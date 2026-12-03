from math import pi
from pathlib import Path

import pytest
import trimesh

from image_to_3d_print.geometry.print_structure import check_main_structure


def frame_parts():
    boxes = [
        ([64, 14, 6], [0, 0, 3]),
        ([6, 8, 56], [-25, 0, 34]),
        ([6, 8, 56], [25, 0, 34]),
        ([55, 8, 6], [0, 0, 42]),
        ([55, 8, 6], [0, 0, 56]),
        ([1, 1, 1], [32, 0, 26]),
    ]
    parts = []
    for extents, position in boxes:
        mesh = trimesh.creation.box(extents=extents)
        mesh.apply_translation(position)
        parts.append(mesh)
    return parts


@pytest.mark.parametrize('removed,kind',[(0,'base'),(1,'vertical'),(3,'horizontal')])
def test_loss_of_major_member_rejected(removed, kind):
    parts = frame_parts()
    reference = trimesh.util.concatenate(parts)
    candidate = trimesh.util.concatenate([mesh for i,mesh in enumerate(parts) if i != removed])
    result = check_main_structure(reference, candidate)
    assert not result['accepted']
    assert any(missing['kind'] == kind for missing in result['missing'])


def test_structure_accepts_thickening_and_removal_of_a_tiny_fragment():
    parts = frame_parts()
    before = trimesh.util.concatenate(parts)
    after = trimesh.util.concatenate(parts[:-1])
    after.apply_scale([1.04,1.08,1.])
    assert check_main_structure(before,after)['accepted']


def test_thickening_accepts_submillimeter_growth():
    from image_to_3d_print.geometry.print_structure import check_thickening_shape

    reference = trimesh.util.concatenate(frame_parts()[:-1])
    candidate = reference.copy()
    candidate.apply_scale([1.01, 1.02, 1.])
    assert check_thickening_shape(reference, candidate)['accepted']


def test_thickening_rejects_filling_one_opening_even_with_high_iou():
    from image_to_3d_print.geometry.print_structure import check_thickening_shape

    parts = frame_parts()[:-1]
    panel = trimesh.creation.box(extents=[40, 4, 100])
    panel.apply_translation([53, 0, 50])
    reference = trimesh.util.concatenate([*parts, panel])
    filler = trimesh.creation.box(extents=[45, 4, 8])
    filler.apply_translation([0, 0, 49])
    candidate = trimesh.util.concatenate([reference, filler])
    result = check_thickening_shape(reference, candidate)
    front = result['views']['xz']
    assert front['iou'] > .93
    assert front['damaged_openings']
    assert not result['accepted']


def test_thickening_rejects_widespread_added_material():
    from image_to_3d_print.geometry.print_structure import check_thickening_shape

    reference = trimesh.creation.box(extents=[30, 10, 30])
    candidate = trimesh.creation.box(extents=[34, 14, 30])
    result = check_thickening_shape(reference, candidate)
    assert not result['accepted']
    assert result['views']['yz']['far_added_fraction'] > .03


def test_local_thickening_has_an_iou_floor():
    from image_to_3d_print.geometry.print_structure import check_thickening_shape

    reference = trimesh.creation.box(extents=[30, 10, 30])
    candidate = reference.copy()
    candidate.apply_scale([1., .9, 1.])
    assert check_thickening_shape(reference, candidate)['accepted']
    assert not check_thickening_shape(reference, candidate, min_view_iou=.93)['accepted']


@pytest.mark.parametrize('change, expected', [('unchanged', True), ('filled', False),
                                              ('slightly_narrower', True), ('too_narrow', False)])
def test_print_copy_checks_shape_even_without_offset_facts(tmp_path, monkeypatch, change, expected):
    from uuid import uuid4

    from image_to_3d_print.geometry.core import MeshStore
    from image_to_3d_print.geometry.print_copy import repair_copy
    from image_to_3d_print.inspection.service import inspect_mesh
    from image_to_3d_print.print_config import PrintRepairConfig
    from image_to_3d_print.schemas.common import MeshInspection, PrinterProfile
    from image_to_3d_print.tools import digest

    reference = trimesh.creation.annulus(r_min=10., r_max=25., height=8., sections=64)
    candidate = reference.copy()
    if change == 'filled':
        candidate = trimesh.creation.cylinder(radius=25., height=8., sections=64)
    elif change in {'slightly_narrower', 'too_narrow'}:
        candidate.apply_scale([1., 1., .94 if change == 'slightly_narrower' else .90])
    for mesh in (reference, candidate):
        mesh.apply_transform(trimesh.transformations.rotation_matrix(pi / 2, (1, 0, 0)))
        mesh.apply_translation([0., 0., 25.])
    path = tmp_path / 'reference.stl'
    reference.export(path)
    store = MeshStore(tmp_path)
    source = store.import_mesh(path.name, uuid4(), 'mm')
    profile_path = Path(__file__).resolve().parents[2] / 'config/printer-profile-wall05.json'
    profile = PrinterProfile.model_validate_json(profile_path.read_text(encoding='utf-8'))
    checked = inspect_mesh(tmp_path, source.run_id, source.mesh_version, profile, height_mm=50.)
    inspection = MeshInspection.model_validate(checked.tool.data['inspection'])
    config = PrintRepairConfig(native_python='unused-test-python', native_paths=['unused-test-path'], policy='print-first-v3')
    native_result = {'algorithm':'test_fixture closure', 'evidence_origin':'test_fixture'}
    monkeypatch.setattr('image_to_3d_print.print_demo.native_call', lambda *args: (candidate, native_result))

    outcome = repair_copy(tmp_path, source.run_id, source.mesh_version, source.mesh_version, 1, inspection, 50., .5, config)
    assert outcome.tool.succeeded is expected
    details = outcome.tool.data['print_copy']
    assert details['main_structure']['accepted']
    assert details['opening_preservation']['accepted'] is (change != 'filled')
    assert details['opening_preservation']['views']['xz']['checked_opening_count'] == 1
    assert details['silhouette_iou']['minimum'] == .93
    if change == 'slightly_narrower':
        assert .93 <= details['silhouette_iou']['views']['yz'] < .95
    if change == 'too_narrow':
        assert details['silhouette_iou']['views']['yz'] < .93
        assert '93%' in outcome.tool.error.message
    assert details['candidate_applied'] is expected
    assert source.sha256 == digest(tmp_path / source.relative_path)
