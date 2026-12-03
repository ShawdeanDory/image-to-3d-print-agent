"""简单展示件的隔离CPU原生算法；不导入重建模型，不保留旧输出。"""
import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import sys
import numpy as np
import trimesh
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'src'))
from image_to_3d_print.geometry.print_components import finish_components,main_component,weld_stl_coordinates
from image_to_3d_print.print_config import PRINT_FIRST_ATTEMPTS,PRINT_FIRST_POLICY

# 打印优先的开壳只用零偏移重建，轮次仅改变采样分辨率。
PRINT_FIRST_VOXELS = {2:.2, 3:.15, 4:.25, 5:.18, 6:.3, 7:.12, 8:.35, 9:.28}


def close_shells(mesh,folder,policy='legacy'):
    import pymeshfix
    from meshlib import mrmeshpy as mm
    vertices,faces=pymeshfix.clean_from_arrays(np.asarray(mesh.vertices,dtype=np.float64),
        np.asarray(mesh.faces,dtype=np.int32),verbose=False,joincomp=False,remove_smallest_components=False)
    fixed=trimesh.Trimesh(vertices,faces,process=False)
    parts=list(fixed.split(only_watertight=False,repair=policy=='legacy'))
    if not parts or len(parts)>(2048 if policy=='wall05-components-v2' else 16) or not all(p.is_watertight for p in parts):
        raise ValueError('MeshFix后仍非闭合或组件过多，不删除未知部件')
    native=[]
    for i,part in enumerate(parts):
        file=folder/f'closed-part-{i}.stl';part.export(file);native.append(mm.loadMesh(str(file)))
    inside=[]
    for i,part in enumerate(parts):
        containers=[]
        for j,outer in enumerate(parts):
            if i==j or abs(outer.volume)<=abs(part.volume):continue
            if np.all(part.bounds[0]>outer.bounds[0]) and np.all(part.bounds[1]<outer.bounds[1]):
                if mm.isInside(mm.MeshPart(native[i]),mm.MeshPart(native[j])):containers.append(j)
        if containers:inside.append({'component':i,'contained_by':containers,'faces':len(part.faces),
            'signed_volume_mm3':float(part.volume),'method':'MeshLib.isInside_closed_mesh'})
    outer=[part for i,part in enumerate(parts) if i not in {x['component'] for x in inside}]
    if not outer:raise ValueError('没有有效外部主体')
    if len(outer)!=1 and policy=='legacy':raise ValueError('存在多个外部独立部件，拒绝默认只保留最大件')
    result=trimesh.util.concatenate(outer);trimesh.repair.fix_normals(result,multibody=True)
    return result,{'algorithm':'MeshFix+closed_shell_containment','meshfix':pymeshfix.__version__,
        'joincomp':False,'remove_smallest_components':False,'filled_internal_cavities':inside,
        'external_components_kept':len(outer),'not_original_uv':True,'policy':policy,
        'removed_external_components':[]}


