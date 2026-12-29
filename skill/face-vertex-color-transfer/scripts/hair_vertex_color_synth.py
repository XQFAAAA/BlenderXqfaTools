# -*- coding: utf-8 -*-
"""
头发顶点色语义合成（无 UV 对应价值，按发束大小 / 边缘 / 根到梢 / 层次数值区分）。

来源参考：Component 0 Bangs（刘海类，厚发束 clump）、Component 1 Hair（后发/长发类，薄片/卡片）。
目标：选中的头发物体（如 R3LaiyaMd010021Hair01* / Hair02*），自动按包围盒分到 bangs / hair 两类。

通道语义（raw 0~255，写入 color_srgb）：
  R 视线深度偏移：大部分为 0，按平滑 3D 噪声形成局部斑块（发束越大/越靠外越容易命中），
    刘海类约 5.7% 顶点 >0.5，长发类约 15.2% 顶点 >0.5；
  G 描边挤出距离：随发束位置（越靠后/越靠下）与发束宽度/长度增大，刘海类均值 ~0.28，长发类 ~0.27；
  B 恒为 0；
  A 描边透明度：发束内部/根部高（~0.95~1.0），边界与发梢降低（刘海类边界 ~0.6~0.7、长发发梢 ~0.55~0.6）。

用法（Blender 内，选中目标物体后）：
    exec(open(r".../hair_vertex_color_synth.py", encoding="utf-8").read())
    run_hair()                 # 处理 bpy.context.selected_objects
    run_hair(CONFIG)

依赖：仅 Blender 自带 numpy。
"""

import numpy as np
from collections import defaultdict
import heapq

DEFAULT_CONFIG = {
    "objects": None,          # None = bpy.context.selected_objects；也可传名称列表
    "attr": "COLOR",
    "seed": 1234,
    "bangs_ratio": 0.057,     # 刘海类 R>0.5 顶点占比（来源统计）
    "hair_ratio": 0.152,      # 长发类 R>0.5 顶点占比（来源统计）
    "face_object": None,      # 脸部物体名（用于计算发束在脸前的间隙）；None 自动找名称含 Face 的网格
    "face_off": 0.004,        # 头发位于脸前超过该距离才可能 R>0（刘海类）
    "verbose": True,
}


# ----------------------------------------------------------------------------
# 网格读取与特征
# ----------------------------------------------------------------------------

def _read_mesh(obj, attr_name):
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
    return dict(obj=obj, me=me, co=co, lv=lv, ls=ls, lt=lt, nv=nv, attr=attr_name)


