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