def prepare_print_first_surface(native, folder, bed, phase, floor_trim_mm=None):
    """保护薄表面的局部松弛和整实体截平，避免逐环填盖相互重叠。"""
    from meshlib import mrmeshpy as mm

    def collision_count(mesh):
        return len(mm.findSelfCollidingTriangles(mm.MeshPart(mesh)))

    before = collision_count(native)
    count = before
    facts = {'surface_collisions_before': before, 'surface_relaxed': False, 'bed_cut_mm': 0.}
    if count:
        trial = mm.Mesh(native)
        options = mm.SelfIntersections.Settings()
        options.method = mm.SelfIntersections.Settings.Method.Relax
        options.maxExpand = 1
        options.relaxIterations = min(12, 4 + phase)
        options.mimicPatch = False
        mm.localFixSelfIntersections(trial, options)
        trial_count = collision_count(trial)
        if trial_count < count and not mm.findRightBoundary(trial.topology):
            native, count = trial, trial_count
            facts['surface_relaxed'] = True
    facts['surface_collisions_after_relax'] = count
    if not bed:
        return native, facts
    if mm.findRightBoundary(native.topology):
        facts['bed_cut_rejection'] = '开放表面不能可靠执行实体截平'
        return native, facts
    bounds = native.computeBoundingBox()
    low = np.array([bounds.min.x, bounds.min.y, bounds.min.z], dtype=float)
    high = np.array([bounds.max.x, bounds.max.y, bounds.max.z], dtype=float)
    depth = floor_trim_mm if floor_trim_mm is not None else min(.5, (high[2] - low[2]) * .1)
    low += [-5., -5., depth]
    high += 5.
    clip = trimesh.creation.box(extents=high - low)
    clip.apply_translation((high + low) / 2)
    placeholder = folder/'bed-volume.stl'
    clip.export(placeholder)
    clipped = mm.boolean(native, mm.loadMesh(str(placeholder)), mm.BooleanOperation.Intersection)
    if (not clipped.valid() or not clipped.mesh.topology.numValidFaces()
            or mm.findRightBoundary(clipped.mesh.topology)):
        facts['bed_cut_rejection'] = '实体截平未得到闭合结果'
        return native, facts
    clipped_count = collision_count(clipped.mesh)
    facts['surface_collisions_after_clip'] = clipped_count
    if clipped_count > before:
        facts['bed_cut_rejection'] = '松弛与截平后的自交比输入更多，保留截平前版本'
        return native, facts
    facts.update(bed_cut_mm=depth, bed_cut_method='solid_intersection')
    return clipped.mesh, facts


