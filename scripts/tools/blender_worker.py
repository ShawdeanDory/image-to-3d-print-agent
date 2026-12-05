"""固定LinuxBlender后台：打印检测及受控简化；不用GPU。"""
import argparse,importlib.util,json,math
from pathlib import Path
from random import Random
import sys
import bpy,bmesh
from mathutils import Vector
from mathutils.bvhtree import BVHTree


def measure_thin_regions(data):
    """在同一三角面编号下量取薄壁证据，不把相邻外露面当作对壁。"""
    vertices = [Vector(point) for point in data['vertices']]
    faces = data['faces']
    selected = set(data['parameters']['face_indices'])
    excluded = set(data['parameters'].get('excluded_face_indices', ()))
    blocked_vertices = {vertex for face in excluded for vertex in faces[face]}
    if blocked_vertices:
        selected = {index for index in selected if blocked_vertices.isdisjoint(faces[index])}
    threshold = data['parameters']['min_wall_mm'] - .00001
    bias_mm = .0001
    tree = BVHTree.FromPolygons(vertices, faces, all_triangles=True)
    normals = []
    for a, b, c in faces:
        normal = (vertices[b] - vertices[a]).cross(vertices[c] - vertices[a])
        normals.append(normal.normalized())
    measured = {}
    probes = {}
    for index in sorted(selected):
        a, b, c = (vertices[i] for i in faces[index])
        normal = normals[index]
        if not normal.length_squared:
            continue
        rng = Random(index)
        accepted = []
        for _ in range(6):
            u, v = rng.uniform(.05, .95), rng.uniform(.05, .95)
            if u + v > 1:
                u, v = 1 - u, 1 - v
            point = a + u * (b - a) + v * (c - a)
            hit, _, opposite, distance = tree.ray_cast(point - normal * bias_mm, -normal, threshold - bias_mm)
            if opposite is None or opposite == index or opposite not in selected:
                continue
            thickness = distance + bias_mm
            other = normals[opposite]
            if not .02 <= thickness < threshold or normal.dot(other) > -.78:
                continue
            back, _, back_face, back_distance = tree.ray_cast(hit - other * bias_mm, -other, .56)
            if back_face is None or (back_face != index and (back - point).length > .12):
                continue
            if not .02 <= back_distance + bias_mm < .57:
                continue
            accepted.append((opposite, thickness, (point + hit) * .5))
        if len(accepted) >= 3:
            for opposite, thickness, midpoint in accepted:
                for face, other_face in ((index, opposite), (opposite, index)):
                    if thickness < measured.get(face, math.inf):
                        measured[face] = thickness
                        probes[face] = [face, other_face, *midpoint, *normal]
    regions = [[face, measured[face]] for face in sorted(measured)]
    return regions, [probes[face] for face, _ in regions]

