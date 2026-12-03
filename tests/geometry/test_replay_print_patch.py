import importlib.util
from pathlib import Path
import sys

import numpy as np
import pytest
import trimesh

from image_to_3d_print.geometry.glb_preserve import write_plain_glb
from image_to_3d_print.tools import ToolFailure, digest


@pytest.fixture
def replay(monkeypatch):
    script = Path(__file__).resolve().parents[2] / 'scripts/tools/replay_print_patch.py'
    monkeypatch.syspath_prepend(str(script.parent))
    spec = importlib.util.spec_from_file_location('replay_print_patch', script)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_replay_alignment_preserves_input_and_rejects_unrelated_geometry(tmp_path, replay):
    source = trimesh.creation.box(extents=[5, 6, 7])
    source.apply_translation([0., 0., 3.65])
    stl, glb = (tmp_path / name for name in ('source.stl', 'source.glb'))
    source.export(stl)
    write_plain_glb(source, glb, 'mm')
    before = digest(stl), digest(glb)
    placed, shift = replay.create_bed_reference(stl, glb, tmp_path / 'aligned.glb')
    assert shift == pytest.approx(-.15, abs=1e-5)
    assert placed.bounds[0, 2] == pytest.approx(0., abs=1e-5)
    assert before == (digest(stl), digest(glb))
    assert replay.report_shape(placed, placed)['accepted']
    wrong = tmp_path / 'wrong.glb'
    write_plain_glb(trimesh.creation.box(extents=[6, 6, 7]), wrong, 'mm')
    with pytest.raises(ToolFailure):
        replay.create_bed_reference(stl, wrong, tmp_path / 'reject.glb')


def test_replay_requires_persistent_missing_material_inside_both_sections(replay):
    mesh = trimesh.creation.box(extents=[4, 4, 1])
    mesh.apply_translation([0., 0., .65])
    probe = [0, 1, 0., 0., .23, 1., 0., 0.]
    layers = {.2: ([], .2), .4: ([], .2)}
    assert replay.thin_path_probes([probe], layers, mesh) == []
    mesh.apply_translation([0., 0., -.15])
    assert replay.thin_path_probes([probe], layers, mesh) == [probe]
    layers[.2][0].append([-1., 0., 1., 0., .4])
    assert replay.thin_path_probes([probe], layers, mesh) == []


def test_replay_excludes_support_and_detects_a_narrow_model_bead(replay):
    gcode = '\n'.join((
        'M83', ';Z:0.2', ';HEIGHT:0.2', 'G1 X0 Y-1', ';TYPE:Support material', 'G1 Y1 E0.060',
        ';Z:0.4', ';HEIGHT:0.2', ';TYPE:External perimeter', 'G1 Y-1 E0.060',
        ';Z:0.6', ';HEIGHT:0.2', ';TYPE:External perimeter', 'G1 Y1 E0.060',
    ))
    paths = replay.extrusion_paths(gcode, np.zeros(2))
    assert not paths[.2][0]
    assert len(paths[.4][0]) == len(paths[.6][0]) == 1
    mesh = trimesh.creation.box(extents=[4, 4, 1])
    mesh.apply_translation([0., 0., .5])
    probe = [0, 1, 0., 0., .4, 1., 0., 0.]
    assert replay.thin_path_probes([probe], paths, mesh, strength=True) == [probe]
    assert replay.thin_path_probes([probe], paths, mesh) == []


def test_repair_review_rejects_removed_floor_face_with_unchanged_vertices(replay):
    script = Path(replay.__file__).with_name('replay_repair_review.py')
    spec = importlib.util.spec_from_file_location('replay_repair_review', script)
    pilot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pilot)
    reference = trimesh.creation.box(extents=[5., 6., 8.])
    reordered = trimesh.Trimesh(vertices=reference.vertices, faces=reference.faces[::-1], process=False)
    assert pilot.protected_floor(reference, reordered)
    triangle = np.flatnonzero(reference.face_normals[:, 2] < -.5)[0]
    altered = reference.copy()
    altered.update_faces(np.arange(len(altered.faces)) != triangle)
    assert len(altered.vertices) == len(reference.vertices)
    assert not pilot.protected_floor(reference, altered)
