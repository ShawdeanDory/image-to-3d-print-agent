"""用同版终态文件自动贴床、切片并验证局部壁厚修复候选。"""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from uuid import uuid4

import numpy as np
import trimesh

from image_to_3d_print.geometry.core import MeshStore, load_mesh
from image_to_3d_print.artifacts.export import _check_same_geometry
from image_to_3d_print.geometry.glb_preserve import GLBDocument, write_plain_glb
from image_to_3d_print.geometry.local_thickening import thicken_measured_faces
from image_to_3d_print.geometry.print_copy import export_copy, MIN_PRINT_REPAIR_VIEW_IOU
from image_to_3d_print.geometry.print_structure import check_main_structure, check_thickening_shape
from image_to_3d_print.inspection.service import blender_call, inspect_mesh
from image_to_3d_print.jobs.config import Settings
from image_to_3d_print.print_demo import gcode_summary
from image_to_3d_print.schemas.common import MeshInspection, PrinterProfile
from image_to_3d_print.tools import ToolFailure, digest

from print_repair_worker import prepare_print_first_surface


MODEL_ROLES = {
    'Perimeter', 'External perimeter', 'Overhang perimeter', 'Gap fill', 'Thin wall',
    'Internal infill', 'Solid infill', 'Top solid infill', 'Bridge infill', 'Internal bridge infill',
}


def slice_file(stl, folder, slicer, settings, *, timeout=180):
    gcode = folder / 'body.gcode'
    with (folder / 'slice.log').open('w', encoding='utf-8') as log:
        process = subprocess.run([
            str(slicer), '--datadir', str(folder / 'slicer-data'), '--load', str(settings),
            '--loglevel', '3', '--support-material', '--center', '110,110',
            '--export-gcode', '--output', str(gcode), str(stl),
        ], stdout=log, stderr=subprocess.STDOUT, timeout=timeout, check=False)
    if process.returncode or not gcode.is_file():
        raise ToolFailure('TOOL_UNAVAILABLE', '切片未生成G-code，见同版日志')
    content = gcode.read_text(encoding='utf-8')
    mesh = load_mesh(stl)
    summary = gcode_summary(content, mesh.extents[2], .2, supports=True)
    # PrusaSlicer落床并将包围盒XY中心置于指定点，恢复与网格一致的坐标。
    shift = 110. - mesh.bounds[:, :2].mean(axis=0)
    paths = extrusion_paths(content, shift)
    levels = [z for z, (lines, _) in paths.items() if lines]
    errors = (folder / 'slice.log').read_text(encoding='utf-8', errors='replace').count('Reversing even wall')
    summary.update(model_layers=len(levels), continuous_model=bool(levels and max(np.diff(levels), default=0.) <= .201),
                   first_layer_segments=len(paths[min(paths)][0]), direction_errors=errors,
                   stl_sha256=digest(stl), gcode_sha256=digest(gcode))
    return summary, paths


def extrusion_paths(content, shift):
    paths = {}
    position = np.zeros(2)
    relative = False
    extruded = 0.
    layer = None
    role = ''
    for line in content.splitlines():
        if line.startswith(';Z:'):
            layer = float(line[3:])
            paths[layer] = ([], .2)
        elif line.startswith(';HEIGHT:') and layer is not None:
            paths[layer] = (paths[layer][0], float(line[8:]))
        elif line.startswith(';TYPE:'):
            role = line[6:].strip()
        elif line.startswith(('M82', 'M83')):
            relative = line.startswith('M83')
        elif line.startswith(('G0 ', 'G1 ', 'G92 ')):
            command, *words = line.split(';', 1)[0].split()
            values = {token[0]: float(token[1:]) for token in words if token[0] in 'XYE'}
            end = np.array([values.get('X', position[0]), values.get('Y', position[1])])
            if 'E' in values:
                amount = values['E'] if relative else values['E'] - extruded
                if command == 'G92' or not relative:
                    extruded = values['E']
                length = np.linalg.norm(end - position)
                if command != 'G92' and amount > 0 and length > 1e-6 and role in MODEL_ROLES and layer is not None:
                    moves, height = paths[layer]
                    width = np.pi * .875**2 * amount / (height * length) + height * (1 - np.pi / 4)
                    moves.append([*list(position - shift), *list(end - shift), np.clip(width, .08, .85)])
            if command != 'G92':
                position = end
    if not paths:
        raise ToolFailure('INVALID_ARGUMENT', '没有带Z层证据的切片走线')
    return paths


