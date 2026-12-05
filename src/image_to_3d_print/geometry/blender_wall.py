"""以同版薄壁测点驱动Blender局部补料，保留范围外的STL三角面。"""
import struct

import numpy as np
from scipy.spatial import cKDTree

from ..inspection.service import blender_call
from ..tools import ToolFailure, digest
from .core import load_mesh, topology


PATCH_RADIUS_MM = 3.65
STL_RECORD = np.dtype([('normal', '<f4', 3), ('points', '<f4', (3, 3)), ('flag', '<u2')])


def wall_patches(mesh, samples, min_wall, excluded=(), *, batch=0):
    """优先处理最薄的成对射线证据，保留床面及已知自交邻域。"""
    regions, probes = samples.get('regions'), samples.get('midpoints_mm')
    if not isinstance(regions, list) or not isinstance(probes, list):
        raise ToolFailure('TOOL_UNAVAILABLE', 'Blender未返回成对薄壁测点')
    measured = dict(regions)
    bed = float(mesh.bounds[0, 2])
    protected = cKDTree(mesh.triangles[list(excluded)].reshape(-1, 3)) if excluded else None
    supported = []
    for probe in probes:
        if len(probe) != 8 or not np.isfinite(probe).all():
            raise ToolFailure('TOOL_UNAVAILABLE', 'Blender返回的薄壁测点无效')
        face, opposite = probe[:2]
        thickness = measured.get(face)
        if (type(face) is not int or type(opposite) is not int or face == opposite
                or not 0 <= min(face, opposite) <= max(face, opposite) < len(mesh.faces)
                or not isinstance(thickness, (int, float)) or not 0 < thickness < min_wall):
            raise ToolFailure('TOOL_UNAVAILABLE', 'Blender测点与同版薄壁检查不一致')
        center = np.array(probe[2:5])
        normal_xy = np.array(probe[5:7])
        if center[2] <= bed + 2 + PATCH_RADIUS_MM or np.linalg.norm(normal_xy) < .8:
            continue
        if protected is not None and protected.query(center)[0] <= PATCH_RADIUS_MM:
            continue
        supported.append((thickness, face, center, normal_xy))

    patches = []
    for thickness, _, center, normal_xy in sorted(supported, key=lambda row: row[:2]):
        if any(np.linalg.norm(center - patch['center_mm']) < 2 * PATCH_RADIUS_MM for patch in patches):
            continue
        deficit = max(.8, min_wall) - thickness
        half_width = .4 + min(.18, .24 * deficit)
        half_span = min(3., 2.05 + 1.22 * deficit)
        half_height = min(1.2, 1.05 + .20 * deficit)
        patches.append({'center_mm': center.tolist(), 'normal_xy': normal_xy.tolist(),
                        'half_axes_mm': [half_width, half_span, half_height]})
        if len(patches) == 2 * (batch + 1):
            break
    return patches[2 * batch:]


def _stl_records(path):
    content = path.read_bytes()
    if len(content) < 84 or (len(content) - 84) % STL_RECORD.itemsize:
        raise ToolFailure('INVALID_ARGUMENT', 'Blender补片需要完整的二进制STL')
    count, = struct.unpack_from('<I', content, 80)
    if count != (len(content) - 84) // STL_RECORD.itemsize:
        raise ToolFailure('INVALID_ARGUMENT', 'Blender补片STL的三角面数不符')
    return np.frombuffer(content, dtype=STL_RECORD, offset=84)


def retain_wall_neighborhoods(source, raw_candidate, output, patches):
    def edited(records):
        inside = np.zeros(len(records), dtype=bool)
        for patch in patches:
            delta = records['points'] - np.asarray(patch['center_mm'])
            inside |= np.any(np.linalg.norm(delta, axis=2) <= PATCH_RADIUS_MM, axis=1)
        return inside

    original = _stl_records(source)
    candidate = _stl_records(raw_candidate)
    keep = original[~edited(original)]
    local = candidate[edited(candidate)]
    if not len(local) or not len(keep):
        raise ToolFailure('INVALID_ARGUMENT', '补片没有保留局部修改边界')
    with output.open('xb') as stream:
        stream.write(b'Blender bounded patch'.ljust(80, b'\0'))
        stream.write(struct.pack('<I', len(keep) + len(local)))
        stream.write(keep.tobytes())
        stream.write(local.tobytes())


def patch_wall(config, mesh, directory, patches, *, local_windows=False):
    if not patches or not mesh.is_volume:
        raise ToolFailure('INVALID_ARGUMENT', '没有闭合网格上的安全局部薄壁测点')
    directory.mkdir(exist_ok=False)
    source = directory / 'wall-patch-input.stl'
    output = directory / 'wall-patch.stl'
    mesh.export(source)
    options = {'local_windows': True} if local_windows else {}
    tool = blender_call(config, 'wall_patch', mesh, directory, {'patches': patches}, **options)
    raw = directory / 'wall-patch-raw.stl'
    if tool.get('algorithm') != 'blender_manifold_wall_patch_v1' or not raw.is_file():
        raise ToolFailure('TOOL_UNAVAILABLE', 'Blender未返回局部补片证据')
    retain_wall_neighborhoods(source, raw, output, patches)
    candidate = load_mesh(output)
    facts = topology(candidate)
    if (not candidate.is_volume or facts['component_count'] != topology(mesh)['component_count']
            or facts['non_manifold_vertex_count'] or candidate.volume <= mesh.volume + 1e-6):
        raise ToolFailure('INVALID_ARGUMENT', 'Blender补片接缝或组件异常，保留输入版本')
    return candidate, {'algorithm': tool['algorithm'], 'blender_version': tool['blender_version'],
                       'offset_scope': 'local_thin_walls', 'offset_mm': max(p['half_axes_mm'][0] for p in patches),
                       'patches': patches, 'edit_radius_mm': PATCH_RADIUS_MM,
                       'input_sha256': digest(source), 'output_sha256': digest(output)}
