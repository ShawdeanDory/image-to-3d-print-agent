"""在原始毫米坐标中检测承托和长构件是否连续保留。"""
import math

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import binary_opening, distance_transform_edt, find_objects, label


def _project(mesh, horizontal, corner, pitch, size):
    image = Image.new('1', size)
    drawer = ImageDraw.Draw(image)
    pixels = np.rint((mesh.vertices[:, [horizontal, 2]] - corner) / pitch).astype(int)
    for triangle in pixels[mesh.faces].tolist():
        drawer.polygon([tuple(point) for point in triangle], fill=1)
    return np.asarray(image, dtype=bool)


def _long_runs(mask, span):
    result = np.zeros_like(mask)
    for target, line in zip(result, mask):
        boundaries = np.flatnonzero(np.diff(np.r_[False, line, False]))
        for start, stop in boundaries.reshape(-1, 2):
            if stop - start >= span:
                target[start:stop] = True
    return result


def check_main_structure(reference, candidate):
    """依据底部承托与长向缺口的物理尺寸，忽略局部装饰及加厚产生的额外几何。"""
    height = float(reference.extents[2])
    if height <= 0 or len(reference.faces) == 0 or len(candidate.faces) == 0:
        raise ValueError('需要有效的毫米网格作为主结构检查输入')
    pitch = max(.12, float(max(reference.extents)) / 256)
    tolerance = max(.24, min(2.5, .018 * height))
    extent_floor = max(pitch * 3, min(3., .026 * height))
    missing = []
    for horizontal in (0, 1):
        view = 'xz' if horizontal == 0 else 'yz'
        low, high = reference.bounds[:, [horizontal, 2]]
        corner = low - 2 * tolerance
        size = tuple(np.ceil((high - corner + 2 * tolerance) / pitch).astype(int) + 1)
        original = _project(reference, horizontal, corner, pitch, size)
        proposed = _project(candidate, horizontal, corner, pitch, size)
        # 只取有连续支撑的粗结构，避免细小散点被当成承托梁。
        solid = binary_opening(original, structure=np.ones((3, 3), dtype=bool))
        distances = distance_transform_edt(~proposed) * pitch if proposed.any() else np.full(proposed.shape, np.inf)
        gap = solid & (distances > tolerance)
        horizontal_runs = _long_runs(solid, math.ceil(max(4 * pitch, .22 * reference.extents[horizontal]) / pitch))
        vertical_runs = _long_runs(solid.T, math.ceil(max(4 * pitch, .19 * height) / pitch)).T
        bed = (corner[1] + np.arange(size[1]) * pitch - low[1])[:, None] <= .14 * height
        for kind, mask, length, across in (
            ('base', gap & horizontal_runs & bed, .16 * reference.extents[horizontal], extent_floor),
            ('vertical', gap & vertical_runs, .12 * height, extent_floor),
            ('horizontal', gap & horizontal_runs & ~bed, .14 * reference.extents[horizontal], extent_floor),
        ):
            components, _ = label(mask, structure=np.ones((3, 3)))
            for index, box in enumerate(find_objects(components), start=1):
                if box is None:
                    continue
                rows, columns = box
                width, depth = (columns.stop - columns.start) * pitch, (rows.stop - rows.start) * pitch
                longitudinal, cross = (depth, width) if kind == 'vertical' else (width, depth)
                area = int(np.count_nonzero(components[box] == index)) * pitch**2
                if longitudinal < max(extent_floor * 2, length) or cross < across or area < longitudinal * across * .55:
                    continue
                missing.append({
                    'kind': kind, 'plane': view, 'area_mm2': round(area, 3),
                    'box_mm': [round(corner[0] + columns.start*pitch,3), round(corner[1] + rows.start*pitch,3),
                               round(corner[0] + columns.stop*pitch,3), round(corner[1] + rows.stop*pitch,3)],
                })
    return {'accepted': not missing, 'method': 'continuous_structure_gaps_v1',
            'sample_pitch_mm': pitch, 'tolerance_mm': tolerance,
            'missing': sorted(missing, key=lambda part: -part['area_mm2'])[:24]}