def _mesh_features(M):
    co = M["co"]; lv = M["lv"]; ls = M["ls"]; lt = M["lt"]; nv = M["nv"]
    adj = defaultdict(set)
    ecount = defaultdict(int)
    for s, t in zip(ls, lt):
        idx = lv[s:s + t]
        for i in range(t):
            a = int(idx[i]); b = int(idx[(i + 1) % t])
            adj[a].add(b); adj[b].add(a)
            ecount[(min(a, b), max(a, b))] += 1
    boundary = set()
    for (a, b), c in ecount.items():
        if c == 1:
            boundary.add(a); boundary.add(b)
    bmask = np.zeros(nv, bool)
    for v in boundary:
        bmask[v] = True
    ebd = _nearest_dist(co, co[bmask]) if bmask.any() else np.full(nv, 1.0)

    # 连通分量（发束/卡片）
    lab = np.full(nv, -1, np.int32)
    nis = 0
    for v in range(nv):
        if lab[v] >= 0:
            continue
        lab[v] = nis
        stack = [v]
        while stack:
            x = stack.pop()
            for w in adj[x]:
                if lab[w] < 0:
                    lab[w] = nis
                    stack.append(w)
        nis += 1

    t = np.zeros(nv)
    ilen = np.zeros(nv); iwid = np.zeros(nv); inv = np.zeros(nv)
    for c in range(nis):
        m = np.where(lab == c)[0]
        p = co[m]
        q = p - p.mean(0)
        if len(m) >= 3:
            try:
                _, _, vt = np.linalg.svd(q, full_matrices=False)
                proj = q @ vt.T
                ilen[m] = proj[:, 0].max() - proj[:, 0].min()
                iwid[m] = np.percentile(proj[:, 1], 95) - np.percentile(proj[:, 1], 5)
            except np.linalg.LinAlgError:
                ilen[m] = np.linalg.norm(p.max(0) - p.min(0))
        else:
            ilen[m] = np.linalg.norm(p.max(0) - p.min(0))
        inv[m] = len(m)
        # 根 = 孤岛最高顶点，Dijkstra 测地距离归一化为 t（0 根 -> 1 梢）
        root = int(m[np.argmax(co[m, 2])])
        dist = {root: 0.0}
        heap = [(0.0, root)]
        while heap:
            d, x = heapq.heappop(heap)
            if d > dist.get(x, 1e18) + 1e-12:
                continue
            for w in adj[x]:
                nd = d + float(np.linalg.norm(co[x] - co[w]))
                if nd < dist.get(w, 1e18) - 1e-12:
                    dist[w] = nd
                    heapq.heappush(heap, (nd, w))
        mx = max(dist.values()) if dist else 0.0
        for v, dd in dist.items():
            t[v] = dd / mx if mx > 1e-9 else 0.0
    return dict(ebd=ebd, lab=lab, nis=nis, t=t, ilen=ilen, iwid=iwid, inv=inv)


def _nearest_dist(points, ref, cell=0.01):
    """纯 numpy 3D 栅格哈希：points 到 ref 的最近欧氏距离。"""
    grid = {}
    for i, p in enumerate(ref):
        key = (int(np.floor(p[0] / cell)), int(np.floor(p[1] / cell)), int(np.floor(p[2] / cell)))
        grid.setdefault(key, []).append(i)
    out = np.full(len(points), np.inf)
    for i, p in enumerate(points):
        cx, cy, cz = int(np.floor(p[0] / cell)), int(np.floor(p[1] / cell)), int(np.floor(p[2] / cell))
        best = np.inf
        ring = 0
        while True:
            found = False
            for dx in range(-ring, ring + 1):
                for dy in range(-ring, ring + 1):
                    for dz in range(-ring, ring + 1):
                        if max(abs(dx), abs(dy), abs(dz)) != ring:
                            continue
                        ids = grid.get((cx + dx, cy + dy, cz + dz))
                        if ids:
                            q = ref[ids]
                            d = np.sqrt(((q - p) ** 2).sum(1)).min()
                            if d < best:
                                best = d
                            found = True
            if found and best <= ring * cell:
                break
            if ring > 40:
                break
            ring += 1
            if not found and ring > 3 and best < np.inf:
                # 已有候选且下一环不可能更近
                if best <= (ring - 1) * cell:
                    break
        out[i] = best
    return out


def _hash_noise(co, seed, cell):
    def h(ix, iy, iz):
        x = np.sin(ix * 127.1 + iy * 311.7 + iz * 74.7 + seed * 0.137) * 43758.5453
        return x - np.floor(x)
    p = co / cell
    i0 = np.floor(p).astype(np.int64)
    f = p - i0
    f = f * f * (3 - 2 * f)
    c = 0.0
    for dx in (0, 1):
        for dy in (0, 1):
            for dz in (0, 1):
                w = ((f[:, 0] if dx else 1 - f[:, 0]) *
                     (f[:, 1] if dy else 1 - f[:, 1]) *
                     (f[:, 2] if dz else 1 - f[:, 2]))
                c = c + w * h(i0[:, 0] + dx, i0[:, 1] + dy, i0[:, 2] + dz)
    return c


def _smoothstep(x):
    x = np.clip(x, 0.0, 1.0)
    return x * x * (3 - 2 * x)