def thin_path_probes(probes, paths, mesh, *, strength=False):
    """定位连续两层缺料或仅剩窄走线的同版薄壁。"""
    levels = np.array(list(paths))
    centers = levels - np.array([paths[z][1] / 2 for z in levels])
    tracks = {z: np.asarray(moves, dtype=float).reshape(-1, 5) for z, (moves, _) in paths.items()}
    cross_sections = {}
    targets = []
    for probe in probes:
        xy = np.asarray(probe[2:4])
        near = np.argsort(np.abs(centers - probe[4]))[:2]
        if len(near) != 2 or np.any(np.abs(centers[near] - probe[4]) > .24):
            continue
        layers = [tracks[levels[i]] for i in near]
        if strength and abs(probe[7]) > .35:
            continue
        if strength:
            transverse = np.array(probe[5:7])
            across = np.arange(-.8, .801, .04)
            points = xy + across[:, None] * transverse / np.linalg.norm(transverse)
            if not all(0 < bead_span(points, segments) < .62 for segments in layers):
                continue
        elif any(bead_covers(xy, segments) for segments in layers):
            continue
        for index in near:
            if index not in cross_sections:
                cross_sections[index] = trimesh.intersections.mesh_plane(mesh, [0, 0, 1], [0, 0, centers[index]])
        if all(inside_section(xy, cross_sections[i]) for i in near):
            targets.append(probe)
    return targets


def bead_span(points, tracks):
    mask = np.array([bead_covers(point, tracks, margin=0.) for point in points])
    pivot = len(mask) // 2
    if not mask[pivot]:
        return 0.
    left = next((index for index in range(pivot, -1, -1) if not mask[index]), -1)
    right = next((index for index in range(pivot, len(mask)) if not mask[index]), len(mask))
    return (right - left - 1) * .04


def inside_section(xy, segments):
    first, second = np.transpose(segments[:, :, :2], (1, 0, 2))
    active = (first[:, 1] > xy[1]) != (second[:, 1] > xy[1])
    start, end = first[active], second[active]
    crossings = start[:, 0] + (xy[1] - start[:, 1]) * (end[:, 0] - start[:, 0]) / (end[:, 1] - start[:, 1])
    return np.count_nonzero(crossings > xy[0]) % 2 == 1


def bead_covers(xy, tracks, margin=.07):
    if not len(tracks):
        return False
    start = tracks[:, :2]
    vector = tracks[:, 2:4] - start
    along = np.clip(np.einsum('ij,ij->i', xy - start, vector) / np.einsum('ij,ij->i', vector, vector), 0., 1.)
    return bool(np.any(np.linalg.norm(xy - start - vector * along[:, None], axis=1) <= tracks[:, 4] / 2 + margin))


def create_bed_reference(stl, glb, output):
    mesh = load_mesh(stl)
    source = load_mesh(glb)
    if not mesh.is_volume or not np.allclose(source.bounds, mesh.bounds, atol=1e-4):
        raise ToolFailure('INVALID_ARGUMENT', 'STL和GLB必须是同版的封闭打印几何')
    _check_same_geometry(mesh, source)
    delta = np.array([0., 0., -mesh.bounds[0, 2]])
    document = GLBDocument(glb)
    logical_shift = np.linalg.solve(document.logical_matrix[:3, :3], delta)
    for primitive in document.primitives:
        attrs = primitive['attributes']
        attrs['POSITION'] = document.append(document.accessor(attrs['POSITION']) + logical_shift, 'VEC3')
    document.save(output)
    source.apply_translation(delta)
    if not np.allclose(load_mesh(output).bounds, source.bounds, atol=1e-4):
        raise ToolFailure('STATE_CONFLICT', '贴床GLB读回坐标不一致')
    return source, float(delta[2])


def report_shape(reference, mesh):
    shape = check_thickening_shape(reference, mesh, min_view_iou=MIN_PRINT_REPAIR_VIEW_IOU)
    openings = {axis: {'checked': view['checked_opening_count'], 'damaged': len(view['damaged_openings']),
                       'iou': view['iou']} for axis, view in shape['views'].items()}
    structure = check_main_structure(reference, mesh)['accepted']
    return {'accepted': bool(shape['accepted'] and structure), 'structure': structure, 'views': openings}


