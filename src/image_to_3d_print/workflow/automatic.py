"""一次提交的GLB生成图；自动策略、检查结论和实际打印认证分别记录。"""
import copy
import math
import time
from langgraph.graph import StateGraph,START,END
from ..geometry.commands import dispatch
from ..geometry.core import MeshStore,load_mesh,topology
from ..image.assets import AutomaticInputAcceptance
from ..schemas.task import ModelTaskRequest
from ..schemas.common import MeshInspection
from ..tools import ToolFailure,ToolOutcome
from ..runtime_contracts import GenerationDelivery,OriginalGLBDelivery,STLSupport,print_check_for
from ..print_config import PRINT_FIRST_ATTEMPTS, PRINT_FIRST_POLICY
from ..reports.quality import write_quality
from .state import save_context,fail
from .llm import LanguageModel


def fitting_height(inspection, bed_size):
    if not (inspection and inspection.dimensions_mm and bed_size
            and any(c.name=='build_volume' and c.status=='fail' for c in inspection.checks)):
        return None
    dimensions=inspection.dimensions_mm
    ratio=min(capacity/extent for capacity,extent in zip(bed_size,dimensions,strict=True))
    return math.floor(dimensions[2]*ratio*10)/10


def build_generation_graph(settings,store,checkpointer,tool_dispatch=dispatch,language_model=None):
    root=store.root;started=time.perf_counter();llm=language_model or LanguageModel(settings.llm)

    def persist(ctx,kind='progress',data=None):save_context(store,ctx,kind,data)

    def tool(ctx,operation,**arguments):
        if store.row(ctx['run_id'])['status']=='cancel_requested':raise ToolFailure('STATE_CONFLICT','任务已请求取消')
        if ctx['tool_calls']>=settings.max_tool_calls:raise ToolFailure('BUDGET_NOT_CONFIGURED','工具调用上限已达')
        ctx['tool_calls']+=1;ctx['inflight']=operation
        persist(ctx,'tool_started',{'operation':operation,'origin':'automatic_policy'})
        outcome=ToolOutcome.model_validate(tool_dispatch(root,{'run_id':ctx['run_id'],'operation':operation,**arguments},settings.tools,
            human_action=False,confirmation_origin='automatic_policy',automatic_action=True,automatic_input=True))
        if str(outcome.tool.run_id)!=ctx['run_id'] or any(str(a.run_id)!=ctx['run_id'] for a in outcome.artifacts):
            raise ToolFailure('STATE_CONFLICT','工具返回了其他任务产物')
        ids={a['artifact_id'] for a in ctx['artifacts']}|{a.artifact_id for a in outcome.artifacts}
        evidence={e['evidence_id'] for e in ctx['evidence']}|{e.evidence_id for e in outcome.evidence}
        if not set(outcome.tool.artifact_ids)<=ids or not set(outcome.tool.evidence_ids)<=evidence:
            raise ToolFailure('STATE_CONFLICT','工具证据引用无效')
        frames=outcome.tool.data.get('artifact_frames',{})
        if not set(frames)<=ids or any(f not in {'z_up','y_up'} for f in frames.values()):raise ToolFailure('STATE_CONFLICT','显示坐标无效')
        ctx['artifacts'].extend(a.model_dump(mode='json') for a in outcome.artifacts)
        ctx['evidence'].extend(e.model_dump(mode='json') for e in outcome.evidence)
        ctx.setdefault('artifact_frames',{}).update(frames)
        ctx['operations'].append({'operation':operation,'mesh_version':ctx.get('mesh_version'),'origin':'automatic_policy','result':outcome.tool.model_dump(mode='json')})
        ctx.pop('inflight',None)
        if outcome.tool.succeeded and operation in {'reconstruct','clean','scale','apply','repair_print_copy'}:
            version=outcome.tool.data['mesh_version'];source=MeshStore(root).get(ctx['run_id'],version)
            ctx.update(mesh_version=version,repair_round=source.repair_round,inspection=None)
        if not outcome.tool.succeeded:raise ToolFailure(outcome.tool.error.code,outcome.tool.error.message)
        return outcome

    def choose_repair(ctx):
        source=MeshStore(root).get(ctx['run_id'],ctx['mesh_version']);mesh=load_mesh(root/source.relative_path);facts=topology(mesh)
        tried={(x['mesh_version'],x['operation']) for x in ctx.get('repair_attempt_log',[])}
        options=[]
        if facts['boundary_edge_count']:options.append({'operation':'fill_small_holes','max_perimeter_mm':40.})
        if facts['component_count']>1 and not facts['non_manifold_edge_count'] and not facts['non_manifold_vertex_count']:
            parts=list(mesh.split(only_watertight=False));area=sum(p.area for p in parts)
            small=[i for i,p in enumerate(parts) if p.area<=area*.01 and len(p.faces)<=len(mesh.faces)*.01]
            if small and len(small)<len(parts):options.append({'operation':'remove_components','remove_components':small})
        # 新任务的减面只由本次有效预算决定，不能再落回固定10万上限。
        if not ctx.get('mesh_budget') and facts['face_count']>100000:
            options.append({'operation':'simplify','target_faces':100000,'min_wall_mm':float(ctx['profile']['min_wall_mm'])})
        return next((o for o in options if (source.mesh_version,o['operation']) not in tried),None)

    def budget_request(ctx):
        budget=ctx.get('mesh_budget')
        if not budget:return None
        mesh=load_mesh(root/MeshStore(root).get(ctx['run_id'],ctx['mesh_version']).relative_path)
        target=budget.get('effective_target_faces',budget['target_faces'])
        if len(mesh.faces)<=target:return None
        tried=budget.setdefault('attempted_targets',[])
        targets=(target,) if budget.get('selection_source')=='manual' else (10000,30000,100000)
        candidate=next((t for t in targets if t>=target and t<len(mesh.faces) and t not in tried),None)
        if candidate is None:return None
        tried.append(candidate)
        return {'operation':'simplify','target_faces':candidate,'min_wall_mm':float(ctx['profile']['min_wall_mm'])}

    def support_result(ctx, status, body_artifact_id):
        if ctx.get('print_repair_policy')!=PRINT_FIRST_POLICY or not ctx.get('auto_stl_supports'):
            return None
        if status!='passed':
            return STLSupport(status='blocked',reason='最终几何复检未通过，支撑STL尚不可用')
        try:
            result=tool(ctx,'add_print_supports',mesh_version=ctx['mesh_version'],body_artifact_id=body_artifact_id,
                        inspection=ctx['inspection'],profile=ctx['profile'])
        except ToolFailure as exc:
            if exc.code=='STATE_CONFLICT':raise
            return STLSupport(status='failed',reason=str(exc)[:300])
        data=result.tool.data
        return STLSupport(status=data['status'],artifact_id=data['artifact_id'],pillar_count=data['pillar_count'],
                          blocked_samples=data.get('blocked_samples',0),top_gap_mm=data.get('top_gap_mm'))

    def node(name):
        def execute(state):
            ctx=copy.deepcopy(state['ctx']);ctx['next']='finish'
            print_first=ctx.get('print_repair_policy')==PRINT_FIRST_POLICY
            if ctx['status'] in {'failed','cancelled','succeeded'}:return {'ctx':ctx}
            try:
                if store.row(ctx['run_id'])['status']=='cancel_requested':
                    ctx.update(status='cancelled',pending=None,error=None);return {'ctx':ctx}
                ctx.update(status='running',pending=None)
                if name=='prepare':
                    ctx['stage']='preprocess'
                    outcome=tool(ctx,'prepare_image',asset_id=ctx['request']['image_asset_id'],preprocessing='official_input')
                    report=next(a for a in outcome.artifacts if a.artifact_id.endswith('_report'))
                    ctx['prepared_outcome']=str((root/report.relative_path).parent.relative_to(root)/'outcome.json').replace('\\','/')
                    ctx['prepared']=outcome.tool.data;ctx['next']='reconstruct'
                    if ctx.get('face_budget_policy')=='image-complexity-v1':
                        analyzed=tool(ctx,'analyze_complexity',asset_id=ctx['request']['image_asset_id'])
                        if analyzed.tool.data.get('asset_id')!=ctx['request']['image_asset_id']:
                            raise ToolFailure('STATE_CONFLICT','复杂度分析不属于本次图片')
                        from ..image.complexity import ImageComplexity
                        ctx['mesh_budget']=ImageComplexity.model_validate(analyzed.tool.data['analysis']).model_dump(mode='json')
                        requested=(ctx.get('export_options') or {}).get('export_target_faces')
                        ctx['mesh_budget'].update(requested_target_faces=requested,
                            effective_target_faces=requested if requested is not None else ctx['mesh_budget']['target_faces'],
                            selection_source='manual' if requested is not None else 'automatic')
                elif name=='reconstruct':
                    ctx['stage']='reconstruct'
                    review=AutomaticInputAcceptance(asset_id=ctx['request']['image_asset_id'],foreground_artifact_id=ctx['prepared']['foreground_artifact_id'])
                    args={'reconstruction_profile':ctx['reconstruction_profile']} if ctx.get('reconstruction_profile') else {}
                    if ctx.get('gpu_hole_policy')=='gpu-boundary-fill-v1':args['gpu_hole_repair']=True
                    if ctx['backend']=='trellis2_candidate':
                        args.update({k:v for k,v in (ctx.get('export_options') or {}).items() if v is not None})
                        if ctx.get('delivery_policy') in {'original-glb-v1','repaired-glb-v1','print-copy-v1','print-copy-color-v1'} and 'export_target_faces' not in args and ctx.get('mesh_budget'):
                            args['export_target_faces']=ctx['mesh_budget'].get('effective_target_faces',ctx['mesh_budget']['target_faces'])
                    outcome=tool(ctx,'reconstruct',backend=ctx['backend'],prepared_outcome=ctx['prepared_outcome'],review=review.model_dump(),**args)
                    ctx['reconstruction_metrics']=outcome.tool.data.get('model');ctx['next']='clean'
                    gpu=(ctx['reconstruction_metrics'] or {}).get('gpu_boundary_repair')
                    if gpu:
                        ctx['gpu_boundary_repair']=gpu
                        used=gpu.get('attempts',0)
                        if type(used)!=int or not 0<=used<=2:raise ToolFailure('STATE_CONFLICT','GPU修补轮数证据无效')
                        ctx['repair_attempts']=used
                        for record in gpu.get('rounds',[]):
                            ctx.setdefault('repair_attempt_log',[]).append({'attempt':record['round'],'mesh_version':ctx['mesh_version'],
                                'operation':'gpu_boundary_fill','status':'applied' if record['accepted'] else 'rejected',
                                'origin':'automatic_policy','details':record})
                        ctx['warnings'].append(gpu['warning'])
                elif name=='clean':
                    ctx['stage']='repair';tool(ctx,'clean',mesh_version=ctx['mesh_version']);ctx['next']='scale'
                elif name=='scale':
                    ctx['stage']='scale';tool(ctx,'scale',mesh_version=ctx['mesh_version'],request=ctx['request']);ctx['next']='inspect'
                elif name=='inspect':
                    ctx['stage']='inspect'
                    outcome=tool(ctx,'inspect',mesh_version=ctx['mesh_version'],profile=ctx['profile'],height_mm=ModelTaskRequest.model_validate(ctx['request']).height_mm)
                    inspection=MeshInspection.model_validate(outcome.tool.data['inspection'])
                    if inspection.mesh_version!=ctx['mesh_version']:raise ToolFailure('STATE_CONFLICT','检查版本不匹配')
                    ctx['inspection']=inspection.model_dump(mode='json');ctx.setdefault('inspection_history',[]).append(ctx['inspection'])
                    mesh=load_mesh(root/MeshStore(root).get(ctx['run_id'],ctx['mesh_version']).relative_path)
                    faces=len(mesh.faces)
                    if print_first:
                        from ..geometry.print_structure import checked_floor_depth
                        height=ModelTaskRequest.model_validate(ctx['request']).height_mm
                        ctx['can_trim_oversized_floor']=checked_floor_depth(mesh,inspection,height) is not None
                    score=(sum(c.status=='not_run' for c in inspection.checks),sum(c.status=='fail' for c in inspection.checks),inspection.boundary_edge_count+inspection.non_manifold_edge_count+inspection.non_manifold_vertex_count,faces)
                    best=ctx.get('best_checked')
                    best_score=tuple(best['score']) if best else ()
                    if print_first:
                        checks={c.name:c for c in inspection.checks}
                        wall=checks.get('wall_thickness')
                        thin=(wall.value or {}).get('thin_face_count',0) if wall and isinstance(wall.value,dict) else 0
                        intersections=checks.get('self_intersection')
                        intersects=intersections.value if intersections and type(intersections.value)==int else 0
                        score=(not inspection.ready_for_print,*score[:3],max(0,inspection.component_count-1),intersects,thin,faces)
                    elif ctx.get('print_repair_policy')=='wall05-components-v2':
                        score=(not inspection.ready_for_print,*score[:3],max(0,inspection.component_count-1),faces)
                    comparison_score=score
                    if print_first and len(best_score)==8 and wall and wall.status=='fail':
                        old_wall=next((c for c in best['inspection']['checks'] if c['name']=='wall_thickness'),None)
                        old_area=(old_wall.get('details') or {}).get('flagged_area_mm2') if old_wall else None
                        area=wall.details.get('flagged_area_mm2')
                        # 三角面加密会改变命中数。仅当两次检查均有面积时使用同单位比较。
                        if type(area) in (int,float) and type(old_area) in (int,float):
                            comparison_score=(*score[:6],area,score[7])
                            best_score=(*best_score[:6],old_area,best_score[7])
                    if not best or best_score>comparison_score:
                        ctx['best_checked']={'score':list(score),'mesh_version':ctx['mesh_version'],'inspection':ctx['inspection']}
                    ctx['next']='plan'
                elif name=='plan':
                    inspection=MeshInspection.model_validate(ctx['inspection']) if ctx.get('inspection') else None
                    if ctx.get('delivery_policy') in {'print-copy-v1','print-copy-color-v1'}:
                        # 单独打印政策不做后续减面，也不先消耗GPU补片轮数。
                        limit=PRINT_FIRST_ATTEMPTS if print_first else 2
                        exhausted=ctx.get('repair_attempts',0)>=limit
                        # 修复与复检需要2次调用，给原件、彩色/单色导出和支撑保留4次。
                        budget_low=print_first and settings.max_tool_calls-ctx['tool_calls']<6
                        oversized=(print_first and ctx.get('repair_attempts',0)==0 and inspection is not None
                                   and inspection.component_count==1
                                   and not ctx.get('can_trim_oversized_floor',False)
                                   and fitting_height(inspection,ctx['profile'].get('build_volume_mm')) is not None)
                        if oversized:
                            ctx['warnings'].append('已保留请求高度，跳过超出打印空间的单主体网格修复。')
                            ctx['next']='deliver'
                        elif inspection is None or inspection.ready_for_print or exhausted or budget_low or ctx.get('print_copy_blocked'):
                            if print_first and (inspection is None or not inspection.ready_for_print):
                                if exhausted:ctx['warnings'].append('已有打印修复方案均已尝试，剩余缺陷见复检报告。')
                                elif budget_low:ctx['warnings'].append('已用完本任务的修复工具调用预算，剩余缺陷见复检报告。')
                            ctx['next']='deliver'
                        else:
                            if print_first and ctx.get('best_checked'):
                                best=ctx['best_checked']
                                ctx.update(mesh_version=best['mesh_version'],inspection=best['inspection'])
                                ctx['repair_round']=MeshStore(root).get(ctx['run_id'],ctx['mesh_version']).repair_round
                            ctx.setdefault('print_copy_reference',ctx['mesh_version'])
                            ctx['repair_attempts']=ctx.get('repair_attempts',0)+1
                            ctx.setdefault('repair_attempt_log',[]).append({'attempt':ctx['repair_attempts'],
                                'mesh_version':ctx['mesh_version'],'operation':'repair_print_copy','status':'planned','origin':'automatic_policy'})
                            ctx['next']='print_repair'
                        persist(ctx,'node_completed',{'node':name,'origin':'automatic_policy'})
                        return {'ctx':ctx}
                    request=budget_request(ctx) if ctx.get('repair_attempts',0)<2 else None
                    adaptive=request is not None
                    if (inspection is not None and inspection.ready_for_print and not adaptive) or ctx.get('repair_attempts',0)>=2:
                        ctx['next']='deliver'
                    else:
                        request=request or choose_repair(ctx)
                        if request is None:
                            ctx['warnings'].append('没有适用的受控修复操作，保留当前有效网格。');ctx['next']='deliver'
                        else:
                            ctx['repair_attempts']=ctx.get('repair_attempts',0)+1
                            ctx.setdefault('repair_attempt_log',[]).append({'attempt':ctx['repair_attempts'],'mesh_version':ctx['mesh_version'],'operation':request['operation'],'target_faces':request.get('target_faces'),'adaptive_budget':adaptive,'status':'planned','origin':'automatic_policy'})
                            ctx['adaptive_proposal']=adaptive
                            ctx['auto_request']=request;ctx['next']='propose'
                elif name=='propose':
                    ctx['stage']='repair'
                    extra={'adaptive_budget':True} if ctx.get('adaptive_proposal') else {}
                    result=tool(ctx,'propose',mesh_version=ctx['mesh_version'],request=ctx['auto_request'],**extra)
                    ctx['proposal']=result.tool.data['proposal'];ctx['next']='confirm'
                elif name=='confirm':
                    ctx['stage']='repair'
                    tool(ctx,'confirm',proposal_id=ctx['proposal']['proposal_id'],reviewer='automatic_policy_v1',accepted=True)
                    ctx['next']='apply'
                elif name=='apply':
                    ctx['stage']='repair';tool(ctx,'apply',proposal_id=ctx['proposal']['proposal_id'])
                    ctx['repair_attempt_log'][-1]['status']='applied';ctx['next']='inspect'
                elif name=='print_repair':
                    ctx['stage']='repair'
                    policy={'policy':ctx['print_repair_policy']} if ctx.get('print_repair_policy') else {}
                    result=tool(ctx,'repair_print_copy',mesh_version=ctx['mesh_version'],reference_version=ctx['print_copy_reference'],
                        phase=ctx['repair_attempts'],inspection=ctx['inspection'],
                        height_mm=ModelTaskRequest.model_validate(ctx['request']).height_mm,min_wall_mm=ctx['profile']['min_wall_mm'],**policy)
                    ctx['repair_attempt_log'][-1].update(status='retained_previous' if result.tool.data.get('retained_previous') else 'applied',details=result.tool.data['print_copy'])
                    if result.tool.data.get('retained_previous'):
                        ctx['warnings'].append('第一轮候选未通过保形，保留上一有效几何并继续末轮修复。')
                    method=result.tool.data['print_copy'].get('method',{})
                    removed=sum(len(method.get(key,{}).get('removed_components',[])) for key in ('components','post_local_components'))
                    if removed:ctx['warnings'].append(f'末轮融合后删除仍分离的副壳体{removed}个，原件和删除前候选后台保留。')
                    ctx['next']='inspect'
                elif name=='deliver':
                    ctx['stage']='export'
                    best=ctx.get('best_checked')
                    if best:
                        ctx.update(mesh_version=best['mesh_version'],inspection=best['inspection'])
                        ctx['repair_round']=MeshStore(root).get(ctx['run_id'],ctx['mesh_version']).repair_round
                    original=ctx.get('delivery_policy')=='original-glb-v1'
                    print_copy=ctx.get('delivery_policy') in {'print-copy-v1','print-copy-color-v1'}
                    original_data=tool(ctx,'export_original_glb',mesh_version=ctx['mesh_version']).tool.data if print_copy else None
                    colored=ctx.get('delivery_policy')=='print-copy-color-v1'
                    operation='export_original_glb' if original else (
                        'export_print_color' if colored else 'export_print_copy') if print_copy else 'export_glb'
                    try:
                        data=tool(ctx,operation,mesh_version=ctx['mesh_version']).tool.data
                    except ToolFailure as exc:
                        if not (print_first and colored and exc.code in {'INVALID_ARGUMENT','REFERENCE_NOT_FOUND'}):raise
                        data=tool(ctx,'export_print_copy',mesh_version=ctx['mesh_version']).tool.data
                        colored=False
                        ctx['warnings'].append('彩色贴图转移失败，提供同版单色GLB与STL：'+str(exc)[:150])
                    inspected_version=data.get('inspection_mesh_version') if original else data.get('mesh_version')
                    if inspected_version!=ctx['mesh_version'] or data.get('independent_readback') is not True:
                        raise ToolFailure('STATE_CONFLICT','GLB缺少本版本独立读回证据')
                    if data.get('appearance',{}).get('warning'):ctx['warnings'].append(data['appearance']['warning'])
                    inspection=MeshInspection.model_validate(ctx['inspection']) if ctx.get('inspection') else None
                    status=print_check_for(inspection)
                    suggested=fitting_height(inspection,ctx['profile'].get('build_volume_mm')) if print_first else None
                    if suggested is not None:
                        warning='当前尺寸超出打印空间。'
                        if suggested>0:
                            warning+=f'保持当前比例与朝向时，可将目标高度调到{suggested:.1f}mm以内，或选择更大的打印空间。'
                        ctx['warnings'].append(warning)
                    if status!='passed':
                        checks=inspection.checks if inspection is not None else []
                        unresolved=[f'{c.name}={c.status}' for c in checks if c.status in {'fail','not_run'} or (c.status=='warn' and c.name!='overhang')]
                        reason='、'.join(unresolved) or '未取得完整检查结果'
                        limit='已达2轮修复上限，' if not print_first and ctx.get('repair_attempts',0)>=2 else ''
                        ctx['warnings'].append(f'{limit}保留最佳有效GLB；打印检查未通过或未完整执行：{reason}。不能作为打印合格证明。')
                    if original:
                        ctx['warnings'].append('交付原始GLB，未应用目标毫米尺寸或副本修复；打印检查属于另一个副本版本。')
                        ctx['delivery']=OriginalGLBDelivery(artifact_id=data['artifact_id'],mesh_version=data['mesh_version'],
                            inspection_mesh_version=ctx['mesh_version'],source_sha256=data['source_sha256'],
                            independent_readback=True,inspection_print_check=status,repair_attempts=ctx.get('repair_attempts',0),warnings=ctx['warnings']).model_dump(mode='json')
                    else:
                        support=support_result(ctx,status,data['stl_artifact_id']) if print_copy else None
                        ctx['delivery']=GenerationDelivery(artifact_id=data['artifact_id'],mesh_version=ctx['mesh_version'],
                            independent_readback=True,print_check=status,repair_attempts=ctx.get('repair_attempts',0),dimensions_mm=data['dimensions_mm'],warnings=ctx['warnings'],
                            stl_support=support,
                            **({'geometry_policy':'print_copy_color' if colored else 'print_copy','stl_artifact_id':data['stl_artifact_id'],
                                'original_artifact_id':original_data['artifact_id']} if print_copy else {})).model_dump(mode='json')
                    ctx['export_data']=data;ctx['next']='explain' if settings.llm.configured else 'finish'
                    if ctx.get('mesh_budget'):
                        inspected_faces=len(load_mesh(root/MeshStore(root).get(ctx['run_id'],ctx['mesh_version']).relative_path).faces)
                        actual=data['face_count'] if original else inspected_faces
                        target=ctx['mesh_budget'].get('effective_target_faces',ctx['mesh_budget']['target_faces'])
                        ctx['mesh_budget'].update(actual_faces=actual,mesh_version=data['mesh_version'] if original else ctx['mesh_version'],
                            inspection_actual_faces=inspected_faces,
                            target_met=actual<=target,
                            fallback_reason=None if actual<=target else '原始生成网格未达到目标面数，按原件交付，不用副本替代' if original else
                            '打印修复保留通过或检查较好的网格，实际面数可能高于生成目标' if print_first else '目标面数未通过保形/缺陷门槛或已达2轮，保留检查较好的有效版本')
                elif name=='eye_texture':
                    # 只接住旧检查点，不执行原试用或重复重建。
                    ctx['stage']='export';ctx['next']='explain' if settings.llm.configured else 'finish'
                    ctx['delivery']['appearance_artifact_id']=None
                    ctx['warnings'].append('局部外观试用已回退，保留原始GLB。')
                elif name=='explain':
                    inspection=ctx.get('inspection') or {}
                    ctx['explanation']=llm.call(ctx,store,'explain',{'mesh_version':ctx['mesh_version'],
                        'checks':[{k:c[k] for k in ['name','status','value','threshold']} for c in inspection.get('checks',[])],
                        'delivery':ctx['delivery']}).explanation
                persist(ctx,'node_completed',{'node':name,'origin':'automatic_policy'})
            except (ToolFailure,ValueError,OSError,KeyError,StopIteration) as exc:
                code=exc.code if isinstance(exc,ToolFailure) else 'TOOL_UNAVAILABLE'
                if name=='print_repair' and code not in {'STATE_CONFLICT','BUDGET_NOT_CONFIGURED'}:
                    attempted=ctx['operations'][-1] if ctx['operations'] else {}
                    details=attempted.get('result',{}).get('data',{}).get('print_copy') if attempted.get('operation')=='repair_print_copy' else None
                    rejected=details and details.get('candidate_applied') is False
                    ctx['repair_attempt_log'][-1].update(status='rejected' if rejected else 'failed',
                        error={'code':code,'message':str(exc)[:300]})
                    if rejected:ctx['repair_attempt_log'][-1]['details']=details
                    ctx['warnings'].append('打印副本修复失败，保留最佳有效版本：'+str(exc)[:200])
                    if print_first:
                        ctx['next']='plan'
                    else:
                        ctx['print_copy_blocked']=True;ctx['next']='deliver'
                elif name in {'propose','confirm','apply'} and code not in {'STATE_CONFLICT','BUDGET_NOT_CONFIGURED'}:
                    ctx['repair_attempt_log'][-1].update(status='failed',error={'code':code,'message':str(exc)[:300]})
                    ctx['warnings'].append('受控修复未执行或失败：'+str(exc)[:200]);ctx['next']='plan'
                elif name=='inspect' and code not in {'STATE_CONFLICT','BUDGET_NOT_CONFIGURED'}:
                    partial=ctx['operations'][-1]['result']['data'].get('inspection') if ctx['operations'] else None
                    ctx['inspection']=None
                    if partial and partial.get('mesh_version')==ctx['mesh_version']:
                        ctx['inspection']=MeshInspection.model_validate(partial).model_dump(mode='json')
                        ctx.setdefault('inspection_history',[]).append(ctx['inspection'])
                    ctx['warnings'].append('打印检查未完整执行：'+str(exc)[:200]);ctx['next']='deliver'
                elif name=='eye_texture' and code not in {'STATE_CONFLICT','BUDGET_NOT_CONFIGURED'}:
                    ctx['delivery']['appearance_artifact_id']=None
                    attempt=ctx['operations'][-1] if ctx['operations'] else {}
                    ctx['eye_texture']=(attempt.get('result',{}).get('data',{}).get('eye_texture')
                        if attempt.get('operation')=='enhance_eye_texture' else None) or {'policy_version':ctx.get('eye_texture_policy','eye-local-v1'),'status':'failed','reason':str(exc)[:220]}
                    ctx['warnings'].append('眼部增强失败，已保留原始GLB：'+str(exc)[:160]);ctx['next']='explain' if settings.llm.configured else 'finish'
                elif name=='explain':ctx['warnings'].append('语言模型说明不可用，保留确定性报告。')
                else:fail(ctx,code,str(exc)[:500]);ctx['next']='finish'
                persist(ctx,'node_failed',{'node':name,'code':code,'origin':'automatic_policy'})
            return {'ctx':ctx}
        return execute

    def finish(state):
        ctx=copy.deepcopy(state['ctx']);ctx['pending']=None
        if store.row(ctx['run_id'])['status']=='cancel_requested':ctx.update(status='cancelled',error=None)
        elif ctx['status']=='running' and ctx.get('delivery'):ctx.update(status='succeeded',stage='complete',error=None)
        elif ctx['status']=='running':fail(ctx,'TOOL_UNAVAILABLE','未取得有效GLB，不能完成生成')
        ctx['llm']['availability']='configured_unused' if settings.llm.configured and not ctx['llm']['calls'] else 'not_configured' if not settings.llm.configured else 'configured_used'
        ctx['current_active_seconds']=time.perf_counter()-started
        target='print_ready_stl' if ctx.get('print_repair_policy')==PRINT_FIRST_POLICY else 'glb'
        write_quality(store,ctx);persist(ctx,'completed',{'target':target,'origin':'automatic_policy'})
        return {'ctx':ctx}

    builder=StateGraph(dict);nodes=['prepare','reconstruct','clean','scale','inspect','plan','propose','confirm','apply','print_repair','deliver','eye_texture','explain']
    for name in nodes:
        builder.add_node(name,node(name));builder.add_conditional_edges(name,lambda state:state['ctx']['next'],{n:n for n in [*nodes,'finish']})
    builder.add_node('finish',finish);builder.add_edge(START,'prepare');builder.add_edge('finish',END)
    return builder.compile(checkpointer=checkpointer)
