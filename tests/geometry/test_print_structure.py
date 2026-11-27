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
