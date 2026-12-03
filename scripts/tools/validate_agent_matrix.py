"""在独立存储运行固定开发图，保留真实Agent、模型和交付证据。"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sys

from fastapi.testclient import TestClient

from image_to_3d_print.api.app import create_app
from image_to_3d_print.geometry.core import load_mesh
from image_to_3d_print.jobs.config import LLMConfig, Settings
from image_to_3d_print.jobs.processes import SingleWorker
from image_to_3d_print.jobs.worker import Worker
from image_to_3d_print.schemas.common import MeshInspection
from image_to_3d_print.tools import digest


CASES = ('dev_n01', 'dev_n02', 'dev_n04', 'dev_n05')
OPTIONAL_CASES = ('dev_n03', 'dev_n06', 'eval_n03')
PROFILE = 'demo_wall05_v2'
HEIGHT_MM = 120


def collect(client, storage, run, prior, height_mm):
    response = client.get(f'/api/v1/model-tasks/{run}/runtime')
    response.raise_for_status()
    runtime = response.json()
    data = runtime['response']
    validation = []
    files = {}
    delivery = data.get('delivery')
    checks = (data.get('data') or {}).get('inspection') or {}
    reports = [item for item in data['artifacts'] if item['kind']=='quality_report'
               and Path(item['relative_path']).name=='quality.json']
    report = {}
    if reports:
        exported = client.get(f'/api/v1/model-tasks/{run}/artifacts/{reports[-1]["artifact_id"]}')
        exported.raise_for_status()
        report = exported.json()
        if report['status']!=data['status']:
            validation.append('终态报告状态不一致')
    operations = report.get('operations', [])
    reconstruction = [step['result'] for step in operations if step['operation']=='reconstruct']
    if delivery:
        artifacts = {item['artifact_id']: item for item in data['artifacts']}
        for kind, field in [('glb', 'artifact_id'), ('stl', 'stl_artifact_id')]:
            artifact = artifacts.get(delivery.get(field))
            if artifact is None:
                validation.append(f'未交付{kind}文件')
                continue
            if artifact['mesh_version']!=delivery['mesh_version']:
                validation.append(f'{kind}版本不一致')
            file = storage / artifact['relative_path']
            file_sha256 = digest(file)
            contents = client.get(f'/api/v1/model-tasks/{run}/artifacts/{artifact["artifact_id"]}')
            if contents.status_code!=200 or hashlib.sha256(contents.content).hexdigest()!=file_sha256:
                validation.append(f'{kind}下载不匹配')
            model = load_mesh(file)
            if abs(model.extents[2]-height_mm)>1.5:
                validation.append(f'{kind}目标高度不符')
            files[kind] = {'artifact_id': artifact['artifact_id'],'relative_path': artifact['relative_path'],
                           'sha256': file_sha256,'dimensions_mm': model.extents.tolist(),'faces': len(model.faces)}
        if checks and delivery['mesh_version']!=checks.get('mesh_version'):
            validation.append('交付与检查版本不一致')
        if not checks and delivery['print_check']!='not_run':
            validation.append('缺检查报告却登记了检查结论')
        if delivery['print_check']=='passed' and not (checks and MeshInspection.model_validate(checks).ready_for_print):
            validation.append('未取得通过结论却标记通过')
        if delivery['print_check']!='passed' and (delivery.get('stl_support') or {}).get('artifact_id'):
            validation.append('未通过检查却暴露支撑版本')
        if prior:
            wrong = client.get(f'/api/v1/model-tasks/{prior}/artifacts/{delivery["artifact_id"]}')
            if wrong.status_code!=404:
                validation.append('跨任务产物请求未拒绝')
    if data['status']=='succeeded' and (not delivery or len(reconstruction)!=1):
        validation.append('完成时缺同任务交付或执行了多次重建')
    return {'run_id': run,'status': data['status'],'error': data.get('error'),
            'active_seconds': runtime['resources']['active_seconds'],'tool_calls': runtime['resources']['tool_calls'],
            'operations': [o['operation'] for o in operations],
            'reconstruction': reconstruction,'delivery': delivery,'checks': checks.get('checks',[]),
            'repair_attempts': report.get('repair_attempt_log',[]),'files': files,
            'consistency_failures': validation}


def run_matrix(project, config, output, selected, height_mm):
    live = Settings.model_validate_json(config.read_text(encoding='utf-8'))
    if output.is_relative_to(live.root.resolve()) or output.exists():
        raise ValueError('选择生产存储之外尚不存在的独立输出目录')
    required = ('scripts/tools/resident_model_worker.py', 'scripts/tools/model_worker.py',
                'scripts/tools/blender_worker.py', 'scripts/tools/print_repair_worker.py',
                'locks/linux-geometry-tools.json')
    missing = [relative for relative in required if not (project/relative).is_file()]
    if missing:
        raise ValueError('测试工作区缺少运行资源：'+'、'.join(missing))
    settings = live.model_copy(update={'root': output/'storage','llm': LLMConfig(),'api_token_env': 'I3D_MATRIX_ACCESS'})
    os.environ.pop('I3D_MATRIX_ACCESS',None)
    dataset = json.loads((project/'evals/dataset_v1.json').read_text(encoding='utf-8'))
    cases = {row['case_id']: row for row in dataset['cases']
             if row['case_id'] in (*CASES,*OPTIONAL_CASES) and row['split']!='holdout'}
    if not set(selected)<=cases.keys():
        raise ValueError('固定开发案例不完整')
    worker = Worker(settings)
    summary = {'evaluation_kind': 'real_development_images_with_worker','dataset': dataset['dataset_version'],
               'profile': PROFILE,'height_mm': height_mm,'export_target_faces': 50000,'texture_size': 2048,
               'cases': [],'boundaries': {}}

    def save():
        (output/'result.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')

    with TestClient(create_app(settings)) as client, SingleWorker(settings.root):
        try:
            wrong = client.post('/api/v1/assets',files={'file':('broken.png',b'invalid PNG','image/png')})
            summary['boundaries']['invalid_upload'] = wrong.status_code
            prior = None
            for key in selected:
                source = project/cases[key]['asset_path']
                asset = client.post('/api/v1/assets',files={'file':(source.name,source.read_bytes(),'image/png')})
                asset.raise_for_status()
                request = {'image_asset_id':asset.json()['asset_id'],'height_value':height_mm,'height_unit':'mm',
                           'scale_source':'user_target','orientation':{'up_axis':'z','confirmed':True},
                           'printer_profile_id':PROFILE}
                task = {'request': request,'backend': 'trellis2_candidate',
                        'export_target_faces': 50000,'texture_size': 2048}
                if prior is None:
                    missing = client.post('/api/v1/model-tasks',json={**task,'request':{**request,'height_value':None}})
                    summary['boundaries']['missing_scale'] = missing.status_code
                headers = {'Idempotency-Key': f'matrix-{key}'}
                created = client.post('/api/v1/model-tasks',json=task,headers=headers)
                created.raise_for_status()
                run = created.json()['run_id']
                duplicate = client.post('/api/v1/model-tasks',json=task,headers=headers)
                duplicate.raise_for_status()
                changed = client.post('/api/v1/model-tasks',json={**task,'request':{**request,'height_value':height_mm+1}},headers=headers)
                entry = {'case_id':key,'split':cases[key]['split'],'source':cases[key]['asset_path'],
                         'image_sha256':digest(source),'run_id':run,
                         'idempotent':duplicate.json()['run_id']==run,'idempotency_conflict_http':changed.status_code}
                summary['cases'].append(entry)
                save()
                worker.run_once()
                entry.update(collect(client,settings.root,run,prior,height_mm))
                prior = run
                save()
                print(json.dumps({k:entry.get(k) for k in ('case_id','status','error','active_seconds','tool_calls','consistency_failures')},
                                 ensure_ascii=False),flush=True)
        finally:
            worker.models.stop()
            save()


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project',type=Path,required=True)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--height-mm',type=float,default=HEIGHT_MM)
    parser.add_argument('--cases',nargs='+',choices=(*CASES,*OPTIONAL_CASES),default=CASES)
    args = parser.parse_args()
    if len(set(args.cases))!=len(args.cases):
        parser.error('每个案例在同一矩阵中最多运行一次')
    if not math.isfinite(args.height_mm) or args.height_mm<=0:
        parser.error('测试高度必须是有限正数')
    sys.exit(run_matrix(args.project.resolve(),args.config.resolve(),args.output.resolve(),args.cases,args.height_mm))