def run(args):
    args.output.mkdir(parents=True, exist_ok=False)
    root = args.output.resolve()
    settings = Settings.model_validate_json(args.config.read_text(encoding='utf-8'))
    profile = PrinterProfile.model_validate_json(args.profile.read_text(encoding='utf-8'))
    if profile.min_wall_mm != .5:
        raise ToolFailure('INVALID_ARGUMENT', '本次修复必须采用0.5mm薄区检测配置')
    for path in reversed(settings.tools.print_repair.native_paths):
        sys.path.insert(0, str(path))
    from meshlib import mrmeshpy as mm, mrmeshnumpy as mn

    def native(vertices, faces):
        return mn.meshFromFacesVerts(np.ascontiguousarray(faces, dtype=np.int32),
                                    np.ascontiguousarray(vertices, dtype=np.float64),
                                    duplicateNonManifoldVertices=False)

    def collisions(vertices, faces):
        return [(int(pair.aFace), int(pair.bFace)) for pair in mm.findSelfCollidingTriangles(mm.MeshPart(native(vertices, faces)))]

    def from_native(mesh):
        vertices = mn.getNumpyVerts(mesh)
        faces = mn.getNumpyFaces(mesh.topology)
        return trimesh.Trimesh(vertices, faces, process=False)

    run_id = uuid4()
    store = MeshStore(root)
    source_sha = {'stl': digest(args.stl), 'glb': digest(args.glb)}
    bed_glb = root / 'aligned-source.glb'
    aligned, translation = create_bed_reference(args.stl, args.glb, bed_glb)
    reference = store._write(run_id, aligned, 'mm', 'align_print_bed', original_path=bed_glb)
    report = {'run_id': str(run_id), 'input_sha256': source_sha, 'z_translation_mm': translation,
              'height_mm': args.height, 'wall_selection_mm': .5, 'wall_target_mm': .8, 'variants': []}

    def save():
        (root / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    def candidate(name, mesh, parent, method):
        directory = root / name
        directory.mkdir()
        version = reference
        if parent is not None:
            geometric_glb = directory / 'candidate-geometry.glb'
            write_plain_glb(mesh, geometric_glb, 'mm')
            version = store._write(run_id, mesh, 'mm', name, parent.mesh_version, original_path=geometric_glb)
        inspected = inspect_mesh(root, run_id, version.mesh_version, profile, args.height,
                                 config=settings.tools.inspection, automatic_bed=True)
        if not inspected.tool.succeeded:
            raise ToolFailure(inspected.tool.error.code, inspected.tool.error.message)
        inspection = MeshInspection.model_validate(inspected.tool.data['inspection'])
        try:
            result = export_copy(root, run_id, version.mesh_version, colored=True)
        except ToolFailure as error:
            result = export_copy(root, run_id, version.mesh_version)
            method = {**method, 'appearance_mapping_error': str(error)}
        files = {record.relative_path.rsplit('.', 1)[1]: root / record.relative_path for record in result.artifacts
                 if record.relative_path.endswith(('.stl', '.glb'))}
        for suffix, path in files.items():
            shutil.copyfile(path, directory / f'body.{suffix}')
        slice_report, paths = slice_file(directory / 'body.stl', directory, args.slicer, args.slice_settings)
        record = {'name': name, 'method': method, 'mesh_version': version.mesh_version,
                  'ready_for_print': inspection.ready_for_print, 'shape': report_shape(aligned, mesh),
                  'checks': {check.name: {'status': check.status, 'value': check.value} for check in inspection.checks},
                  'slice': slice_report, 'glb_sha256': digest(directory / 'body.glb')}
        report['variants'].append(record)
        save()
        print(name, record['checks']['bed_contact'], slice_report['model_layers'], flush=True)
        return version, inspection, record, paths

    base, checked, current, paths = candidate('aligned', aligned, None, {'operation': 'rigid_z_translation'})
    born = aligned
    if current['checks']['bed_contact']['status'] != 'pass':
        scratch = root / 'floor-tool'
        scratch.mkdir()
        clipped, facts = prepare_print_first_surface(native(aligned.vertices, aligned.faces), scratch, True, 2, .05)
        if facts.get('bed_cut_method'):
            clipped = from_native(clipped)
            clipped.apply_translation([0., 0., -clipped.bounds[0, 2]])
            version, inspection, trial, trial_paths = candidate('bed', clipped, base, facts)
            if trial['shape']['accepted'] and trial['checks']['bed_contact']['status'] == 'pass' and trial['slice']['first_layer_segments']:
                base, checked, current, paths, born = version, inspection, trial, trial_paths, clipped

    # 只使用对应检查版本的同一份三角面编号。
    born = load_mesh(root / base.relative_path)
    wall = next(check for check in checked.checks if check.name == 'wall_thickness')
    samples = root / 'samples'
    samples.mkdir()
    result = blender_call(settings.tools.inspection, 'thin_wall_samples', born, samples,
                          {'face_indices': wall.details.get('face_indices', []), 'min_wall_mm': .5,
                           'unit': 'mm', 'report_midpoints': True})
    missing = thin_path_probes(result['midpoints_mm'], paths, born)
    narrow = thin_path_probes(result['midpoints_mm'], paths, born, strength=True)
    points = np.array([probe[2:5] for probe in narrow]).reshape(-1, 3)
    persistent = []
    for probe, point in zip(narrow, points):
        neighbors = points[np.linalg.norm(points[:, :2] - point[:2], axis=1) <= 1.]
        if np.ptp(neighbors[:, 2]) >= .6:
            persistent.append(probe)
    probes = list({tuple(probe[2:5]): probe for probe in missing + persistent}.values())
    selected = {face for probe in probes for face in probe[:2]}
    region = [sample for sample in result['regions'] if sample[0] in selected]
    report.update(thin_measured_faces=len(result['regions']), gcode_missing_probes=len(missing),
                  gcode_narrow_persistent_probes=len(persistent),
                  selected_faces=len(region), slice_profile_sha256=digest(args.slice_settings))
    report['selected'] = current['name']
    if region and current['checks']['self_intersection']['status'] == 'pass':
        for phase in (3, 5, None):
            name = f'local-wall-{phase}' if phase else 'local-volume'
            try:
                if phase:
                    repaired, facts = thicken_measured_faces(born, region, .5, phase, collisions)
                else:
                    repair = native(born.vertices, born.faces)
                    if len(probes) > 12:
                        raise ToolFailure('INVALID_ARGUMENT', '薄区密集，超出小范围材积补偿适用条件')
                    for probe in probes:
                        patch = trimesh.creation.icosphere(subdivisions=2)
                        patch.apply_scale([.39, .65, .65])
                        normal = np.asarray(probe[5:])
                        patch.apply_transform(trimesh.geometry.align_vectors([1., 0., 0.], normal))
                        # 保留另一侧的间隙，将补料集中在薄壁法向的一侧。
                        patch.apply_translation(np.asarray(probe[2:5]) - .23 * normal)
                        if patch.bounds[0, 2] <= .01:
                            raise ToolFailure('INVALID_ARGUMENT', '薄区补偿与保留底面冲突')
                        combined = mm.boolean(repair, native(patch.vertices, patch.faces), mm.BooleanOperation.Union)
                        if not combined.valid():
                            raise ToolFailure('INVALID_ARGUMENT', '局部体积融合失败')
                        repair = combined.mesh
                    repaired = from_native(repair)
                    facts = {'operation': 'bounded_local_volume_union', 'probe_centers_mm': [p[2:5] for p in probes],
                             'target_wall_mm': .8}
                _, _, trial, trial_paths = candidate(name, repaired, base, facts)
                recheck = root / name / 'probes'
                recheck.mkdir()
                matrix = blender_call(settings.tools.inspection, 'wall_probe_recheck', repaired, recheck,
                                      {'midpoints_mm': probes})['thickness_mm']
                remaining = len(thin_path_probes(missing, trial_paths, repaired))
                narrow_remaining = len(thin_path_probes(persistent, trial_paths, repaired, strength=True))
                trial.update(target_probe_thickness_mm=matrix, remaining_uncovered_probes=remaining,
                             remaining_narrow_probes=narrow_remaining)
                healthy = (trial['shape']['accepted'] and trial['checks']['self_intersection']['status'] == 'pass'
                           and trial['checks']['bed_contact']['status'] == 'pass' and trial['slice']['passed']
                           and trial['slice']['continuous_model'] and trial['slice']['direction_errors'] == 0)
                if (healthy and remaining <= len(missing) and narrow_remaining <= len(persistent)
                        and remaining + narrow_remaining < len(probes)
                        and all(value is not None and .8 <= value <= 1. for value in matrix)):
                    report['selected'] = name
                    save()
                    break
            except (ToolFailure, RuntimeError, ValueError) as error:
                report['variants'].append({'name': name, 'error': str(error)})
                print(name, str(error), flush=True)
            save()

    try:
        params = mm.GeneralOffsetParameters()
        params.voxelSize = .10
        params.signDetectionMode = mm.SignDetectionMode.HoleWindingRule
        params.closeHolesInHoleWindingNumber = True
        shell = mm.generalOffsetMesh(mm.MeshPart(native(born.vertices, born.faces)), .20, params)
        decimate = mm.DecimateSettings()
        decimate.maxError = .06
        decimate.maxDeletedFaces = max(0, shell.topology.numValidFaces() - 50000)
        mm.decimateMesh(shell, decimate)
        wrapped = from_native(shell)
        wrapped.apply_translation([0., 0., -wrapped.bounds[0, 2]])
        candidate('meshlib-wrap', wrapped, base, {'voxel_mm': .10, 'offset_mm': .20, 'comparison_only': True})
    except (ToolFailure, RuntimeError, ValueError) as error:
        report['variants'].append({'name': 'meshlib-wrap', 'error': str(error)})
        print('meshlib-wrap', str(error), flush=True)

    if source_sha != {'stl': digest(args.stl), 'glb': digest(args.glb)}:
        raise ToolFailure('STATE_CONFLICT', '只读输入文件摘要发生变化')
    save()
    print(json.dumps({'selected': report['selected'], 'selected_faces': len(region)}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ('stl', 'glb', 'output', 'config', 'profile', 'slicer', 'slice-settings'):
        parser.add_argument(f'--{field}', type=Path, required=True)
    parser.add_argument('--height', type=float, required=True)
    run(parser.parse_args())