def compensate(mesh,folder,thin,bed,min_wall,height,policy='legacy',phase=2,open_mesh=False,floor_trim_mm=None):
    from meshlib import mrmeshpy as mm
    print_first=policy==PRINT_FIRST_POLICY
    modern=policy=='wall05-components-v2' or print_first
    degenerate=0
    if print_first:
        mesh=mesh.copy()
        valid=mesh.area_faces>1e-12
        degenerate=int(np.count_nonzero(~valid))
        if not np.any(valid):raise ValueError('没有有效三角面可修复')
        mesh.update_faces(valid)
        mesh.remove_unreferenced_vertices()
        open_mesh=not mesh.is_watertight
    file=folder/'input-mm.stl';mesh.export(file);native=mm.loadMesh(str(file))
    multiple=modern and main_component(mesh)[1]['component_count']>1
    if print_first:
        if thin:raise ValueError('薄壁必须走局部测量和加厚路径')
        offset=open_mesh or multiple
        scale=max(.2,min(1.,height/100))
        radius,voxel=0.,PRINT_FIRST_VOXELS[phase]*scale
    else:
        offset=thin or multiple
        radius,voxel=min_wall/2+.1 if offset else 0.,.2 if modern else .35
    facts={'algorithm':'MeshLib bounded offset/plane cut/local self-intersection repair',
        'offset_mm':radius,'voxel_mm':None,'bed_cut_mm':0.,'rebaked':False,'not_original_uv':True}
    scope='zero_offset_topology' if print_first else 'whole_print_copy'
    facts.update(policy=policy,offset_scope=scope if offset else 'none',
        fusion_attempted=bool(multiple and offset),degenerate_input_faces_removed=degenerate)
    if offset:
        # 有限体素分辨率仍需最终厚度复检；不把偏移距离当成实测最小壁厚。
        requested_voxel=voxel
        padding=mesh.extents+radius*2
        if print_first and np.prod(np.ceil(padding/voxel))>150000000:
            voxel=max(voxel,float(np.cbrt(np.prod(padding)/145000000)))
            while np.prod(np.ceil(padding/voxel))>150000000:voxel*=1.02
        if modern and np.prod(np.ceil(padding/voxel))>150000000:
            raise ValueError('有界包裹体素数量超限，保留输入及失败记录')
        params=mm.GeneralOffsetParameters();params.voxelSize=voxel
        params.signDetectionMode=mm.SignDetectionMode.HoleWindingRule;params.closeHolesInHoleWindingNumber=True
        native=mm.generalOffsetMesh(mm.MeshPart(native),radius,params)
        decimate=mm.DecimateSettings();decimate.maxError=.02 if policy=='wall05-components-v2' else .06
        decimate.maxDeletedFaces=max(0,native.topology.numValidFaces()-100000);mm.decimateMesh(native,decimate)
        if print_first and native.topology.numValidFaces()>500000:
            decimate.maxError=.12
            decimate.maxDeletedFaces=native.topology.numValidFaces()-180000
            mm.decimateMesh(native,decimate)
        facts.update(voxel_mm=voxel,requested_voxel_mm=requested_voxel,decimate_max_error_mm=decimate.maxError,
            offset_mode=params.mode.name,sign_detection_mode=params.signDetectionMode.name)
    if modern:
        complete=folder/'after-fusion.stl';mm.saveMesh(native,str(complete))
        complete_mesh=trimesh.load(complete,force='mesh',process=False)
        retained,components=finish_components(complete_mesh,folder,phase=2)
        facts['components']=components
        selected=folder/'retained-body.stl';retained.export(selected);native=mm.loadMesh(str(selected))
    if print_first:
        native,surface=prepare_print_first_surface(native,folder,bed or floor_trim_mm is not None,phase,floor_trim_mm)
        if floor_trim_mm is not None:
            if not surface.get('bed_cut_method') or surface['surface_collisions_after_clip']:
                raise ValueError('越界薄层截平未取得闭合且无自交的底面')
            surface['oversized_floor_trim_mm']=floor_trim_mm
        facts.update(surface)
    elif bed or offset:
        params=mm.TrimWithPlaneParams();params.plane=mm.Plane3f(mm.Vector3f(0,0,1),float(native.computeBoundingBox().min.z)+.5)
        mm.trimWithPlane(native,params)
        loops=mm.findRightBoundary(native.topology)
        if len(loops)!=1:raise ValueError('底部切口无法闭合')
        for loop in loops:mm.fillHole(native,loop[0])
        facts.update(bed_cut_mm=.5,bed_cut_loops=len(loops))
    intermediate=folder/'resampled.stl';mm.saveMesh(native,str(intermediate));result=trimesh.load(intermediate,force='mesh',process=False)
    result.apply_scale(height/result.extents[2]);result.apply_translation([0,0,-result.bounds[0,2]])
    scaled=folder/'scaled.stl';result.export(scaled);native=mm.loadMesh(str(scaled))
    before=len(mm.findSelfCollidingTriangles(mm.MeshPart(native)))
    if before and not print_first:
        settings=mm.SelfIntersections.Settings();settings.method=mm.SelfIntersections.Settings.Method.CutAndFill
        settings.maxExpand=2;settings.relaxIterations=0;settings.mimicPatch=False
        mm.localFixSelfIntersections(native,settings)
    after=len(mm.findSelfCollidingTriangles(mm.MeshPart(native))) if before and not print_first else before
    facts.update(native_intersection_pairs_before=before,native_intersection_pairs_after=after)
    if after and not print_first:raise ValueError('局部切口修复后仍存在自交')
    final=folder/'native-final.stl';mm.saveMesh(native,str(final))
    result=weld_stl_coordinates(trimesh.load(final,force='mesh',process=False))
    trimesh.repair.fix_normals(result,multibody=True)
    if modern and main_component(result)[1]['component_count']>1:
        last=folder/'post-local-repair';last.mkdir()
        result,removal=finish_components(result,last,phase=2)
        facts['post_local_components']=removal
    return result,facts


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--request',type=Path,required=True);args=parser.parse_args()
    req=json.loads(args.request.read_text(encoding='utf-8'));allowed={'input','output','native_paths','phase','thin','bed','min_wall','height'}
    if not allowed<=set(req) or set(req)-allowed-{'policy','wall_regions','floor_trim_mm'} or type(req['phase'])!=int:raise ValueError('未知原生算法参数')
    policy=req.get('policy','legacy')
    if policy not in {'legacy','wall05-components-v2',PRINT_FIRST_POLICY}:raise ValueError('未知打印修复政策')
    print_first=policy==PRINT_FIRST_POLICY
    if not 1<=req['phase']<=(PRINT_FIRST_ATTEMPTS if print_first else 2):raise ValueError('未知修复轮次')
    if policy!='legacy' and req['min_wall']!=.5:raise ValueError('新政策必须配合0.5mm打印配置')
    folder=args.request.resolve().parent;source=Path(req['input']).resolve();target=Path(req['output']).resolve()
    if source.parent!=folder or target.parent!=folder or target.exists():raise ValueError('文件不属于本轮目录或已有输出')
    valid_height=0<req['height']<=1000 if print_first else 100<=req['height']<=150
    if not valid_height or not 0<req['min_wall']<=1.4:raise ValueError('超出打印修复参数范围')
    for path in reversed(req['native_paths']):
        if not Path(path).is_dir():raise ValueError('原生依赖目录不存在')
        sys.path.insert(0,path)
    versions={n:importlib.metadata.version(n) for n in ['pymeshfix','meshlib-core']}
    if versions!={'pymeshfix':'0.18.1','meshlib-core':'3.1.4.297'}:raise ValueError('修复工具版本未锁定')
    data=np.load(source,allow_pickle=False);v=data['vertices'];f=data['faces']
    if v.ndim!=2 or v.shape[1]!=3 or not len(v) or not np.isfinite(v).all() or f.ndim!=2 or f.shape[1]!=3 or not 0<len(f)<=5000000 or f.min()<0 or f.max()>=len(v):raise ValueError('网格输入无效')
    mesh=trimesh.Trimesh(v,f,process=False)
    if print_first and req['thin']:
        raise ValueError('薄壁必须走局部测量和加厚路径')
    if 'floor_trim_mm' in req:
        depth=req['floor_trim_mm']
        if (not print_first or 'wall_regions' in req or not mesh.is_volume
                or type(depth) not in (int,float) or not .25<=depth<=min(1.5,.015*mesh.extents[2])):
            raise ValueError('越界薄层截平参数无效')
        out,facts=compensate(mesh,folder,False,False,req['min_wall'],req['height'],policy,
            phase=max(2,req['phase']),floor_trim_mm=depth)
    elif 'wall_regions' in req:
        if not print_first or not mesh.is_volume or not isinstance(req['wall_regions'], list):
            raise ValueError('局部重网格需要打印优先策略及可靠毫米体积')
        from meshlib import mrmeshpy as mm, mrmeshnumpy as mn
        from image_to_3d_print.geometry.local_thickening import thicken_measured_faces

        def collision_pairs(vertices, faces):
            triangles = np.asarray(faces, dtype=np.int32, order='C')
            native = mn.meshFromFacesVerts(triangles, np.asarray(vertices, dtype=np.float64, order='C'),
                                          duplicateNonManifoldVertices=False)
            if not np.array_equal(np.sort(mn.getNumpyFaces(native.topology), axis=1), np.sort(triangles, axis=1)):
                raise ValueError('原生工具改变了面编号，无法验证局部碰撞归属')
            return [(int(pair.aFace), int(pair.bFace)) for pair in mm.findSelfCollidingTriangles(mm.MeshPart(native))]

        out,facts=thicken_measured_faces(mesh,req['wall_regions'],req['min_wall'],req['phase'],collision_pairs)
        facts['policy']=policy
    elif req['phase']==1:
        out,facts=close_shells(mesh,folder,'wall05-components-v2' if print_first else policy)
        facts['policy']=policy
    else:
        out,facts=compensate(mesh,folder,req['thin'],req['bed'],req['min_wall'],req['height'],policy,
            phase=req['phase'],open_mesh=print_first and not mesh.is_watertight)
    np.savez(target,vertices=np.asarray(out.vertices),faces=np.asarray(out.faces))
    facts.update(versions=versions,input_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),output_sha256=hashlib.sha256(target.read_bytes()).hexdigest())
    (folder/'native-result.json').write_text(json.dumps(facts,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    if print_first:
        # 输入输出NPZ、候选GLB及删除前备份可复核，不重复留下转换用STL。
        for name in ('input-mm.stl','retained-body.stl','resampled.stl','scaled.stl','native-final.stl'):
            (folder/name).unlink(missing_ok=True)
        if not facts.get('components',{}).get('removed_components'):
            (folder/'after-fusion.stl').unlink(missing_ok=True)


if __name__=='__main__':main()
