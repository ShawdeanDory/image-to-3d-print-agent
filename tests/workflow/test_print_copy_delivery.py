"""打印副本接入；重建/Blender/原生修复替身标明test_fixture。"""
from pathlib import Path
import numpy as np
import pytest
from image_to_3d_print.jobs.service import TaskService
from image_to_3d_print.runtime_contracts import CreateTask
from image_to_3d_print.tools import digest,ToolFailure
from image_to_3d_print.geometry.core import load_mesh
from .test_automatic_generation import automatic
from .test_repaired_delivery import TexturedFixture
from .conftest import pump


def configured(setup_service):
    service,settings,request=automatic(setup_service)
    data=settings.model_dump();data['tools']['print_repair']={'native_python':Path('unused-test-fixture'),'native_paths':[Path('unused-test-fixture')]}
    # 从实际服务端契约加载，不能由客户端注入工具路径。
    settings=type(settings).model_validate(data)
    return TaskService(settings),settings,{**request,'height_value':120.}


def test_policy_snapshot_and_original_stl_binding(setup_service,monkeypatch):
    service,settings,request=configured(setup_service)
    tools=TexturedFixture(monkeypatch)
    run=service.create(CreateTask(request=request),'same')['run_id']
    ctx=service.store.row(run)['context']
    assert ctx['delivery_policy']=='print-copy-color-v1' and not ctx.get('gpu_hole_policy')
    assert not ctx.get('auto_stl_supports')
    row=pump(service,settings,run,tools);assert row['status']=='succeeded',row['context'].get('error')
    delivery=row['response']['delivery'];assert delivery['geometry_policy']=='print_copy_color'
    assert delivery['print_certified'] is False
    artifacts={a['artifact_id']:a for a in row['response']['artifacts']}
    stl=artifacts[delivery['stl_artifact_id']];glb=artifacts[delivery['artifact_id']]
    assert stl['mesh_version']==glb['mesh_version']==delivery['mesh_version']
    assert delivery['stl_support'] is None
    np.testing.assert_allclose(load_mesh(settings.root/stl['relative_path']).extents,load_mesh(settings.root/glb['relative_path']).extents,atol=.01)
    from image_to_3d_print.geometry.glb_preserve import GLBDocument
    exported=GLBDocument(settings.root/glb['relative_path'])
    assert exported.has_uv and exported.tree.get('images')
    assert exported.material_signature()==GLBDocument(tools.original).material_signature()
    original=artifacts[delivery['original_artifact_id']]
    assert digest(settings.root/original['relative_path'])==tools.original_sha
    assert tools.calls.count('reconstruct')==1 and tools.calls.count('export_print_color')==1
    assert 'add_print_supports' not in tools.calls
    assert service.create(CreateTask(request=request),'same')['run_id']==run


@pytest.mark.parametrize('failure',['missing','shape'])
def test_native_failure_keeps_valid_files_and_explains_failure(setup_service,monkeypatch,failure):
    service,settings,request=configured(setup_service);tools=TexturedFixture(monkeypatch,mesh='open_cube.obj')
    def native(mesh,*args):
        if failure=='missing':raise ToolFailure('TOOL_UNAVAILABLE','test_fixture缺原生依赖')
        candidate=mesh.copy();candidate.apply_scale(.5)
        return candidate,{'evidence_origin':'test_fixture'}
    monkeypatch.setattr('image_to_3d_print.print_demo.native_call',native)
    run=service.create(CreateTask(request=request))['run_id'];row=pump(service,settings,run,tools)
    assert row['status']=='succeeded',row['context'].get('error')
    delivery=row['response']['delivery']
    assert delivery['print_check']!='passed' and delivery['repair_attempts']==1
    assert delivery['stl_support'] is None
    assert 'add_print_supports' not in tools.calls
    assert any('打印副本修复失败' in w for w in delivery['warnings'])
    assert digest(tools.original)==tools.original_sha and tools.calls.count('reconstruct')==1