def _face_surface_points(face_obj):
    """采样脸部表面点（顶点 + 三角形重心），用于计算头发在脸前的间隙。"""
    me = face_obj.data
    nv = len(me.vertices)
    co = np.zeros(nv * 3, dtype=np.float64)
    me.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)
    nl = len(me.loops)
    lv = np.zeros(nl, dtype=np.int32)
    me.loops.foreach_get("vertex_index", lv)
    ls = np.zeros(len(me.polygons), dtype=np.int32)
    lt = np.zeros(len(me.polygons), dtype=np.int32)
    me.polygons.foreach_get("loop_start", ls)
    me.polygons.foreach_get("loop_total", lt)
    cents = []
    for s, t in zip(ls, lt):
        idx = lv[s:s + t]
        for i in range(1, t - 1):
            cents.append((co[idx[0]] + co[idx[i]] + co[idx[i + 1]]) / 3.0)
    if cents:
        co = np.concatenate([co, np.array(cents)], 0)
    return co


def _nearest_xz_face_y(co, face_pts, cell=0.004):
    """在 xz 平面找最近脸部采样点，返回该点 y（即该处脸面深度）。纯 numpy 栅格哈希。"""
    grid = {}
    for i, p in enumerate(face_pts):
        key = (int(np.floor(p[0] / cell)), int(np.floor(p[2] / cell)))
        grid.setdefault(key, []).append(i)
    out = np.zeros(len(co))
    for i, p in enumerate(co):
        cx, cy = int(np.floor(p[0] / cell)), int(np.floor(p[2] / cell))
        best = None
        ring = 0
        while ring <= 60:
            found = False
            for dx in range(-ring, ring + 1):
                for dy in range(-ring, ring + 1):
                    if max(abs(dx), abs(dy)) != ring:
                        continue
                    ids = grid.get((cx + dx, cy + dy))
                    if ids:
                        q = face_pts[ids]
                        d2 = (q[:, 0] - p[0]) ** 2 + (q[:, 2] - p[2]) ** 2
                        j = int(np.argmin(d2))
                        dd = d2[j]
                        if best is None or dd < best[0]:
                            best = (dd, float(q[j, 1]))
                        found = True
            if best is not None and (not found or best[0] <= (ring * cell) ** 2):
                break
            ring += 1
        out[i] = best[1] if best is not None else p[1] - 1.0
    return out


def _raw_r_bangs(co, F, face_pts, seed, face_off=0.004):
    """刘海类 R 原始条带：仅作用于位于脸前（间隙>face_off）的前排发束，在每束中部沿
    根->梢方向取一段连续条带（中心=发束最靠前处，宽度带确定性抖动），不做零散噪声。"""
    nv = len(co); lab = F["lab"]; nis = F["nis"]; t = F["t"]
    if face_pts is not None and len(face_pts):
        gap = _nearest_xz_face_y(co, face_pts) - co[:, 1]
    else:
        # 无脸部物体时的退化：用组包围盒前 35% 深度作为“脸前”
        gap = np.where(co[:, 1] < np.percentile(co[:, 1], 35), 0.01, -0.01)
    score = np.zeros(nv)
    for c in range(nis):
        m = np.where(lab == c)[0]
        if len(m) == 0:
            continue
        g = gap[m]
        if (g > face_off).mean() < 0.5:
            continue
        cen = co[m].mean(0)
        h = np.sin(cen @ np.array([12.9898, 78.233, 37.719]) + seed * 0.017) * 43758.5453
        h = h - np.floor(h)
        gg = np.clip(g, 0, None)
        tc = float(t[m][np.argmax(gg)]) if gg.max() > face_off else 0.45
        tc = float(np.clip(tc, 0.15, 0.80))
        hw = 0.075 + 0.025 * ((h * 7.3) % 1.0)   # 条带半宽（沿 t），宽约整束 15%~20%
        tt = t[m]
        band = _smoothstep((tt - (tc - hw)) / 0.05) * _smoothstep(((tc + hw) - tt) / 0.05)
        band *= (g > face_off * 0.6)
        score[m] = np.maximum(score[m], band)
    return score


