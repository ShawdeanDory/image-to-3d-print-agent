from types import SimpleNamespace

import numpy as np
import pytest
import trimesh

from image_to_3d_print.geometry.blender_wall import patch_wall, wall_patches
from image_to_3d_print.print_demo import native_call
from image_to_3d_print.tools import ToolFailure


def thin_panel():
    mesh = trimesh.creation.box(extents=(9, .3, 18))
    mesh.apply_translation((0, 0, 9))
    indices = np.flatnonzero(abs(mesh.face_normals[:, 1]) > .99).tolist()
    face, opposite = indices[0], indices[-1]
    return mesh, indices, {'regions': [[face, .3]],
                           'midpoints_mm': [[face, opposite, 0., 0., 9., 0., 1., 0.]]}


def test_existing_print_workflow_switches_to_blender_wall_patch(tmp_path, monkeypatch):
    mesh, indices, samples = thin_panel()
    wall = SimpleNamespace(name='wall_thickness', status='fail', details={'face_indices': indices})

    def sample(*args):
        assert args[1] == 'thin_wall_samples' and args[4]['report_midpoints']
        return samples

    def patch(config, input_mesh, directory, patches):
        assert input_mesh is mesh and directory == tmp_path / 'wall-patch'
        assert len(patches) == 1 and patches[0]['center_mm'] == [0., 0., 9.]
        return mesh.copy(), {'algorithm': 'blender_manifold_wall_patch_v1'}

    monkeypatch.setattr('image_to_3d_print.print_demo.blender_call', sample)
    monkeypatch.setattr('image_to_3d_print.geometry.blender_wall.patch_wall', patch)
    build_volume = SimpleNamespace(name='build_volume', status='pass')
    inspection = SimpleNamespace(checks=[wall, build_volume], component_count=1, watertight=True,
                                 dimensions_mm=mesh.extents.tolist())
    _, facts = native_call(mesh, tmp_path, 1, SimpleNamespace(policy='print-first-v3'),
                           inspection, 18., .5, object())
    assert facts == {'algorithm': 'blender_manifold_wall_patch_v1', 'policy': 'print-first-v3'}


def test_patch_keeps_the_protected_bed_clear():
    mesh, _, samples = thin_panel()
    samples['midpoints_mm'][0][4] = 2.3
    assert wall_patches(mesh, samples, .5) == []


def test_patch_refuses_a_probe_from_another_mesh():
    mesh, _, samples = thin_panel()
    samples['midpoints_mm'][0][1] = len(mesh.faces)
    with pytest.raises(ToolFailure, match='薄壁检查不一致'):
        wall_patches(mesh, samples, .5)


def test_default_patch_uses_the_existing_blender_call_signature(tmp_path, monkeypatch):
    mesh, _, samples = thin_panel()
    patches = wall_patches(mesh, samples, .5)

    def run_blender(config, operation, input_mesh, directory, parameters=None):
        assert operation == 'wall_patch' and input_mesh is mesh
        assert parameters == {'patches': patches}
        return {'operation': operation}

    monkeypatch.setattr('image_to_3d_print.geometry.blender_wall.blender_call', run_blender)
    with pytest.raises(ToolFailure, match='未返回局部补片证据'):
        patch_wall(object(), mesh, tmp_path / 'patch', patches)
