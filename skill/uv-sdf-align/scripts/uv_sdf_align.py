# -*- coding: utf-8 -*-
"""
UV 孤岛布局对齐（面向复用 SDF / 脸部贴图）

思路：把源网格的 UV 孤岛（如 Face 的 ORG 层）对齐到目标网格的 UV 布局（如 Component 2 Face 的
TEXCOORD.xy），使源网格采样目标贴图时落在正确区域，且不产生 UV 重叠。
- 主脸等大块且形状相近的孤岛：3D 投影锚点 + 外环/洞环吸附目标边界 + mean-value 谐波贴合
  （外边界严格贴到目标外轮廓、洞环贴到目标洞环、关键特征对位），贴合后做解翻面松弛
- 其余孤岛：平移 + 旋转 + 均匀缩放的相似变换，按目标孤岛分组打包进目标轮廓内（不拉扯、在区域内）
- 全局去重叠：栅格占用检测，冲突孤岛围绕自身中心等比缩小直到不重叠；无目标孤岛放入空白区域
- 目标没有对应几何的孤岛（如耳朵）：用场景 snap layer（左耳/右耳）的区域点云包围框作虚拟目标
- 全程写入新建输出层，不动源层；默认不修改网格拓扑（不切缝）

运行方式（Blender 5.x，需要 numpy + scipy，Blender 自带）：
    exec(open(r"<本文件路径>", encoding="utf-8").read())
或：
    blender --background --python uv_sdf_align.py
"""

import bpy
import bmesh
import math
import os
import json
from collections import defaultdict

import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from scipy.sparse import lil_matrix, csr_matrix
from scipy.sparse.linalg import spsolve

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
CONFIG = dict(
    source_obj="Face",                 # 源网格物体
    target_obj="Component 2 Face",     # 目标网格物体（参考布局）
    source_uv="ORG",                   # 待对齐的源 UV 层
    reference_uv="TEXCOORD.xy",        # 源物体上按目标模板排布的参考 UV 层（用于语义配对）；无则 None
    target_uv="TEXCOORD.xy",           # 目标 UV 层
    output_uv="ORG_AI",                # 输出 UV 层（新建，不覆盖源层）
    ear_snap_layers={0: "左耳", 1: "右耳"},  # 目标缺少对应几何时使用的 snap layer 名称（0=左/-x，1=右/+x）
    # conform（贴合）模式准入条件：面积比、长宽比、以及贴合后拉扯检查
    conform_area_range=(0.55, 1.8),
    conform_aspect_range=(0.6, 1.67),
    conform_max_flip_ratio=0.05,
    conform_max_area_spread=12.0,      # 允许拉伸形变（各面面积比 p90/p10 上限），但不允许翻面/交叉
    conform_try_all=True,              # 所有孤岛先尝试谐波贴合（填满目标区域），失败再退回相似变换
    conform_min_faces=4,               # 面数下限（过小的孤岛直接相似变换）
    sim_fit_margin=0.96,
    sim_area_fraction=0.92,            # 打包时占用目标轮廓面积上限
    sim_max_upscale=4.0,               # 相似变换最大放大倍数（防止极小孤岛撑满目标区域）
    untangle_boundary_shift=0.006,     # 解翻面时边界顶点允许偏离目标边界的最大距离
    overlap_grid=1024,                 # 去重叠栅格分辨率
    log_path=None,                     # 可选：mapping log 输出路径
)


# ---------------------------------------------------------------------------
# 基础：UV 孤岛 / 网格数组
# ---------------------------------------------------------------------------
def uv_islands(me, uv_name):
    """UV 连通孤岛：共享边且两侧角点 UV 一致才算连通。返回 (islands, fid2isl)"""
    bm = bmesh.new()
    bm.from_mesh(me)
    bm.faces.ensure_lookup_table()
    uvl = bm.loops.layers.uv.get(uv_name)
    edge_faces = {}
    for f in bm.faces:
        for l in f.loops:
            a = l[uvl].uv
            b = l.link_loop_next[uvl].uv
            edge_faces.setdefault(l.edge.index, []).append(
                (f.index, (round(a.x, 5), round(a.y, 5)), (round(b.x, 5), round(b.y, 5))))
    adj = {}
    for entries in edge_faces.values():
        if len(entries) != 2:
            continue
        (f1, a1, b1), (f2, a2, b2) = entries
        if tuple(sorted((a1, b1))) == tuple(sorted((a2, b2))):
            adj.setdefault(f1, set()).add(f2)
            adj.setdefault(f2, set()).add(f1)
    fid2isl = {}
    islands = []
    for f in bm.faces:
        if f.index in fid2isl:
            continue
        stack = [f.index]
        fid2isl[f.index] = len(islands)
        faces = []
        while stack:
            fi = stack.pop()
            faces.append(fi)
            for nf in adj.get(fi, ()):
                if nf not in fid2isl:
                    fid2isl[nf] = len(islands)
                    stack.append(nf)
        islands.append(faces)
    bm.free()
    return islands, fid2isl


def mesh_arrays(me, uv_name):
    verts = np.array([v.co[:] for v in me.vertices], dtype=np.float64)
    uvs = np.zeros(len(me.loops) * 2, dtype=np.float64)
    me.uv_layers[uv_name].data.foreach_get("uv", uvs)
    uvs = uvs.reshape(-1, 2)
    lv = np.zeros(len(me.loops), dtype=np.int32)
    me.loops.foreach_get("vertex_index", lv)
    ls = np.zeros(len(me.polygons), dtype=np.int32)
    me.polygons.foreach_get("loop_start", ls)
    lt = np.zeros(len(me.polygons), dtype=np.int32)
    me.polygons.foreach_get("loop_total", lt)
    return dict(verts=verts, uvs=uvs, lv=lv, ls=ls, lt=lt)