def _raw_r_hair(co, F, bbox, seed):
    """长发/后发类 R 原始连续带：在中段高度（zn≈0.47±0.23）与中段前后层次
    （yn≈0.47±0.20）的连续空间带内成片置 1（对应来源中段重叠区域），按孤岛加轻微相位抖动。"""
    nv = len(co); lab = F["lab"]; nis = F["nis"]
    bmin, bmax = bbox
    H = max(bmax[2] - bmin[2], 1e-6); D = max(bmax[1] - bmin[1], 1e-6)
    yn = np.clip((co[:, 1] - bmin[1]) / D, 0, 1)
    zn = np.clip((bmax[2] - co[:, 2]) / H, 0, 1)
    isl_j = np.zeros(nis)
    for c in range(nis):
        p = co[lab == c].mean(0)
        h = np.sin(p @ np.array([12.9898, 78.233, 37.719]) + seed * 0.017) * 43758.5453
        isl_j[c] = h - np.floor(h)
    j = isl_j[lab] - 0.5
    zc = 0.47 + 0.06 * j
    yc = 0.47 + 0.06 * j
    wz, wy = 0.23, 0.20
    Bz = _smoothstep((zn - (zc - wz)) / 0.07) * _smoothstep(((zc + wz) - zn) / 0.07)
    By = _smoothstep((yn - (yc - wy)) / 0.07) * _smoothstep(((yc + wy) - yn) / 0.07)
    return Bz * By


# ----------------------------------------------------------------------------
# 合成规则（系数由来源 Component 0 Bangs / Component 1 Hair 统计拟合）
# ----------------------------------------------------------------------------

def _base_channels(co, lv, ls, lt, kind, bbox, seed):
    """计算单物体的 A、G 与 R 原始得分（未校准增益）。"""
    nv = len(co)
    M = dict(co=co, lv=lv, ls=ls, lt=lt, nv=nv)
    F = _mesh_features(M)
    bmin, bmax = bbox
    H = max(bmax[2] - bmin[2], 1e-6)
    D = max(bmax[1] - bmin[1], 1e-6)
    yn = np.clip((co[:, 1] - bmin[1]) / D, 0, 1)      # 0 前 -> 1 后
    zn = np.clip((bmax[2] - co[:, 2]) / H, 0, 1)      # 0 顶/根 -> 1 底/梢
    L = F["ilen"] / H
    W = F["iwid"] / H
    # 目标发束尺寸可能超出源拟合样本范围（如长发大面片），限幅避免线性外推失真
    if kind == "bangs":
        L = np.minimum(L, 0.85); W = np.minimum(W, 0.28)
    else:
        L = np.minimum(L, 0.50); W = np.minimum(W, 0.06)
    e = F["ebd"] / H
    t = F["t"]
    ep = np.exp(-F["ebd"] / 0.0025)                   # 边缘贴近度：边界=1，内部->0
    nA = _hash_noise(co, seed + 77, 0.018)

    if kind == "bangs":
        # 刘海类：厚发束，A 主要受边缘影响 + 梢部渐隐；G 随靠后/靠下/宽发束增大
        A = 1.0 - 0.30 * ep - 0.15 * t * ep - 0.03 * t * (1 - ep) + 0.32 * ep * (2 * nA - 1)
        G0 = 0.146 + 0.209 * yn + 0.243 * zn + 0.306 * W - 0.116 * L + 0.98 * e - 0.114 * t
        G = 0.283 + 1.45 * (G0 - 0.283)
        gmax = 0.52
    else:
        # 长发/后发类：A 随高度降低（发梢渐隐）并在边界/梢部叠加变化；G 随靠后/宽发束显著增大
        A = 1.0 - 0.42 * zn - 0.08 * ep - 0.03 * t * ep + 0.42 * ep * (2 * nA - 1)
        G0 = 0.124 + 0.452 * yn - 0.127 * zn + 0.029 * L + 1.266 * W - 0.815 * e - 0.008 * t
        G = 0.267 + 1.25 * (G0 - 0.267)
        gmax = 0.62
    A = np.clip(A, 0.10, 1.0)
    G = np.clip(G, 0.08, gmax)
    return F, G, A


