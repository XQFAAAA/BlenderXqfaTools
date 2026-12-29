# -*- coding: utf-8 -*-
"""
脸部顶点色语义迁移：按 UV 图集对应把来源模型（如 Component 2 Face）的顶点色迁移到目标模型
（如 R3LaiyaMd010031Face），并对 UV 错位导致的语义污染做 3D 一致性修正。

用法（Blender 内）：
    exec(open(r".../face_vertex_color_transfer.py", encoding="utf-8").read())
    run(CONFIG)

依赖：仅 Blender 自带 numpy（不依赖 scipy）。
"""

import numpy as np


DEFAULT_CONFIG = {
    "source": "Component 2 Face",
    "target": "R3LaiyaMd010031Face",
    "source_attr": "COLOR",
    "target_attr": "COLOR",
    "uv_layer": "TEXCOORD.xy",
    "grid_res": 256,             # UV 空间栅格分辨率（用于最近三角形查询）
    "max_search_rings": 10,      # 超出源覆盖时的最大搜索环数
    "mismatch_3d_ratio": 0.10,   # 3D 不一致阈值 = ratio * 主脸包围盒高度
    "mismatch_loop_frac": 0.30,  # 孤岛内映射到 3D 不一致源岛的比例超过该值即整岛修正
    "decal_dist": 0.003,         # 目标孤岛到主脸表面距离小于该值视为脸部贴花
    "small_island_max_verts": 160,
    "verbose": True,
}


# ----------------------------------------------------------------------------
# 数据读取
# ----------------------------------------------------------------------------

def _read_mesh(obj, attr_name, uv_name):
    me = obj.data
    nv = len(me.vertices)
    nl = len(me.loops)
    co = np.zeros(nv * 3, dtype=np.float64)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)

    lv = np.zeros(nl, dtype=np.int32)
    me.loops.foreach_get("vertex_index", lv)

    ls = np.zeros(len(me.polygons), dtype=np.int32)
    lt = np.zeros(len(me.polygons), dtype=np.int32)
    me.polygons.foreach_get("loop_start", ls)
    me.polygons.foreach_get("loop_total", lt)

    uvl = me.uv_layers[uv_name]
    uv = np.zeros(nl * 2, dtype=np.float64)
    uvl.data.foreach_get("uv", uv)
    uv = uv.reshape(-1, 2)

    ca = me.color_attributes[attr_name]
    if ca.domain == "CORNER":
        col = np.array([d.color_srgb[:] for d in ca.data], dtype=np.float64)
    elif ca.domain == "POINT":
        vc = np.array([d.color_srgb[:] for d in ca.data], dtype=np.float64)
        col = vc[lv]
    else:
        raise ValueError(f"unsupported color domain: {ca.domain}")

    # 三角形列表（多边形扇形三角化），记录 loop 索引
    tris = []
    for s, t in zip(ls, lt):
        for a in range(1, t - 1):
            tris.append((s, s + a, s + a + 1))
    tris = np.array(tris, dtype=np.int32)

    return dict(co=co, lv=lv, uv=uv, col=col, tris=tris, nv=nv, nl=nl)


def _island_labels(mesh):
    """并查集求顶点连通分量，返回每个顶点所属孤岛编号。"""
    nv = mesh["nv"]
    lv = mesh["lv"]
    parent = np.arange(nv, dtype=np.int32)

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    tris = mesh["tris"]
    for a, b, c in tris:
        va, vb, vc = lv[a], lv[b], lv[c]
        ra, rb, rc = find(va), find(vb), find(vc)
        if ra != rb:
            parent[rb] = ra
        ra, rc = find(va), find(vc)
        if ra != rc:
            parent[rc] = ra

    roots = np.array([find(i) for i in range(nv)], dtype=np.int32)
    uniq, inv = np.unique(roots, return_inverse=True)
    return inv.astype(np.int32), len(uniq)


def _island_info(mesh, lab, nc, col_per_loop=None):
    """每个孤岛的 3D 质心/包围盒/顶点数/平均色。"""
    co = mesh["co"]
    lv = mesh["lv"]
    lisl = lab[lv]
    infos = []
    for i in range(nc):
        vmask = lab == i
        pts = co[vmask]
        cmask = lisl == i
        if col_per_loop is not None and cmask.any():
            mean_col = col_per_loop[cmask].mean(0)
        else:
            mean_col = mesh["col"][cmask].mean(0) if cmask.any() else np.zeros(4)
        infos.append(dict(
            nv=int(vmask.sum()),
            centroid=pts.mean(0) if len(pts) else np.zeros(3),
            bmin=pts.min(0) if len(pts) else np.zeros(3),
            bmax=pts.max(0) if len(pts) else np.zeros(3),
            mean_col=mean_col,
        ))
    return infos