def test_two_round_limit_with_failed_thickness(setup_service,monkeypatch):
    service,settings,request=configured(setup_service);tools=TexturedFixture(monkeypatch,thin=True)
    phases=[]
    def native(mesh,directory,phase,*args):
        phases.append(phase);return mesh.copy(),{'evidence_origin':'test_fixture','phase':phase}
    monkeypatch.setattr('image_to_3d_print.print_demo.native_call',native)
    run=service.create(CreateTask(request=request))['run_id'];row=pump(service,settings,run,tools)
    assert row['status']=='succeeded',row['context'].get('error')
    assert phases==[1,2] and row['response']['delivery']['repair_attempts']==2
    assert row['response']['delivery']['print_check']=='failed'
    assert row['context']['pending'] is None and tools.calls.count('reconstruct')==1


def test_schema_rejects_wrong_stl_and_original_references(setup_service,monkeypatch):
    from image_to_3d_print.runtime_contracts import GenerationTaskResponse
    from pydantic import ValidationError
    service,settings,request=configured(setup_service);tools=TexturedFixture(monkeypatch)
    run=service.create(CreateTask(request=request))['run_id'];row=pump(service,settings,run,tools)
    for field in ['stl_artifact_id','original_artifact_id']:
        response=GenerationTaskResponse.model_validate(row['response']).model_dump(mode='json')
        response['delivery'][field]=response['delivery']['artifact_id']
        with pytest.raises(ValidationError):GenerationTaskResponse.model_validate(response)


def test_native_tool_requires_server_policy_and_current_inspection(setup_service,monkeypatch):
    from image_to_3d_print.geometry.commands import dispatch
    service,settings,request=configured(setup_service);tools=TexturedFixture(monkeypatch)
    run=service.create(CreateTask(request=request))['run_id'];row=pump(service,settings,run,tools)
    response=row['response'];v=response['delivery']['mesh_version']
    command={'run_id':run,'operation':'repair_print_copy','mesh_version':v,'reference_version':v,'phase':1,
        'inspection':response['data']['inspection'],'height_mm':120.,'min_wall_mm':1.2}
    result=dispatch(settings.root,command,settings.tools)
    assert not result.tool.succeeded and result.tool.error.code=='STATE_CONFLICT'
    command['inspection']={**command['inspection'],'mesh_version':'m_'+'f'*24}
    result=dispatch(settings.root,command,settings.tools,automatic_action=True,confirmation_origin='automatic_policy')
    assert not result.tool.succeeded and result.tool.error.code=='STATE_CONFLICT'


def test_download_is_registered_stl_and_read_only(setup_service,monkeypatch):
    from image_to_3d_print.artifacts.stl import delivery_stl
    service,settings,request=configured(setup_service);tools=TexturedFixture(monkeypatch)
    run=service.create(CreateTask(request=request))['run_id'];row=pump(service,settings,run,tools)
    delivery=row['response']['delivery'];stl=next(a for a in row['response']['artifacts'] if a['artifact_id']==delivery['stl_artifact_id'])
    payload,headers=delivery_stl(settings.root,run,row['response'],delivery['mesh_version'])
    assert payload==(settings.root/stl['relative_path']).read_bytes()
    assert headers['X-Print-Certified']=='false' and service.store.row(run)['response']==row['response']