def synthesize_hair_group(ms, kind, bbox, seed_base, ratio, face_pts=None, face_off=0.004):
    """对同组（bangs 或 hair）全部物体统一计算：先求每个物体 A/G 与 R 原始得分，
    再在整组尺度上二分校准增益使 R>0.5 顶点总占比等于 ratio（避免拆成多物体后各自校准失衡）。"""
    bases = []
    scores = []
    for i, M in enumerate(ms):
        seed = seed_base + 1000 + i
        F, G, A = _base_channels(M["co"], M["lv"], M["ls"], M["lt"], kind, bbox, seed)
        if kind == "bangs":
            sc = _raw_r_bangs(M["co"], F, face_pts, seed, face_off)
        else:
            sc = _raw_r_hair(M["co"], F, bbox, seed)
        bases.append((G, A))
        scores.append(sc)
    allsc = np.concatenate(scores, 0)
    lo, hi = 0.05, 20.0
    for _ in range(40):
        mid = (lo + hi) / 2
        if (_smoothstep(np.clip(allsc * mid, 0, 1)) > 0.5).mean() > ratio:
            hi = mid
        else:
            lo = mid
    gain = (lo + hi) / 2
    out = []
    for (G, A), sc in zip(bases, scores):
        R = _smoothstep(np.clip(sc * gain, 0, 1))
        out.append(np.stack([R, G, np.zeros(len(G)), A], 1))
    return out


def synthesize_hair_color(co, lv, ls, lt, kind, bbox, seed=1234, bangs_ratio=0.057, hair_ratio=0.152,
                          face_pts=None, face_off=0.004):
    M = dict(co=co, lv=lv, ls=ls, lt=lt)
    ratio = bangs_ratio if kind == "bangs" else hair_ratio
    return synthesize_hair_group([M], kind, bbox, seed, ratio, face_pts, face_off)[0]


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------