def union_wall_patches(body, patches):
    """在毫米坐标中融合有界的椭球补料。"""
    from mathutils import Matrix

    for patch in patches:
        transverse = Vector((*patch['normal_xy'], 0)).normalized()
        tangent = Vector((-transverse.y, transverse.x, 0))
        bpy.ops.mesh.primitive_uv_sphere_add(segments=32, ring_count=16, location=patch['center_mm'])
        operand = bpy.context.object
        operand.rotation_euler = Matrix((transverse, tangent, Vector((0, 0, 1)))).transposed().to_euler()
        operand.scale = patch['half_axes_mm']
        bpy.ops.object.select_all(action='DESELECT')
        body.select_set(True)
        bpy.context.view_layer.objects.active = body
        modifier = body.modifiers.new('Local wall patch', 'BOOLEAN')
        modifier.operation = 'UNION'
        modifier.solver = 'MANIFOLD'
        modifier.object = operand
        bpy.ops.object.modifier_apply(modifier=modifier.name)
        bpy.data.objects.remove(operand, do_unlink=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--operation',choices=['inspect','simplify','preview','pbr_export','thin_wall_samples','wall_probe_recheck','wall_patch'],required=True)
    parser.add_argument('--input',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--addon-dir',type=Path,required=True)
    args=parser.parse_args(sys.argv[sys.argv.index('--')+1:])
    data=json.loads(args.input.read_text());parameters=data['parameters']
    result={'operation':args.operation,'blender_version':'.'.join(map(str,bpy.app.version)), 'blender_build':bpy.app.build_hash.decode(), 'toolbox_revision':'b42d68627734cb18af0e6f41537063984313a284','gpu_used':False}
    if args.operation=='wall_patch':
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.ops.wm.stl_import(filepath=str(args.output.with_name('wall-patch-input.stl')), use_mesh_validate=True)
        body=bpy.context.object
        union_wall_patches(body, parameters['patches'])
        bpy.ops.wm.stl_export(filepath=str(args.output.with_name('wall-patch-raw.stl')), export_selected_objects=True)
        result['algorithm']='blender_manifold_wall_patch_v1'
        args.output.write_text(json.dumps(result,allow_nan=False)+'\n',encoding='utf-8')
        return
    if args.operation=='thin_wall_samples':
        result['regions'], probes = measure_thin_regions(data)
        if parameters.get('report_midpoints'):
            result['midpoints_mm'] = probes
        args.output.write_text(json.dumps(result,allow_nan=False)+'\n',encoding='utf-8')
        return
    if args.operation=='wall_probe_recheck':
        tree = BVHTree.FromPolygons([Vector(point) for point in data['vertices']], data['faces'], all_triangles=True)
        result['thickness_mm'] = []
        for probe in parameters['midpoints_mm']:
            point = Vector(probe[2:5])
            direction = Vector(probe[5:]).normalized()
            _, normal_a, _, distance_a = tree.ray_cast(point, direction, 2.)
            _, normal_b, _, distance_b = tree.ray_cast(point, -direction, 2.)
            value = None
            if distance_a is not None and distance_b is not None and normal_a.dot(direction) > .2 and normal_b.dot(direction) < -.2:
                value = distance_a + distance_b
            result['thickness_mm'].append(value)
        args.output.write_text(json.dumps(result,allow_nan=False)+'\n',encoding='utf-8')
        return
    bpy.ops.object.select_all(action='SELECT');bpy.ops.object.delete(use_global=False)
    mesh=bpy.data.meshes.new('task_mesh')
    factor=.001 if parameters.get('unit')=='mm' else 1.
    mesh.from_pydata([[v*factor for v in row] for row in data['vertices']],[],data['faces']);mesh.update()
    obj=bpy.data.objects.new('task_mesh',mesh);bpy.context.collection.objects.link(obj)
    obj.select_set(True);bpy.context.view_layer.objects.active=obj
    spec=importlib.util.spec_from_file_location('fixed_print_helpers',args.addon_dir/'object_print3d_utils/mesh_helpers.py')
    helper=importlib.util.module_from_spec(spec);spec.loader.exec_module(helper)
    if args.operation=='inspect':
        solid=bmesh.new();solid.from_mesh(mesh);solid.normal_update()
        result['solid_crosscheck']={'non_manifold_edges_including_boundary':sum(not edge.is_manifold for edge in solid.edges),
            'inconsistent_contiguous_edges':sum(edge.is_manifold and not edge.is_contiguous for edge in solid.edges),
            'non_manifold_vertices_including_boundary':sum(not vertex.is_manifold for vertex in solid.verts)}
        solid.free()
        result['self_intersection_faces']=sorted(helper.bmesh_check_self_intersect_object(obj))
        if parameters['unit']=='mm':
            tolerance=parameters.get('wall_tolerance_mm',.02)
            # Blender的射线包含端点，留出浮点误差后按严格小于0.5mm判定。
            lower=parameters['min_wall_mm']-tolerance-(.00001 if tolerance==0 else 0)
            result['thin_faces_low']=sorted(helper.bmesh_check_thick_object(obj,lower*.001))
            result['thin_faces_high']=(result['thin_faces_low'] if tolerance==0 else
                sorted(helper.bmesh_check_thick_object(obj,(parameters['min_wall_mm']+tolerance)*.001)))
        else:result.update(thin_faces_low=[],thin_faces_high=[])
        down=Vector((0,0,-1));overhang=[];critical=[]
        for face in mesh.polygons:
            angle=math.degrees(face.normal.angle(down,math.pi))
            bed=parameters['unit']=='mm' and all(abs(mesh.vertices[i].co.z)<=.00001 for i in face.vertices)
            if not bed:
                if angle<45-1e-5:overhang.append(face.index)
                elif abs(angle-45)<=1e-5:critical.append(face.index)
        result.update(overhang_faces=overhang,critical_overhang_faces=critical)
    elif args.operation=='simplify':
        modifier=obj.modifiers.new('confirmed_decimation','DECIMATE');modifier.ratio=max(1,parameters['target_faces']-8)/len(mesh.polygons)
        bpy.ops.object.modifier_apply(modifier=modifier.name)
        triangulate=obj.modifiers.new('triangulate','TRIANGULATE');bpy.ops.object.modifier_apply(modifier=triangulate.name)
        result.update(vertices=[[v/factor for v in vertex.co] for vertex in obj.data.vertices],faces=[list(face.vertices) for face in obj.data.polygons])
    elif args.operation=='pbr_export':
        raise ValueError('PBR重烘焙已停用；请直接交付原始GLB')
    else:
        scene=bpy.context.scene;scene.render.engine='CYCLES';scene.cycles.device='CPU';scene.cycles.samples=8
        scene.render.resolution_x=512;scene.render.resolution_y=512;scene.render.resolution_percentage=100
        scene.render.image_settings.file_format='PNG'
        low=Vector(tuple(min(v.co[i] for v in mesh.vertices) for i in range(3)))
        high=Vector(tuple(max(v.co[i] for v in mesh.vertices) for i in range(3)))
        center=(low+high)/2;span=max(high-low)
        material=bpy.data.materials.new('mesh_appearance');material.diffuse_color=(.16,.42,.56,1.)
        material_kind='diagnostic_blue'
        if data.get('vertex_colors') and len(data['vertex_colors'])==len(mesh.vertices):
            attribute=mesh.color_attributes.new(name='base_color',type='BYTE_COLOR',domain='POINT')
            for item,color in zip(attribute.data,data['vertex_colors']):item.color_srgb=[c/255 for c in color]
            material.use_nodes=True
            color_node=material.node_tree.nodes.new('ShaderNodeVertexColor');color_node.layer_name='base_color'
            material.node_tree.links.new(color_node.outputs['Color'],material.node_tree.nodes.get('Principled BSDF').inputs['Base Color'])
            material_kind='vertex_base_color_approximation'
        obj.data.materials.append(material)
        bpy.ops.object.camera_add(location=center+Vector((1.8,-2.5,1.8))*span)
        camera=bpy.context.object;camera.rotation_euler=(center-camera.location).to_track_quat('-Z','Y').to_euler()
        camera.data.type='ORTHO';camera.data.ortho_scale=span*1.6;scene.camera=camera
        for offset in [(2,-3,4),(-3,-1,2)]:
            bpy.ops.object.light_add(type='AREA',location=center+Vector(offset)*span)
            lamp=bpy.context.object;lamp.data.energy=max(1.,span*span*300);lamp.data.shape='DISK';lamp.data.size=span*3
            lamp.rotation_euler=(center-lamp.location).to_track_quat('-Z','Y').to_euler()
        scene.world.color=(.4,.4,.4);scene.render.filepath=str(args.output.parent/'preview.png')
        bpy.ops.render.render(write_still=True)
        result.update(preview_file='preview.png',render_device='CPU',material_override=material_kind)
    args.output.write_text(json.dumps(result,allow_nan=False)+'\n',encoding='utf-8')
    print(json.dumps({'operation':args.operation,'status':'completed','blender':bpy.app.version_string}))

if __name__=='__main__':main()