def test_v2_policy_is_snapshotted_and_reaches_both_rounds(setup_service,monkeypatch):
    service,settings,request=configured(setup_service)
    old=service.create(CreateTask(request=request),'old')['run_id']
    settings=settings.model_copy(update={'profile_files':[Path('config/printer-profile-wall05.json')],
        'tools':settings.tools.model_copy(update={'print_repair':settings.tools.print_repair.model_copy(update={'policy':'wall05-components-v2'})})})
    service=TaskService(settings)
    # 旧幂等请求先返回历史任务，不受新配置要求影响。
    assert service.create(CreateTask(request=request),'old')['run_id']==old
    assert service.store.row(old)['context']['print_repair_policy']=='legacy'
    with pytest.raises(ToolFailure):service.create(CreateTask(request=request))
    request={**request,'printer_profile_id':'demo_wall05_v2'}
    tools=TexturedFixture(monkeypatch,thin=True);seen=[]
    def native(mesh,directory,phase,config,*args):
        seen.append((phase,config.policy,args[-1]));return mesh.copy(),{'evidence_origin':'test_fixture'}
    monkeypatch.setattr('image_to_3d_print.print_demo.native_call',native)
    run=service.create(CreateTask(request=request))['run_id']
    row=pump(service,settings,run,tools)
    assert row['status']=='succeeded',row['context'].get('error')
    assert seen==[(1,'wall05-components-v2',.5),(2,'wall05-components-v2',.5)]
    assert row['context']['profile']['min_wall_mm']==.5
    assert row['response']['delivery']['print_check']=='failed'
    assert row['response']['delivery']['stl_artifact_id'] and row['response']['delivery']['artifact_id']


def test_v2_rejected_first_candidate_retains_mesh_and_still_tries_second_round(setup_service,monkeypatch):
    service,settings,request=configured(setup_service)
    settings=settings.model_copy(update={'profile_files':[Path('config/printer-profile-wall05.json')],
        'tools':settings.tools.model_copy(update={'print_repair':settings.tools.print_repair.model_copy(update={'policy':'wall05-components-v2'})})})
    service=TaskService(settings);request={**request,'printer_profile_id':'demo_wall05_v2'}
    tools=TexturedFixture(monkeypatch,thin=True);seen=[]
    def native(mesh,directory,phase,*args):
        seen.append((phase,mesh.extents.copy()))
        candidate=mesh.copy()
        if phase==1:candidate.apply_scale(.5)
        return candidate,{'evidence_origin':'test_fixture'}
    monkeypatch.setattr('image_to_3d_print.print_demo.native_call',native)
    run=service.create(CreateTask(request=request))['run_id'];row=pump(service,settings,run,tools)
    assert row['status']=='succeeded' and [s[0] for s in seen]==[1,2]
    np.testing.assert_allclose(seen[0][1],seen[1][1])
    assert row['context']['repair_attempt_log'][0]['status']=='retained_previous'
    assert row['context']['repair_attempt_log'][0]['details']['shape']['accepted'] is False
    for artifact in row['response']['artifacts']:
        if artifact['relative_path'].endswith('acceptance.json'):
            import json
            record=json.loads((settings.root/artifact['relative_path']).read_text(encoding='utf-8'))
            assert record['candidate_applied']==(record['phase']==2)


def print_first_service(setup_service):
    _,settings,request=configured(setup_service)
    native=settings.tools.print_repair.model_copy(update={'policy':'print-first-v3'})
    settings=settings.model_copy(update={
        'profile_files':[Path('config/printer-profile-wall05.json')],
        'tools':settings.tools.model_copy(update={'print_repair':native})})
    return TaskService(settings),settings,{**request,'printer_profile_id':'demo_wall05_v2'}


def test_print_first_keeps_requested_scale_and_stops_when_single_shell_exceeds_bed(setup_service, monkeypatch):
    service, settings, request = print_first_service(setup_service)
    tools = TexturedFixture(monkeypatch)
    phases = []

    def native(mesh, directory, phase, *args):
        phases.append(phase)
        return mesh.copy(), {'evidence_origin':'test_fixture'}

    monkeypatch.setattr('image_to_3d_print.print_demo.native_call', native)
    run = service.create(CreateTask(request={**request,'height_value':240.}))['run_id']
    row = pump(service, settings, run, tools)
    assert row['status'] == 'succeeded'
    response = row['response']
    delivery = response['delivery']
    assert delivery['print_check'] == 'failed'
    assert delivery['stl_support']['status'] == 'blocked'
    assert delivery['dimensions_mm'] == pytest.approx([240.,240.,240.])
    assert delivery['mesh_version'] == response['data']['inspection']['mesh_version']
    assert phases == [] and delivery['repair_attempts'] == 0
    assert any('超出打印空间' in item and '220.0mm' in item for item in delivery['warnings'])