def run_hair(cfg=None):
    import bpy
    c = dict(DEFAULT_CONFIG)
    if cfg:
        c.update(cfg)
    if c["objects"] is None:
        objs = [o for o in bpy.context.selected_objects if o.type == "MESH"]
    else:
        objs = [bpy.data.objects[n] for n in c["objects"]]
    meshes = [_read_mesh(o, c["attr"]) for o in objs]
    for M in meshes:
        M["bbox"] = (M["co"].min(0), M["co"].max(0))

    # 脸部表面采样点（用于刘海类 R 通道判断发束是否位于脸前）
    face_pts = None
    face_obj = None
    if c.get("face_object"):
        face_obj = bpy.data.objects.get(c["face_object"])
    if face_obj is None:
        hair_center = np.zeros(3)
        if meshes:
            for M in meshes:
                mw = np.array(M["obj"].matrix_world)
                hair_center += (M["co"] @ mw[:3, :3].T + mw[:3, 3]).mean(0)
            hair_center /= len(meshes)
        cands = [o for o in bpy.data.objects if o.type == "MESH" and "Face" in o.name]
        best_d = 1e9
        for o in cands:
            co = np.zeros(len(o.data.vertices) * 3)
            o.data.vertices.foreach_get("co", co)
            co = co.reshape(-1, 3)
            mw = np.array(o.matrix_world)
            wc = co @ mw[:3, :3].T + mw[:3, 3]
            # 排除偏移摆放的参考模型（如 x=-0.377 的 Component 2 Face），取与目标头发同一空间的近邻脸
            d = float(np.linalg.norm(wc.mean(0) - hair_center))
            if d < best_d:
                best_d = d
                face_obj = o
        if face_obj is not None and c.get("verbose"):
            print("[hair_vcol] face reference:", face_obj.name, "dist=%.3f" % best_d)
    if face_obj is not None:
        face_pts = _face_surface_points(face_obj)

    # 自动分类：后发/长发（靠后 y_min>0.05 或高度>0.3m）归 hair，其余归 bangs
    groups = {"bangs": [], "hair": []}
    for M in meshes:
        bmin, bmax = M["bbox"]
        if bmin[1] > 0.05 or (bmax[2] - bmin[2]) > 0.3:
            groups["hair"].append(M)
        else:
            groups["bangs"].append(M)

    report = []
    for kind, ms in groups.items():
        if not ms:
            continue
        allco = np.concatenate([M["co"] for M in ms], 0)
        bbox = (allco.min(0), allco.max(0))
        ratio = c["bangs_ratio"] if kind == "bangs" else c["hair_ratio"]
        vcols = synthesize_hair_group(ms, kind, bbox, c["seed"], ratio,
                                      face_pts=face_pts, face_off=c.get("face_off", 0.004))
        for i, (M, vcol) in enumerate(zip(ms, vcols)):
            vcol = np.round(np.clip(vcol, 0, 1) * 255.0) / 255.0
            _apply_hair(M, vcol, c["attr"])
            info = (M["obj"].name, kind, len(M["co"]), vcol.mean(0).round(3).tolist())
            report.append(info)
            if c["verbose"]:
                print("[hair_vcol]", info[0], kind, "v=%d" % info[2],
                      "mean=", info[3], "R>0.5=%.3f" % float((vcol[:, 0] > 0.5).mean()))
    if c["verbose"]:
        print("[hair_vcol] applied to %d objects (bangs=%d, hair=%d)" % (
            len(report), len(groups["bangs"]), len(groups["hair"])))
    return report


def _apply_hair(M, vcol, attr_name):
    me = M["me"]
    ca = me.color_attributes[attr_name]
    if ca.domain == "CORNER":
        cols = vcol[M["lv"]]
        for i, d in enumerate(ca.data):
            d.color_srgb = (float(cols[i, 0]), float(cols[i, 1]), float(cols[i, 2]), float(cols[i, 3]))
    else:
        for i, d in enumerate(ca.data):
            d.color_srgb = (float(vcol[i, 0]), float(vcol[i, 1]), float(vcol[i, 2]), float(vcol[i, 3]))
    me.update()


# ----------------------------------------------------------------------------
# 仅调整 R 通道：直接参考 Component 0 Bangs 的 R 空间分布场
# ----------------------------------------------------------------------------

def _read_mesh_co_loops(me, attr):
    nv = len(me.vertices)
    co = np.zeros(nv * 3); me.vertices.foreach_get("co", co); co = co.reshape(-1, 3)
    nl = len(me.loops)
    lv = np.zeros(nl, dtype=np.int32); me.loops.foreach_get("vertex_index", lv)
    ls = np.zeros(len(me.polygons), dtype=np.int32); me.polygons.foreach_get("loop_start", ls)
    lt = np.zeros(len(me.polygons), dtype=np.int32); me.polygons.foreach_get("loop_total", lt)
    ca = me.color_attributes[attr]
    col = np.zeros(len(ca.data) * 4); ca.data.foreach_get("color_srgb", col); col = col.reshape(-1, 4)
    return co, lv, ls, lt, col, ca


def _vertex_avg_r(co, lv, col):
    nv = len(co)
    vc = np.zeros((nv, 4)); cnt = np.zeros(nv)
    np.add.at(vc, lv, col); np.add.at(cnt, lv, 1)
    cnt[cnt == 0] = 1
    return vc[:, 0] / cnt


