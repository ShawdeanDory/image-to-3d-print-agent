import numpy as np
import pytest
import trimesh


def floored_body(level=0., thickness=1.05):
    profile = [(0., 0.), (38., 0.)]
    if level:
        profile.append((38., level))
    profile.extend([(267., level), (267., level+thickness),
                    (38., level+thickness), (38., 100.), (0., 100.)])
    return trimesh.creation.revolve(np.asarray(profile), sections=64)


def test_oversized_bed_skin_has_a_bounded_cut_depth():
    from image_to_3d_print.geometry.print_structure import oversized_floor_depth

    mesh = floored_body()
    assert oversized_floor_depth(mesh, [220., 220., 250.]) == pytest.approx(1.3)


@pytest.mark.parametrize('level,thickness', [(5.8, .95), (0., 3.), (0., 1.45)])
def test_oversized_bed_skin_leaves_nonlocal_or_deep_sections_alone(level, thickness):
    from image_to_3d_print.geometry.print_structure import oversized_floor_depth

    assert oversized_floor_depth(floored_body(level, thickness), [220., 220., 250.]) is None


def test_oversized_bed_skin_leaves_a_printable_base_alone():
    from image_to_3d_print.geometry.print_structure import oversized_floor_depth

    assert oversized_floor_depth(floored_body(), [600., 600., 250.]) is None
