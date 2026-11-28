"""依据同版实测壁厚外推薄壁网格，固定与非薄区相接的边界。"""
import numpy as np
import trimesh

from ..tools import ToolFailure
from .wall_remesh import refine_locked_patch


def thicken_measured_faces(mesh, regions, min_wall_mm, phase, collision_pairs=None, *, retry_conflicts=True):
    vertices = np.asarray(mesh.vertices)
    faces = np.asarray(mesh.faces)
    bed_z = float(vertices[:, 2].min())
    grounded = vertices[:, 2] <= bed_z + .01
    known_collisions = set()
    protected = np.zeros(len(faces), dtype=bool)
    if collision_pairs is not None:
        known_collisions = {tuple(sorted(pair)) for pair in collision_pairs(vertices, faces)}
        if known_collisions:
            nearby = np.zeros(len(vertices), dtype=bool)
            nearby[faces[np.asarray(sorted(known_collisions)).ravel()]] = True
            protected = nearby[faces].any(axis=1)
    amounts = np.zeros(len(faces))
    for face, measured_mm in regions:
        if (type(face) is not int or not 0 <= face < len(faces)
                or type(measured_mm) not in (int, float) or not 0 < measured_mm < min_wall_mm):
            raise ToolFailure('INVALID_ARGUMENT', '局部壁厚证据的面索引或距离无效')
        amounts[face] = max(amounts[face], min_wall_mm - measured_mm)
    amounts[protected] = 0.
    target_wall_mm = max(.8, min_wall_mm)
    affected = amounts > 0
    amounts[affected] += target_wall_mm - min_wall_mm
    # 对壁两侧各承担一半增量，已有保形及同版复检决定是否采用。
    amounts *= (.50, .38, .46)[(phase - 3) % 3]
    amounts[grounded[faces].all(axis=1)] = 0
    affected = amounts > 0
    if not affected.any():
        raise ToolFailure('INVALID_ARGUMENT', '没有可安全外推的低于门槛的薄壁区域')
    locked = grounded.copy()
    locked[faces[~affected].ravel()] = True

    normals = mesh.face_normals[affected]
    patch_faces = faces[affected]
    weights = amounts[affected]
    displacement = np.zeros_like(vertices)
    contributions = np.zeros(len(vertices), dtype=np.int64)
    np.add.at(displacement, patch_faces.ravel(), np.repeat(normals * weights[:, None], 3, axis=0))
    np.add.at(contributions, patch_faces.ravel(), 1)
    movable = ~locked & (contributions > 0)
    displacement[movable] /= contributions[movable, None]
    displacement[~movable] = 0
    displacement[vertices[:, 2] + displacement[:, 2] < bed_z] = 0.
    proposed, output_faces, face_sources, rest, subdivided, split_edges = refine_locked_patch(
        mesh, affected, locked, amounts, vertices + displacement)
    delta = proposed - rest
    parent_normals = mesh.face_normals[face_sources]
    new_collisions = np.empty((0, 2), dtype=np.int64)
    for iteration in range(6):
        candidate = trimesh.Trimesh(vertices=rest + delta, faces=output_faces, process=False)
        reversed_faces = np.einsum('ij,ij->i', candidate.face_normals, parent_normals) <= 0
        if collision_pairs is not None:
            current_collisions = collision_pairs(candidate.vertices, output_faces)
            new_collisions = np.array([(a, b) for a, b in current_collisions
                if tuple(sorted((face_sources[a], face_sources[b]))) not in known_collisions], dtype=np.int64)
        if not reversed_faces.any() and not new_collisions.size:
            break
        invalid = np.concatenate((np.flatnonzero(reversed_faces), new_collisions.ravel()))
        delta[np.unique(output_faces[invalid])] *= .4 if iteration < 2 else 0.
    max_displacement = float(np.linalg.norm(delta, axis=1).max())
    if retry_conflicts and (reversed_faces.any() or new_collisions.size):
        conflict_parents = set(face_sources[np.r_[np.flatnonzero(reversed_faces), new_collisions.ravel()]])
        reduced = [region for region in regions if region[0] not in conflict_parents and not protected[region[0]]]
        if 0 < len(reduced) < len(regions):
            return thicken_measured_faces(mesh,reduced,min_wall_mm,phase,collision_pairs,retry_conflicts=False)
    if (max_displacement == 0 or reversed_faces.any() or new_collisions.size or not candidate.is_watertight
            or not candidate.is_winding_consistent):
        raise ToolFailure('INVALID_ARGUMENT', '局部外推不满足位移、网格方向或自交约束，保留输入版本')
    return candidate, {
        'algorithm': 'locked_patch_remesh_v2',
        'offset_scope': 'local_thin_walls',
        'offset_mm': max_displacement,
        'target_wall_mm': target_wall_mm,
        'selection_threshold_mm': min_wall_mm,
        'measured_face_count': int(affected.sum()),
        'max_deficit_mm': float(max(target_wall_mm - measured for _, measured in regions)),
        'moved_original_vertices': int(np.count_nonzero(np.any(delta[:len(vertices)] != 0, axis=1))),
        'subdivided_faces': subdivided,
        'split_shared_thin_edges': split_edges,
        **({'collision_pairs_before': len(known_collisions),
            'collision_pairs_after': len(current_collisions)} if collision_pairs is not None else {}),
    }