def _source_r_field(co, sco, sR, yscale=0.25, sigma=0.016, chunk=512):
    """各向异性 3D 高斯核：把来源 Bangs 的 R 值投影成目标头顶空间中的参考场
    （y 方向权重压低，避免目标侧发靠后导致匹配不上来源侧发）。"""
    p = co.copy(); p[:, 1] *= yscale
    q = sco.copy(); q[:, 1] *= yscale
    out = np.zeros(len(p))
    inv = 1.0 / (sigma * sigma)
    for i in range(0, len(p), chunk):
        pp = p[i:i + chunk]
        d2 = ((pp[:, None, :] - q[None, :, :]) ** 2).sum(2)
        w = np.exp(-d2 * inv)
        out[i:i + chunk] = (w * sR[None, :]).sum(1) / np.maximum(w.sum(1), 1e-12)
    return out


def _uf_islands(nv, lv, ls, lt):
    parent = np.arange(nv, dtype=np.int64)

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for s, t in zip(ls, lt):
        idx = lv[s:s + t]
        a = int(idx[0])
        for i in range(1, t):
            b = int(idx[i])
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra
    roots = {}
    lab = np.zeros(nv, dtype=np.int64)
    nis = 0
    for v in range(nv):
        r = find(v)
        if r not in roots:
            roots[r] = nis
            nis += 1
        lab[v] = roots[r]
    return lab, nis


def _geodesic_t(co, adj, idx):
    """以岛内最高 z 顶点为根，Dijkstra 测地距离归一化到 0~1（0 根 -> 1 梢）。"""
    import heapq
    root = int(idx[np.argmax(co[idx, 2])])
    sub = set(int(x) for x in idx)
    dist = {root: 0.0}
    h = [(0.0, root)]
    while h:
        dd, x = heapq.heappop(h)
        if dd > dist.get(x, 1e18):
            continue
        for w in adj[x]:
            if w in sub:
                nd = dd + float(np.linalg.norm(co[x] - co[w]))
                if nd < dist.get(w, 1e18):
                    dist[w] = nd
                    heapq.heappush(h, (nd, w))
    mx = max(dist.values()) if dist else 1.0
    t = np.zeros(len(co))
    for k, v in dist.items():
        t[k] = v / mx if mx > 0 else 0.0
    return t


