"""从单图工作流的同版终态回放AI复诊，在隔离目录进行CPU复检和切片。"""
import argparse
import importlib.metadata
import json
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

import numpy as np

from image_to_3d_print.artifacts.export import _check_same_geometry
from image_to_3d_print.geometry.core import MeshStore, load_mesh
from image_to_3d_print.geometry.print_copy import export_copy
from image_to_3d_print.inspection.service import inspect_mesh
from image_to_3d_print.jobs.config import Settings
from image_to_3d_print.schemas.common import MeshInspection, PrinterProfile
from image_to_3d_print.tools import ToolFailure, digest
from image_to_3d_print.workflow.llm import LanguageModel
from image_to_3d_print.workflow.repair_review import propose_repair, slice_passed
from image_to_3d_print.workflow.state import initial_context
from replay_print_patch import report_shape, slice_file


REVIEW_SLICER_TIMEOUT_S = 480


def protected_floor(reference, candidate):
    cutoff = reference.bounds[0, 2] + 2.

    def floor_geometry(mesh):
        faces = mesh.triangles[np.any(mesh.triangles[:, :, 2] <= cutoff, axis=1)]
        positions, indices = np.unique(np.round(faces.reshape(-1, 3), 4), axis=0, return_inverse=True)
        connectivity = np.unique(np.sort(indices.reshape(-1, 3), axis=1), axis=0)
        return positions, connectivity

    saved, saved_faces = floor_geometry(reference)
    current, current_faces = floor_geometry(candidate)
    return bool(len(saved) and np.array_equal(saved, current) and np.array_equal(saved_faces, current_faces))


def native_candidate(mesh, operation, config, output):
    for path in reversed(config.native_paths):
        sys.path.insert(0, str(path))
    from meshlib import mrmeshpy as mm, mrmeshnumpy as mn

    version = importlib.metadata.version('meshlib-core')
    if version != '3.1.4.297':
        raise ToolFailure('TOOL_UNAVAILABLE', 'MeshLib版本与基线不一致')
    native = mn.meshFromFacesVerts(np.ascontiguousarray(mesh.faces, dtype=np.int32),
                                  np.ascontiguousarray(mesh.vertices, dtype=np.float64),
                                  duplicateNonManifoldVertices=False)
    settings = mm.SelfIntersections.Settings()
    if operation == 'relax_surface':
        settings.method = mm.SelfIntersections.Settings.Method.Relax
        settings.maxExpand, settings.relaxIterations, settings.mimicPatch = 2, 12, False
    elif operation == 'cut_and_patch':
        settings.method = mm.SelfIntersections.Settings.Method.CutAndFill
        settings.maxExpand, settings.relaxIterations, settings.mimicPatch = 3, 0, True
    else:
        raise ToolFailure('INVALID_ARGUMENT', '未登记的AI修复操作')
    before = len(mm.findSelfCollidingTriangles(mm.MeshPart(native)))
    problem = mm.localFixSelfIntersections(native, settings)
    after = len(mm.findSelfCollidingTriangles(mm.MeshPart(native)))
    mm.saveMesh(native, str(output))
    return {'meshlib_version': version, 'collision_pairs_before': before, 'collision_pairs_after': after,
            'tool_note': str(problem) if problem else None, 'max_expand': settings.maxExpand,
            'relax_iterations': settings.relaxIterations, 'mimic_patch': settings.mimicPatch}


