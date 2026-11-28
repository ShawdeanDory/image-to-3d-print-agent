"""保持补片外边界，细分确认过薄面的内部及其共边。"""
import numpy as np
import trimesh


def refine_locked_patch(mesh, target, locked, amounts, moved_vertices):
    """返回共形补片、每个子面的原面索引及未位移时的补片坐标。"""
    faces = np.asarray(mesh.faces)
    vertices = np.asarray(mesh.vertices)
    bed_z = float(vertices[:, 2].min())
    normals = mesh.face_normals
    seeded = target & locked[faces].any(axis=1)
    edge_ids = mesh.edges_unique_inverse.reshape(-1, 3)
    edge_use = np.bincount(edge_ids[target].ravel(), minlength=len(mesh.edges_unique))
    edge_seeded = np.zeros(len(edge_use), dtype=bool)
    edge_seeded[edge_ids[seeded].ravel()] = True
    edges = mesh.edges_unique
    # 只有两侧都确认过薄的共边可以细分，区边界与贴床边保持原样。
    split_edges = np.flatnonzero((edge_use == 2) & edge_seeded & (vertices[edges, 2].max(axis=1) > bed_z + .01))
    midpoint_ids = np.full(len(edges), -1, dtype=np.int64)
    midpoint_ids[split_edges] = np.arange(len(split_edges)) + len(vertices)
    mid_ids = midpoint_ids[edge_ids]
    patch_ids = np.flatnonzero(seeded | (mid_ids >= 0).any(axis=1))
    if not len(patch_ids):
        return moved_vertices, faces, np.arange(len(faces)), vertices, 0, 0

    # 共边点沿两侧薄壁的合成外法线外推，避免沿面逐个鼓包。
    vectors = normals * amounts[:, None]
    edge_offsets = np.zeros((len(edges), 3))
    np.add.at(edge_offsets, edge_ids[target].ravel(), np.repeat(vectors[target] * .5, 3, axis=0))
    mids = vertices[edges[split_edges]].mean(axis=1)
    centers = vertices[faces[patch_ids]].mean(axis=1)
    additions = np.concatenate((mids, centers))
    displacement = np.concatenate((edge_offsets[split_edges], vectors[patch_ids]))
    # 新增点不得越过床面，床面附近的原坐标不通过整体平移补偿。
    displacement[(additions[:, 2] <= bed_z + .01) | (additions[:, 2] + displacement[:, 2] < bed_z)] = 0.
    final_vertices = np.concatenate((moved_vertices, additions + displacement))
    rest_vertices = np.concatenate((vertices, additions))

    # 每个旧三角形的方向和外边保持，共边中点在相邻子面间使用同一索引。
    edges_in_order = faces[patch_ids]
    edge_ends = np.roll(edges_in_order, -1, axis=1)
    centers_ids = np.arange(len(patch_ids)) + len(vertices) + len(mids)
    center_index = np.broadcast_to(centers_ids[:, None], edges_in_order.shape)
    has_mid = mid_ids[patch_ids] >= 0
    mid = mid_ids[patch_ids]
    starts = np.stack((edges_in_order, np.where(has_mid, mid, edge_ends), center_index), axis=-1)
    ends = np.stack((mid[has_mid], edge_ends[has_mid], center_index[has_mid]), axis=-1)
    untouched = np.ones(len(faces), dtype=bool)
    untouched[patch_ids] = False
    sources = np.broadcast_to(patch_ids[:, None], edges_in_order.shape)
    output_faces = np.concatenate((faces[untouched], starts.reshape(-1, 3), ends))
    parent_faces = np.concatenate((np.flatnonzero(untouched), sources.ravel(), sources[has_mid]))
    return final_vertices, output_faces, parent_faces, rest_vertices, len(patch_ids), len(split_edges)
