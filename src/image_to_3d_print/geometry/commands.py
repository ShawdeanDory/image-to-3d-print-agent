"""供工作流调用的统一工具门面；不包含HTTP和Agent状态机。"""
from pathlib import Path
import hashlib
from typing import Annotated,Literal,Union
from uuid import UUID
from pydantic import Field,TypeAdapter,model_validator,StrictBool
from ..schemas.common import ContractModel,Id,RelativePath,Text
from ..schemas.task import ModelTaskRequest
from ..schemas.validation import resolve_artifact_path
from ..schemas import PrinterProfile,MeshInspection
from ..tools import ToolSession,ToolFailure,ToolOutcome
from ..image.assets import AssetStore,InputReview,AutomaticInputAcceptance
from ..image.complexity import analyze_image
from ..adapters.reconstruction import BackendConfig,ReconstructionAdapter
from ..inspection.service import InspectionConfig,BedReview,ComponentReview,inspect_mesh,preview_mesh
from ..artifacts.export import export_mesh,export_preview,export_original
from .core import MeshStore
from .structure import StructureRequest,propose,confirm,apply_proposal
from .view import measure_view
from ..export_options import ExportTargetFaces,TextureSize
from ..print_config import PRINT_FIRST_ATTEMPTS, PrintRepairConfig, PrintRepairPolicy

class Call(ContractModel):run_id:UUID
class ImportCall(Call):
    operation:Literal['import_image']
    source:RelativePath
class ComplexityCall(Call):
    operation:Literal['analyze_complexity']
    asset_id:Id
class PrepareCall(Call):
    operation:Literal['prepare_image']
    asset_id:Id
    background_backend:Literal['trellis2_candidate']|None=None
    preprocessing:Literal['legacy_foreground','official_input']='legacy_foreground'
class ReconstructCall(Call):
    operation:Literal['reconstruct']
    backend:Literal['triposr','trellis2_candidate']
    prepared_outcome:RelativePath
    review:InputReview|AutomaticInputAcceptance
    reconstruction_profile:Literal['official','course_fast']|None=None
    export_target_faces:ExportTargetFaces|None=None
    texture_size:TextureSize|None=None
    gpu_hole_repair:StrictBool=False
class MeshCall(Call):
    operation:Literal['clean','export','export_glb','export_original_glb','export_print_copy','export_print_color','preview']
    mesh_version:Id
class EyeTextureCall(Call):
    operation:Literal['enhance_eye_texture']
    mesh_version:Id
    original_artifact_id:Id
    source_sha256:str=Field(pattern=r'^[a-f0-9]{64}$')
    policy_version:Literal['eye-local-v1','eye-local-v2']='eye-local-v1'
class ScaleCall(Call):
    operation:Literal['scale']
    mesh_version:Id
    request:ModelTaskRequest
class InspectCall(Call):
    operation:Literal['inspect']
    mesh_version:Id
    profile:PrinterProfile
    height_mm:float|None=Field(default=None,gt=0)
    bed_review:BedReview|None=None
    component_review:ComponentReview|None=None
class PrintRepairCall(Call):
    operation:Literal['repair_print_copy']
    mesh_version:Id
    reference_version:Id
    phase:Annotated[int,Field(strict=True,ge=1,le=PRINT_FIRST_ATTEMPTS)]
    inspection:MeshInspection
    height_mm:float=Field(gt=0,le=1000)
    min_wall_mm:float=Field(gt=0,le=1.4)
    policy:PrintRepairPolicy='legacy'
class PrintSupportCall(Call):
    operation:Literal['add_print_supports']
    mesh_version:Id
    body_artifact_id:Id
    inspection:MeshInspection
    profile:PrinterProfile
class ProposeCall(Call):
    operation:Literal['propose']
    mesh_version:Id
    request:StructureRequest
    adaptive_budget:StrictBool=False
class ConfirmCall(Call):
    operation:Literal['confirm']
    proposal_id:Id
    reviewer:Text
    accepted:bool
class ApplyCall(Call):
    operation:Literal['apply']
    proposal_id:Id
class MeasureCall(Call):
    operation:Literal['measure_view']
    mesh_version:Id
    mask_path:RelativePath
    backend:Literal['triposr','trellis2_candidate']

Command=Annotated[Union[ImportCall,ComplexityCall,PrepareCall,ReconstructCall,MeshCall,EyeTextureCall,ScaleCall,InspectCall,PrintRepairCall,PrintSupportCall,ProposeCall,ConfirmCall,ApplyCall,MeasureCall],Field(discriminator='operation')]
COMMANDS=TypeAdapter(Command)