# ----------------------------------------------------------------------------
# UV 空间最近三角形查询（纯 numpy 栅格加速）
# ----------------------------------------------------------------------------

def _closest_on_tri(p, a, b, c):
    """p,a,b,c: (N,2) -> 重心坐标 (N,3) 与最近点 (N,2)"""
    ab = b - a
    ac = c - a
    ap = p - a
    d1 = (ab * ap).sum(1)
    d2 = (ac * ap).sum(1)
    bp = p - b
    d3 = (ab * bp).sum(1)
    d4 = (ac * bp).sum(1)
    cp = p - c
    d5 = (ab * cp).sum(1)
    d6 = (ac * cp).sum(1)
    va = d3 * d6 - d5 * d4
    vb = d5 * d2 - d1 * d6
    vc = d1 * d4 - d3 * d2
    denom = va + vb + vc
    denom = np.where(np.abs(denom) < 1e-20, 1e-20, denom)
    v = vb / denom
    w = vc / denom
    w0 = 1 - v - w
    w1 = v.copy()
    w2 = w.copy()

    cond_a = (d1 <= 0) & (d2 <= 0)
    cond_b = (d3 >= 0) & (d4 <= d3)
    cond_c = (d6 >= 0) & (d5 <= d6)
    vc_ab = d1 * d4 - d3 * d2
    t_ab = d1 / (d1 - d3 + 1e-20)
    cond_ab = (vc_ab <= 0) & (d1 >= 0) & (d3 <= 0)
    vb_ac = d5 * d2 - d1 * d6
    t_ac = d2 / (d2 - d6 + 1e-20)
    cond_ac = (vb_ac <= 0) & (d2 >= 0) & (d6 <= 0)
    va_bc = d3 * d6 - d5 * d4
    t_bc = (d6 - d4) / ((d6 - d4) + (d3 - d5) + 1e-20)
    cond_bc = (va_bc <= 0) & ((d4 - d3) >= 0) & ((d5 - d6) >= 0)

    w0 = np.where(cond_a, 1, w0); w1 = np.where(cond_a, 0, w1); w2 = np.where(cond_a, 0, w2)
    w0 = np.where(cond_b, 0, w0); w1 = np.where(cond_b, 1, w1); w2 = np.where(cond_b, 0, w2)
    w0 = np.where(cond_c, 0, w0); w1 = np.where(cond_c, 0, w1); w2 = np.where(cond_c, 1, w2)
    w0 = np.where(cond_ab, 1 - t_ab, w0); w1 = np.where(cond_ab, t_ab, w1); w2 = np.where(cond_ab, 0, w2)
    w0 = np.where(cond_ac, 1 - t_ac, w0); w1 = np.where(cond_ac, 0, w1); w2 = np.where(cond_ac, t_ac, w2)
    w0 = np.where(cond_bc, 0, w0); w1 = np.where(cond_bc, 1 - t_bc, w1); w2 = np.where(cond_bc, t_bc, w2)

    bary = np.stack([w0, w1, w2], 1)
    q = a * w0[:, None] + b * w1[:, None] + c * w2[:, None]
    return bary, q


