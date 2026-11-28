from types import SimpleNamespace

import numpy as np
import pytest
import trimesh

from image_to_3d_print.geometry.local_thickening import thicken_measured_faces
from image_to_3d_print.print_demo import native_call
from image_to_3d_print.tools import ToolFailure


def test_only_verified_faces_change_and_shared_edges_stay_fixed(tmp_path, monkeypatch):
    thin = trimesh.creation.box(extents=[8, .4, 6])
    thin.apply_translation([0, 0, 3])
    thick = trimesh.creation.box(extents=[4, 4, 4])
    thick.apply_translation([10, 0, 2])
    original = trimesh.util.concatenate([thin, thick])
    before = original.vertices.copy()
    face_ids = np.flatnonzero(np.abs(thin.face_normals[:, 1]) > .99).tolist()
    call = SimpleNamespace(name='wall_thickness', status='fail', details={'face_indices': face_ids})

    def samples(config, operation, input_mesh, directory, parameters):
        assert operation == 'thin_wall_samples' and input_mesh is original
        assert parameters['face_indices'] == face_ids
        return {'regions': [[face, .4] for face in face_ids], 'blender_version': '4.5.14'}

    monkeypatch.setattr('image_to_3d_print.print_demo.blender_call', samples)
    candidate, facts = native_call(original, tmp_path, 3, SimpleNamespace(policy='print-first-v3'),
                                   SimpleNamespace(checks=[call]), 6., .5, object())
    assert facts['offset_scope'] == 'local_thin_walls'
    assert facts['subdivided_faces'] == len(face_ids)
    assert candidate.is_watertight
    np.testing.assert_array_equal(original.vertices, before)
    np.testing.assert_array_equal(candidate.vertices[:len(before)], before)
    assert np.min(candidate.vertices[:, 2]) == 0


@pytest.mark.parametrize('regions', [[], [[0, .5]], [[100, .4]]])
def test_unconfirmed_or_invalid_thin_wall_does_not_move(regions):
    with pytest.raises(ToolFailure, match='薄壁|壁厚'):
        thicken_measured_faces(trimesh.creation.box(), regions, .5, 2)