def poly_area(uv):
    x = uv[:, 0]
    y = uv[:, 1]
    return 0.5 * (np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def loop_area(pts):
    x = pts[:, 0]
    y = pts[:, 1]
    return 0.5 * (np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def uv_stats(arr, faces):
    pts = np.concatenate([arr["uvs"][arr["ls"][p]:arr["ls"][p] + arr["lt"][p]] for p in faces])
    area = sum(abs(poly_area(arr["uvs"][arr["ls"][p]:arr["ls"][p] + arr["lt"][p]])) for p in faces)
    mn = pts.min(0)
    mx = pts.max(0)
    size = mx - mn
    aspect = max(size[0], size[1]) / max(min(size[0], size[1]), 1e-9)
    return dict(pts=pts, area=float(area), mn=mn, mx=mx, size=size, aspect=float(aspect))


def bbox3_of_faces(arr, faces):
    vs = np.unique(np.concatenate([arr["lv"][arr["ls"][p]:arr["ls"][p] + arr["lt"][p]] for p in faces]))
    p = arr["verts"][vs]
    return p.min(0), p.max(0), p.mean(0)


def island_verts3(arr, faces):
    vs = np.unique(np.concatenate([arr["lv"][arr["ls"][p]:arr["ls"][p] + arr["lt"][p]] for p in faces]))
    return arr["verts"][vs]


def refine_pairing(f_arr_ref, f_ref_isl, fb, c_arr, c_isl, ref2tgt, ear_side_of_ref):
    """配对精修：左右一致性修正 + 眼周小孤岛（睫毛卡片等）按 3D 位置/模板 IoU/面积做 1-1 匹配"""
    from scipy.optimize import linear_sum_assignment
    N = len(f_ref_isl)
    M = len(c_isl)
    ref3 = [island_verts3(f_arr_ref, f) for f in f_ref_isl]
    ref_cen = np.array([p.mean(0) for p in ref3])
    tgt3 = [island_verts3(c_arr, f) for f in c_isl]
    tgt_cen = np.array([p.mean(0) for p in tgt3])
    tb = [uv_bbox(c_arr, f) for f in c_isl]
    fa = [uv_stats(f_arr_ref, f)["area"] for f in f_ref_isl]
    ta = [uv_stats(c_arr, f)["area"] for f in c_isl]
    # 全目标网格 BVH：把源孤岛顶点投影到目标表面得到预测 3D 位置
    bvh_all = build_bvh_for_island(c_arr, list(range(len(c_arr["ls"]))))[0]
    pred = np.zeros((N, 3))
    for i in range(N):
        ps = []
        for v in ref3[i]:
            loc, nrm, idx, dist = bvh_all.find_nearest(Vector(v))
            if loc is not None:
                ps.append((loc[0], loc[1], loc[2]))
        pred[i] = np.mean(ps, axis=0) if ps else ref_cen[i]

    def d3(i, j):
        tv = tgt3[j]
        return float(np.sqrt(((tv - pred[i]) ** 2).sum(1)).min())

    def side_bad(i, j):
        rx = ref_cen[i][0]
        tx = tgt_cen[j][0]
        return abs(rx) > 0.012 and abs(tx) > 0.012 and rx * tx < 0

    def in_eye(p):
        return 1.43 < p[2] < 1.485 and p[1] < -0.003 and abs(p[0]) < 0.065

    # snap layer 语义命名：点云多数落入目标岛 UV 框内
    named_tgt = set()
    for layer in getattr(bpy.context.scene, "xqfa_uv_snap_layers", []):
        if not layer.points:
            continue
        pts = np.array([[p.u, p.v] for p in layer.points])
        for j in range(M):
            b = tb[j]
            inside = ((pts[:, 0] >= b[0]) & (pts[:, 0] <= b[2]) &
                      (pts[:, 1] >= b[1]) & (pts[:, 1] <= b[3])).mean()
            if inside > 0.5:
                named_tgt.add(j)

    newmap = {}
    # 1) 默认配对；左右颠倒的改选同侧最优（IoU + 3D）
    for i in range(N):
        if i in ear_side_of_ref:
            continue
        j, iv = ref2tgt[i]
        if j >= 0 and not side_bad(i, j):
            newmap[i] = (j, iv)
            continue
        best = None
        fbm = [1.0 - fb[i][2], fb[i][1], 1.0 - fb[i][0], fb[i][3]]  # 模板镜像框（两套模板左右约定可能相反）
        for jj in range(M):
            if side_bad(i, jj):
                continue
            ratio = max(ta[jj], 1e-12) / max(fa[i], 1e-12)
            if ratio > 100.0 or ratio < 0.01:
                continue
            ar = min(abs(math.log(ratio)), 5.0) / 5.0
            iou_eff = max(iou(fb[i], tb[jj]), iou(fbm, tb[jj]))
            s = 0.6 * iou_eff + 0.4 * math.exp(-(d3(i, jj) / 0.015) ** 2) - 0.5 * ar
            if best is None or s > best[0]:
                best = (s, jj)
        if best is not None:
            newmap[i] = (best[1], iou(fb[i], tb[best[1]]))
        else:
            newmap[i] = (j, iv)

    # 2) 眼周小孤岛（默认目标无 snap 语义名）：在未命名眼周小目标中做 1-1 匹配
    src_ids = []
    for i in range(N):
        if i in ear_side_of_ref:
            continue
        j, iv = newmap[i]
        if j >= 0 and j in named_tgt:
            continue
        if len(f_ref_isl[i]) > 120 or not in_eye(ref_cen[i]):
            continue
        src_ids.append(i)
    tgt_ids = [j for j in range(M)
               if j not in named_tgt and len(c_isl[j]) <= 35 and in_eye(tgt_cen[j])]
    if src_ids and tgt_ids:
        S = np.zeros((len(src_ids), len(tgt_ids)))
        for a, i in enumerate(src_ids):
            for b, j in enumerate(tgt_ids):
                if side_bad(i, j):
                    S[a, b] = -2.0
                    continue
                ar = min(abs(math.log(max(ta[j], 1e-12) / max(fa[i], 1e-12))), 4.0) / 1.5
                S[a, b] = (0.55 * math.exp(-(d3(i, j) / 0.010) ** 2)
                           + 0.30 * iou(fb[i], tb[j])
                           + 0.15 * math.exp(-ar))
        ri_idx, cj_idx = linear_sum_assignment(-S)
        for a, b in zip(ri_idx, cj_idx):
            if S[a, b] > 0.05:
                i = src_ids[a]
                j = tgt_ids[b]
                newmap[i] = (j, iou(fb[i], tb[j]))
    return newmap


def iou(a, b):
    x0 = max(a[0], b[0]); y0 = max(a[1], b[1]); x1 = min(a[2], b[2]); y1 = min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    inter = (x1 - x0) * (y1 - y0)
    ar_a = max((a[2] - a[0]) * (a[3] - a[1]), 1e-12)
    ar_b = max((b[2] - b[0]) * (b[3] - b[1]), 1e-12)
    return inter / (ar_a + ar_b - inter)


def uv_bbox(arr, faces):
    uv = np.concatenate([arr["uvs"][arr["ls"][p]:arr["ls"][p] + arr["lt"][p]] for p in faces])
    return [float(uv[:, 0].min()), float(uv[:, 1].min()), float(uv[:, 0].max()), float(uv[:, 1].max())]


# ---------------------------------------------------------------------------
# 边界环提取 / 环匹配
# ---------------------------------------------------------------------------
def subset_loops(arr, faces):
    """提取面集合的边界环（有序顶点索引列表）与顶点在该集合内的 UV"""
    ls, lt, lv, uvs = arr["ls"], arr["lt"], arr["lv"], arr["uvs"]
    edge_count = defaultdict(int)
    edge_dir = {}
    uv_of_vert = {}
    for p in faces:
        s = int(ls[p]); n = int(lt[p])
        vi = lv[s:s + n]; uv = uvs[s:s + n]
        for k in range(n):
            a = int(vi[k]); b = int(vi[(k + 1) % n])
            edge_count[(min(a, b), max(a, b))] += 1
            edge_dir[(a, b)] = True
            uv_of_vert[a] = uv[k]
    bnext = {}
    for (a, b), c in edge_count.items():
        if c != 1:
            continue
        if (a, b) in edge_dir:
            bnext[a] = b
        else:
            bnext[b] = a
    loops = []
    visited = set()
    for start in list(bnext.keys()):
        if start in visited:
            continue
        loop = []
        cur = start
        while cur not in visited and cur in bnext:
            visited.add(cur)
            loop.append(cur)
            cur = bnext[cur]
        if len(loop) >= 3:
            loops.append(loop)
    return loops, uv_of_vert


def resample_closed(pts, n):
    """闭合环按弧长均匀重采样成 n 个点"""
    p = np.asarray(pts, dtype=np.float64)
    q = np.vstack([p, p[0]])
    seg = np.linalg.norm(np.diff(q, axis=0), axis=1)
    cum = np.concatenate([[0.0], np.cumsum(seg)])
    total = cum[-1]
    if total <= 1e-12:
        return np.repeat(p[:1], n, axis=0)
    t = np.linspace(0.0, total, n, endpoint=False)
    idx = np.searchsorted(cum, t, side="right") - 1
    idx = np.clip(idx, 0, len(seg) - 1)
    frac = (t - cum[idx]) / np.maximum(seg[idx], 1e-12)
    return p[idx] + frac[:, None] * (q[idx + 1] - p[idx])


def normalize_loop(pts):
    c = pts.mean(axis=0)
    r = np.sqrt(((pts - c) ** 2).sum(axis=1).mean())
    return (pts - c) / max(r, 1e-12)


def match_boundary_arc(src_pts, tgt_pts, samples=4096):
    """弧长对应边界：先按归一化形状做循环移位+方向对齐（Procrustes），再按弧长比例映射源环顶点"""
    dense_t = resample_closed(tgt_pts, samples)
    q = np.vstack([src_pts, src_pts[0]])
    seg = np.linalg.norm(np.diff(q, axis=0), axis=1)
    cs = np.concatenate([[0.0], np.cumsum(seg)])[:-1]
    cs = cs / max(seg.sum(), 1e-12)
    dense_s = resample_closed(src_pts, 128)
    sn = normalize_loop(dense_s)
    best = None
    for d in (1, -1):
        for shift in range(128):
            ts = (shift / 128.0 + d * np.arange(128) / 128.0) % 1.0
            cand = dense_t[np.mod((ts * samples).astype(int), samples)]
            tn = normalize_loop(cand)
            cost = float(((sn - tn) ** 2).sum())
            if best is None or cost < best[0]:
                best = (cost, d, shift / 128.0)
    _, d, s0 = best
    ts = (s0 + d * cs) % 1.0
    return dense_t[np.mod((ts * samples).astype(int), samples)]


def pava(y):
    """等渗回归（非递减最小二乘）"""
    blocks = []
    for val in y:
        blocks.append([float(val), 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            m1, c1 = blocks.pop()
            m2, c2 = blocks.pop()
            blocks.append([(m1 * c1 + m2 * c2) / (c1 + c2), c1 + c2])
    out = []
    for m, c in blocks:
        out.extend([m] * c)
    return np.array(out)


def _strip_chains(pts):
    """取环上最远两点作为条带两端 A/B，返回沿环正向(A→B)、反向(A→B)两条链的顶点索引"""
    n = len(pts)
    d2 = ((pts[:, None, :] - pts[None, :, :]) ** 2).sum(2)
    ia, ib = np.unravel_index(int(np.argmax(d2)), d2.shape)
    ia, ib = int(ia), int(ib)
    fwd = []
    i = ia
    while True:
        fwd.append(i)
        if i == ib:
            break
        i = (i + 1) % n
    bwd = []
    i = ia
    while True:
        bwd.append(i)
        if i == ib:
            break
        i = (i - 1) % n
    return ia, ib, np.array(fwd), np.array(bwd)


def _chain_frac(pts, ch):
    p = pts[ch]
    seg = np.linalg.norm(np.diff(p, axis=0), axis=1)
    cum = np.concatenate([[0.0], np.cumsum(seg)])
    return p, cum / max(cum[-1], 1e-12)


def _chain_point(p, q, t):
    if t <= 0:
        return p[0]
    if t >= 1:
        return p[-1]
    j = min(max(int(np.searchsorted(q, t)), 1), len(q) - 1)
    f = (t - q[j - 1]) / max(q[j] - q[j - 1], 1e-12)
    return p[j - 1] * (1.0 - f) + p[j] * f


def strip_lens_setup(src_pts, tgt_pts, h=0.35):
    """条带/月牙类孤岛的保形拉伸方案：
    1) 把源外环映射到凸透镜域（两端点为 (0,0)/(1,0)，上下两链分别映射到上下凸弧）——凸域保证
       mean-value 谐波解严格无翻折（Rado-Kneser-Choquet）；
    2) 返回 φ：透镜坐标 (a,b) 线性插值到目标条带上下链，把凸域贴回目标月牙形状。
    只产生拉伸，不交叉、不重叠、不翻面。"""
    sa, sb, sfwd, sbwd = _strip_chains(src_pts)
    ta, tb, tfwd, tbwd = _strip_chains(tgt_pts)
    sign_s = np.sign(loop_area(src_pts))
    sign_t = np.sign(loop_area(tgt_pts))
    lens = np.zeros_like(src_pts)
    for ch, sgn in ((sfwd, 1.0), (sbwd, -1.0)):
        p, q = _chain_frac(src_pts, ch)
        for k, qv in enumerate(q):
            lens[ch[k]] = (qv, sgn * h * math.sin(math.pi * qv))
    lens[sa] = (0.0, 0.0)
    lens[sb] = (1.0, 0.0)
    # 目标上/下链：选择使最终映射保持源环朝向
    if sign_s == sign_t:
        top_ch, bot_ch = tfwd, tbwd
    else:
        top_ch, bot_ch = tbwd, tfwd
    # 目标上下链按“弦向坐标”对齐（同一条垂直弦上的上下点配对），避免按弧长比例导致弦段交叉翻折
    u = tgt_pts[tb] - tgt_pts[ta]
    L = max(float(np.linalg.norm(u)), 1e-12)
    u = u / L

    def chord_profile(ch):
        p = tgt_pts[ch]
        t = (p - tgt_pts[ta]) @ u / L
        t = np.clip(t, 0.0, 1.0)
        order = np.argsort(t)
        return p[order], t[order]

    pt_top, tt_top = chord_profile(top_ch)
    pt_bot, tt_bot = chord_profile(bot_ch)

    def phi(p):
        x, y = float(p[0]), float(p[1])
        a = min(max(x, 0.0), 1.0)
        yu = h * math.sin(math.pi * a)
        yl = -yu
        b = 0.0 if yu - yl < 1e-12 else min(max((y - yl) / (yu - yl), 0.0), 1.0)
        pb = _chain_point(pt_bot, tt_bot, a)
        pt = _chain_point(pt_top, tt_top, a)
        return (1.0 - b) * pb + b * pt

    return lens, phi


def snap_loop_to_target(src_loop, proj_map, tgt_pts, samples=8192):
    """把源环顶点的投影 UV 按顺序吸附到目标环上（最近点 + 单调化），使边界严格贴合目标轮廓"""
    dense = resample_closed(tgt_pts, samples)
    M = len(dense)
    ts = np.array([int(np.argmin(((dense - proj_map[v]) ** 2).sum(axis=1))) for v in src_loop], dtype=np.float64)
    diffs = np.diff(ts)
    diffs = (diffs + M / 2.0) % M - M / 2.0
    cum = np.concatenate([[ts[0]], ts[0] + np.cumsum(diffs)])
    total = cum[-1] - cum[0]
    if abs(total) < 0.35 * M:
        return None
    sign = 1.0 if total > 0 else -1.0
    u = pava(sign * cum)
    idx = np.mod(sign * u, M).astype(int) % M
    return {v: dense[k].copy() for v, k in zip(src_loop, idx)}


# ---------------------------------------------------------------------------
# 目标孤岛 BVH 与 3D 投影
# ---------------------------------------------------------------------------
def build_bvh_for_island(arr, faces):
    verts = arr["verts"]; uvs = arr["uvs"]; ls = arr["ls"]; lt = arr["lt"]; lv = arr["lv"]
    vlist = []; tri_uvs = []
    for pi in faces:
        n = int(lt[pi]); s = int(ls[pi])
        vi = lv[s:s + n]; uv = uvs[s:s + n]
        for k in range(1, n - 1):
            vlist.append((int(vi[0]), int(vi[k]), int(vi[k + 1])))
            tri_uvs.append((uv[0], uv[k], uv[k + 1]))
    if not vlist:
        return None, None, None
    bvh = BVHTree.FromPolygons([tuple(v) for v in verts], vlist)
    return bvh, tri_uvs, vlist


def project_to_island(bvh, tri_uvs, tri_vids, arr, point):
    """把 3D 点投影到目标孤岛表面，返回 (uv, dist)"""
    loc, nrm, idx, dist = bvh.find_nearest(Vector(point))
    if idx is None:
        return None, None
    verts = arr["verts"]
    va, vb, vc = tri_vids[idx]
    a = Vector(verts[va]); b = Vector(verts[vb]); c = Vector(verts[vc])
    p = loc
    v0 = b - a; v1 = c - a; v2 = p - a
    d00 = v0.dot(v0); d01 = v0.dot(v1); d11 = v1.dot(v1)
    d20 = v2.dot(v0); d21 = v2.dot(v1)
    den = d00 * d11 - d01 * d01
    if abs(den) < 1e-24:
        w1 = w2 = 0.0
    else:
        w1 = (d11 * d20 - d01 * d21) / den
        w2 = (d00 * d21 - d01 * d20) / den
    w0 = 1.0 - w1 - w2
    uva, uvb, uvc = tri_uvs[idx]
    return w0 * uva + w1 * uvb + w2 * uvc, dist


def match_boundary_proj(src_loop, src_uv, arr_src, tgt_pts, tgt_bvh, tgt_arr):
    """用 3D 投影作锚点，把源边界顶点单调对应到目标边界环；失败返回 (None, False)"""
    try:
        bvh, tri_uvs, tri_vids = tgt_bvh
        src_verts = arr_src["verts"]
        n = len(src_loop)
        M = max(n * 4, 256)
        dense = resample_closed(tgt_pts, M)
        ts = np.zeros(n, dtype=np.float64)
        for i, v in enumerate(src_loop):
            uv, dist = project_to_island(bvh, tri_uvs, tri_vids, tgt_arr, src_verts[v])
            if uv is None:
                return None, False
            ts[i] = float(np.argmin(((dense - uv) ** 2).sum(axis=1)))
        diffs = np.diff(ts)
        diffs = (diffs + M / 2) % M - M / 2
        cum = np.concatenate([[ts[0]], ts[0] + np.cumsum(diffs)])
        total = cum[-1] - cum[0]
        if abs(total) < 0.35 * M:
            return None, False
        sign = 1.0 if total > 0 else -1.0
        u = pava(sign * cum)
        idx = np.mod(sign * u, M).astype(int) % M
        return dense[idx], True
    except Exception:
        return None, False


# ---------------------------------------------------------------------------
# 贴合模式：边界锚点 + mean-value 谐波内部求解 + 解翻面
# ---------------------------------------------------------------------------
def _vert_uv(arr, faces):
    ls, lt, lv, uvs = arr["ls"], arr["lt"], arr["lv"], arr["uvs"]
    d = {}
    for p in faces:
        s = int(ls[p]); n = int(lt[p])
        for k in range(n):
            v = int(lv[s + k])
            if v not in d:
                d[v] = np.asarray(uvs[s + k], dtype=float)
    return d


def _bary(p, a, b, c):
    v0 = b - a; v1 = c - a; v2 = p - a
    den = v0[0] * v1[1] - v1[0] * v0[1]
    if abs(den) < 1e-18:
        return None
    v = (v2[0] * v1[1] - v1[0] * v2[1]) / den
    w = (v0[0] * v2[1] - v2[0] * v0[1]) / den
    return (1.0 - v - w, v, w)


def _harmonic_embed(arr, faces, bpos):
    """给定外环顶点的目标坐标 bpos，内部顶点用 mean-value 权重谐波求解。
    返回 (pos: v->np(2), tris, vert_uv)"""
    vuv = _vert_uv(arr, faces)
    ls, lt, lv = arr["ls"], arr["lt"], arr["lv"]
    verts = set()
    tris = []
    for p in faces:
        s = int(ls[p]); n = int(lt[p])
        vi = [int(x) for x in lv[s:s + n]]
        verts.update(vi)
        for k in range(1, n - 1):
            tris.append((vi[0], vi[k], vi[k + 1]))
    interior = sorted(v for v in verts if v not in bpos)
    pos = dict(bpos)
    if interior:
        idx = {v: i for i, v in enumerate(interior)}
        nI = len(interior)
        A = lil_matrix((nI, nI))
        B = np.zeros((nI, 2))
        adj = defaultdict(list)
        for (a, b, c) in tris:
            adj[a] += [(b, c), (c, b)]
            adj[b] += [(c, a), (a, c)]
            adj[c] += [(a, b), (b, a)]
        for v in interior:
            i = idx[v]; pv = vuv[v]; seen = {}
            for y, z in adj[v]:
                if y != z:
                    seen.setdefault(y, []).append(z)
            diag = 0.0
            for y, zs in seen.items():
                vy = vuv[y] - pv; ly = float(np.linalg.norm(vy))
                if ly < 1e-12:
                    continue
                w = 0.0
                for z in zs:
                    vz = vuv[z] - pv; lz = float(np.linalg.norm(vz))
                    if lz < 1e-12:
                        continue
                    w += math.tan(math.acos(float(np.clip(np.dot(vy, vz) / (ly * lz), -1.0, 1.0))) * 0.5) / ly
                w /= max(len(zs), 1)
                if w <= 0:
                    w = 1.0 / ly
                diag += w
                if y in idx:
                    A[i, idx[y]] -= w
                else:
                    B[i] += w * pos[y]
            A[i, i] = diag
        sol = spsolve(csr_matrix(A), B)
        for v in interior:
            pos[v] = sol[idx[v]]
    return pos, tris, vuv


def _tutte_disk(arr, faces, swap=False, radius=1.0):
    """把孤岛无翻折地参数化到圆盘（外环按两条侧链分别映射到上下半圆，内部 mean-value 谐波）。
    返回 (pos: v->np(2), tris, outer_loop, vert_uv)"""
    loops = subset_loops(arr, faces)
    vuv = _vert_uv(arr, faces)
    outer = sorted(loops[0], key=lambda l: -abs(loop_area(np.array([vuv[v] for v in l]))))[0]
    pts = np.array([vuv[v] for v in outer])
    ia, ib, fwd, bwd = _strip_chains(pts)
    ang = {}
    for ch, mode in ((fwd, 0 if not swap else 1), (bwd, 1 if not swap else 0)):
        p, q = _chain_frac(pts, ch)
        for k, qv in enumerate(q):
            if qv <= 0.0:
                th = 0.0
            elif qv >= 1.0:
                th = math.pi
            elif mode == 0:
                th = math.pi * qv
            else:
                th = 2.0 * math.pi - math.pi * qv
            ang[outer[ch[k]]] = th
    bpos = {v: np.array([radius * math.cos(ang[v]), radius * math.sin(ang[v])]) for v in outer}
    pos, tris, _ = _harmonic_embed(arr, faces, bpos)
    return pos, tris, outer, vuv


def warp_island_tutte(arr_src, faces_src, arr_tgt, faces_tgt):
    """双向 Tutte 参数化（无翻折、双射）把源孤岛映射到目标孤岛内部：
    目标无翻折参数化到略大于单位圆的圆盘；源外环按侧链弧长比例径向投影到目标圆盘边界多边形
    （边界严格贴合目标轮廓），源内部在该凸边界下 mean-value 谐波；最后在目标圆盘三角网中
    定位源顶点并重心插值回目标 UV。结果填满目标岛、只拉伸、不交叉不翻面。"""
    vuv_s = _vert_uv(arr_src, faces_src)
    vuv_t = _vert_uv(arr_tgt, faces_tgt)
    loops_s = subset_loops(arr_src, faces_src)
    loops_t = subset_loops(arr_tgt, faces_tgt)
    os_ = sorted(loops_s[0], key=lambda l: -abs(loop_area(np.array([vuv_s[v] for v in l]))))[0]
    ot_ = sorted(loops_t[0], key=lambda l: -abs(loop_area(np.array([vuv_t[v] for v in l]))))[0]
    sign_s = np.sign(loop_area(np.array([vuv_s[v] for v in os_])))
    sign_t = np.sign(loop_area(np.array([vuv_t[v] for v in ot_])))
    nt_b = max(len(ot_), 3)
    r_t = 1.06 / math.cos(math.pi / nt_b)
    pos_t, tris_t, outer_t, _ = _tutte_disk(arr_tgt, faces_tgt, swap=(sign_s != sign_t), radius=r_t)
    nt = len(outer_t)
    bedges = [(outer_t[i], outer_t[(i + 1) % nt]) for i in range(nt)]

    def radial_hit(d):
        best = None
        for (e0, e1) in bedges:
            a0 = pos_t[e0]; b0 = pos_t[e1]
            dx = b0[0] - a0[0]; dy = b0[1] - a0[1]
            det = d[0] * (-dy) - (-dx) * d[1]
            if abs(det) < 1e-14:
                continue
            t = (a0[0] * (-dy) - (-dx) * a0[1]) / det
            f = (d[0] * a0[1] - a0[0] * d[1]) / det
            if t > 0 and -1e-6 <= f <= 1.0 + 1e-6:
                if best is None or t < best[0]:
                    best = (t, f, e0, e1)
        if best is None:
            return 0.0, bedges[0][0], bedges[0][1]
        _, f, e0, e1 = best
        return min(max(f, 0.0), 1.0), e0, e1

    # 源外环顶点角度规则与 _tutte_disk 一致（正链→上半圆，反链→下半圆）
    pts_s = np.array([vuv_s[v] for v in os_])
    ia, ib, fwd, bwd = _strip_chains(pts_s)
    ang = {}
    for ch, mode in ((fwd, 0), (bwd, 1)):
        p, q = _chain_frac(pts_s, ch)
        for k, qv in enumerate(q):
            if qv <= 0.0:
                th = 0.0
            elif qv >= 1.0:
                th = math.pi
            elif mode == 0:
                th = math.pi * qv
            else:
                th = 2.0 * math.pi - math.pi * qv
            ang[os_[ch[k]]] = th
    src_bpos = {}
    out = {}
    for v, th in ang.items():
        d = np.array([math.cos(th), math.sin(th)])
        f, e0, e1 = radial_hit(d)
        a0 = pos_t[e0]; b0 = pos_t[e1]
        src_bpos[v] = (1.0 - f) * a0 + f * b0
        out[v] = (1.0 - f) * vuv_t[e0] + f * vuv_t[e1]
    pos_s, tris_s, _ = _harmonic_embed(arr_src, faces_src, src_bpos)
    ttri = [(a, b, c, pos_t[a], pos_t[b], pos_t[c]) for (a, b, c) in tris_t]
    for v, p in pos_s.items():
        if v in out:
            continue
        hit = None
        for (a, b, c, A, B, C) in ttri:
            w = _bary(p, A, B, C)
            if w is not None and w[0] >= -1e-7 and w[1] >= -1e-7 and w[2] >= -1e-7:
                hit = (a, b, c, w)
                break
        if hit is not None:
            a, b, c, w = hit
            out[v] = w[0] * vuv_t[a] + w[1] * vuv_t[b] + w[2] * vuv_t[c]
        else:
            f, e0, e1 = radial_hit(np.asarray(p, dtype=float))
            out[v] = (1.0 - f) * vuv_t[e0] + f * vuv_t[e1]
    return {v: tuple(float(x) for x in out[v]) for v in out}, "tutte"


def warp_island_uv(arr_src, faces_src, arr_tgt, faces_tgt, tgt_bvh=None, boundary_shift=0.006,
                   outer_arc=False, strip_lens=False):
    """源孤岛 -> 目标孤岛轮廓的谐波贴合。
    outer_arc=True 时外环用形状对齐的弧长对应；strip_lens=True 时用凸透镜域谐波 + 条带映射
    （适合细长条带/弯曲弧与月牙形状差异大的情况，允许拉伸但不翻折、不交叉）。
    返回 (dict(vi -> (u,v)), msg)；失败返回 (None, msg)
    """
    src_loops, src_uv = subset_loops(arr_src, faces_src)
    tgt_loops, tgt_uv = subset_loops(arr_tgt, faces_tgt)
    if not src_loops or not tgt_loops:
        return None, "no loops"

    def loop_pts(loop, uvmap):
        return np.array([uvmap[v] for v in loop])

    src_sorted = sorted(src_loops, key=lambda lp: -abs(loop_area(loop_pts(lp, src_uv))))
    tgt_sorted = sorted(tgt_loops, key=lambda lp: -abs(loop_area(loop_pts(lp, tgt_uv))))

    boundary_target = {}
    proj_anchor = False
    strip_phi = None
    if strip_lens:
        lens_pts, strip_phi = strip_lens_setup(loop_pts(src_sorted[0], src_uv), loop_pts(tgt_sorted[0], tgt_uv))
        for v, p in zip(src_sorted[0], lens_pts):
            boundary_target[v] = (float(p[0]), float(p[1]))
        msg_note = "strip-lens "
    # 方案 A：边界环顶点用 3D 投影 UV 作锚点，并把外环/洞环吸附到目标边界（边缘严格贴近目标轮廓）
    if tgt_bvh is not None and not outer_arc and not strip_lens:
        bvh, tri_uvs, tri_vids = tgt_bvh
        all_tgt_pts = np.vstack([loop_pts(l, tgt_uv) for l in tgt_loops])
        tmin = all_tgt_pts.min(0); tmax = all_tgt_pts.max(0)
        t_area = max((tmax[0] - tmin[0]) * (tmax[1] - tmin[1]), 1e-12)
        proj_map = {}
        ok_all = True
        for l in src_loops:
            for v in l:
                uv, dist = project_to_island(bvh, tri_uvs, tri_vids, arr_tgt, arr_src["verts"][v])
                if uv is None:
                    ok_all = False
                    break
                proj_map[v] = uv
            if not ok_all:
                break
        if ok_all and proj_map:
            pp = np.array(list(proj_map.values()))
            pmin = pp.min(0); pmax = pp.max(0)
            ratio = ((pmax[0] - pmin[0]) * (pmax[1] - pmin[1])) / t_area
            if ratio >= 0.4:
                proj_anchor = True
                boundary_target = {v: tuple(uv) for v, uv in proj_map.items()}
                # 外环吸附到目标外环（最近点 + 单调化）
                snapped = snap_loop_to_target(src_sorted[0], proj_map, loop_pts(tgt_sorted[0], tgt_uv))
                if snapped is not None:
                    for v, uv in snapped.items():
                        boundary_target[v] = tuple(uv)
                # 洞环对齐：源洞环投影点吸附到对应目标洞环（洞位置/大小与目标一致）；
                # 目标没有对应洞环的源洞环不钉边界，交给谐波当内部顶点求解（否则会被挤到错误位置）
                if len(src_loops) > 1:
                    from scipy.optimize import linear_sum_assignment
                    tgt_holes = tgt_sorted[1:] if len(tgt_loops) > 1 else []
                    tgt_hole_pts = [loop_pts(l, tgt_uv) for l in tgt_holes]
                    src_holes = src_sorted[1:]
                    matched_src_holes = set()
                    if tgt_hole_pts:
                        src_pv = [np.array([proj_map[v] for v in sl]) for sl in src_holes]
                        BIG = 1e9
                        S = np.full((len(src_holes), len(tgt_holes)), BIG)
                        for a, pv in enumerate(src_pv):
                            pc = pv.mean(axis=0)
                            for b, tp in enumerate(tgt_hole_pts):
                                d = float(np.linalg.norm(tp.mean(axis=0) - pc))
                                # 只允许投影质心足够接近的洞环配对（小缝/细孔不抢占嘴洞/眼洞）
                                if d < 0.04:
                                    S[a, b] = d
                        ri_idx, cj_idx = linear_sum_assignment(S)
                        for a, b in zip(ri_idx, cj_idx):
                            if S[a, b] >= BIG * 0.5:
                                continue
                            sl = src_holes[a]
                            matched_src_holes.add(a)
                            dense = resample_closed(tgt_hole_pts[b], max(len(sl) * 4, 128))
                            for v, p in zip(sl, src_pv[a]):
                                j = int(np.argmin(((dense - p) ** 2).sum(axis=1)))
                                boundary_target[v] = tuple(dense[j])
                    # 未匹配的源小洞环保留 3D 投影锚点（不吸附到目标洞环），避免自由谐波被挤翻面
                msg_note = "proj-anchor(%.2f)" % ratio

    if not proj_anchor and not strip_lens:
        # 方案 B：外环 + 洞环逐一配对（投影单调化优先，失败退回弧长 Procrustes）
        pairs = [(src_sorted[0], tgt_sorted[0], True)]
        sh = src_sorted[1:]; th = tgt_sorted[1:]
        used = set()
        for sl in sh:
            sp = loop_pts(sl, src_uv)
            sc = normalize_loop(sp).mean(axis=0)
            sa = abs(loop_area(sp))
            best = None
            for k, tl in enumerate(th):
                if k in used:
                    continue
                tp = loop_pts(tl, tgt_uv)
                tc = normalize_loop(tp).mean(axis=0)
                cost = np.linalg.norm(sc - tc) + abs(np.log((sa + 1e-12) / (abs(loop_area(tp)) + 1e-12))) * 0.2
                if best is None or cost < best[0]:
                    best = (cost, k)
            if best is None:
                pairs.append((sl, None, False))  # 无目标洞环：不钉边界，作为内部顶点求解
            else:
                used.add(best[1])
                pairs.append((sl, th[best[1]], True))

        extra = len(src_sorted) != len(tgt_sorted)
        so = loop_pts(src_sorted[0], src_uv)
        to = loop_pts(tgt_sorted[0], tgt_uv)
        mapped = None
        if outer_arc:
            mapped = match_boundary_arc(so, to)
        elif tgt_bvh is not None:
            mapped, ok = match_boundary_proj(src_sorted[0], src_uv, arr_src, to, tgt_bvh, arr_tgt)
        if mapped is None:
            mapped = match_boundary_arc(so, to)
        mo = mapped
        for v, uv in zip(src_sorted[0], mo):
            boundary_target[v] = uv
        # 外环对齐得到的相似变换，用于没有目标洞环的源洞环
        pc = so - so.mean(axis=0); qc = mo - mo.mean(axis=0)
        denom = float((pc ** 2).sum())
        if denom > 1e-18:
            a = float((pc[:, 0] * qc[:, 0] + pc[:, 1] * qc[:, 1]).sum() / denom)
            b = float((pc[:, 0] * qc[:, 1] - pc[:, 1] * qc[:, 0]).sum() / denom)
        else:
            a, b = 1.0, 0.0
        sc0 = so.mean(axis=0); tc0 = mo.mean(axis=0)

        def sim(p):
            d = p - sc0
            return np.stack([a * d[:, 0] - b * d[:, 1], b * d[:, 0] + a * d[:, 1]], axis=1) + tc0

        for sl, tl, exact in pairs[1:]:
            if tl is None:
                continue
            sp = loop_pts(sl, src_uv)
            tp = loop_pts(tl, tgt_uv)
            if not exact:
                mapped_h = sim(sp)
            elif outer_arc:
                mapped_h = match_boundary_arc(sp, tp)
            else:
                mapped_h = None
                if tgt_bvh is not None:
                    mapped_h, ok = match_boundary_proj(sl, src_uv, arr_src, tp, tgt_bvh, arr_tgt)
                if mapped_h is None:
                    mapped_h = match_boundary_arc(sp, tp)
            for v, uv in zip(sl, mapped_h):
                boundary_target[v] = uv
        msg_note = ("loop mismatch %d->%d " % (len(src_sorted), len(tgt_sorted))) if extra else "ok"

    # 内部顶点：mean-value 权重谐波求解
    ls, lt, lv = arr_src["ls"], arr_src["lt"], arr_src["lv"]
    verts = set()
    tris = []
    for p in faces_src:
        s = int(ls[p]); n = int(lt[p])
        vi = [int(x) for x in lv[s:s + n]]
        verts.update(vi)
        for k in range(1, n - 1):
            tris.append((vi[0], vi[k], vi[k + 1]))
    interior = sorted(v for v in verts if v not in boundary_target)
    if not interior:
        if strip_phi is not None:
            return {v: tuple(float(x) for x in strip_phi(np.array(boundary_target[v]))) for v in verts}, msg_note + " (no interior)"
        return {v: tuple(boundary_target[v]) for v in verts}, msg_note + " (no interior)"
    idx_of = {v: i for i, v in enumerate(interior)}
    nI = len(interior)
    A = lil_matrix((nI, nI))
    B = np.zeros((nI, 2))
    adj = defaultdict(list)
    # 注意：每个三角形要同时登记顶点的两条邻边（(y,z) 与 (z,y)），否则权重不对称会导致 UV 歪斜
    for (a, b, c) in tris:
        adj[a].append((b, c)); adj[a].append((c, b))
        adj[b].append((c, a)); adj[b].append((a, c))
        adj[c].append((a, b)); adj[c].append((b, a))
    for v in interior:
        i = idx_of[v]
        pv = src_uv[v]
        seen = {}
        for (y, z) in adj[v]:
            if y == z:
                continue
            seen.setdefault(y, []).append(z)
        diag = 0.0
        for y, zs in seen.items():
            py = src_uv[y]
            vy = py - pv
            ly = np.linalg.norm(vy)
            if ly < 1e-12:
                continue
            w = 0.0
            for z in zs:
                pz = src_uv[z]
                vz = pz - pv
                lz = np.linalg.norm(vz)
                if lz < 1e-12:
                    continue
                cosang = np.clip(np.dot(vy, vz) / (ly * lz), -1.0, 1.0)
                w += math.tan(math.acos(cosang) * 0.5) / ly
            w /= max(len(zs), 1)
            if w <= 0:
                w = 1.0 / ly
            diag += w
            if y in idx_of:
                A[i, idx_of[y]] -= w
            else:
                B[i] += w * np.array(boundary_target[y])
        A[i, i] = diag
    sol = spsolve(csr_matrix(A), B)
    out = {v: np.array(boundary_target[v], dtype=np.float64) for v in verts if v in boundary_target}
    for v in interior:
        out[v] = np.array([sol[idx_of[v], 0], sol[idx_of[v], 1]], dtype=np.float64)

    # 解翻面：对翻面三角形的顶点做拉普拉斯松弛（先内部顶点，再边界顶点微移）
    nbr = defaultdict(set)
    for (a, b, c) in tris:
        nbr[a] |= {b, c}
        nbr[b] |= {a, c}
        nbr[c] |= {a, b}

    def flipped_faces(out_map):
        fl = []
        for p in faces_src:
            s0 = int(ls[p]); n0 = int(lt[p])
            oa = poly_area(arr_src["uvs"][s0:s0 + n0])
            au = np.array([out_map[int(lv[s0 + k])] for k in range(n0)])
            na = poly_area(au)
            # 翻面，或原本非退化却被压成零面积的退化三角形，都视为需要修复
            if oa * na < 0 or (abs(oa) >= 1e-6 and abs(na) < 1e-7):
                fl.append(p)
        return fl

    def relax(out_map, alpha, allow_boundary):
        fl = flipped_faces(out_map)
        if not fl:
            return out_map, 0
        vset = set()
        for p in fl:
            s0 = int(ls[p]); n0 = int(lt[p])
            for k in range(n0):
                vi = int(lv[s0 + k])
                if allow_boundary or vi in idx_of:
                    vset.add(vi)
        if not vset:
            return out_map, len(fl)
        new = {v: out_map[v].copy() for v in out_map}
        for v in vset:
            nb = [out_map[u] for u in nbr[v] if u in out_map]
            if not nb:
                continue
            cand = (1.0 - alpha) * out_map[v] + alpha * np.mean(nb, axis=0)
            if allow_boundary and v in boundary_target:
                b = out[v]
                d = cand - b
                L = float(np.linalg.norm(d))
                if L > boundary_shift:
                    cand = b + d / L * boundary_shift
            new[v] = cand
        if len(flipped_faces(new)) < len(fl):
            return new, len(flipped_faces(new))
        return out_map, len(fl)

    alpha = 0.5
    for _ in range(200):
        if not flipped_faces(out):
            break
        nxt, cnt = relax(out, alpha, False)
        if nxt is out:
            alpha *= 0.5
            if alpha < 1e-3:
                break
        else:
            out = nxt
    alpha = 0.35
    for _ in range(100):
        if not flipped_faces(out):
            break
        nxt, cnt = relax(out, alpha, True)
        if nxt is out:
            alpha *= 0.5
            if alpha < 1e-3:
                break
        else:
            out = nxt
    fl_left = len(flipped_faces(out))
    if fl_left:
        msg_note += " flips_left=%d" % fl_left
    if strip_phi is not None:
        out = {v: tuple(float(x) for x in strip_phi(np.array(uv))) for v, uv in out.items()}
    return {v: tuple(uv) for v, uv in out.items()}, msg_note


# ---------------------------------------------------------------------------
# 相似变换 / 打包 / 去重叠
# ---------------------------------------------------------------------------
def pca_angle(pts):
    q = pts - pts.mean(0)
    w, V = np.linalg.eigh(q.T @ q)
    v = V[:, int(np.argmax(w))]
    return math.atan2(v[1], v[0])


def elongation(pts):
    """PCA 特征值伸长率：>1.15 视为细长/条带（需要按主轴旋转对齐），否则视为团状不旋转"""
    q = pts - pts.mean(0)
    w = np.linalg.eigvalsh(q.T @ q)
    return math.sqrt(max(w[1], 1e-18) / max(w[0], 1e-18))


def rot2(theta):
    c, s = math.cos(theta), math.sin(theta)
    return np.array([[c, -s], [s, c]])


def point_in_poly(pts, poly):
    """向量化射线法：pts (N,2) 是否在闭合多边形 poly 内"""
    x = pts[:, 0][:, None]
    y = pts[:, 1][:, None]
    x1 = poly[:, 0][None, :]
    y1 = poly[:, 1][None, :]
    x2 = np.roll(poly[:, 0], -1)[None, :]
    y2 = np.roll(poly[:, 1], -1)[None, :]
    cond = (y1 > y) != (y2 > y)
    xint = (x2 - x1) * (y - y1) / np.where(y2 - y1 == 0, 1e-18, y2 - y1) + x1
    return ((cond & (x < xint)).sum(axis=1) % 2) == 1


def convex_hull(pts):
    """Andrew 单调链凸包（逆时针），返回 (H,2) 顶点数组"""
    p = np.unique(np.round(np.asarray(pts, dtype=np.float64), 9), axis=0)
    if len(p) <= 3:
        return p
    p = p[np.lexsort((p[:, 1], p[:, 0]))]

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for q in p:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], q) <= 0:
            lower.pop()
        lower.append(q)
    upper = []
    for q in p[::-1]:
        while len(upper) >= 2 and cross(upper[-2], upper[-1], q) <= 0:
            upper.pop()
        upper.append(q)
    return np.array(lower[:-1] + upper[:-1])


def rect_free_mask(occ, rw, rh):
    """占用栅格中所有 rw×rh 矩形完全空闲的左上角位置"""
    integ = np.pad(occ.astype(np.int32).cumsum(0).cumsum(1), ((1, 0), (1, 0)))
    S = integ[rh:, rw:] - integ[:-rh, rw:] - integ[rh:, :-rw] + integ[:-rh, :-rw]
    return S == 0


def pack_mask(rects, allowed, g, origin, s, pad=1):
    """把若干旋转后的矩形（按尺度 s 缩放）贪心放进 allowed 栅格；成功返回各矩形中心（目标帧坐标），否则 None"""
    ny, nx = allowed.shape
    occ = ~allowed
    cells = np.argwhere(allowed)
    if len(cells) == 0:
        return None
    centroid = cells.mean(axis=0)  # (row, col)
    pos = {}
    order = sorted(range(len(rects)), key=lambda i: -(rects[i][0] * rects[i][1]))
    for i in order:
        w, h = rects[i]
        rw = max(int(math.ceil(w * s / g)), 1)
        rh = max(int(math.ceil(h * s / g)), 1)
        rwp, rhp = rw + 2 * pad, rh + 2 * pad
        if rwp > nx or rhp > ny:
            return None
        free = rect_free_mask(occ, rwp, rhp)
        if not free.any():
            return None
        ys, xs = np.nonzero(free)
        pcx = xs + pad + rw / 2.0
        pcy = ys + pad + rh / 2.0
        d = (pcx - centroid[1]) ** 2 + (pcy - centroid[0]) ** 2
        k = int(np.argmin(d))
        y0 = int(ys[k]); x0 = int(xs[k])
        occ[y0:y0 + rhp, x0:x0 + rwp] = True
        fx = origin[0] + (x0 + pad + rw / 2.0) * g
        fy = origin[1] + (y0 + pad + rh / 2.0) * g
        pos[i] = (fx, fy)
    return pos


def make_item(faces, loop_idx, uv, tri_idx):
    return dict(faces=faces, loop_idx=loop_idx, uv=uv, tri_idx=tri_idx)


def item_topology(arr, faces):
    """构造 item 的 loop 索引数组与三角化局部索引"""
    ls, lt = arr["ls"], arr["lt"]
    loop_idx = []
    tri_idx = []
    base = 0
    for p in faces:
        s0 = int(ls[p]); n0 = int(lt[p])
        loop_idx.append(np.arange(s0, s0 + n0))
        for k in range(1, n0 - 1):
            tri_idx.append((base, base + k, base + k + 1))
        base += n0
    return np.concatenate(loop_idx), np.array(tri_idx, dtype=np.int32)


def place_in_target(tasks, arr_src, tgt_st, tgt_loops=None, tgt_uvmap=None,
                    fit_margin=0.96, area_fraction=0.92, max_upscale=4.0):
    """把一组源孤岛按目标区域（目标点集凸包）做相似变换并打包放置。
    tasks: [dict(item=..., src_st=...)]；返回放置后的 item 列表（uv 已更新）与信息字符串。
    做法：在目标 PCA 帧内把目标凸包栅格化，按共同缩放 s 把各孤岛的旋转包围框贪心打包进凸包
    （二分搜索最大可行 s）。既保证在目标区域内、互不重叠，又不会像整体缩放那样把弯曲条带压成一点。
    """
    tgt_pts = tgt_st["pts"]
    hull = convex_hull(tgt_pts)
    if len(hull) < 3:
        hull = np.array([[tgt_pts[:, 0].min(), tgt_pts[:, 1].min()],
                         [tgt_pts[:, 0].max(), tgt_pts[:, 1].min()],
                         [tgt_pts[:, 0].max(), tgt_pts[:, 1].max()],
                         [tgt_pts[:, 0].min(), tgt_pts[:, 1].max()]])
    hull_area = abs(loop_area(hull))
    tgt_c = tgt_pts.mean(axis=0)
    tgt_theta = pca_angle(tgt_pts) if elongation(tgt_pts) >= 1.15 else 0.0
    Rt = rot2(tgt_theta)
    frame_pts = (tgt_pts - tgt_c) @ Rt  # 目标帧坐标（行向量：全局 -> 目标帧 = @Rt）
    hull_f = (hull - tgt_c) @ Rt
    fmn = frame_pts.min(0)
    fmx = frame_pts.max(0)
    bw, bh = fmx - fmn

    # 目标凸包栅格化（allowed 栅格）
    g0 = max(bw, bh) / 256.0
    nx = max(int(math.ceil(bw / max(g0, 1e-9))), 6)
    ny = max(int(math.ceil(bh / max(g0, 1e-9))), 6)
    g = max(bw / nx, bh / ny, 1e-9)
    xs = fmn[0] + (np.arange(nx) + 0.5) * g
    ys = fmn[1] + (np.arange(ny) + 0.5) * g
    X, Y = np.meshgrid(xs, ys)
    allowed = point_in_poly(np.stack([X.ravel(), Y.ravel()], axis=1), hull_f).reshape(ny, nx)
    if allowed.sum() < 8:
        allowed = np.ones((ny, nx), dtype=bool)

    # 各源孤岛在目标帧内的旋转 bbox（PCA 主轴对齐目标帧 x 轴）
    rects = []
    frames = []
    for t in tasks:
        st = t["src_st"]
        theta_s = pca_angle(st["pts"]) if elongation(st["pts"]) >= 1.15 else 0.0
        Rq = rot2(-theta_s)
        q = (st["pts"] - st["pts"].mean(0)) @ Rq
        qmn = q.min(0); qmx = q.max(0)
        rects.append((float(qmx[0] - qmn[0]), float(qmx[1] - qmn[1])))
        frames.append(dict(Rq=Rq, cs=st["pts"].mean(0), qc=(qmn + qmx) / 2.0))

    src_area = sum(t["src_st"]["area"] for t in tasks)
    s_area = math.sqrt(max(hull_area, 1e-12) * area_fraction / max(src_area, 1e-12))
    s_hi = min(s_area, max_upscale)
    s_best = 0.0
    pos_best = None
    res = pack_mask(rects, allowed, g, fmn, s_hi)
    if res is not None:
        s_best, pos_best = s_hi, res
    else:
        lo, hi = 0.0, s_hi
        for _ in range(16):
            mid = (lo + hi) / 2.0
            r = pack_mask(rects, allowed, g, fmn, mid)
            if r is not None:
                lo = mid
                s_best, pos_best = mid, r
            else:
                hi = mid
    if pos_best is None:
        # 极小目标兜底：放在凸包重心处，缩到能放下
        c = hull.mean(axis=0)
        cf = (c - tgt_c) @ Rt
        pos_best = {i: (cf[0], cf[1]) for i in range(len(tasks))}
        s_best = 1e-3

    placed = []
    for i, t in enumerate(tasks):
        fr = frames[i]
        item = t["item"]
        q = (item["uv"] - fr["cs"]) @ fr["Rq"] - fr["qc"]
        fpos = np.array(pos_best[i])
        uv_global = (fpos + s_best * q) @ Rt.T + tgt_c
        item["uv"] = uv_global
        placed.append(item)
    info = "pack k=%d s=%.2f(area=%.2f)" % (len(tasks), s_best, s_area)
    return placed, info


def count_self_overlap(tri_uv, N=512, eps=1e-4):
    """统计同一孤岛内三角形严格内部重叠的栅格数（排除共享边造成的边界伪影）"""
    cnt = np.zeros((N, N), dtype=np.int16)
    for tri in tri_uv:
        x0 = int(math.floor(tri[:, 0].min() * N)); x1 = int(math.ceil(tri[:, 0].max() * N))
        y0 = int(math.floor(tri[:, 1].min() * N)); y1 = int(math.ceil(tri[:, 1].max() * N))
        x0 = max(x0, 0); y0 = max(y0, 0); x1 = min(x1, N - 1); y1 = min(y1, N - 1)
        if x1 < x0 or y1 < y0:
            continue
        xs = (np.arange(x0, x1 + 1) + 0.5) / N
        ys = (np.arange(y0, y1 + 1) + 0.5) / N
        X, Y = np.meshgrid(xs, ys)
        d = ((tri[1, 1] - tri[2, 1]) * (tri[0, 0] - tri[2, 0]) + (tri[2, 0] - tri[1, 0]) * (tri[0, 1] - tri[2, 1]))
        if abs(d) < 1e-14:
            continue
        w0 = ((tri[1, 1] - tri[2, 1]) * (X - tri[2, 0]) + (tri[2, 0] - tri[1, 0]) * (Y - tri[2, 1])) / d
        w1 = ((tri[2, 1] - tri[0, 1]) * (X - tri[2, 0]) + (tri[0, 0] - tri[2, 0]) * (Y - tri[2, 1])) / d
        m = (w0 > eps) & (w1 > eps) & ((1.0 - w0 - w1) > eps)
        cnt[y0:y1 + 1, x0:x1 + 1] += m.astype(np.int16)
    return int((cnt > 1).sum())


def raster_mask(tri_uv, N):
    mask = np.zeros((N, N), dtype=bool)
    for tri in tri_uv:
        x0 = int(math.floor(tri[:, 0].min() * N)); x1 = int(math.ceil(tri[:, 0].max() * N))
        y0 = int(math.floor(tri[:, 1].min() * N)); y1 = int(math.ceil(tri[:, 1].max() * N))
        x0 = max(x0, 0); y0 = max(y0, 0); x1 = min(x1, N); y1 = min(y1, N)
        if x1 <= x0 or y1 <= y0:
            continue
        xs = (np.arange(x0, x1) + 0.5) / N
        ys = (np.arange(y0, y1) + 0.5) / N
        X, Y = np.meshgrid(xs, ys)
        d = ((tri[1, 1] - tri[2, 1]) * (tri[0, 0] - tri[2, 0]) + (tri[2, 0] - tri[1, 0]) * (tri[0, 1] - tri[2, 1]))
        if abs(d) < 1e-14:
            continue
        w0 = ((tri[1, 1] - tri[2, 1]) * (X - tri[2, 0]) + (tri[2, 0] - tri[1, 0]) * (Y - tri[2, 1])) / d
        w1 = ((tri[2, 1] - tri[0, 1]) * (X - tri[2, 0]) + (tri[0, 0] - tri[2, 0]) * (Y - tri[2, 1])) / d
        m = (w0 >= 0) & (w1 >= 0) & ((1.0 - w0 - w1) >= 0)
        mask[y0:y1, x0:x1] |= m
    return mask


def relocate_free(item, occ, N, margin=0.012):
    """把 item 平移（必要时缩小）到 [0,1] 内不与占用栅格重叠的空白位置，优先靠近原位置"""
    uv = item["uv"]
    c0 = (uv.min(0) + uv.max(0)) / 2.0
    integ = np.pad(occ.astype(np.int32).cumsum(0).cumsum(1), ((1, 0), (1, 0)))
    for scale in (1.0, 0.7, 0.5, 0.35, 0.2):
        u = c0 + scale * (uv - c0)
        mn = u.min(0); mx = u.max(0)
        w = mx[0] - mn[0] + 2 * margin
        h = mx[1] - mn[1] + 2 * margin
        if w >= 1.0 or h >= 1.0:
            continue
        best = None
        step = max(min(w, h) * 0.5, 0.004)
        gx = np.arange(0.0, 1.0 - w + 1e-9, step)
        gy = np.arange(0.0, 1.0 - h + 1e-9, step)
        if len(gx) == 0 or len(gy) == 0:
            continue
        for y0 in gy:
            iy0 = int(math.floor(y0 * N)); iy1 = int(math.ceil((y0 + h) * N))
            for x0 in gx:
                ix0 = int(math.floor(x0 * N)); ix1 = int(math.ceil((x0 + w) * N))
                if iy1 > N or ix1 > N:
                    continue
                s = integ[iy1, ix1] - integ[iy0, ix1] - integ[iy1, ix0] + integ[iy0, ix0]
                if s == 0:
                    tx = x0 + margin - mn[0]
                    ty = y0 + margin - mn[1]
                    d = (x0 + w / 2 - c0[0]) ** 2 + (y0 + h / 2 - c0[1]) ** 2
                    if best is None or d < best[0]:
                        best = (d, tx, ty)
        if best is not None:
            item["uv"] = u + np.array([best[1], best[2]])
            return True
    return False


def resolve_overlaps(fixed_items, move_items, N=1024):
    """栅格占用去重叠：先固定项占位，再按面数从大到小依次放置，冲突项围绕自身中心等比缩小"""
    occ = np.zeros((N, N), dtype=bool)
    stats = dict(shrunk=0, relocated=0, failed=0)
    for it in fixed_items:
        occ |= raster_mask(it["uv"][it["tri_idx"]], N)
    for it in sorted(move_items, key=lambda d: -len(d["faces"])):
        if it.get("relocate"):
            if relocate_free(it, occ, N):
                stats["relocated"] += 1
            else:
                stats["failed"] += 1
            occ |= raster_mask(it["uv"][it["tri_idx"]], N)
            continue
        uv0 = it["uv"]
        c = (uv0.min(0) + uv0.max(0)) / 2.0
        uv = uv0
        mask = raster_mask(uv[it["tri_idx"]], N)
        k = 0
        while (mask & occ).any() and k < 28:
            k += 1
            f = 0.88 ** k
            uv = c + f * (uv0 - c)
            mask = raster_mask(uv[it["tri_idx"]], N)
        if k > 0:
            it["uv"] = uv
            stats["shrunk"] += 1
        if (mask & occ).any():
            # 缩小仍避不开（例如目标区域与已放置区域重叠）：就近重定位到空白处
            if relocate_free(it, occ, N):
                stats["relocated"] += 1
                mask = raster_mask(it["uv"][it["tri_idx"]], N)
            else:
                stats["failed"] += 1
        occ |= mask
    return stats


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def run(cfg=None):
    cfg = dict(CONFIG if cfg is None else cfg)
    src_obj = bpy.data.objects[cfg["source_obj"]]
    tgt_obj = bpy.data.objects[cfg["target_obj"]]
    fm = src_obj.data
    cm = tgt_obj.data
    src_uv = cfg["source_uv"]
    tgt_uv = cfg["target_uv"]
    ref_uv = cfg.get("reference_uv")
    out_name = cfg["output_uv"]
    N = int(cfg.get("overlap_grid", 1024))

    c_isl, _ = uv_islands(cm, tgt_uv)
    f_src_isl, f_src_f2i = uv_islands(fm, src_uv)
    if ref_uv and ref_uv in fm.uv_layers and ref_uv != src_uv:
        f_ref_isl, f_ref_f2i = uv_islands(fm, ref_uv)
        f_arr_ref = mesh_arrays(fm, ref_uv)
    else:
        f_ref_isl, f_ref_f2i = f_src_isl, f_src_f2i
        f_arr_ref = None
    f_arr_src = mesh_arrays(fm, src_uv)
    c_arr = mesh_arrays(cm, tgt_uv)

    # 3D 坐标系对齐：源/目标来自不同物体时局部坐标框可能偏移/缩放，把源 3D 顶点按包围框对齐到目标框，
    # 使 3D 投影锚点、左右一致性、眼周/耳朵区域判断都落在同一坐标系
    sv = f_arr_src["verts"]; tv = c_arr["verts"]
    sc3 = (sv.min(0) + sv.max(0)) / 2; se3 = np.maximum(sv.max(0) - sv.min(0), 1e-9)
    tc3 = (tv.min(0) + tv.max(0)) / 2; te3 = np.maximum(tv.max(0) - tv.min(0), 1e-9)
    if np.abs(sc3 - tc3).max() > 0.02 or np.abs(te3 / se3 - 1.0).max() > 0.05:
        def _align3(a):
            a["verts"] = tc3 + (a["verts"] - sc3) * (te3 / se3)
        _align3(f_arr_src)
        if f_arr_ref is not None and f_arr_ref is not f_arr_src:
            _align3(f_arr_ref)

    # 语义配对：参考层孤岛 -> 目标孤岛（UV 框 IoU 最大）
    if f_arr_ref is not None:
        fb = [uv_bbox(f_arr_ref, f) for f in f_ref_isl]
        ref2tgt = {}
        for i in range(len(f_ref_isl)):
            best = (-1, 0.0)
            for j in range(len(c_isl)):
                v = iou(fb[i], uv_bbox(c_arr, c_isl[j]))
                if v > best[1]:
                    best = (j, v)
            ref2tgt[i] = best
    else:
        c_cen = np.array([bbox3_of_faces(c_arr, f)[2] for f in c_isl])
        ref2tgt = {}
        for i, faces in enumerate(f_src_isl):
            cen = bbox3_of_faces(f_arr_src, faces)[2]
            j = int(np.argmin(((c_cen - cen) ** 2).sum(axis=1)))
            ref2tgt[i] = (j, 0.0)

    # 目标缺少对应几何的孤岛（如耳朵：源网格超出目标 3D 范围）-> 用 snap layer 区域做虚拟目标
    tmax = c_arr["verts"].max(0)
    ear_side_of_ref = {}
    if f_arr_ref is not None:
        for ri, faces in enumerate(f_ref_isl):
            mn, mx, cen = bbox3_of_faces(f_arr_ref, faces)
            beyond = mx[1] > tmax[1] + 0.002 and abs(cen[0]) > 0.045
            no_pair = ref2tgt[ri][0] < 0 and cen[1] > 0.015 and abs(cen[0]) > 0.045
            if beyond or no_pair:
                ear_side_of_ref[ri] = 0 if cen[0] < 0 else 1

    # 配对精修：左右一致性 + 眼周小岛（睫毛/眼线卡片）按 3D 位置 + 模板 IoU + 面积做 1-1 匹配
    if f_arr_ref is not None:
        ref2tgt = refine_pairing(f_arr_ref, f_ref_isl, fb, c_arr, c_isl, ref2tgt, ear_side_of_ref)

    ear_faces_by_ref = {0: defaultdict(list), 1: defaultdict(list)}
    groups = {}
    for face_idx in range(len(fm.polygons)):
        ri = f_ref_f2i[face_idx]
        if ri in ear_side_of_ref:
            ear_faces_by_ref[ear_side_of_ref[ri]][ri].append(face_idx)
            continue
        key = (f_src_f2i[face_idx], ri)
        groups.setdefault(key, []).append(face_idx)

    render_layer = next((u.name for u in fm.uv_layers if u.active_render), None)
    if out_name in fm.uv_layers:
        fm.uv_layers.remove(fm.uv_layers[out_name])
    fm.uv_layers.new(name=out_name)
    out_uv = f_arr_src["uvs"].copy()

    log = []
    stats = dict(groups=len(groups), fail=0, conform=0, sim=0, ear=0)
    fixed_items = []       # 贴合完成、不再移动的孤岛（主脸等）
    sim_tasks_by_tgt = defaultdict(list)  # 目标孤岛 j -> [task]
    sim_meta = {}
    unmapped_items = []    # 无目标孤岛的 item（保留原位置，后续移到空白处）
    N_guard = max(N // 2, 256)
    guard = np.zeros((N_guard, N_guard), dtype=bool)  # 已接受贴合孤岛的占用栅格（防交叉重叠）

    main_key = max(groups.items(), key=lambda kv: len(kv[1]))[0] if groups else None
    for (si, ri), flist in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        j, iv = ref2tgt[ri]
        src_st = uv_stats(f_arr_src, flist)
        loop_idx, tri_idx = item_topology(f_arr_src, flist)
        if j < 0:
            stats["fail"] += 1
            it = make_item(flist, loop_idx, f_arr_src["uvs"][loop_idx].copy(), tri_idx)
            it["relocate"] = True
            unmapped_items.append(it)
            log.append("SRC%03d REF%03d nf=%d -> NO TARGET (relocate free space)" % (si, ri, len(flist)))
            continue
        tgt_st = uv_stats(c_arr, c_isl[j])
        area_ratio = tgt_st["area"] / max(src_st["area"], 1e-12)
        aspect_ratio = src_st["aspect"] / max(tgt_st["aspect"], 1e-9)
        a0, a1 = cfg["conform_area_range"]
        b0, b1 = cfg["conform_aspect_range"]
        if cfg.get("conform_try_all", False):
            use_conform = len(flist) >= cfg["conform_min_faces"]
        else:
            use_conform = ((a0 <= area_ratio <= a1) and (b0 <= aspect_ratio <= b1)
                           and len(flist) >= cfg["conform_min_faces"])

        done = False
        msg = ""
        if use_conform:
            ls, lt, lv = f_arr_src["ls"], f_arr_src["lt"], f_arr_src["lv"]
            fset = set(flist)
            dfs_order = [p for p in f_src_isl[si] if p in fset]
            trial_orders = [flist]
            if len(dfs_order) == len(flist) and dfs_order != flist:
                trial_orders.append(dfs_order)

            def eval_uv(res, faces_eval):
                ratios = []; flips = 0
                for p in faces_eval:
                    s0 = int(ls[p]); n0 = int(lt[p])
                    oa = poly_area(f_arr_src["uvs"][s0:s0 + n0])
                    pu = np.array([res[int(lv[s0 + k])] for k in range(n0)])
                    na = poly_area(pu)
                    if oa * na < 0:
                        flips += 1
                    if abs(oa) > 1e-10:
                        ratios.append(abs(na) / abs(oa))
                ratios = np.array(ratios) if ratios else np.array([1.0])
                spread = max(np.percentile(ratios, 90), 1e-6) / max(np.percentile(ratios, 10), 1e-6)
                med = float(np.median(ratios))
                min_ratio = float(ratios.min())
                ok = (flips == 0 and min_ratio >= 1e-5 and 0.02 <= med <= 50.0
                      and spread <= cfg["conform_max_area_spread"])
                return ok, flips, med, spread, min_ratio

            for mode in ("proj", "arc", "tutte"):
                best = None
                for trial_faces in (trial_orders if mode != "tutte" else [flist]):
                    if mode == "tutte":
                        res, wmsg = warp_island_tutte(f_arr_src, flist, c_arr, c_isl[j])
                    else:
                        res, wmsg = warp_island_uv(f_arr_src, trial_faces, c_arr, c_isl[j],
                                                   tgt_bvh=build_bvh_for_island(c_arr, c_isl[j]),
                                                   boundary_shift=cfg["untangle_boundary_shift"],
                                                   outer_arc=(mode == "arc"))
                    if res is None:
                        msg = wmsg + " -> sim"
                        continue
                    ok, flips, med, spread, min_ratio = eval_uv(res, flist)
                    cand_key = (0 if ok else 1, flips, spread)
                    if best is None or cand_key < best[0]:
                        best = (cand_key, ok, res, wmsg, flips, med, spread, min_ratio)
                    if ok:
                        break
                if best is None:
                    continue
                _, ok, res, wmsg, flips, med, spread, min_ratio = best
                tag = "" if mode == "proj" else mode
                if ok:
                    uv = np.array([res[int(f_arr_src["lv"][i])] for i in loop_idx])
                    cand = make_item(flist, loop_idx, uv, tri_idx)
                    cmask = raster_mask(cand["uv"][cand["tri_idx"]], N_guard)
                    if (cmask & guard).any():
                        msg = "conform%s rejected(overlap with placed) -> sim" % tag
                        continue
                    if (si, ri) != main_key and count_self_overlap(cand["uv"][cand["tri_idx"]]) > 0:
                        msg = "conform%s rejected(self-overlap) -> sim" % tag
                        continue
                    guard |= cmask
                    fixed_items.append(cand)
                    done = True
                    stats["conform"] += 1
                    msg = "CONFORM %s%s med=%.2f spread=%.2f flips=%d" % (wmsg, tag, med, spread, flips)
                    break
                else:
                    msg = "conform%s rejected(med=%.2f spread=%.2f flips=%d minr=%.1e) -> sim" % (
                        tag, med, spread, flips, min_ratio)
        if not done:
            task = dict(item=make_item(flist, loop_idx, f_arr_src["uvs"][loop_idx].copy(), tri_idx),
                        src_st=src_st)
            sim_tasks_by_tgt[j].append(task)
            sim_meta.setdefault(j, []).append("SRC%03d REF%03d nf=%d -> TGT%03d(iou=%.2f) [%s]" % (
                si, ri, len(flist), j, iv, msg if msg else "skip"))
        else:
            log.append("SRC%03d REF%03d nf=%d -> TGT%03d(iou=%.2f) %s" % (si, ri, len(flist), j, iv, msg))

    # SIM 孤岛：按目标孤岛分组打包进目标轮廓（不拉扯、互不重叠）
    move_items = []
    for j, tasks in sorted(sim_tasks_by_tgt.items()):
        tgt_loops, tgt_uvmap = subset_loops(c_arr, c_isl[j])
        tgt_loops = sorted(tgt_loops, key=lambda l: -abs(loop_area(np.array([tgt_uvmap[v] for v in l]))))
        tgt_st = uv_stats(c_arr, c_isl[j])
        placed, info = place_in_target(tasks, f_arr_src, tgt_st,
                                       tgt_loops=tgt_loops, tgt_uvmap=tgt_uvmap,
                                       fit_margin=cfg["sim_fit_margin"],
                                       area_fraction=cfg["sim_area_fraction"],
                                       max_upscale=cfg["sim_max_upscale"])
        move_items.extend(placed)
        stats["sim"] += len(placed)
        for line in sim_meta.get(j, []):
            log.append(line + " SIM " + info)

    # 耳朵：目标缺失几何，用 snap layer 区域点云凸包作虚拟目标区域；
    # 每个耳部子孤岛单独作为打包任务（不再把整耳拼在一起），让耳廓等大块尽量填满该区域
    scn = bpy.context.scene
    layer_by_name = {l.name: l for l in getattr(scn, "xqfa_uv_snap_layers", [])}
    for side, lname in cfg.get("ear_snap_layers", {}).items():
        by_ref = ear_faces_by_ref.get(side, {})
        if not by_ref:
            continue
        layer = layer_by_name.get(lname)
        if layer is None or not layer.points:
            nf = sum(len(v) for v in by_ref.values())
            log.append("EAR side=%d nf=%d -> no snap layer '%s', keep %s" % (side, nf, lname, src_uv))
            continue
        pts = np.array([[p.u, p.v] for p in layer.points], dtype=np.float64)
        mn = pts.min(0); mx = pts.max(0); size = mx - mn
        tgt_st = dict(pts=pts, area=float(max(size[0] * size[1], 1e-12)), mn=mn, mx=mx, size=size,
                      aspect=float(max(size) / max(min(size), 1e-9)))
        tasks = []
        for ri, flist in sorted(by_ref.items(), key=lambda kv: -len(kv[1])):
            loop_idx, tri_idx = item_topology(f_arr_src, flist)
            tasks.append(dict(item=make_item(flist, loop_idx, f_arr_src["uvs"][loop_idx].copy(), tri_idx),
                              src_st=uv_stats(f_arr_src, flist)))
        placed, info = place_in_target(tasks, f_arr_src, tgt_st,
                                       fit_margin=cfg["sim_fit_margin"],
                                       area_fraction=cfg["sim_area_fraction"],
                                       max_upscale=cfg["sim_max_upscale"])
        move_items.extend(placed)
        stats["ear"] += 1
        nf = sum(len(v) for v in by_ref.values())
        log.append("EAR side=%d nf=%d refs=%d -> snap layer %s SIM %s" % (
            side, nf, len(by_ref), lname, info))

    # 全局去重叠
    ov = resolve_overlaps(fixed_items, move_items, N=N)
    all_items = fixed_items + move_items
    for it in all_items:
        out_uv[it["loop_idx"]] = it["uv"]
    # 无目标孤岛：放到空白区域，避免与已放置 UV 重叠
    if unmapped_items:
        occ = np.zeros((N, N), dtype=bool)
        for it in all_items:
            occ |= raster_mask(it["uv"][it["tri_idx"]], N)
        reloc_ok = 0
        for it in unmapped_items:
            if relocate_free(it, occ, N):
                reloc_ok += 1
                out_uv[it["loop_idx"]] = it["uv"]
                occ |= raster_mask(it["uv"][it["tri_idx"]], N)
        ov["relocated"] += reloc_ok
        if reloc_ok < len(unmapped_items):
            ov["failed"] += len(unmapped_items) - reloc_ok

    fm.uv_layers[out_name].data.foreach_set("uv", out_uv.astype(np.float32).reshape(-1))
    fm.uv_layers.active = fm.uv_layers[out_name]
    if render_layer and render_layer in fm.uv_layers:
        fm.uv_layers[render_layer].active_render = True  # 保持原渲染 UV 层不变

    # 验证指标
    ls, lt = f_arr_src["ls"], f_arr_src["lt"]
    flips = 0
    for p in range(len(fm.polygons)):
        s0 = int(ls[p]); n0 = int(lt[p])
        if poly_area(f_arr_src["uvs"][s0:s0 + n0]) * poly_area(out_uv[s0:s0 + n0]) < 0:
            flips += 1
    mapped = sum(1 for p in range(len(fm.polygons))
                 if not np.allclose(out_uv[ls[p]:ls[p] + lt[p]], f_arr_src["uvs"][ls[p]:ls[p] + lt[p]]))
    out_of_range = int(((out_uv < 0) | (out_uv > 1)).any(axis=1).sum())
    stats.update(flips=flips, faces=len(fm.polygons), mapped=mapped,
                 overlap_shrunk=ov["shrunk"], overlap_relocated=ov["relocated"],
                 overlap_failed=ov["failed"], out_of_range=out_of_range, log=log)
    if cfg.get("log_path"):
        with open(cfg["log_path"], "w", encoding="utf-8") as f:
            f.write("\n".join(log))
    print("[uv_sdf_align] groups=%d conform=%d sim=%d ear=%d fail=%d mapped=%d/%d flips=%d "
          "overlap_shrunk=%d relocated=%d failed=%d uv_out_of_range=%d" % (
              stats["groups"], stats["conform"], stats["sim"], stats["ear"], stats["fail"],
              stats["mapped"], stats["faces"], stats["flips"], stats["overlap_shrunk"],
              stats["overlap_relocated"], stats["overlap_failed"], stats["out_of_range"]))
    return stats


if __name__ == "__main__":
    run()
