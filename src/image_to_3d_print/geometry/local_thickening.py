"""依据同版实测壁厚外推薄壁网格，固定与非薄区相接的边界。"""
import numpy as np
import trimesh

from ..tools import ToolFailure


def thicken_measured_faces(mesh, regions, min_wall_mm, phase):
    vertices = np.asarray(mesh.vertices)
    faces = np.asarray(mesh.faces)
    bed_z = float(vertices[:, 2].min())
    grounded = vertices[:, 2] <= bed_z + .01
    amounts = np.zeros(len(faces))
    for face, measured_mm in regions:
        if (type(face) is not int or not 0 <= face < len(faces)
                or type(measured_mm) not in (int, float) or not 0 < measured_mm < min_wall_mm):
            raise ToolFailure('INVALID_ARGUMENT', '局部壁厚证据的面索引或距离无效')
        amounts[face] = max(amounts[face], min_wall_mm - measured_mm)
    # 同一薄区的两侧均参与补偿。后续轮次仍按本轮实测差值逐步外推。
    amounts *= min(.85, .52 + .05 * (phase - 1))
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
    moved = vertices + displacement
    moved[:, 2] = np.maximum(moved[:, 2], bed_z)

    # 三角面边界全固定时，只在该面的内部添点。原边保持，邻接厚面坐标与拓扑保持。
    interior_only = affected & ~movable[faces].any(axis=1)
    interior_ids = np.flatnonzero(interior_only)
    face_sources = np.flatnonzero(~interior_only)
    output_faces = faces[face_sources]
    output_vertices = moved
    max_displacement = float(np.linalg.norm(moved - vertices, axis=1).max())
    if len(interior_ids):
        interior_faces = faces[interior_ids]
        centers = vertices[interior_faces].mean(axis=1)
        displaced_centers = centers + mesh.face_normals[interior_ids] * amounts[interior_ids, None]
        displaced_centers[:, 2] = np.maximum(displaced_centers[:, 2], bed_z)
        centers_ids = np.arange(len(vertices), len(vertices) + len(centers))
        split = np.stack((interior_faces, np.roll(interior_faces, -1, axis=1),
                          np.broadcast_to(centers_ids[:, None], interior_faces.shape)), axis=-1).reshape(-1, 3)
        output_faces = np.concatenate((output_faces, split))
        output_vertices = np.concatenate((output_vertices, displaced_centers))
        face_sources = np.concatenate((face_sources, np.repeat(interior_ids, 3)))
        max_displacement = max(max_displacement, float(np.linalg.norm(displaced_centers - centers, axis=1).max()))

    candidate = trimesh.Trimesh(vertices=output_vertices, faces=output_faces, process=False)
    if (max_displacement == 0 or not candidate.is_watertight or not candidate.is_winding_consistent
            or np.any(np.einsum('ij,ij->i', candidate.face_normals, mesh.face_normals[face_sources]) <= 0)):
        raise ToolFailure('INVALID_ARGUMENT', '局部外推无有效位移或改变了网格方向，保留输入版本')
    return candidate, {
        'algorithm': 'measured_local_thickening_v1',
        'offset_scope': 'local_thin_walls',
        'offset_mm': max_displacement,
        'target_wall_mm': min_wall_mm,
        'measured_face_count': int(affected.sum()),
        'max_deficit_mm': float(max(min_wall_mm - measured for _, measured in regions)),
        'moved_original_vertices': int(np.count_nonzero(np.any(moved != vertices, axis=1))),
        'subdivided_faces': len(interior_ids),
    }