def run(args):
    settings = Settings.model_validate_json(args.config.read_text(encoding='utf-8'))
    profile = PrinterProfile.model_validate_json(args.profile.read_text(encoding='utf-8'))
    if profile.layer_height_mm != .2 or profile.min_wall_mm != .5:
        raise ToolFailure('INVALID_ARGUMENT', '回放须使用同口径的0.2mm层高和0.5mm壁厚配置')
    previous = json.loads(args.previous_evidence.read_text(encoding='utf-8'))
    sources = {'stl': digest(args.stl), 'glb': digest(args.glb)}
    if sources != {'stl': previous['sha256'], 'glb': previous['glb_sha256']}:
        raise ToolFailure('STATE_CONFLICT', 'STL/GLB与固定基线摘要不一致')
    source = load_mesh(args.stl)
    _check_same_geometry(source, load_mesh(args.glb))
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    run_id = uuid4()
    store = MeshStore(root)
    version = store._write(run_id, source, 'mm', 'review_source', original_path=args.glb)
    report = {'source_run_id': previous['run_id'], 'source_mesh_version': previous['mesh_version'],
              'input_sha256': sources, 'replay_run_id': str(run_id), 'selected': 'before',
              'physical_print': 'not_run', 'slicer_executable': args.slicer.name,
              'slice_profile_sha256': digest(args.slice_settings)}

    def save():
        (root / 'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    def diagnose(folder, mesh_version):
        outcome = inspect_mesh(root, run_id, mesh_version, profile, args.height,
                               config=settings.tools.inspection, automatic_bed=True)
        if not outcome.tool.succeeded:
            raise ToolFailure(outcome.tool.error.code, outcome.tool.error.message)
        inspection = MeshInspection.model_validate(outcome.tool.data['inspection'])
        metrics = {c.name: {'status': c.status, 'value': c.value} for c in inspection.checks}
        try:
            slicing, _ = slice_file(folder / 'body.stl', folder, args.slicer, args.slice_settings,
                                    timeout=REVIEW_SLICER_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            slicing = {'status': 'timeout', 'reason': f'切片超过{REVIEW_SLICER_TIMEOUT_S}秒，未取得完整走线'}
        except (ToolFailure, ValueError, OSError) as error:
            slicing = {'status': 'failed', 'reason': str(error)[:220]}
        slicing['mesh_version'] = mesh_version
        return inspection, {'ready_for_print': inspection.ready_for_print, 'checks': metrics, 'slicing': slicing}

    before = root / 'before'
    before.mkdir()
    for name in ('stl', 'glb'):
        shutil.copyfile(getattr(args, name), before / f'body.{name}')
    save()
    checked, baseline = diagnose(before, version.mesh_version)
    report['before'] = baseline
    save()
    ctx = initial_context(run_id, {}, {}, None)
    model = LanguageModel(settings.llm)
    evidence = {'thin_face_count': baseline['checks']['wall_thickness']['value'],
                'component_count': checked.component_count,
                'protected_openings_xz': previous['cut_and_fill']['shape']['views']['xz']['checked_opening_count'],
                'past_attempts': {'relaxation_pairs': [previous['relaxation']['surface_collisions_before'],
                    previous['relaxation']['surface_collisions_after_relax']],
                    'cut_patch_pairs': [previous['cut_and_fill']['before_pairs'], previous['cut_and_fill']['after_pairs']],
                    'cut_patch_components': previous['cut_and_fill']['components'],
                    'cut_patch_floor_preserved': previous['cut_and_fill']['floor_points_equal']}}
    try:
        status, advice = propose_repair(checked, baseline['slicing'], evidence,
            lambda payload: model.call(ctx, None, 'repair_review', payload))
        report['review'] = {'status': status, 'advice': advice.model_dump(mode='json') if advice else None}
        save()
        if status == 'planned':
            folder = root / 'trial'
            folder.mkdir()
            trial_file = folder / 'native.stl'
            facts = native_candidate(source, advice.operation, settings.tools.print_repair, trial_file)
            trial = load_mesh(trial_file)
            candidate = store._write(run_id, trial, 'mm', 'ai_review_trial', version.mesh_version)
            exported = export_copy(root, run_id, candidate.mesh_version)
            for artifact in exported.artifacts:
                suffix = Path(artifact.relative_path).suffix
                shutil.copyfile(root / artifact.relative_path, folder / f'body{suffix}')
            inspected_trial, result = diagnose(folder, candidate.mesh_version)
            result.update(method=facts, shape=report_shape(source, trial), floor_preserved=protected_floor(source, trial),
                          before_components=checked.component_count, components=inspected_trial.component_count)
            guards = {'shape': result['shape']['accepted'], 'floor': result['floor_preserved'],
                      'components': result['components'] == result['before_components'],
                      'inspection': inspected_trial.ready_for_print, 'slicing': slice_passed(result['slicing'])}
            result['guards'] = guards
            report['trial'] = result
            if all(guards.values()):
                report['selected'] = 'trial'
                report['review']['status'] = 'accepted'
            else:
                report['review']['status'] = 'rejected'
    except (ToolFailure, ValueError, RuntimeError, OSError) as error:
        report['review'] = {'status': 'failed', 'code': getattr(error, 'code', 'TOOL_UNAVAILABLE'),
                            'reason': str(error)[:220], 'advice': report.get('review', {}).get('advice')}
    finally:
        report['llm'] = ctx['llm']
        report['source_unchanged'] = sources == {'stl': digest(args.stl), 'glb': digest(args.glb)}
        save()
    if not report['source_unchanged']:
        raise ToolFailure('STATE_CONFLICT', '源文件摘要发生变化')
    print(json.dumps({'selected': report['selected'], 'review': report['review']['status']}, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ('stl', 'glb', 'previous-evidence', 'output', 'config', 'profile', 'slicer', 'slice-settings'):
        parser.add_argument(f'--{field}', type=Path, required=True)
    parser.add_argument('--height', type=float, required=True)
    run(parser.parse_args())
