from types import SimpleNamespace

import numpy as np
import pytest
import trimesh

from image_to_3d_print.geometry.local_thickening import thicken_measured_faces
from image_to_3d_print.print_demo import native_call
from image_to_3d_print.tools import ToolFailure


def test_only_verified_faces_change_and_shared_edges_stay_fixed():
    thin = trimesh.creation.box(extents=[8, .4, 6])
    thin.apply_translation([0, 0, 3])
    thick = trimesh.creation.box(extents=[4, 4, 4])
    thick.apply_translation([10, 0, 2])
    original = trimesh.util.concatenate([thin, thick])
    before = original.vertices.copy()
    face_ids = np.flatnonzero(np.abs(thin.face_normals[:, 1]) > .99).tolist()
    candidate, facts = thicken_measured_faces(original, [[face, .4] for face in face_ids], .5, 3)
    assert facts['offset_scope'] == 'local_thin_walls'
    assert facts['subdivided_faces'] == len(face_ids)
    assert facts['split_shared_thin_edges'] == 2
    assert facts['selection_threshold_mm'] == .5
    assert facts['target_wall_mm'] == .8
    assert candidate.is_watertight
    np.testing.assert_array_equal(original.vertices, before)
    np.testing.assert_array_equal(candidate.vertices[:len(before)], before)
    local = candidate.vertices[candidate.vertices[:, 0] < 5]
    assert np.ptp(local[:, 1]) == pytest.approx(.8)
    assert np.min(candidate.vertices[:, 2]) == 0


def test_persistent_new_collision_cannot_be_returned_as_a_candidate():
    mesh = trimesh.creation.box(extents=[8, .4, 6])
    mesh.apply_translation([0, 0, 3])
    indices = np.flatnonzero(np.abs(mesh.face_normals[:, 1]) > .99).tolist()

    def irreducible_collision(vertices, faces):
        return [(0, 1)] if len(faces) > len(mesh.faces) else []

    with pytest.raises(ToolFailure, match='自交约束'):
        thicken_measured_faces(mesh, [[i, .4] for i in indices], .5, 3, irreducible_collision)


@pytest.mark.parametrize('regions', [[], [[0, .5]], [[100, .4]]])
def test_unconfirmed_or_invalid_thin_wall_does_not_move(regions):
    with pytest.raises(ToolFailure, match='薄壁|壁厚'):
        thicken_measured_faces(trimesh.creation.box(), regions, .5, 2)


def test_later_local_repair_excludes_known_self_intersections(tmp_path, monkeypatch):
    mesh = trimesh.creation.box(extents=[8, .4, 6])
    mesh.apply_translation([0, 0, 3])
    indices = np.flatnonzero(np.abs(mesh.face_normals[:, 1]) > .99).tolist()
    collision = int(np.flatnonzero(mesh.face_normals[:, 2] > .99)[0])
    checks = [SimpleNamespace(name='wall_thickness', status='fail', details={'face_indices': indices}),
              SimpleNamespace(name='self_intersection', status='fail', details={'face_indices': [collision]}),
              SimpleNamespace(name='bed_contact', status='pass')]

    def samples(config, operation, input_mesh, directory, parameters):
        assert parameters['excluded_face_indices'] == [collision]
        raise ToolFailure('TOOL_UNAVAILABLE', '本轮无可靠采样')

    monkeypatch.setattr('image_to_3d_print.print_demo.blender_call', samples)
    with pytest.raises(ToolFailure, match='本轮无可靠采样'):
        native_call(mesh, tmp_path, 3, SimpleNamespace(policy='print-first-v3'),
                    SimpleNamespace(checks=checks), 6., .5, object())
