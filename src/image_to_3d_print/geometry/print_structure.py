"""在原始毫米坐标中检测承托和长构件是否连续保留。"""
import math

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import binary_fill_holes, binary_opening, distance_transform_edt, find_objects, label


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


def check_thickening_shape(reference, candidate, *, min_view_iou=None):
    """从同一原件限制累积外扩，并逐个检查贯穿开口的核心区域。"""
    pitch = max(.12, float(max(reference.extents)) / 512)
    allowance_mm = .9
    max_extent_growth_mm = 2.5
    max_far_added_fraction = .03
    min_opening_retention = .65
    outward_growth = np.maximum(reference.bounds[0] - candidate.bounds[0],
                                candidate.bounds[1] - reference.bounds[1])
    views = {}
    for horizontal, plane in ((0, 'xz'), (1, 'yz')):
        low, high = reference.bounds[:, [horizontal, 2]]
        padding = max_extent_growth_mm + pitch
        corner = low - padding
        size = tuple(np.ceil((high - low + 2 * padding) / pitch).astype(int) + 1)
        original = _project(reference, horizontal, corner, pitch, size)
        proposed = _project(candidate, horizontal, corner, pitch, size)
        distance = distance_transform_edt(~original) * pitch
        far_added_fraction = np.count_nonzero(proposed & (distance > allowance_mm)) / np.count_nonzero(original)
        openings, count = label(binary_fill_holes(original) & ~original)
        core = (openings > 0) & (distance > allowance_mm)
        area = np.bincount(openings.ravel(), minlength=count + 1)
        core_area = np.bincount(openings[core], minlength=count + 1)
        remaining = np.bincount(openings[core & ~proposed], minlength=count + 1)
        significant = np.flatnonzero((area[1:] * pitch**2 >= 12) & (core_area[1:] * pitch**2 >= 3)) + 1
        damaged = []
        for index in significant:
            retention = float(remaining[index] / core_area[index])
            if retention < min_opening_retention:
                damaged.append({'opening': int(index), 'area_mm2': float(area[index] * pitch**2),
                                'retained_core_fraction': retention})
        views[plane] = {
            'iou': np.count_nonzero(original & proposed) / np.count_nonzero(original | proposed),
            'far_added_fraction': far_added_fraction,
            'checked_opening_count': len(significant),
            'damaged_openings': damaged,
        }
    return {
        'method': 'bounded_thickening_v1',
        'accepted': bool(np.max(outward_growth) <= max_extent_growth_mm and all(
            view['far_added_fraction'] <= max_far_added_fraction and not view['damaged_openings']
            and (min_view_iou is None or view['iou'] >= min_view_iou)
            for view in views.values())),
        'sample_pitch_mm': pitch,
        'edge_allowance_mm': allowance_mm,
        'max_extent_growth_mm': max_extent_growth_mm,
        'outward_growth_xyz_mm': np.maximum(0, outward_growth).tolist(),
        'max_far_added_fraction': max_far_added_fraction,
        'min_view_iou': min_view_iou,
        'min_opening_core_retention': min_opening_retention,
        'views': views,
    }