class _UVField:
    """源网格 UV 颜色场：栅格索引三角形，支持任意 UV 点的最近点重心插值。"""

    def __init__(self, src, src_lab, src_tri_island, res=256):
        self.res = res
        self.tri_uv = src["uv"][src["tris"]]        # (T,3,2)
        self.tri_col = src["col"][src["tris"]]      # (T,3,4)
        self.tri_isl = src_tri_island
        tmin = self.tri_uv.min(1)
        tmax = self.tri_uv.max(1)
        self.grid = {}
        g0 = np.clip(np.floor(tmin * res).astype(int), -res, res * 2)
        g1 = np.clip(np.floor(tmax * res).astype(int), -res, res * 2)
        for ti in range(len(self.tri_uv)):
            for gx in range(g0[ti, 0], g1[ti, 0] + 1):
                for gy in range(g0[ti, 1], g1[ti, 1] + 1):
                    self.grid.setdefault((gx, gy), []).append(ti)

    def query(self, points, max_rings=10):
        n = len(points)
        best_d = np.full(n, np.inf)
        best_bary = np.zeros((n, 3))
        best_tri = np.full(n, -1, dtype=np.int32)
        gx = np.floor(points[:, 0] * self.res).astype(int)
        gy = np.floor(points[:, 1] * self.res).astype(int)
        # 逐环搜索：同一环内统一处理所有未命中点
        for ring in range(max_rings + 1):
            todo = np.where(~np.isfinite(best_d))[0]
            if len(todo) == 0:
                break
            for i in todo:
                cx, cy = gx[i], gy[i]
                cand = set()
                if ring == 0:
                    cand.update(self.grid.get((cx, cy), ()))
                else:
                    for dx in range(-ring, ring + 1):
                        for dy in (-ring, ring):
                            cand.update(self.grid.get((cx + dx, cy + dy), ()))
                    for dy in range(-ring + 1, ring):
                        for dx in (-ring, ring):
                            cand.update(self.grid.get((cx + dx, cy + dy), ()))
                if not cand:
                    continue
                cand = np.fromiter(cand, dtype=np.int32)
                a = self.tri_uv[cand, 0]
                b = self.tri_uv[cand, 1]
                c = self.tri_uv[cand, 2]
                p = np.repeat(points[i:i + 1], len(cand), 0)
                bary, q = _closest_on_tri(p, a, b, c)
                d = np.linalg.norm(q - points[i], axis=1)
                j = int(np.argmin(d))
                if d[j] < best_d[i]:
                    best_d[i] = d[j]
                    best_bary[i] = bary[j]
                    best_tri[i] = cand[j]
        # 仍未命中的（极远点）放宽到全量三角形
        for i in np.where(best_tri < 0)[0]:
            p = np.repeat(points[i:i + 1], len(self.tri_uv), 0)
            bary, q = _closest_on_tri(p, self.tri_uv[:, 0], self.tri_uv[:, 1], self.tri_uv[:, 2])
            d = np.linalg.norm(q - points[i], axis=1)
            j = int(np.argmin(d))
            best_d[i] = d[j]
            best_bary[i] = bary[j]
            best_tri[i] = j
        colors = np.einsum("nb,nbc->nc", best_bary, self.tri_col[best_tri])
        isls = self.tri_isl[best_tri]
        return colors, best_d, best_tri, isls


# ----------------------------------------------------------------------------
# 语义修正
# ----------------------------------------------------------------------------

def _main_face_island(infos):
    return int(np.argmax([x["nv"] for x in infos]))


def _map_point(p, s_min, s_max, t_min, t_max):
    sc = ((t_max[0] - t_min[0]) / max(s_max[0] - s_min[0], 1e-9) +
          (t_max[2] - t_min[2]) / max(s_max[2] - s_min[2], 1e-9)) * 0.5
    s_c = (s_min + s_max) * 0.5
    t_c = (t_min + t_max) * 0.5
    return (p - s_c) * sc + t_c