class ToolConfiguration(ContractModel):
    backends:dict[Literal['triposr','trellis2_candidate'],BackendConfig]=Field(default_factory=dict)
    inspection:InspectionConfig|None=None
    print_repair:PrintRepairConfig|None=None
    view_mappings:dict[Literal['triposr','trellis2_candidate'],RelativePath]=Field(default_factory=dict)

    @model_validator(mode='after')
    def backend_keys_match(self):
        if any(key!=value.backend for key,value in self.backends.items()):raise ValueError('后端注册键与实际配置不一致，不能静默换模型')
        return self

def dispatch(root,command,configuration:ToolConfiguration,cancel_event=None,*,human_action=False,confirmation_origin='human',automatic_input=False,automatic_action=False):
    root=Path(root).resolve();command=COMMANDS.validate_python(command)
    store=MeshStore(root);assets=AssetStore(root);op=command.operation;run=command.run_id
    tool_name={'analyze_complexity':'preprocess','import_image':'preprocess','prepare_image':'preprocess','propose':'repair','confirm':'repair','apply':'repair','clean':'repair','repair_print_copy':'repair','scale':'repair','inspect':'inspect','export':'export','export_glb':'export','export_print_copy':'export','export_print_color':'export','export_original_glb':'export','add_print_supports':'export','enhance_eye_texture':'export','preview':'inspect','measure_view':'inspect','reconstruct':'reconstruct'}[op]
    # 包装只有原子返回值的资产/提案接口；已有ToolOutcome直接返回。
    session=None
    try:
        if confirmation_origin not in {'human','test_fixture','automatic_policy'} or (confirmation_origin=='automatic_policy' and not automatic_action):
            raise ToolFailure('INVALID_ARGUMENT','服务端确认来源无效')
        if op=='propose' and command.adaptive_budget and not (automatic_action and confirmation_origin=='automatic_policy'):
            raise ToolFailure('STATE_CONFLICT','低面数预算只能由已启用的服务端自动策略批准')
        if op=='confirm' and human_action is not True and not (automatic_action and confirmation_origin=='automatic_policy'):
            raise ToolFailure('STATE_CONFLICT','结构修改确认只能由已核对当前等待项的人工接口提交，不能由模型工具自行批准')
        if op=='reconstruct' and isinstance(command.review,AutomaticInputAcceptance) and automatic_input is not True:
            raise ToolFailure('STATE_CONFLICT','自动图片继续仅允许服务端已启用的政策调用')
        needs_confirmation=(op=='reconstruct' and isinstance(command.review,InputReview) and command.review.decision=='accepted' or
            op=='scale' and not command.request.pending_inputs or
            op=='inspect' and any(review is not None and review.confirmed for review in [command.bed_review,command.component_review]))
        if needs_confirmation and human_action is not True and not (automatic_action and confirmation_origin=='automatic_policy'):
            raise ToolFailure('STATE_CONFLICT','图片、姿态或打印复核须由服务端核对实际人工输入后调用，模型不能自行声明已确认')
        if op=='analyze_complexity':
            from PIL import Image
            session=ToolSession(root,run,tool_name)
            asset=assets.get(command.asset_id);path=resolve_artifact_path(root,asset.relative_path)
            with Image.open(path) as image:analysis=analyze_image(image)
            return session.finish({'asset_id':command.asset_id,'input_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                'analysis':analysis.model_dump(mode='json')})
        if op=='import_image':
            session=ToolSession(root,run,tool_name)
            source=resolve_artifact_path(root,command.source);asset=assets.save(source.read_bytes(),source.name)
            session.add('input',root/asset.relative_path,'input_image')
            return session.finish({'asset':asset.model_dump(mode='json')})
        if op=='prepare_image':
            config=configuration.backends.get(command.background_backend) if command.background_backend else None
            return assets.prepare(command.asset_id,run,ReconstructionAdapter(root,config).remove_background if config else None,command.preprocessing)
        if op=='reconstruct':
            prepared=ToolOutcome.model_validate_json(resolve_artifact_path(root,command.prepared_outcome).read_text(encoding='utf-8'))
            config=configuration.backends.get(command.backend)
            if command.gpu_hole_repair and not automatic_action:raise ToolFailure('STATE_CONFLICT','GPU自动修补只能由服务端新任务政策启用')
            if command.gpu_hole_repair or any(getattr(command,k) is not None for k in ('reconstruction_profile','export_target_faces','texture_size')):
                if config is None:raise ToolFailure('MODEL_NOT_CONFIGURED','所选后端没有配置，不自动换模型')
                updates={k:getattr(command,k) for k in ('export_target_faces','texture_size') if getattr(command,k) is not None}
                if command.reconstruction_profile is not None:updates['inference_profile']=command.reconstruction_profile
                if command.gpu_hole_repair:updates['gpu_hole_repair']=True
                config=BackendConfig.model_validate({**config.model_dump(),**updates})
            return ReconstructionAdapter(root,config).reconstruct(run,prepared,command.review,cancel_event,automatic_input=automatic_input)
        if op=='clean':return store.clean(run,command.mesh_version,count_repair_round=not automatic_action)
        if op=='scale':return store.scale(run,command.mesh_version,command.request,automatic_orientation=automatic_action)
        if op=='inspect':return inspect_mesh(root,run,command.mesh_version,command.profile,command.height_mm,command.bed_review,configuration.inspection,command.component_review,automatic_bed=automatic_action)
        if op=='export':return export_mesh(root,run,command.mesh_version,configuration.inspection)
        if op=='export_glb':return export_preview(root,run,command.mesh_version,configuration.inspection)
        if op=='add_print_supports':
            if not (automatic_action and confirmation_origin=='automatic_policy'):
                raise ToolFailure('STATE_CONFLICT','自动支撑只允许服务端已启用的交付策略调用')
            from .supports import export_supported_stl
            return export_supported_stl(root,run,command.mesh_version,command.inspection,command.profile,command.body_artifact_id)
        if op in {'repair_print_copy','export_print_copy','export_print_color'}:
            if not (automatic_action and confirmation_origin=='automatic_policy'):
                raise ToolFailure('STATE_CONFLICT','打印副本结构修改仅允许服务端授权自动策略')
            from .print_copy import repair_copy,export_copy
            if op in {'export_print_copy','export_print_color'}:return export_copy(root,run,command.mesh_version,colored=op=='export_print_color')
            native_config=configuration.print_repair
            if command.policy!='legacy' and (native_config is None or native_config.policy!=command.policy):
                raise ToolFailure('STATE_CONFLICT','当前部署未启用该打印修复政策')
            if native_config is not None:native_config=native_config.model_copy(update={'policy':command.policy})
            return repair_copy(root,run,command.mesh_version,command.reference_version,command.phase,
                command.inspection,command.height_mm,command.min_wall_mm,native_config,configuration.inspection)
        if op=='export_original_glb':return export_original(root,run,command.mesh_version)
        if op=='enhance_eye_texture':
            raise ToolFailure('TOOL_UNAVAILABLE','眼部与局部底色试用已按用户要求回退，使用原始GLB')
        if op=='preview':return preview_mesh(root,run,command.mesh_version,configuration.inspection)
        if op=='measure_view':return measure_view(root,run,command.mesh_version,command.mask_path,command.backend,configuration.view_mappings.get(command.backend))
        if op=='apply':return apply_proposal(root,run,command.proposal_id)
        session=ToolSession(root,run,tool_name,getattr(command,'mesh_version',None))
        if op=='propose':
            record=propose(root,run,command.mesh_version,command.request,configuration.inspection,adaptive_budget=command.adaptive_budget)
            session.add('preview',root/record.preview_path,'repaired_mesh')
            session.add('preview_glb',root/record.preview_glb_path,'repaired_mesh')
            return session.finish({'proposal':record.model_dump(mode='json'),'pending_input_type':'repair_confirmation'})
        data=confirm(root,run,command.proposal_id,command.reviewer,command.accepted,origin=confirmation_origin)
        session.add('confirmation',root/f'runs/{run}/proposals/{command.proposal_id}/confirmation.json','inspection_report')
        return session.finish({'confirmation':data,'next_step':'apply' if command.accepted else 'stop_or_revise'})
    except ToolFailure as exc:
        session=session or ToolSession(root,run,tool_name,getattr(command,'mesh_version',None))
        return session.fail(exc.code,str(exc))
    except (OSError,ValueError) as exc:
        session=session or ToolSession(root,run,tool_name,getattr(command,'mesh_version',None))
        return session.fail('INVALID_ARGUMENT','工具输入或文件引用无效')