def adjust_hair_r(cfg=None):
    """只重写选中头发物体的 R 通道（视线深度偏移），保留原有 G/B/A 不变。

    参考来源 `Component 0 Bangs` 的 R 空间分布：
      - 前额/眉眼上方刘海（z≈1.44~1.50、x≈-0.06~+0.02、y 靠前）的成片中上段条带；
      - 左右侧发靠根处（z≈1.28~1.32、x≈±0.06~0.07）的小片条带；
      - 其余区域（中段、梢部、后侧）R=0。
    做法：把来源 R 场按各向异性高斯核投影到目标每个顶点 → 每岛沿根→梢找参考重心 tc
    与宽度 hw，生成连续条带 × 参考强度，最后在全部选中物体上按顶点占比 5.7% 校准增益。
    """
    import bpy
    c = dict(objects=None, source="Component 0 Bangs", source_attr="COLOR", attr="COLOR",
             ratio=0.057, yscale=0.25, sigma=0.016,
             hw_sd=1.2, hw_add=0.04, hw_min=0.05, hw_max=0.16, edge=0.04,
             s0=0.10, sspan=0.30, verbose=True)
    if cfg:
        c.update(cfg)

    if c["objects"]:
        objs = [bpy.data.objects[n] for n in c["objects"]]
    else:
        objs = [o for o in bpy.context.selected_objects if o.type == "MESH"]
    objs = [o for o in objs if o.data.color_attributes.get(c["attr"])]
    if not objs:
        raise ValueError("no target mesh objects selected")

    src = bpy.data.objects.get(c["source"])
    if src is None:
        raise ValueError("source object not found: %s" % c["source"])
    sco, slv, _, _, scol, _ = _read_mesh_co_loops(src.data, c["source_attr"])
    sR = _vertex_avg_r(sco, slv, scol)

    items = []
    for o in objs:
        me = o.data
        co, lv, ls, lt, col, ca = _read_mesh_co_loops(me, c["attr"])
        nv = len(co)
        ref = _source_r_field(co, sco, sR, c["yscale"], c["sigma"])
        lab, nis = _uf_islands(nv, lv, ls, lt)
        adj = defaultdict(set)
        for s, t in zip(ls, lt):
            idx = lv[s:s + t]
            for i in range(t):
                a, b = int(idx[i]), int(idx[(i + 1) % t])
                adj[a].add(b); adj[b].add(a)
        tpar = np.zeros(nv)
        bands = []
        for ci in range(nis):
            m = np.where(lab == ci)[0]
            if len(m) == 0:
                continue
            tt_full = _geodesic_t(co, adj, m)
            tt = tt_full[m]
            tpar[m] = tt
            r = ref[m]
            if len(m) >= 3 and r.max() > 0.2:
                w = np.clip(r - 0.15, 0, None) ** 2
                if w.sum() > 1e-9:
                    tc = float((w * tt).sum() / w.sum())
                    sd = float(np.sqrt((w * (tt - tc) ** 2).sum() / w.sum()))
                else:
                    tc = float(tt.mean()); sd = 0.1
                hw = float(np.clip(c["hw_sd"] * sd + c["hw_add"], c["hw_min"], c["hw_max"]))
                bands.append((m, tc, hw))
        score = np.zeros(nv)
        for m, tc, hw in bands:
            tt = tpar[m]
            band = _smoothstep((tt - (tc - hw)) / c["edge"]) * _smoothstep(((tc + hw) - tt) / c["edge"])
            strength = _smoothstep((ref[m] - c["s0"]) / c["sspan"])
            score[m] = np.maximum(score[m], band * strength)
        items.append(dict(obj=o, me=me, lv=lv, col=col, ca=ca, nv=nv, ref=ref, score=score, tpar=tpar))

    allsc = np.concatenate([it["score"] for it in items], 0)
    lo, hi = 0.05, 30.0
    for _ in range(40):
        mid = (lo + hi) / 2
        if (_smoothstep(np.clip(allsc * mid, 0, 1)) > 0.5).mean() > c["ratio"]:
            hi = mid
        else:
            lo = mid
    gain = (lo + hi) / 2

    report = []
    tot_hi = 0; tot_v = 0
    for it in items:
        R = _smoothstep(np.clip(it["score"] * gain, 0, 1))
        Rq = np.round(np.clip(R, 0, 1) * 255.0) / 255.0
        # 只替换 R，保留原 G/B/A
        newcol = it["col"].copy()
        newcol[:, 0] = Rq[it["lv"]]
        ca = it["ca"]
        if ca.domain == "CORNER":
            for i, d in enumerate(ca.data):
                d.color_srgb = (float(newcol[i, 0]), float(newcol[i, 1]), float(newcol[i, 2]), float(newcol[i, 3]))
        else:
            vc_new = np.zeros((it["nv"], 4))
            cnt = np.zeros(it["nv"])
            np.add.at(vc_new, it["lv"], newcol); np.add.at(cnt, it["lv"], 1)
            cnt[cnt == 0] = 1; vc_new /= cnt[:, None]
            for i, d in enumerate(ca.data):
                d.color_srgb = (float(vc_new[i, 0]), float(vc_new[i, 1]), float(vc_new[i, 2]), float(vc_new[i, 3]))
        it["me"].update()
        rhi = float((Rq > 0.5).mean())
        tot_hi += int((Rq > 0.5).sum()); tot_v += it["nv"]
        info = (it["obj"].name, it["nv"], rhi, float(Rq.mean()))
        report.append(info)
        if c["verbose"]:
            print("[hair_r] %-28s v=%5d R>0.5=%.3f Rmean=%.3f" % info)
    if c["verbose"]:
        print("[hair_r] adjusted R on %d objects, overall R>0.5=%.3f (target %.3f)" % (
            len(report), tot_hi / max(tot_v, 1), c["ratio"]))
    return report