def _transfer(cfg):
    import bpy
    src_obj = bpy.data.objects[cfg["source"]]
    dst_obj = bpy.data.objects[cfg["target"]]
    src = _read_mesh(src_obj, cfg["source_attr"], cfg["uv_layer"])
    dst = _read_mesh(dst_obj, cfg["target_attr"], cfg["uv_layer"])

    s_lab, s_nc = _island_labels(src)
    d_lab, d_nc = _island_labels(dst)
    s_infos = _island_info(src, s_lab, s_nc)
    d_infos = _island_info(dst, d_lab, d_nc)

    s_tri_isl = s_lab[src["lv"][src["tris"][:, 0]]]
    field = _UVField(src, s_lab, s_tri_isl, res=cfg["grid_res"])

    # 1) UV 空间最近点采样
    loop_col, loop_dist, loop_tri, loop_sisl = field.query(dst["uv"], cfg["max_search_rings"])

    # 2) 3D 对齐（以主脸孤岛包围盒做尺度/平移归一）
    s_main = _main_face_island(s_infos)
    d_main = _main_face_island(d_infos)
    s_min, s_max = s_infos[s_main]["bmin"], s_infos[s_main]["bmax"]
    t_min, t_max = d_infos[d_main]["bmin"], d_infos[d_main]["bmax"]
    thresh = cfg["mismatch_3d_ratio"] * float(t_max[2] - t_min[2])
    small_max = cfg["small_island_max_verts"]
    main_co = dst["co"][d_lab == d_main]

    # 源孤岛顶点映射到目标空间
    s_vco = src["co"]
    s_verts_mapped = []
    for j in range(s_nc):
        pts = s_vco[s_lab == j]
        s_verts_mapped.append(_map_point(pts, s_min, s_max, t_min, t_max) if len(pts) else np.zeros((0, 3)))

    d_lisl = d_lab[dst["lv"]]

    # 主脸孤岛先按 UV 采样结果算逐顶点色（供贴花引用）
    main_vmask = d_lab == d_main
    main_vcol = np.zeros((dst["nv"], 4))
    cnt = np.zeros(dst["nv"])
    np.add.at(main_vcol, dst["lv"], loop_col)
    np.add.at(cnt, dst["lv"], 1)
    main_vcol = main_vcol / np.maximum(cnt, 1)[:, None]
    main_vidx = np.where(main_vmask)[0]

    report = []
    for i in range(d_nc):
        info = d_infos[i]
        lm = d_lisl == i
        if not lm.any() or i == d_main:
            continue
        t_pts = dst["co"][d_lab == i]
        mapped = loop_sisl[lm]
        # 判断该孤岛映射到的每个源岛在 3D 上是否邻近（最近顶点距离）
        uniq_s = np.unique(mapped)
        consistent = {}
        for sj in uniq_s:
            sv = s_verts_mapped[sj]
            if len(sv) == 0:
                consistent[int(sj)] = False
                continue
            # 用包围盒粗筛后算最小顶点距离
            dmin = 1e9
            if len(t_pts) * len(sv) <= 4_000_000:
                diff = t_pts[:, None, :] - sv[None, :, :]
                dmin = float(np.sqrt((diff * diff).sum(-1)).min())
            else:
                # 大规模时用质心距离近似
                dmin = float(np.linalg.norm(t_pts.mean(0) - sv.mean(0)))
            consistent[int(sj)] = dmin < thresh
        bad_loops = np.array([not consistent[int(s)] for s in mapped])
        bad_frac = float(bad_loops.mean())
        if bad_frac <= cfg["mismatch_loop_frac"]:
            continue

        is_small = info["nv"] <= small_max
        # 语义错位：优先判断是否为贴在主脸上的贴花
        d_to_face = np.min(np.linalg.norm(main_co - info["centroid"], axis=1))
        mapped_card = np.mean([s_infos[int(s)]["mean_col"][2] for s in uniq_s]) < 0.5
        if d_to_face < cfg["decal_dist"] and is_small and mapped_card:
            dd = np.linalg.norm(main_co - info["centroid"], axis=1)
            k = np.argsort(dd)[:5]
            newc = main_vcol[main_vidx[k]].mean(0)
            loop_col[lm] = newc
            report.append((i, "decal", info["nv"], round(bad_frac, 2), newc.round(3).tolist()))
            continue

        # 否则按 3D 最近顶点距离选择同量级的源孤岛，取其平均色
        best = -1
        best_d = 1e9
        for j, sj in enumerate(s_infos):
            if j == s_main:
                continue
            if is_small and sj["nv"] > small_max * 2:
                continue
            sv = s_verts_mapped[j]
            if len(sv) == 0:
                continue
            # 最近顶点距离（小岛直接算，大岛用质心近似）
            if len(t_pts) * len(sv) <= 200_000:
                diff = t_pts[:, None, :] - sv[None, :, :]
                dd = float(np.sqrt((diff * diff).sum(-1)).min())
            else:
                dd = float(np.linalg.norm(t_pts.mean(0) - sv.mean(0)))
            if dd < best_d:
                best_d = dd
                best = j
        if best >= 0:
            newc = s_infos[best]["mean_col"]
            loop_col[lm] = newc
            report.append((i, f"reassign->S{best}", info["nv"], round(bad_frac, 2), newc.round(3).tolist()))

    # 3) 逐顶点平均并量化
    vcol = np.zeros((dst["nv"], 4))
    cnt = np.zeros(dst["nv"])
    np.add.at(vcol, dst["lv"], loop_col)
    np.add.at(cnt, dst["lv"], 1)
    vcol = vcol / np.maximum(cnt, 1)[:, None]
    vcol = np.round(np.clip(vcol, 0, 1) * 255.0) / 255.0

    if cfg["verbose"]:
        print(f"[face_vcol] source islands={s_nc}, target islands={d_nc}, "
              f"main src={s_main}, main dst={d_main}, 3d thresh={thresh:.4f}")
        for r in report:
            print("[face_vcol] fix island", r)

    return dst_obj, dst, vcol, report


def _apply(dst_obj, dst, vcol, attr_name):
    me = dst_obj.data
    ca = me.color_attributes[attr_name]
    cols = vcol[dst["lv"]]
    if ca.domain == "CORNER":
        for i, d in enumerate(ca.data):
            d.color_srgb = (float(cols[i, 0]), float(cols[i, 1]), float(cols[i, 2]), float(cols[i, 3]))
    else:
        for i, d in enumerate(ca.data):
            d.color_srgb = (float(vcol[i, 0]), float(vcol[i, 1]), float(vcol[i, 2]), float(vcol[i, 3]))
    me.update()


def run(cfg=None):
    c = dict(DEFAULT_CONFIG)
    if cfg:
        c.update(cfg)
    dst_obj, dst, vcol, report = _transfer(c)
    _apply(dst_obj, dst, vcol, c["target_attr"])
    print(f"[face_vcol] applied to {c['target']} / {c['target_attr']}, "
          f"mean={vcol.mean(0).round(3).tolist()}, fixes={len(report)}")
    return vcol, report