def test_print_first_retries_and_accepts_changed_shape(setup_service,monkeypatch):
    service,settings,request=print_first_service(setup_service)
    tools=TexturedFixture(monkeypatch,thin=True)
    calls=[]

    def native(mesh,directory,phase,*args):
        calls.append(phase)
        candidate=mesh.copy()
        if phase==1:candidate.apply_scale([1.,1.,.75])
        if phase==2:candidate.apply_scale([1.10,1.,1.])
        if phase==3:
            candidate.apply_scale([1.005,1.,1.])
            backup=directory/'post-local-repair'/'before-component-removal.stl'
            backup.parent.mkdir()
            mesh.export(backup)
            tools.thin=False
        return candidate,{'evidence_origin':'test_fixture','phase':phase,'offset_mm':0 if phase==1 else .35}

    def reject_iou(*args):
        pytest.fail('打印优先策略不调用旧的全局保形门槛')

    monkeypatch.setattr('image_to_3d_print.print_demo.native_call',native)
    monkeypatch.setattr('image_to_3d_print.print_demo.shape_gate',reject_iou)
    run=service.create(CreateTask(request=request))['run_id']
    row=pump(service,settings,run,tools)
    assert row['status']=='succeeded',row['context'].get('error')
    delivery=row['response']['delivery']
    assert calls==[1,2,3] and delivery['repair_attempts']==3
    attempts=row['context']['repair_attempt_log']
    assert [a['status'] for a in attempts] == ['rejected','rejected','applied']
    assert len({a['mesh_version'] for a in attempts}) == 1
    assert attempts[0]['details']['main_structure']['accepted'] is False
    assert 'thickening_shape' not in attempts[0]['details']
    assert attempts[1]['details']['thickening_shape']['accepted'] is False
    assert attempts[2]['details']['thickening_shape']['accepted'] is True
    assert row['response']['data']['state']['repair_round']==3
    assert delivery['print_check']=='passed' and delivery['dimensions_mm'][0]==pytest.approx(120.6)
    assert delivery['stl_support']['status']=='not_required'
    assert delivery['stl_support']['artifact_id']==delivery['stl_artifact_id']
    assert any(a['artifact_id'].endswith('_pre_local_removal') for a in row['response']['artifacts'])
    assert tools.calls.count('add_print_supports')==1
    assert digest(tools.original)==tools.original_sha


@pytest.mark.parametrize('last_round_passes', [False, True])
def test_print_first_runs_ninth_candidate_and_checks_support(setup_service,monkeypatch,last_round_passes):
    service,settings,request=print_first_service(setup_service)
    tools=TexturedFixture(monkeypatch,thin=True)
    calls=[]

    def native(mesh,directory,phase,*args):
        calls.append(phase)
        if phase==9 and last_round_passes:
            tools.thin=False
        return mesh.copy(),{'evidence_origin':'test_fixture','phase':phase}

    monkeypatch.setattr('image_to_3d_print.print_demo.native_call',native)
    run=service.create(CreateTask(request=request))['run_id']
    row=pump(service,settings,run,tools)
    assert row['status']=='succeeded',row['context'].get('error')
    delivery=row['response']['delivery']
    assert calls==list(range(1,10)) and delivery['repair_attempts']==9
    if last_round_passes:
        assert delivery['print_check']=='passed'
        assert delivery['stl_support']['artifact_id']==delivery['stl_artifact_id']
        assert tools.calls.count('add_print_supports')==1
    else:
        assert delivery['print_check']=='failed' and delivery['stl_support']['status']=='blocked'
        assert delivery['stl_support']['artifact_id'] is None
        assert 'add_print_supports' not in tools.calls
        assert any('方案均已尝试' in warning for warning in delivery['warnings'])
