# type: ignore
# -*- coding: utf-8 -*-
"""UV 孤岛对齐交互工具（主脸最小闭环）

工作流程：
① 在 3D 视图恰好选中 2 个网格物体（非活动=源模型，活动=目标模型），点击「确认并进入工作视图」
   · 源模型的活动 UV 作为参考 UV；目标模型的活动 UV 作为目标 UV（求解后直接原位修改，不新建输出层）
② 3D 视图自动拆为左右两个：左侧聚焦源模型（参考）、右侧聚焦目标模型（被修改）；两模型保持物体模式（实体着色 + 叠加层线框，沿用工程设置），左右视图通过各自的局部视图只显示自己一侧的模型；
   各自的 UV 布局由插件直接绘制在 3D 视口正下方 1/3 区域
③ 左键点击网格表面 = 选中该面所在的 UV 孤岛（非点线面选择；左右各只能选一个孤岛）
④ 左右都选好后点击侧栏求解算法按钮 → 写入目标活动 UV
孤岛显示过滤按处理状态隐藏显示：全部 / 未处理 / 已处理（侧栏过滤按钮切换）
会话与锚点保存在场景自定义属性 xqfa_uv_align_session (JSON) 中，随 .blend 保存。
"""
from contextlib import contextmanager, suppress
import functools
import importlib.util
import json
import math
import os
import traceback

import blf
import bmesh
import bpy
import gpu
import numpy as np
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree

from ..panel import panel_is_visible, SUBPANEL_INDEX


# ---------------------------------------------------------------------------
# 加载 uv-sdf-align 核心脚本（复用孤岛划分、投影、谐波、环吸附等函数）
# ---------------------------------------------------------------------------

_CORE = None
_CORE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "skill", "uv-sdf-align", "scripts", "uv_sdf_align.py")


def _core():
    global _CORE
    if _CORE is None:
        spec = importlib.util.spec_from_file_location("xqfa_uv_sdf_align_core", _CORE_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _CORE = mod
    return _CORE


# ---------------------------------------------------------------------------
# 会话存储 / 场景属性
# ---------------------------------------------------------------------------

SESSION_KEY = "xqfa_uv_align_session"
REV_KEY = "xqfa_uv_align_rev"
_SEEN_REV = {}
_SESSION_CACHE = {}


def _load_session(scene):
    if scene is None:
        return None
    try:
        ptr = scene.as_pointer()
        rev = int(scene.get(REV_KEY, 0))
    except Exception:
        ptr = None
        rev = 0
    raw = scene.get(SESSION_KEY, "")
    if not raw:
        if ptr is not None:
            _SEEN_REV.pop(ptr, None)
            _SESSION_CACHE.pop(ptr, None)
        return None
    if ptr is not None:
        cached = _SESSION_CACHE.get(ptr)
        if cached is not None and cached[0] == rev:
            return cached[1]
    try:
        sess = json.loads(raw)
    except Exception:
        return None
    if not isinstance(sess, dict) or not sess.get("src_obj"):
        return None
    if ptr is not None:
        prev = _SEEN_REV.get(ptr)
        _SEEN_REV[ptr] = rev
        _SESSION_CACHE[ptr] = (rev, sess)
        if prev is not None and prev != rev:
            # 求解/撤销/重做等使会话版本变化，同步失效几何与绘制缓存
            _SIDE_CACHE.clear()
            _clear_session_caches()
    return sess


def _save_session(scene, sess):
    sess["rev"] = int(sess.get("rev", 0)) + 1
    scene[SESSION_KEY] = json.dumps(sess, ensure_ascii=False)
    scene[REV_KEY] = sess["rev"]


def _target_island_list(sess):
    """目标模型（内部 src_*）当前选中的孤岛列表，支持 Shift 多选合并处理"""
    if not isinstance(sess, dict):
        return []
    raw = sess.get("src_islands")
    if raw is None:
        raw = [sess.get("src_island", -1)]
    out = []
    for v in raw or []:
        try:
            i = int(v)
        except Exception:
            continue
        if i >= 0 and i not in out:
            out.append(i)
    return out


def _redraw_all():
    wm = bpy.context.window_manager
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type in {'VIEW_3D', 'IMAGE_EDITOR'}:
                area.tag_redraw()


@contextmanager
def _override_win(win, area=None, region=None):
    """以指定窗口（可选区域）为上下文执行 Blender 算子"""
    with bpy.context.temp_override(window=win, screen=win.screen, area=area, region=region,
                                   scene=win.scene, view_layer=win.view_layer):
        yield


def _defer(fn, *args, interval=0.06):
    """安全注册延迟调用的定时器；注册失败返回 False"""
    try:
        bpy.app.timers.register(functools.partial(fn, *args), first_interval=interval)
        return True
    except Exception:
        traceback.print_exc()
        return False


_REGION_ATTRS = ("show_region_ui", "show_region_toolbar", "show_region_tool_header",
                 "show_region_header", "show_region_asset_shelf")


def _set_if_has(obj, name, value, cast=None):
    """仅当对象具备该属性时赋值，异常静默"""
    if not hasattr(obj, name):
        return
    with suppress(Exception):
        setattr(obj, name, cast(value) if cast is not None else value)


def _copy_flag_attrs(obj, data, names):
    for k in names:
        if k in data:
            _set_if_has(obj, k, data[k], bool)


# ---------------------------------------------------------------------------
# 数学 / BVH 小工具
# ---------------------------------------------------------------------------

def _align_matrices(scale, offset):
    """源局部坐标与目标局部坐标的包围框对齐：t = offset + s * scale"""
    A = Matrix.Identity(4)
    A_inv = Matrix.Identity(4)
    for i in range(3):
        sc = float(scale[i]) if abs(float(scale[i])) > 1e-12 else 1.0
        A[i][i] = sc
        A[i][3] = float(offset[i])
        A_inv[i][i] = 1.0 / sc
        A_inv[i][3] = -float(offset[i]) / sc
    return A, A_inv


def _build_bvh(verts, arr, faces, want_uvs=False):
    """按面集合构建 BVH，返回 (bvh, tri_face, tri_verts, tri_uvs)"""
    ls, lt, lv, uvs = arr["ls"], arr["lt"], arr["lv"], arr["uvs"]
    polys = []
    tri_face = []
    tri_verts = []
    tri_uvs = []
    for p in faces:
        s = int(ls[p])
        n = int(lt[p])
        vi = [int(lv[s + k]) for k in range(n)]
        for k in range(1, n - 1):
            polys.append((vi[0], vi[k], vi[k + 1]))
            tri_face.append(int(p))
            tri_verts.append((vi[0], vi[k], vi[k + 1]))
            if want_uvs:
                tri_uvs.append((uvs[s], uvs[s + k], uvs[s + k + 1]))
    if not polys:
        return None, [], [], []
    vco = [tuple(float(c) for c in v) for v in verts]
    bvh = BVHTree.FromPolygons(vco, polys)
    return bvh, tri_face, tri_verts, tri_uvs


def _raycast(bvh, origin, direction):
    if bvh is None:
        return None
    loc, nrm, idx, dist = bvh.ray_cast(origin, direction)
    if idx is None:
        return None
    return loc, idx


def _bary3(p, a, b, c):
    v0 = b - a
    v1 = c - a
    v2 = p - a
    d00 = v0.dot(v0)
    d01 = v0.dot(v1)
    d11 = v1.dot(v1)
    d20 = v2.dot(v0)
    d21 = v2.dot(v1)
    den = d00 * d11 - d01 * d01
    if abs(den) < 1e-24:
        return 1.0, 0.0, 0.0
    w1 = (d11 * d20 - d01 * d21) / den
    w2 = (d00 * d21 - d01 * d20) / den
    return 1.0 - w1 - w2, w1, w2


def _area_under_mouse(window, mx, my, area_type='VIEW_3D'):
    if window is None:
        return None, None, None
    for area in window.screen.areas:
        if area.type != area_type:
            continue
        if not (area.x <= mx <= area.x + area.width and area.y <= my <= area.y + area.height):
            continue
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        if region is None:
            continue
        space = area.spaces.active
        if area_type == 'VIEW_3D' and getattr(space, "region_3d", None) is None:
            continue
        return area, region, space
    return None, None, None


def _ray_from_mouse(static, window, mx, my):
    """窗口鼠标坐标 -> 叠合坐标系中的射线 (origin, dir)"""
    area, region, space = _area_under_mouse(window, mx, my, 'VIEW_3D')
    if area is None:
        return None
    lx = mx - region.x
    ly = my - region.y
    try:
        origin = view3d_utils.region_2d_to_origin_3d(region, space.region_3d, (lx, ly))
        vec = view3d_utils.region_2d_to_vector_3d(region, space.region_3d, (lx, ly))
    except Exception:
        return None
    if origin is None or vec is None:
        return None
    m = static["M_wc"]
    o = m @ origin
    d = m.to_3x3() @ vec
    if d.length < 1e-12:
        return None
    return o, d.normalized()


# ---------------------------------------------------------------------------
# 会话缓存（静态几何 / 动态叠合数据）
# ---------------------------------------------------------------------------

_STATIC_CACHE = {"key": None, "data": None}
_REV_CACHE = {"scene_ptr": None, "rev": None, "sess": None, "dyn": None}


def _struct_key(scene, sess):
    return (
        scene.as_pointer(),
        sess.get("src_obj"), sess.get("src_uv"),
        sess.get("tgt_obj"), sess.get("tgt_uv"),
        sess.get("work_uv"),
        tuple(_target_island_list(sess)), sess.get("tgt_island"),
        tuple(round(float(x), 6) for x in sess.get("scale", [1, 1, 1])),
        tuple(round(float(x), 6) for x in sess.get("offset", [0, 0, 0])),
        tuple(round(float(v), 4) for row in bpy.data.objects[sess["src_obj"]].matrix_world for v in row)
        if sess.get("src_obj") in bpy.data.objects else (),
    )


def _build_static(scene, sess):
    core = _core()
    src_obj = bpy.data.objects.get(sess["src_obj"])
    tgt_obj = bpy.data.objects.get(sess["tgt_obj"])
    if src_obj is None or tgt_obj is None:
        return None
    fm = src_obj.data
    cm = tgt_obj.data
    src_uv = sess["src_uv"]
    tgt_uv = sess["tgt_uv"]
    if src_uv not in fm.uv_layers or tgt_uv not in cm.uv_layers:
        return None

    arr_src = core.mesh_arrays(fm, src_uv)
    arr_tgt = core.mesh_arrays(cm, tgt_uv)
    src_islands, src_f2i = core.uv_islands(fm, src_uv)
    tgt_islands, tgt_f2i = core.uv_islands(cm, tgt_uv)
    si_list = [i for i in _target_island_list(sess) if 0 <= i < len(src_islands)]
    ti = int(sess.get("tgt_island", -1))
    if not (0 <= ti < len(tgt_islands)):
        ti = -1
    src_faces = []
    for i in si_list:
        src_faces.extend(src_islands[i])
    tgt_faces = tgt_islands[ti] if ti >= 0 else []

    scale = np.array(sess.get("scale", [1.0, 1.0, 1.0]), dtype=float)
    offset = np.array(sess.get("offset", [0.0, 0.0, 0.0]), dtype=float)
    aligned_src_verts = offset + arr_src["verts"] * scale
    arr_src_aligned = dict(arr_src)
    arr_src_aligned["verts"] = aligned_src_verts

    src_loops, _src_uvmap = core.subset_loops(arr_src, src_faces)
    tgt_loops, tgt_uvmap = core.subset_loops(arr_tgt, tgt_faces)
    tgt_loop_pts = [np.array([tgt_uvmap[v] for v in lp], dtype=float)
                    for lp in tgt_loops if len(lp) >= 3]

    A, A_inv = _align_matrices(scale, offset)
    M_wc = A @ src_obj.matrix_world.inverted()
    M_cw = src_obj.matrix_world @ A_inv

    # 目标主岛边缘 -> 世界坐标（用于 3D 叠合 ghost 线框）
    ls, lt, lv = arr_tgt["ls"], arr_tgt["lt"], arr_tgt["lv"]
    edges = set()
    for p in tgt_faces:
        s = int(ls[p])
        n = int(lt[p])
        vi = [int(lv[s + k]) for k in range(n)]
        for k in range(n):
            a = vi[k]
            b = vi[(k + 1) % n]
            edges.add((a, b) if a < b else (b, a))
    edge_coords = []
    tv = arr_tgt["verts"]
    for a, b in edges:
        pa = M_cw @ Vector(tv[a])
        pb = M_cw @ Vector(tv[b])
        edge_coords.append(tuple(pa))
        edge_coords.append(tuple(pb))

    return dict(
        core=core, src_obj=src_obj, tgt_obj=tgt_obj, fm=fm, cm=cm,
        src_uv=src_uv, tgt_uv=tgt_uv,
        arr_src=arr_src, arr_src_aligned=arr_src_aligned, arr_tgt=arr_tgt,
        src_islands=src_islands, tgt_islands=tgt_islands,
        src_f2i=src_f2i, tgt_f2i=tgt_f2i,
        src_faces=src_faces, tgt_faces=tgt_faces,
        src_loops=src_loops, tgt_loops=tgt_loops, tgt_loop_pts=tgt_loop_pts,
        aligned_src_verts=aligned_src_verts, tgt_verts=arr_tgt["verts"],
        M_wc=M_wc, M_cw=M_cw,
        tgt_edge_coords=edge_coords,
        bvh={},
        # 兼容交互使用的字段名
        scale=scale, offset=offset,
    )


def _get_static(scene, sess):
    if sess is None:
        return None
    key = _struct_key(scene, sess)
    if _STATIC_CACHE["key"] == key and _STATIC_CACHE["data"] is not None:
        return _STATIC_CACHE["data"]
    data = _build_static(scene, sess)
    _STATIC_CACHE["key"] = key
    _STATIC_CACHE["data"] = data
    return data


def _get_bvh(static, kind):
    """按需构建并缓存 BVH：src_full / tgt_full / src_isl / tgt_isl"""
    cache = static["bvh"]
    if kind in cache:
        return cache[kind]
    if kind == "src_full":
        faces = range(len(static["fm"].polygons))
        res = _build_bvh(static["aligned_src_verts"], static["arr_src"], faces, want_uvs=False)
    elif kind == "tgt_full":
        faces = range(len(static["cm"].polygons))
        res = _build_bvh(static["tgt_verts"], static["arr_tgt"], faces, want_uvs=False)
    elif kind == "src_isl":
        res = _build_bvh(static["aligned_src_verts"], static["arr_src"],
                         static["src_faces"], want_uvs=False)
    else:
        res = _build_bvh(static["tgt_verts"], static["arr_tgt"],
                         static["tgt_faces"], want_uvs=True)
    cache[kind] = res
    return res


def _build_dynamic(scene, sess, static):
    core = static["core"]
    fm = static["fm"]
    work_name = sess.get("work_uv", "")
    if work_name and work_name in fm.uv_layers:
        arr_work = core.mesh_arrays(fm, work_name)
    else:
        arr_work = static["arr_src"]
    work_uv_of_vert = core._vert_uv(arr_work, static["src_faces"])
    src_boundary_pts = []
    for lp in static["src_loops"]:
        pts = [work_uv_of_vert[v] for v in lp if v in work_uv_of_vert]
        if len(pts) >= 3:
            src_boundary_pts.append(np.array(pts, dtype=float))

    manual = sess.get("manual_anchors", {})
    manual_order = sess.get("manual_order") or list(manual.keys())
    manual_lines = []
    markers_world = []
    src_verts_local = static["arr_src"]["verts"]
    for key in manual_order:
        if key not in manual:
            continue
        v = int(key)
        if v not in work_uv_of_vert:
            continue
        uv_cur = work_uv_of_vert[v]
        uv_tgt = manual[key]
        manual_lines.append(((float(uv_cur[0]), float(uv_cur[1])),
                             (float(uv_tgt[0]), float(uv_tgt[1]))))
        markers_world.append(tuple(static["src_obj"].matrix_world @ Vector(src_verts_local[v])))

    flipped_polys = []
    stats = sess.get("stats") or {}
    ls, lt = arr_work["ls"], arr_work["lt"]
    for p in stats.get("flipped_faces", [])[:240]:
        p = int(p)
        s = int(ls[p])
        n = int(lt[p])
        flipped_polys.append(np.array(arr_work["uvs"][s:s + n], dtype=float))

    return dict(
        arr_work=arr_work,
        src_boundary_pts=src_boundary_pts,
        manual_lines=manual_lines,
        markers_world=markers_world,
        flipped_polys=flipped_polys,
    )


def _ensure_draw_cache(scene):
    if scene is None:
        return None, None, None
    sess = _load_session(scene)
    if sess is None:
        return None, None, None
    static = _get_static(scene, sess)
    if static is None:
        return None, None, None
    rev = int(scene.get(REV_KEY, -1))
    ptr = scene.as_pointer()
    key = _struct_key(scene, sess)
    if (_REV_CACHE["scene_ptr"] == ptr and _REV_CACHE["rev"] == rev
            and _REV_CACHE["sess"] is not None
            and _REV_CACHE.get("struct_key") == key):
        return sess, static, _REV_CACHE["dyn"]
    dyn = _build_dynamic(scene, sess, static)
    _REV_CACHE["scene_ptr"] = ptr
    _REV_CACHE["rev"] = rev
    _REV_CACHE["struct_key"] = key
    _REV_CACHE["sess"] = sess
    _REV_CACHE["dyn"] = dyn
    return sess, static, dyn


# ---------------------------------------------------------------------------
# 自动锚点 & 求解
# ---------------------------------------------------------------------------

def _compute_auto_anchors(static, sess):
    """主脸 proj 方案的自动锚点：边界 3D 投影 -> 外环 PAVA 吸附 -> 洞环匈牙利匹配"""
    core = static["core"]
    arr_src = static["arr_src"]
    arr_tgt = static["arr_tgt"]
    src_faces = static["src_faces"]
    tgt_faces = static["tgt_faces"]
    aligned_verts = static["aligned_src_verts"]

    src_vuv = core._vert_uv(arr_src, src_faces)
    tgt_vuv = core._vert_uv(arr_tgt, tgt_faces)
    src_loops = sorted(static["src_loops"],
                       key=lambda lp: -abs(core.loop_area(np.array([src_vuv[v] for v in lp], dtype=float))))
    tgt_loops = sorted(static["tgt_loops"],
                       key=lambda lp: -abs(core.loop_area(np.array([tgt_vuv[v] for v in lp], dtype=float))))
    if not src_loops or not tgt_loops:
        return None, "无边界环"

    bvh, _tri_face, tri_vids, tri_uvs = _get_bvh(static, "tgt_isl")
    if bvh is None:
        return None, "目标孤岛 BVH 构建失败"

    proj_map = {}
    for lp in src_loops:
        for v in lp:
            uv, _dist = core.project_to_island(
                bvh, tri_uvs, tri_vids, arr_tgt, aligned_verts[v])
            if uv is None:
                return None, "3D 投影失败"
            proj_map[v] = np.array(uv, dtype=float)

    tgt_pts_all = np.vstack([np.array([tgt_vuv[v] for v in lp], dtype=float) for lp in tgt_loops])
    tmin = tgt_pts_all.min(0)
    tmax = tgt_pts_all.max(0)
    t_area = max(float((tmax[0] - tmin[0]) * (tmax[1] - tmin[1])), 1e-12)
    pp = np.array(list(proj_map.values()))
    pmin = pp.min(0)
    pmax = pp.max(0)
    ratio = float(((pmax[0] - pmin[0]) * (pmax[1] - pmin[1])) / t_area)

    anchors = {int(v): tuple(float(x) for x in uv) for v, uv in proj_map.items()}
    tgt_outer_pts = np.array([tgt_vuv[v] for v in tgt_loops[0]], dtype=float)
    snapped = core.snap_loop_to_target(src_loops[0], proj_map, tgt_outer_pts)
    outer_ok = snapped is not None
    if snapped is not None:
        for v, uv in snapped.items():
            anchors[int(v)] = (float(uv[0]), float(uv[1]))

    holes_total = max(len(src_loops) - 1, 0)
    holes_matched = 0
    if holes_total and len(tgt_loops) > 1:
        from scipy.optimize import linear_sum_assignment
        tgt_holes = tgt_loops[1:]
        src_holes = src_loops[1:]
        tgt_hole_pts = [np.array([tgt_vuv[v] for v in lp], dtype=float) for lp in tgt_holes]
        BIG = 1e9
        S = np.full((len(src_holes), len(tgt_hole_pts)), BIG)
        src_pv = {}
        for a, sl in enumerate(src_holes):
            pv = np.array([proj_map[v] for v in sl], dtype=float)
            src_pv[a] = pv
            pc = pv.mean(axis=0)
            for b, tp in enumerate(tgt_hole_pts):
                d = float(np.linalg.norm(tp.mean(axis=0) - pc))
                if d < 0.04:
                    S[a, b] = d
        ri_idx, cj_idx = linear_sum_assignment(S)
        for a, b in zip(ri_idx, cj_idx):
            if S[a, b] >= BIG * 0.5:
                continue
            holes_matched += 1
            sl = src_holes[a]
            dense = core.resample_closed(tgt_hole_pts[b], max(len(sl) * 4, 128))
            for v, p in zip(sl, src_pv[a]):
                j = int(np.argmin(((dense - p) ** 2).sum(axis=1)))
                anchors[int(v)] = (float(dense[j][0]), float(dense[j][1]))

    info = "proj=%.2f 外环吸附=%s 洞环=%d/%d" % (ratio, "OK" if outer_ok else "失败",
                                                 holes_matched, holes_total)
    return anchors, info


def _solve_with_anchors(static, anchors, fixed_verts, boundary_shift=0.006):
    """根据锚点（边界自动锚点 + 手工锚点）做 mean-value 谐波 + 解翻面松弛。
    返回 (pos: v->np(2), flipped_faces: [face_idx], free_interior_count)。"""
    core = static["core"]
    arr_src = static["arr_src_aligned"]
    faces = static["src_faces"]
    ls, lt, lv, uvs = arr_src["ls"], arr_src["lt"], arr_src["lv"], arr_src["uvs"]

    bpos = {int(v): np.array(uv, dtype=float) for v, uv in anchors.items()}
    pos, tris, _vuv = core._harmonic_embed(arr_src, faces, bpos)
    verts = set(pos.keys())
    fixed = set(int(v) for v in fixed_verts)

    nbr = {}
    for (a, b, c) in tris:
        nbr.setdefault(a, set()).update((b, c))
        nbr.setdefault(b, set()).update((a, c))
        nbr.setdefault(c, set()).update((a, b))

    face_org_area = {}
    for p in faces:
        s0 = int(ls[p])
        n0 = int(lt[p])
        face_org_area[p] = abs(float(core.poly_area(uvs[s0:s0 + n0])))

    def flipped_faces(out_map):
        fl = []
        for p in faces:
            s0 = int(ls[p])
            n0 = int(lt[p])
            oa = core.poly_area(uvs[s0:s0 + n0])
            au = np.array([out_map[int(lv[s0 + k])] for k in range(n0)], dtype=float)
            na = core.poly_area(au)
            if oa * na < 0 or (abs(oa) >= 1e-6 and abs(na) < 1e-7):
                fl.append(p)
        return fl

    def relax(out_map, alpha, allow_boundary):
        fl = flipped_faces(out_map)
        if not fl:
            return out_map, 0
        vset = set()
        for p in fl:
            s0 = int(ls[p])
            n0 = int(lt[p])
            for k in range(n0):
                vi = int(lv[s0 + k])
                if vi in fixed:
                    continue
                if allow_boundary or vi not in bpos:
                    vset.add(vi)
        if not vset:
            return out_map, len(fl)
        new = {v: np.array(uv, dtype=float, copy=True) for v, uv in out_map.items()}
        for v in vset:
            nb = [out_map[u] for u in nbr.get(v, ()) if u in out_map]
            if not nb:
                continue
            cand = (1.0 - alpha) * out_map[v] + alpha * np.mean(nb, axis=0)
            if allow_boundary and v in bpos:
                base = bpos[v]
                d = cand - base
                L = float(np.linalg.norm(d))
                if L > boundary_shift:
                    cand = base + d / L * boundary_shift
            new[v] = cand
        if len(flipped_faces(new)) < len(fl):
            return new, len(flipped_faces(new))
        return out_map, len(fl)

    alpha = 0.5
    for _ in range(200):
        if not flipped_faces(pos):
            break
        nxt, _cnt = relax(pos, alpha, False)
        if nxt is pos:
            alpha *= 0.5
            if alpha < 1e-3:
                break
        else:
            pos = nxt
    alpha = 0.35
    for _ in range(100):
        if not flipped_faces(pos):
            break
        nxt, _cnt = relax(pos, alpha, True)
        if nxt is pos:
            alpha *= 0.5
            if alpha < 1e-3:
                break
        else:
            pos = nxt

    fl = flipped_faces(pos)
    free_interior = len([v for v in verts if v not in bpos])
    return pos, fl, free_interior


def _evaluate_solution(static, pos):
    core = static["core"]
    arr_src = static["arr_src"]
    faces = static["src_faces"]
    ls, lt, lv, uvs = arr_src["ls"], arr_src["lt"], arr_src["lv"], arr_src["uvs"]
    flips = 0
    flipped_faces = []
    ratios = []
    for p in faces:
        s0 = int(ls[p])
        n0 = int(lt[p])
        oa = core.poly_area(uvs[s0:s0 + n0])
        au = np.array([pos[int(lv[s0 + k])] for k in range(n0)], dtype=float)
        na = core.poly_area(au)
        if oa * na < 0:
            flips += 1
            flipped_faces.append(int(p))
        if abs(oa) > 1e-10:
            ratios.append(abs(float(na)) / abs(float(oa)))
    if not ratios:
        ratios = [1.0]
    ratios = np.array(ratios, dtype=float)
    p10 = float(np.percentile(ratios, 10))
    p90 = float(np.percentile(ratios, 90))
    return dict(
        flips=int(flips),
        faces=int(len(faces)),
        med=float(np.median(ratios)),
        p10=p10,
        p90=p90,
        spread=float(p90 / max(p10, 1e-6)),
        min_ratio=float(ratios.min()),
        flipped_faces=flipped_faces[:400],
    )


def _procrustes_rotation_2d(src_pts, dst_pts):
    """2D 相似变换的纯旋转部分：最小化 ||R·p + t - q||"""
    P = np.asarray(src_pts, dtype=float)
    Q = np.asarray(dst_pts, dtype=float)
    pc = P.mean(axis=0)
    qc = Q.mean(axis=0)
    P0 = P - pc
    Q0 = Q - qc
    A = float(np.sum(P0[:, 0] * Q0[:, 0] + P0[:, 1] * Q0[:, 1]))
    B = float(np.sum(P0[:, 0] * Q0[:, 1] - P0[:, 1] * Q0[:, 0]))
    r = math.hypot(A, B)
    if r < 1e-12:
        return np.eye(2), pc, qc
    c = A / r
    s = B / r
    return np.array([[c, -s], [s, c]], dtype=float), pc, qc


def _poly_centroid(pts):
    pts = np.asarray(pts, dtype=float)
    x = pts[:, 0]
    y = pts[:, 1]
    x2 = np.roll(x, -1)
    y2 = np.roll(y, -1)
    cross = x * y2 - x2 * y
    a = float(cross.sum()) * 0.5
    if abs(a) < 1e-14:
        return pts.mean(axis=0)
    cx = float(((x + x2) * cross).sum()) / (6.0 * a)
    cy = float(((y + y2) * cross).sum()) / (6.0 * a)
    return np.array([cx, cy], dtype=float)


def _points_in_polygon(points, poly):
    pts = np.asarray(points, dtype=float)
    pg = np.asarray(poly, dtype=float)
    if len(pts) == 0 or len(pg) < 3:
        return np.zeros(len(pts), dtype=bool)
    x = pts[:, 0][:, None]
    y = pts[:, 1][:, None]
    x1 = pg[:, 0][None, :]
    y1 = pg[:, 1][None, :]
    x2 = np.roll(pg[:, 0], -1)[None, :]
    y2 = np.roll(pg[:, 1], -1)[None, :]
    cond = (y1 > y) != (y2 > y)
    denom = np.where(cond, (y2 - y1), 1.0)
    xin = (x2 - x1) * (y - y1) / denom + x1
    return np.logical_xor.reduce(cond & (x < xin), axis=1)


def _points_in_island(points, outer, holes):
    inside = _points_in_polygon(points, outer)
    for hole in holes:
        inside = inside & ~_points_in_polygon(points, hole)
    return inside


def _find_interior_point(outer, holes):
    outer = np.asarray(outer, dtype=float)
    holes = [np.asarray(h, dtype=float) for h in holes]

    def inside(p):
        return bool(_points_in_island(np.array([p], dtype=float), outer, holes)[0])

    c = _poly_centroid(outer)
    if inside(c):
        return c
    cand = outer.mean(axis=0)
    if inside(cand):
        return cand
    n = len(outer)
    for i in range(n):
        tri = np.array([outer[i], outer[(i + 1) % n], outer[(i + 2) % n]], dtype=float)
        p = tri.mean(axis=0)
        if inside(p):
            return p
        for t in (0.25, 0.5, 0.75):
            p2 = tri[0] * (1.0 - t) + tri[1] * t
            if inside(p2):
                return p2
    return c


def _island_uv_points(arr, faces):
    ls, lt, uvs = arr["ls"], arr["lt"], arr["uvs"]
    pts = []
    for p in faces:
        s0 = int(ls[p])
        n0 = int(lt[p])
        poly = np.asarray(uvs[s0:s0 + n0], dtype=float)
        if len(poly) == 0:
            continue
        pts.extend(poly.tolist())
        pts.append(poly.mean(axis=0).tolist())
    if not pts:
        return np.zeros((0, 2), dtype=float)
    return np.array(pts, dtype=float)


def _island_uv_centroid(arr, faces):
    core = _core()
    ls, lt, uvs = arr["ls"], arr["lt"], arr["uvs"]
    total = 0.0
    acc = np.zeros(2, dtype=float)
    for p in faces:
        s0 = int(ls[p])
        n0 = int(lt[p])
        poly = np.asarray(uvs[s0:s0 + n0], dtype=float)
        if len(poly) < 3:
            continue
        a = abs(float(core.poly_area(poly)))
        if a <= 1e-14:
            continue
        acc += a * _poly_centroid(poly)
        total += a
    if total <= 1e-14:
        pts = _island_uv_points(arr, faces)
        if len(pts):
            return pts.mean(axis=0)
        return np.zeros(2, dtype=float)
    return acc / total


def _fit_contains(P, c_src, outer, holes, sx, sy):
    pts = np.column_stack((c_src[0] + P[:, 0] * sx, c_src[1] + P[:, 1] * sy))
    return bool(np.all(_points_in_island(pts, outer, holes)))


def _axis_bbox_limit(P, c_src, outer, axis):
    """仅按源外接框估算该轴缩放的必要上限"""
    lo = float(outer[:, axis].min())
    hi = float(outer[:, axis].max())
    p = P[:, axis]
    lim = math.inf
    pos = p > 1e-12
    if np.any(pos):
        lim = min(lim, float(((hi - c_src[axis]) / p[pos]).min()))
    neg = p < -1e-12
    if np.any(neg):
        lim = min(lim, float(((lo - c_src[axis]) / p[neg]).min()))
    return lim if (math.isfinite(lim) and lim > 0.0) else math.inf


def _fit_max_axis(P, c_src, outer, holes, other_scale, axis, area_ratio, axis_limit):
    """固定另一个轴的缩放，求当前轴可容纳的最大缩放（受面积与外接框上限约束）"""
    hi = axis_limit if math.isfinite(axis_limit) else 1.0
    if area_ratio > 0 and other_scale > 1e-12:
        hi = min(hi, area_ratio / other_scale)
    if hi <= 1e-12:
        return 0.0

    def fits(s):
        if axis == 0:
            return _fit_contains(P, c_src, outer, holes, s, other_scale)
        return _fit_contains(P, c_src, outer, holes, other_scale, s)

    if fits(hi):
        return hi
    lo = 0.0
    for _ in range(20):
        mid = 0.5 * (lo + hi)
        if fits(mid):
            lo = mid
        else:
            hi = mid
    return lo


def _fit_max_ray(P, c_src, outer, holes, k, area_ratio, x_lim, y_lim):
    """沿 sx = k * sy 方向求最大可容纳缩放，返回 (sx, sy)"""
    hi = y_lim if math.isfinite(y_lim) else 1.0
    if math.isfinite(x_lim):
        hi = min(hi, x_lim / max(k, 1e-12))
    if area_ratio > 0 and k > 1e-12:
        hi = min(hi, math.sqrt(area_ratio / k))
    if hi <= 1e-12:
        return 0.0, 0.0

    def fits(t):
        return _fit_contains(P, c_src, outer, holes, k * t, t)

    if fits(hi):
        return k * hi, hi
    lo = 0.0
    for _ in range(20):
        mid = 0.5 * (lo + hi)
        if fits(mid):
            lo = mid
        else:
            hi = mid
    return k * lo, lo


def _solve_rigid_or_fit(static, anchors, fit_inside, work_name=None):
    """不拉伸内部顶点的求解：
    fit_inside=False：仅旋转+位移；
    fit_inside=True：不旋转，仅平移并在 U/V 两个方向独立缩放以最大化利用源孤岛面积，
    保证目标孤岛完整落在源孤岛内部。
    返回 (loop_uvs, area_factor)，loop_uvs 为 loop_index -> (u, v)。"""
    core = static["core"]
    arr_src = static["arr_src"]
    fm = static["fm"]
    work_name = work_name or static.get("src_uv", "")
    cur_uvs = arr_src["uvs"]
    if work_name and work_name in fm.uv_layers:
        raw = np.zeros(len(fm.loops) * 2, dtype=float)
        fm.uv_layers[work_name].data.foreach_get("uv", raw)
        cur_uvs = raw.reshape(-1, 2)
    arr_cur = dict(arr_src)
    arr_cur["uvs"] = cur_uvs
    src_faces = static["src_faces"]
    ls, lt, lv, uvs = arr_cur["ls"], arr_cur["lt"], arr_cur["lv"], arr_cur["uvs"]
    vuv = core._vert_uv(arr_cur, src_faces)
    src_pts = []
    dst_pts = []
    for key, uv in anchors.items():
        v = int(key)
        if v in vuv:
            src_pts.append(np.asarray(vuv[v], dtype=float))
            dst_pts.append(np.asarray(uv, dtype=float))
    if src_pts:
        R, pc, qc = _procrustes_rotation_2d(src_pts, dst_pts)
    else:
        R, pc, qc = np.eye(2), None, None

    scale = 1.0
    if fit_inside:
        loop_pts = [np.asarray(p, dtype=float) for p in static["tgt_loop_pts"] if len(p) >= 3]
        if not loop_pts:
            return None, 1.0
        loop_pts.sort(key=lambda p: -abs(float(core.loop_area(p))))
        outer = loop_pts[0]
        holes = loop_pts[1:]
        c_src = _find_interior_point(outer, holes)
        c_tgt = _island_uv_centroid(arr_cur, src_faces)
        target_pts = _island_uv_points(arr_cur, src_faces)
        if len(target_pts) == 0:
            return None, 1.0
        tgt_arr = static["arr_tgt"]
        tgt_ls, tgt_lt = tgt_arr["ls"], tgt_arr["lt"]
        area_src = 0.0
        for p in static["tgt_faces"]:
            s0 = int(tgt_ls[p])
            n0 = int(tgt_lt[p])
            area_src += abs(float(core.poly_area(tgt_arr["uvs"][s0:s0 + n0])))
        area_tgt = 0.0
        for p in src_faces:
            s0 = int(ls[p])
            n0 = int(lt[p])
            area_tgt += abs(float(core.poly_area(uvs[s0:s0 + n0])))
        area_ratio = (area_src / area_tgt) if (area_tgt > 1e-14 and area_src > 0) else 1.0
        P = target_pts - c_tgt
        p_ext = np.maximum(P.max(axis=0) - P.min(axis=0), 1e-9)
        s_ext = np.maximum(outer.max(axis=0) - outer.min(axis=0), 1e-9)
        bbox_k = float((s_ext[0] / p_ext[0]) / max(s_ext[1] / p_ext[1], 1e-12))
        cands = [1.0]
        for mult in (0.5, 0.75, 1.0, 1.33, 2.0):
            cands.append(bbox_k * mult)
        x_lim = _axis_bbox_limit(P, c_src, outer, 0)
        y_lim = _axis_bbox_limit(P, c_src, outer, 1)
        best_prod = -1.0
        sx = sy = 0.0
        for k in cands:
            if not (1e-4 <= k <= 1e4):
                continue
            ax, ay = _fit_max_ray(P, c_src, outer, holes, k, area_ratio, x_lim, y_lim)
            prod = ax * ay
            if prod > best_prod:
                best_prod = prod
                sx, sy = ax, ay
        # 在最佳方向上再做轴向坐标上升，进一步贴合轮廓提高面积利用率
        for _ in range(2):
            nsx = _fit_max_axis(P, c_src, outer, holes, sy, 0, area_ratio, x_lim)
            if nsx > sx:
                sx = nsx
            nsy = _fit_max_axis(P, c_src, outer, holes, sx, 1, area_ratio, y_lim)
            if nsy > sy:
                sy = nsy
        scale = float(sx * sy)

        def xf(pts):
            q = pts - c_tgt
            return np.column_stack((c_src[0] + q[:, 0] * sx, c_src[1] + q[:, 1] * sy))
    else:
        t = np.zeros(2, dtype=float) if pc is None else (qc - R @ pc)

        def xf(pts):
            return pts @ R.T + t

    loop_uvs = {}
    for p in src_faces:
        s0 = int(ls[p])
        n0 = int(lt[p])
        idx = list(range(s0, s0 + n0))
        pts = np.asarray([uvs[i] for i in idx], dtype=float)
        new_pts = xf(pts)
        for li, uv in zip(idx, new_pts):
            loop_uvs[li] = (float(uv[0]), float(uv[1]))
    return loop_uvs, float(scale)


def _rigid_stats(static, area_factor):
    n = len(static["src_faces"])
    ratio = float(area_factor)
    return dict(
        flips=0,
        faces=int(n),
        med=ratio,
        p10=ratio,
        p90=ratio,
        spread=1.0,
        min_ratio=ratio,
        flipped_faces=[],
    )


def _write_work_uv_loops(static, sess, loop_uvs):
    """按 loop 写入目标活动 UV 层（保持孤岛内部顶点形状不变）"""
    fm = static["fm"]
    work_name = sess.get("work_uv", "")
    if work_name not in fm.uv_layers:
        return False
    uvl = fm.uv_layers[work_name]
    data = np.zeros(len(fm.loops) * 2, dtype=np.float32)
    uvl.data.foreach_get("uv", data)
    data = data.reshape(-1, 2)
    for li, uv in loop_uvs.items():
        data[int(li)] = (float(uv[0]), float(uv[1]))
    uvl.data.foreach_set("uv", data.reshape(-1))
    fm.update()
    with suppress(Exception):
        fm.uv_layers.active = uvl
    return True


def _write_work_uv(static, sess, pos):
    """把求解结果直接写入目标物体的活动 UV 层（内部 src_* 角色；只写目标主岛的面）"""
    fm = static["fm"]
    work_name = sess.get("work_uv", "")
    if work_name not in fm.uv_layers:
        return False
    uvl = fm.uv_layers[work_name]
    arr_src = static["arr_src"]
    ls, lt, lv = arr_src["ls"], arr_src["lt"], arr_src["lv"]
    data = np.zeros(len(fm.loops) * 2, dtype=np.float32)
    uvl.data.foreach_get("uv", data)
    data = data.reshape(-1, 2)
    for p in static["src_faces"]:
        s0 = int(ls[p])
        n0 = int(lt[p])
        for k in range(n0):
            v = int(lv[s0 + k])
            if v in pos:
                data[s0 + k] = np.asarray(pos[v], dtype=np.float32)
    uvl.data.foreach_set("uv", data.reshape(-1))
    fm.update()
    with suppress(Exception):
        fm.uv_layers.active = uvl
    return True


def _first_window():
    try:
        wins = bpy.context.window_manager.windows
        return wins[0] if len(wins) else None
    except Exception:
        return None


def _get_window(context):
    win = getattr(context, "window", None) if context is not None else None
    return win if win is not None else _first_window()


def _find_window(win_ptr):
    try:
        for w in bpy.context.window_manager.windows:
            if w.as_pointer() == win_ptr:
                return w
    except Exception:
        pass
    return None


def _view_window_region(win):
    if win is None:
        return None, None
    for a in win.screen.areas:
        if a.type == 'VIEW_3D':
            for r in a.regions:
                if r.type == 'WINDOW' and r.width > 1 and r.height > 1:
                    return a, r
    for a in win.screen.areas:
        if a.type == 'VIEW_3D':
            r = next((x for x in a.regions if x.type == 'WINDOW'), None)
            if r is not None:
                return a, r
    return None, None


def _selected_objects_global(context):
    """返回当前视图层中所有被选中的物体（不受局部视图过滤影响，工作视图里也能拿到两侧物体）"""
    vl = getattr(context, "view_layer", None)
    if vl is None:
        return list(context.selected_objects)
    out = []
    try:
        for o in vl.objects:
            try:
                if o.select_get():
                    out.append(o)
            except Exception:
                pass
    except Exception:
        return list(context.selected_objects)
    return out


def _any_edit_object(win):
    if win is None:
        return None
    try:
        for o in win.view_layer.objects:
            if o.mode == 'EDIT':
                return o
    except Exception:
        pass
    return None


def _exit_edit_mode(win):
    """退出当前多物体编辑模式（恢复 OBJECT）"""
    obj = _any_edit_object(win)
    if obj is None:
        return False
    area, reg = _view_window_region(win)
    try:
        with _override_win(win, area, reg):
            vl = win.view_layer
            try:
                if vl.objects.active is None or vl.objects.active.mode != 'EDIT':
                    vl.objects.active = obj
            except Exception:
                pass
            bpy.ops.object.mode_set(mode='OBJECT')
        return True
    except Exception:
        traceback.print_exc()
        return False


def _clear_edit_selection(obj):
    """清空编辑模式下的原生点/线/面选择，避免与孤岛高亮混淆"""
    if obj is None or obj.mode != 'EDIT':
        return
    try:
        me = obj.data
        bm = bmesh.from_edit_mesh(me)
        for v in bm.verts:
            v.select = False
        for e in bm.edges:
            e.select = False
        for f in bm.faces:
            f.select = False
        bm.select_flush_mode()
        bmesh.update_edit_mesh(me)
    except Exception:
        traceback.print_exc()


def _enter_work_edit(win, src, tgt):
    """让源/目标两个网格同时进入多物体编辑模式，并清空原生选择"""
    if win is None or src is None or tgt is None:
        return False
    area, reg = _view_window_region(win)
    try:
        with _override_win(win, area, reg):
            vl = win.view_layer
            for o in vl.objects:
                with suppress(Exception):
                    o.select_set(False)
            for o in (src, tgt):
                with suppress(Exception):
                    o.select_set(True)
            vl.objects.active = src
            if src.mode != 'EDIT':
                bpy.ops.object.mode_set(mode='EDIT')
        _clear_edit_selection(src)
        _clear_edit_selection(tgt)
        return src.mode == 'EDIT' and tgt.mode == 'EDIT'
    except Exception:
        traceback.print_exc()
        return False


class _EditModeGuard:
    """在需要读取/写入 Mesh 数组（编辑模式下数据不可用）时临时退回物体模式，结束后恢复多物体编辑"""

    def __init__(self, win, scene):
        self.win = win
        self.scene = scene
        self.edit_before = False
        self.src = None
        self.tgt = None

    def __enter__(self):
        raw = _load_session(self.scene)
        if raw is not None:
            self.src = bpy.data.objects.get(raw.get("src_obj", ""))
            self.tgt = bpy.data.objects.get(raw.get("tgt_obj", ""))
        self.edit_before = _any_edit_object(self.win) is not None
        if self.edit_before:
            _exit_edit_mode(self.win)
        return self

    def __exit__(self, exc_type, exc, tb):
        raw = _load_session(self.scene)
        workview = bool(raw is not None and raw.get("workview_active"))
        if self.edit_before and not workview and self.src is not None and self.tgt is not None:
            _enter_work_edit(self.win, self.src, self.tgt)
        return False


# ---------------------------------------------------------------------------
# 绘制叠加
# ---------------------------------------------------------------------------

_DRAW_HANDLES = []
_HUD = {"active": False, "lines": []}
_PICK_STATE = {
    "active": False, "stage": None,
    "src_world": None, "hover_world": None,
}
_GPU_CACHE = {"shader": None, "batch_key": None, "batch": None}
_LAST_DRAW_ERROR = None


def _log_draw_error(tag):
    global _LAST_DRAW_ERROR
    msg = traceback.format_exc()
    if msg != _LAST_DRAW_ERROR:
        _LAST_DRAW_ERROR = msg
        print("[uv_align draw %s] %s" % (tag, msg))


def _append_circle(coords, indices, cx, cy, radius, segments=12):
    base = len(coords)
    coords.append((cx, cy))
    for i in range(segments):
        ang = (2.0 * math.pi * i) / segments
        coords.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
    for i in range(segments):
        nxt = (i + 1) % segments
        indices.append((base, base + 1 + i, base + 1 + nxt))


def _get_shader():
    if _GPU_CACHE["shader"] is None:
        _GPU_CACHE["shader"] = gpu.shader.from_builtin('UNIFORM_COLOR')
    return _GPU_CACHE["shader"]


def _draw_3d_overlay_view():
    context = bpy.context
    scene = getattr(context, "scene", None)
    if scene is None:
        return
    space = getattr(context, "space_data", None)
    if space is not None and getattr(space, "type", "") != 'VIEW_3D':
        return
    sess = _load_session(scene)
    if sess is None or not sess.get("workview_active"):
        return
    area = _draw_area(context)
    side = _work_side_for_area(area)
    if side is None:
        return
    try:
        _draw_work_highlight(scene, side)
    except Exception:
        _log_draw_error("3d_view")
    finally:
        try:
            gpu.state.depth_test_set('LESS_EQUAL')
            gpu.state.blend_set('NONE')
        except Exception:
            pass


def _draw_3d_overlay_pixel():
    context = bpy.context
    scene = getattr(context, "scene", None)
    region = getattr(context, "region", None)
    space = getattr(context, "space_data", None)
    if scene is None or region is None or space is None:
        return
    if getattr(space, "type", "") != 'VIEW_3D' or getattr(space, "region_3d", None) is None:
        return
    sess = _load_session(scene)
    workview = bool(sess is not None and sess.get("workview_active"))
    if not workview and not _PICK_STATE["active"] and not (_HUD["active"] and _HUD["lines"]):
        return
    try:
        area = _draw_area(context)
        side = _work_side_for_area(area) if workview else None
        shader = _get_shader()
        circles = []
        circle_idx = []
        lines = []

        # 配对过程中的动态标记
        if side is None and _PICK_STATE["active"]:
            src_world = _PICK_STATE.get("src_world")
            hover_world = _PICK_STATE.get("hover_world")
            p_src = None
            p_hover = None
            if src_world is not None:
                p_src = view3d_utils.location_3d_to_region_2d(
                    region, space.region_3d, Vector(src_world))
            if hover_world is not None:
                p_hover = view3d_utils.location_3d_to_region_2d(
                    region, space.region_3d, Vector(hover_world))
            if p_src is not None:
                _append_circle(circles, circle_idx, p_src.x, p_src.y, 6.0, 16)
            if p_hover is not None:
                _append_circle(circles, circle_idx, p_hover.x, p_hover.y, 4.5, 14)
            if p_src is not None and p_hover is not None:
                lines.extend([(p_src.x, p_src.y), (p_hover.x, p_hover.y)])

        gpu.state.blend_set('ALPHA')
        gpu.state.depth_test_set('NONE')

        if circles and circle_idx:
            batch = batch_for_shader(shader, 'TRIS', {"pos": circles}, indices=circle_idx)
            shader.bind()
            shader.uniform_float("color", (1.0, 0.85, 0.15, 0.95))
            batch.draw(shader)

        if lines:
            batch = batch_for_shader(shader, 'LINES', {"pos": lines})
            shader.bind()
            shader.uniform_float("color", (1.0, 0.9, 0.3, 0.95))
            batch.draw(shader)

        if _HUD["active"] and _HUD["lines"]:
            font_id = _hud_font()
            blf.size(font_id, 16)
            y = region.height - 30
            for i, line in enumerate(_HUD["lines"]):
                blf.color(font_id, 1.0, 0.95, 0.35, 1.0) if i == 0 else blf.color(font_id, 0.85, 0.95, 1.0, 1.0)
                blf.position(font_id, 16, y, 0)
                blf.draw(font_id, line)
                y -= 22

        if side is not None:
            _draw_work_hud(context, area, side, region, space, shader)
            _draw_uv_panel(scene, sess, side, area, region, shader)
    except Exception:
        _log_draw_error("3d_pixel")
    finally:
        try:
            gpu.state.depth_test_set('LESS_EQUAL')
            gpu.state.blend_set('NONE')
        except Exception:
            pass


def _uv_panel_wire_edges(entry):
    """缓存该侧日常活动 UV 的全部去重边（UV 坐标）"""
    edges = entry.get("uv_wire_edges")
    if edges is not None:
        return edges
    arr = entry["arr"]
    uvs = arr["uvs"]
    ls, lt = arr["ls"], arr["lt"]
    edge_set = set()
    for p in range(len(ls)):
        s = int(ls[p])
        n = int(lt[p])
        if n < 2:
            continue
        for k in range(n):
            a = uvs[s + k]
            b = uvs[s + (k + 1) % n]
            ka = (round(float(a[0]), 5), round(float(a[1]), 5))
            kb = (round(float(b[0]), 5), round(float(b[1]), 5))
            if ka == kb:
                continue
            edge_set.add((ka, kb) if ka < kb else (kb, ka))
    edges = list(edge_set)
    entry["uv_wire_edges"] = edges
    return edges


def _uv_panel_island_geo(entry, isl):
    """缓存某孤岛在 UV 空间的三角面片与边界边"""
    cache = entry.setdefault("uv_island_geo", {})
    if isl in cache:
        return cache[isl]
    islands = entry["islands"]
    if not (0 <= isl < len(islands)):
        cache[isl] = ([], [])
        return cache[isl]
    arr = entry["arr"]
    uvs = arr["uvs"]
    ls, lt = arr["ls"], arr["lt"]
    tris = []
    edge_count = {}
    for p in islands[isl]:
        s = int(ls[p])
        n = int(lt[p])
        pts = [(float(uvs[s + k][0]), float(uvs[s + k][1])) for k in range(n)]
        for k in range(1, n - 1):
            tris.append((pts[0], pts[k], pts[k + 1]))
        for k in range(n):
            a = pts[k]
            b = pts[(k + 1) % n]
            ka = (round(a[0], 5), round(a[1], 5))
            kb = (round(b[0], 5), round(b[1], 5))
            if ka == kb:
                continue
            e = (ka, kb) if ka < kb else (kb, ka)
            edge_count[e] = edge_count.get(e, 0) + 1
    boundary = [e for e, c in edge_count.items() if c == 1]
    res = (tris, boundary)
    cache[isl] = res
    return res


def _uv_filter_mode(scene):
    mode = getattr(scene, "xqfa_uv_align_filter", 'ALL')
    return mode if mode in ('ALL', 'UNPROCESSED', 'PROCESSED') else 'ALL'


def _on_filter_update(self, context):
    scene = self if isinstance(self, bpy.types.Scene) else getattr(context, "scene", None)
    with suppress(Exception):
        _update_filter_masks(scene)
    with suppress(Exception):
        _redraw_all()


def _processed_islands(sess, side):
    """该侧已处理孤岛集合（side='src' 左源模型 → processed_tgt；side='tgt' 右目标模型 → processed_src）"""
    key = "processed_tgt" if side == 'src' else "processed_src"
    out = set()
    for v in (sess.get(key) or []):
        with suppress(Exception):
            out.add(int(v))
    return out


def _visible_islands(entry, side, sess, mode):
    """返回过滤模式下该侧可见的孤岛集合；None 表示全部可见"""
    if mode == 'ALL':
        return None
    processed = _processed_islands(sess, side)
    total = set(range(len(entry["islands"])))
    return (processed & total) if mode == 'PROCESSED' else (total - processed)


def _island_visible(side, sess, scene, isl):
    """该孤岛在当前过滤模式下是否可见（side='src' 左源模型 / 'tgt' 右目标模型）"""
    mode = _uv_filter_mode(scene)
    if mode == 'ALL' or isl is None or isl < 0:
        return True
    processed = _processed_islands(sess, side) if sess is not None else set()
    return (isl in processed) if mode == 'PROCESSED' else (isl not in processed)


_MASK_ATTR = "xqfa_uv_align_hide"
_MASK_MOD = "XQFA_UVAlign_FilterMask"
_MASK_NG = "XQFA_UVAlign_FilterMask"


def _filter_mask_node_group():
    """创建/复用按面属性隐藏几何的几何节点组（属性值 1 的面被删除）"""
    ng = bpy.data.node_groups.get(_MASK_NG)
    if ng is not None:
        return ng
    ng = bpy.data.node_groups.new(_MASK_NG, 'GeometryNodeTree')
    ng.interface.new_socket(name="Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    ng.interface.new_socket(name="Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    n_in = ng.nodes.new('NodeGroupInput')
    n_out = ng.nodes.new('NodeGroupOutput')
    n_attr = ng.nodes.new('GeometryNodeInputNamedAttribute')
    n_attr.data_type = 'FLOAT'
    n_attr.inputs["Name"].default_value = _MASK_ATTR
    n_del = ng.nodes.new('GeometryNodeDeleteGeometry')
    n_del.domain = 'FACE'
    n_del.mode = 'ALL'
    ng.links.new(n_in.outputs[0], n_del.inputs["Geometry"])
    ng.links.new(n_attr.outputs[0], n_del.inputs["Selection"])
    ng.links.new(n_del.outputs[0], n_out.inputs[0])
    return ng


def _apply_filter_mask(obj, hide_values):
    """给物体施加/移除按面隐藏蒙版；hide_values=None 时移除并恢复全部可见"""
    if obj is None or obj.type != 'MESH':
        return
    me = obj.data
    for mod in [m for m in obj.modifiers if m.name == _MASK_MOD]:
        with suppress(Exception):
            obj.modifiers.remove(mod)
    attr = me.attributes.get(_MASK_ATTR)
    if attr is not None:
        with suppress(Exception):
            me.attributes.remove(attr)
    if hide_values is None:
        return
    try:
        attr = me.attributes.new(name=_MASK_ATTR, type='FLOAT', domain='FACE')
        attr.data.foreach_set("value", hide_values)
        mod = obj.modifiers.new(name=_MASK_MOD, type='NODES')
        mod.node_group = _filter_mask_node_group()
        mod.show_viewport = True
        mod.show_render = False
        obj.update_tag()
    except Exception:
        traceback.print_exc()


def _update_filter_masks(scene):
    """按显示过滤模式隐藏左右 3D 物体中不可见的孤岛（几何节点按面隐藏）"""
    sess = _load_session(scene) if scene is not None else None
    if sess is None:
        return
    objs = (('src', bpy.data.objects.get(sess.get("tgt_obj", "")), sess.get("tgt_uv")),
            ('tgt', bpy.data.objects.get(sess.get("src_obj", "")), sess.get("src_uv")))
    mode = _uv_filter_mode(scene)
    if not sess.get("workview_active") or mode == 'ALL':
        for _side, obj, _uv in objs:
            _apply_filter_mask(obj, None)
        return
    for side, obj, uv in objs:
        if obj is None or obj.type != 'MESH':
            continue
        try:
            entry = _get_side_mesh(obj, uv)
        except Exception:
            traceback.print_exc()
            entry = None
        visible = _visible_islands(entry, side, sess, mode) if entry is not None else None
        if visible is None:
            _apply_filter_mask(obj, None)
            continue
        n = len(obj.data.polygons)
        hide = [0.0] * n
        for isl, faces in enumerate(entry["islands"]):
            if isl in visible:
                continue
            for p in faces:
                pi = int(p)
                if 0 <= pi < n:
                    hide[pi] = 1.0
        _apply_filter_mask(obj, hide)


def _cleanup_filter_masks_all():
    for obj in bpy.data.objects:
        if obj.type == 'MESH':
            _apply_filter_mask(obj, None)


def _uv_panel_island_wire_edges(entry, isl):
    """缓存单个孤岛的 UV 去重边"""
    cache = entry.setdefault("uv_island_wire", {})
    if isl in cache:
        return cache[isl]
    islands = entry["islands"]
    if not (0 <= isl < len(islands)):
        cache[isl] = []
        return cache[isl]
    arr = entry["arr"]
    uvs, ls, lt = arr["uvs"], arr["ls"], arr["lt"]
    edge_set = set()
    for p in islands[isl]:
        s = int(ls[p])
        n = int(lt[p])
        if n < 2:
            continue
        for k in range(n):
            a = uvs[s + k]
            b = uvs[s + (k + 1) % n]
            ka = (round(float(a[0]), 5), round(float(a[1]), 5))
            kb = (round(float(b[0]), 5), round(float(b[1]), 5))
            if ka == kb:
                continue
            edge_set.add((ka, kb) if ka < kb else (kb, ka))
    cache[isl] = list(edge_set)
    return cache[isl]


def _uv_panel_batches(entry, shader, vp_key, p0x, p0y, ax, ay, visible=None):
    """按当前 view2d 映射生成 UV 面板的像素坐标批次；visible 为可见孤岛集合（None=全部）"""
    cache = entry.get("uv_panel_draw")
    if cache is None or cache.get("vp_key") != vp_key:
        cache = {"vp_key": vp_key, "isl": {}, "wire": None, "wire_key": ("<init>",)}
        entry["uv_panel_draw"] = cache
    fkey = None if visible is None else tuple(sorted(visible))
    if cache["wire_key"] != fkey:
        if visible is None:
            edges = _uv_panel_wire_edges(entry)
        else:
            edge_set = set()
            for isl in visible:
                edge_set.update(_uv_panel_island_wire_edges(entry, isl))
            edges = edge_set
        pts = []
        for a, b in edges:
            pts.append((p0x + a[0] * ax, p0y + a[1] * ay, 0.0))
            pts.append((p0x + b[0] * ax, p0y + b[1] * ay, 0.0))
        cache["wire"] = batch_for_shader(shader, 'LINES', {"pos": pts}) if pts else None
        cache["wire_key"] = fkey

    def island_batches(isl):
        b = cache["isl"].get(isl)
        if b is None:
            tris, boundary = _uv_panel_island_geo(entry, isl)
            tp = []
            for tri in tris:
                for u, v in tri:
                    tp.append((p0x + u * ax, p0y + v * ay, 0.0))
            ep = []
            for a, bb in boundary:
                ep.append((p0x + a[0] * ax, p0y + a[1] * ay, 0.0))
                ep.append((p0x + bb[0] * ax, p0y + bb[1] * ay, 0.0))
            tb = batch_for_shader(shader, 'TRIS', {"pos": tp}) if tp else None
            eb = batch_for_shader(shader, 'LINES', {"pos": ep}) if ep else None
            b = (tb, eb)
            cache["isl"][isl] = b
        return b

    return cache["wire"], island_batches


def _draw_uv_panel(scene, sess, side, area, region, shader):
    """在工作 3D 视口正下方 1/3 绘制该侧 UV 布局与选中/悬停高亮"""
    try:
        reg_w = float(getattr(region, "width", 0.0))
        reg_h = float(getattr(region, "height", 0.0))
        if reg_w < 8.0 or reg_h < 8.0:
            return
        panel_h = reg_h / 3.0
        pad = 6.0
        sq = max(10.0, min(reg_w - pad * 2.0, panel_h - pad * 2.0))
        p0x = (reg_w - sq) * 0.5
        p0y = (panel_h - sq) * 0.5
        ax = sq
        ay = sq
        if side == 'src':
            obj = bpy.data.objects.get(sess.get("tgt_obj", ""))
            uv = sess.get("tgt_uv")
            sel_list = [int(sess.get("tgt_island", -1))]
            fill = (1.0, 0.52, 0.10, 0.22)
            edge = (1.0, 0.68, 0.18, 1.0)
            hover_col = (1.0, 0.74, 0.30, 0.55)
            accent = (1.0, 0.66, 0.20, 1.0)
        else:
            obj = bpy.data.objects.get(sess.get("src_obj", ""))
            uv = sess.get("src_uv")
            sel_list = _target_island_list(sess)
            fill = (0.05, 0.72, 1.0, 0.20)
            edge = (0.25, 0.86, 1.0, 1.0)
            hover_col = (0.36, 0.86, 1.0, 0.55)
            accent = (0.25, 0.86, 1.0, 1.0)
        entry = _get_side_mesh(obj, uv)
        if entry is None:
            return
        mode = _uv_filter_mode(scene)
        visible = _visible_islands(entry, side, sess, mode)
        vp_key = (round(p0x, 2), round(p0y, 2), round(ax, 2), round(ay, 2))
        sel_list = [i for i in sel_list if 0 <= i < len(entry["islands"])]
        hover = -1
        if _tool_running():
            h = int(_TOOL["hover"].get(side, -1))
            if 0 <= h < len(entry["islands"]):
                hover = h
        # 过滤模式下仅隐藏被过滤掉的孤岛，选中/悬停高亮仍保留
        if visible is not None:
            sel_list = [i for i in sel_list if i in visible]
            if hover >= 0 and hover not in visible:
                hover = -1
        wire_batch, island_batches = _uv_panel_batches(
            entry, shader, vp_key, p0x, p0y, ax, ay, visible)
        gpu.state.blend_set('ALPHA')
        try:
            with suppress(Exception):
                gpu.state.line_width_set(1.0)
            _fill_rect(shader, 0.0, 0.0, reg_w, panel_h, (0.035, 0.042, 0.055, 0.90))
            top_line = [(0.0, panel_h, 0.0), (reg_w, panel_h, 0.0)]
            tlb = batch_for_shader(shader, 'LINES', {"pos": top_line})
            shader.bind()
            shader.uniform_float("color", (accent[0], accent[1], accent[2], 0.75))
            tlb.draw(shader)
            if wire_batch is not None:
                shader.bind()
                shader.uniform_float("color", (0.56, 0.62, 0.70, 0.55))
                wire_batch.draw(shader)
            if hover >= 0 and hover not in sel_list:
                _tb, eb = island_batches(hover)
                if eb is not None:
                    with suppress(Exception):
                        gpu.state.line_width_set(2.0)
                    shader.bind()
                    shader.uniform_float("color", hover_col)
                    eb.draw(shader)
            for sel in sel_list:
                tb, eb = island_batches(sel)
                if tb is not None:
                    shader.bind()
                    shader.uniform_float("color", fill)
                    tb.draw(shader)
                if eb is not None:
                    with suppress(Exception):
                        gpu.state.line_width_set(2.2)
                    shader.bind()
                    shader.uniform_float("color", edge)
                    eb.draw(shader)
            border = [(p0x, p0y, 0.0), (p0x + ax, p0y, 0.0),
                      (p0x + ax, p0y + ay, 0.0), (p0x, p0y + ay, 0.0),
                      (p0x, p0y, 0.0)]
            bb = batch_for_shader(shader, 'LINE_STRIP', {"pos": border})
            with suppress(Exception):
                gpu.state.line_width_set(1.0)
            shader.bind()
            shader.uniform_float("color", (0.36, 0.42, 0.50, 0.65))
            bb.draw(shader)
        finally:
            with suppress(Exception):
                gpu.state.line_width_set(1.0)
            with suppress(Exception):
                gpu.state.blend_set('NONE')
    except Exception:
        _log_draw_error("uv_panel")


# ---------------------------------------------------------------------------
# 算子公共辅助
# ---------------------------------------------------------------------------

def _session_ready(context, need_pair=True):
    scene = context.scene
    if scene is None:
        return None, None, "没有活动场景"
    sess = _load_session(scene)
    if sess is None:
        return None, None, "请先执行 ① 初始化叠合"
    if need_pair:
        si_list = _target_island_list(sess)
        ti = int(sess.get("tgt_island", -1))
        if not si_list or ti < 0:
            return None, None, "请先在左侧点选源 UV 孤岛、右侧点选目标 UV 孤岛"
    static = _get_static(scene, sess)
    if static is None:
        return None, None, "无法读取源/目标物体或 UV 层，请重新初始化"
    if need_pair:
        si_list = _target_island_list(sess)
        if not si_list or not all(0 <= i < len(static["src_islands"]) for i in si_list):
            return None, None, "目标孤岛无效，请在右侧重新点选"
        if not (0 <= int(sess.get("tgt_island", -1)) < len(static["tgt_islands"])):
            return None, None, "源孤岛无效，请在左侧重新点选"
    return sess, static, None


def _clear_interaction():
    _HUD["active"] = False
    _HUD["lines"] = []
    _PICK_STATE.update(active=False, stage=None, src_world=None, hover_world=None)


def _finish_modal(context):
    _clear_interaction()
    _redraw_all()


# ---------------------------------------------------------------------------
# 工作视图：左右分屏、局部视图隔离、线框显示、UV 孤岛选择
# ---------------------------------------------------------------------------

_SIDE_CACHE = {}
_WORKVIEW = {"left_ptr": None, "right_ptr": None, "uv_src_ptr": None, "uv_tgt_ptr": None}


def _reset_workview_map():
    for key in _WORKVIEW:
        _WORKVIEW[key] = None
_UVWORK_SNAPSHOT = None
_UVWORK_LAYOUT = None
_LAYOUT_BUILDING = False
_TOOL = {
    "instance": None,
    "running": False,
    "stop": False,
    "hover": {"src": -1, "tgt": -1},
}
_HUD_FONT = {"loaded": False, "id": 0}


def _hud_font():
    if not _HUD_FONT["loaded"]:
        _HUD_FONT["loaded"] = True
        for path in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\msyh.ttf",
                     r"C:\Windows\Fonts\simhei.ttf", r"C:\Windows\Fonts\simsun.ttc"):
            try:
                if os.path.exists(path):
                    fid = blf.load(path)
                    if fid is not None and fid >= 0:
                        _HUD_FONT["id"] = fid
                        break
            except Exception:
                pass
    return _HUD_FONT["id"]


def _tool_running():
    return _TOOL.get("instance") is not None and not bool(_TOOL.get("stop"))


def _request_stop_tool():
    if _TOOL.get("instance") is not None:
        _TOOL["stop"] = True


def _clear_session_caches():
    _STATIC_CACHE["key"] = None
    _STATIC_CACHE["data"] = None
    _REV_CACHE["rev"] = None
    _GPU_CACHE["batch_key"] = None
    _GPU_CACHE["batch"] = None


def _on_undo_redo(*_args):
    """撤销/重做后 Mesh 的 UV 数据与会话状态已变化，清理绘制缓存并重绘"""
    _clear_session_caches()
    _SIDE_CACHE.clear()
    _TOOL["hover"] = {"src": -1, "tgt": -1}
    _redraw_all()


def _invalidate_solution(sess, clear_anchors=False):
    """清空求解结果（可选连同锚点），并清理派生缓存"""
    sess["solved"] = False
    sess["stats"] = {}
    if clear_anchors:
        sess["auto_anchors"] = {}
        sess["auto_info"] = ""
        sess["manual_anchors"] = {}
        sess["manual_order"] = []
        _clear_session_caches()


def _get_side_mesh(obj, uv_name):
    """按物体 + UV 层缓存：孤岛划分、世界坐标 BVH、世界坐标顶点与面三角化"""
    if obj is None or obj.type != 'MESH' or not uv_name:
        return None
    me = obj.data
    if uv_name not in me.uv_layers:
        return None
    key = (obj.as_pointer(), uv_name, me.as_pointer(),
           len(me.vertices), len(me.polygons), len(me.loops))
    ent = _SIDE_CACHE.get(key)
    if ent is not None:
        return ent
    try:
        if len(me.uv_layers[uv_name].data) == 0:
            return None
    except Exception:
        return None
    core = _core()
    islands, f2i = core.uv_islands(me, uv_name)
    arr = core.mesh_arrays(me, uv_name)
    mw = obj.matrix_world
    wv = [tuple(mw @ Vector(v)) for v in arr["verts"]]
    ls, lt, lv = arr["ls"], arr["lt"], arr["lv"]
    polys = []
    tri_face = []
    tri_verts = []
    for p in range(len(me.polygons)):
        s = int(ls[p])
        n = int(lt[p])
        vi = [int(lv[s + k]) for k in range(n)]
        for k in range(1, n - 1):
            polys.append((vi[0], vi[k], vi[k + 1]))
            tri_face.append(p)
            tri_verts.append((vi[0], vi[k], vi[k + 1]))
    bvh = BVHTree.FromPolygons(wv, polys) if polys else None
    ent = dict(
        obj=obj, me=me, uv_name=uv_name, islands=islands, f2i=f2i,
        arr=arr, world_verts=wv, tri_face=tri_face, tri_verts=tri_verts,
        bvh=bvh, hl={}, batch={},
    )
    _SIDE_CACHE[key] = ent
    return ent


def _island_highlight(entry, isl):
    """返回孤岛的世界坐标三角面片坐标 + 边界线坐标 + 面数（带缓存）"""
    cached = entry["hl"].get(isl)
    if cached is not None:
        return cached
    islands = entry["islands"]
    if not (0 <= isl < len(islands)):
        res = ([], [], 0)
        entry["hl"][isl] = res
        return res
    faces = islands[isl]
    arr = entry["arr"]
    ls, lt, lv = arr["ls"], arr["lt"], arr["lv"]
    wv = entry["world_verts"]
    tris = []
    edge_count = {}
    for p in faces:
        s = int(ls[p])
        n = int(lt[p])
        vi = [int(lv[s + k]) for k in range(n)]
        for k in range(1, n - 1):
            tris.append(wv[vi[0]])
            tris.append(wv[vi[k]])
            tris.append(wv[vi[k + 1]])
        for k in range(n):
            a = vi[k]
            b = vi[(k + 1) % n]
            e = (a, b) if a < b else (b, a)
            edge_count[e] = edge_count.get(e, 0) + 1
    edges = []
    for (a, b), c in edge_count.items():
        if c == 1:
            edges.append(wv[a])
            edges.append(wv[b])
    res = (tris, edges, len(faces))
    entry["hl"][isl] = res
    return res


def _highlight_batches(entry, isl, shader):
    b = entry["batch"].get(isl)
    if b is not None:
        return b
    tris, edges, _n = _island_highlight(entry, isl)
    tb = batch_for_shader(shader, 'TRIS', {"pos": tris}) if tris else None
    eb = batch_for_shader(shader, 'LINES', {"pos": edges}) if edges else None
    b = (tb, eb)
    entry["batch"][isl] = b
    return b


def _world_ray(space, region, mx, my):
    r3d = getattr(space, "region_3d", None)
    if r3d is None or region is None:
        return None
    lx = mx - region.x
    ly = my - region.y
    try:
        origin = view3d_utils.region_2d_to_origin_3d(region, r3d, (lx, ly))
        vec = view3d_utils.region_2d_to_vector_3d(region, r3d, (lx, ly))
    except Exception:
        return None
    if origin is None or vec is None:
        return None
    d = Vector(vec)
    if d.length < 1e-12:
        return None
    return Vector(origin), d.normalized()


def _island_at_mouse(scene, space, region, side, mx, my):
    sess = _load_session(scene)
    if sess is None:
        return -1, None
    if region is not None and (my - region.y) < float(region.height) / 3.0:
        return -1, None
    # 左视图 = 源模型（参考 UV，存于内部 tgt_* 字段）；右视图 = 目标模型（被修改，存于内部 src_* 字段）
    if side == 'src':
        obj = bpy.data.objects.get(sess.get("tgt_obj", ""))
        uv = sess.get("tgt_uv")
    else:
        obj = bpy.data.objects.get(sess.get("src_obj", ""))
        uv = sess.get("src_uv")
    entry = _get_side_mesh(obj, uv)
    if entry is None or entry["bvh"] is None:
        return -1, entry
    ray = _world_ray(space, region, mx, my)
    if ray is None:
        return -1, entry
    origin, direction = ray
    bvh = entry["bvh"]
    for _ in range(16):
        loc, _nrm, idx, _dist = bvh.ray_cast(origin, direction)
        if idx is None:
            return -1, entry
        face = entry["tri_face"][int(idx)]
        isl = int(entry["f2i"].get(face, -1))
        if isl >= 0 and _island_visible(side, sess, scene, isl):
            return isl, entry
        origin = loc + direction * 1e-4
    return -1, entry


def _view_area_under_mouse(win, mx, my):
    """鼠标若位于左右工作 3D 视图的画布上，返回 (area, window_region, space, side)"""
    if win is None:
        return None
    target = None
    for area in win.screen.areas:
        if area.type != 'VIEW_3D' or area.width < 2 or area.height < 2:
            continue
        if area.x <= mx < area.x + area.width and area.y <= my < area.y + area.height:
            target = area
            break
    if target is None:
        return None
    win_region = None
    for r in target.regions:
        if r.width <= 1 or r.height <= 1:
            continue
        inside = (r.x <= mx < r.x + r.width and r.y <= my < r.y + r.height)
        if r.type in ('UI', 'TOOLS', 'HEADER', 'TOOL_HEADER', 'ASSET_SHELF',
                      'ASSET_SHELF_HEADER', 'NAVIGATION_BAR'):
            if inside:
                return None
        elif r.type == 'WINDOW' and inside:
            win_region = r
    if win_region is None:
        return None
    lp, rp = _work_area_ptrs(win)
    if lp is None or rp is None:
        return None
    if target.as_pointer() == lp:
        side = 'src'
    elif target.as_pointer() == rp:
        side = 'tgt'
    else:
        return None
    return target, win_region, target.spaces.active, side


def _work_area_ptrs(win):
    if win is None:
        return None, None
    lp = _WORKVIEW.get("left_ptr")
    rp = _WORKVIEW.get("right_ptr")
    if lp and rp and lp != rp:
        ptrs = {a.as_pointer() for a in win.screen.areas if a.type == 'VIEW_3D'}
        if lp in ptrs and rp in ptrs:
            return lp, rp
    vas = sorted([a for a in win.screen.areas
                  if a.type == 'VIEW_3D' and a.width > 2], key=lambda a: a.x)
    if len(vas) < 2:
        return None, None
    return vas[0].as_pointer(), vas[-1].as_pointer()


def _work_side_for_area(area):
    if area is None:
        return None
    try:
        for win in bpy.context.window_manager.windows:
            for a in win.screen.areas:
                if a.as_pointer() == area.as_pointer():
                    lp, rp = _work_area_ptrs(win)
                    if lp is None or rp is None:
                        return None
                    if area.as_pointer() == lp:
                        return 'src'
                    if area.as_pointer() == rp:
                        return 'tgt'
                    return None
    except Exception:
        pass
    return None


def _draw_area(context):
    area = getattr(context, "area", None)
    if area is not None:
        return area
    space = getattr(context, "space_data", None)
    win = getattr(context, "window", None) or _first_window()
    if space is None or win is None:
        return None
    sp_ptr = space.as_pointer()
    for a in win.screen.areas:
        if a.spaces.active is not None:
            try:
                if a.spaces.active.as_pointer() == sp_ptr:
                    return a
            except Exception:
                pass
    return None


def _frame_objects(area, objs, rot, persp):
    """按当前朝向把指定物体框紧到视图中央（正交/透视自适应）"""
    sp = area.spaces.active
    r3d = getattr(sp, "region_3d", None)
    if r3d is None:
        return False
    reg = next((r for r in area.regions if r.type == 'WINDOW'), None)
    if reg is None or reg.width < 2 or reg.height < 2:
        return False
    w = float(reg.width)
    h = float(reg.height)
    corners = []
    for obj in objs:
        if obj is None or obj.type != 'MESH':
            continue
        mw = obj.matrix_world
        try:
            bb = obj.bound_box
        except Exception:
            bb = None
        if not bb or len(bb) != 8:
            continue
        for c in bb:
            corners.append(mw @ Vector((c[0], c[1], c[2])))
    if not corners:
        return False
    center = Vector((0.0, 0.0, 0.0))
    for c in corners:
        center += c
    center /= len(corners)
    right = rot @ Vector((1.0, 0.0, 0.0))
    up = rot @ Vector((0.0, 1.0, 0.0))
    ex = max(abs((c - center).dot(right)) for c in corners) * 2.0
    ey = max(abs((c - center).dot(up)) for c in corners) * 2.0
    ex = max(ex, 1e-4)
    ey = max(ey, 1e-4)
    aspect = w / max(h, 1.0)
    k = 0.72 if persp == 'PERSP' else 1.44
    fill = 0.80
    if aspect >= 1.0:
        need = max(ex, ey * aspect) / (fill * k)
    else:
        need = max(ey, ex / aspect) / (fill * k)
    dist = max(need, 0.03)
    r3d.view_rotation = rot
    r3d.view_perspective = persp
    r3d.view_location = center
    r3d.view_distance = dist
    return True


def _apply_workview_layout(win):
    """把左视图聚焦源物体、右视图聚焦目标物体（保持各自当前朝向）"""
    if win is None:
        return False
    sess = _load_session(win.scene)
    if sess is None:
        return False
    lp, rp = _work_area_ptrs(win)
    by_ptr = {a.as_pointer(): a for a in win.screen.areas
              if a.type == 'VIEW_3D' and a.width > 2 and a.height > 2}
    if lp in by_ptr and rp in by_ptr:
        left, right = by_ptr[lp], by_ptr[rp]
    else:
        vas = sorted([a for a in win.screen.areas
                      if a.type == 'VIEW_3D' and a.width > 2 and a.height > 2], key=lambda a: a.x)
        if len(vas) < 2:
            return False
        left, right = vas[0], vas[-1]
    # 左视图 = 源模型（参考，内部 tgt_obj）；右视图 = 目标模型（被修改，内部 src_obj）
    ref_src = bpy.data.objects.get(sess.get("tgt_obj", ""))
    edit_tgt = bpy.data.objects.get(sess.get("src_obj", ""))
    if ref_src is None or edit_tgt is None:
        return False
    ok_l = ok_r = False
    for a, obj in ((left, ref_src), (right, edit_tgt)):
        r3d = getattr(a.spaces.active, "region_3d", None)
        if r3d is None:
            continue
        rot = r3d.view_rotation.copy()
        persp = r3d.view_perspective
        if persp not in ('ORTHO', 'PERSP'):
            persp = 'ORTHO'
        ok = _frame_objects(a, [obj], rot, persp)
        if a is left:
            ok_l = ok
        else:
            ok_r = ok
    for a in (left, right):
        for r in a.regions:
            if r.type == 'UI' and r.width > 1:
                with suppress(Exception):
                    r.active_panel_category = 'XQFA'
    for a in (left, right):
        with suppress(Exception):
            a.tag_redraw()
    for ptr in (_WORKVIEW.get("uv_src_ptr"), _WORKVIEW.get("uv_tgt_ptr")):
        if not ptr:
            continue
        for a in win.screen.areas:
            if a.as_pointer() == ptr:
                with suppress(Exception):
                    a.tag_redraw()
    return ok_l and ok_r


_VIEW_UI_OVERLAY_ATTRS = (
    "show_overlays", "show_floor", "show_axis_x", "show_axis_y",
    "show_extras", "show_cursor", "show_relationship_lines",
    "show_text", "show_stats", "show_outline_selected",
)


def _capture_view_ui(area):
    """记录单个 3D 视图当前的叠加层与侧栏显示状态，退出工作视图时还原"""
    data = {"overlay": {}}
    sp = area.spaces.active
    ov = getattr(sp, "overlay", None)
    if ov is not None:
        for attr in _VIEW_UI_OVERLAY_ATTRS:
            if hasattr(ov, attr):
                with suppress(Exception):
                    data["overlay"][attr] = bool(getattr(ov, attr))
    with suppress(Exception):
        data["show_region_ui"] = bool(sp.show_region_ui)
    return data


def _apply_view_ui(area, data):
    """把记录下来的叠加层与侧栏显示状态还原到 3D 视图"""
    if area is None or not data:
        return
    sp = area.spaces.active
    ov = getattr(sp, "overlay", None)
    overlay = data.get("overlay") or {}
    if ov is not None:
        for attr, val in overlay.items():
            if attr in _VIEW_UI_OVERLAY_ATTRS and hasattr(ov, attr):
                with suppress(Exception):
                    setattr(ov, attr, bool(val))
    if "show_region_ui" in data:
        with suppress(Exception):
            sp.show_region_ui = bool(data["show_region_ui"])
    with suppress(Exception):
        area.tag_redraw()


def _snapshot_workview_ui(win):
    """捕获进入工作视图前各 3D 视图的显示状态（左/右各一份）"""
    vas = sorted([a for a in win.screen.areas if a.type == 'VIEW_3D'], key=lambda a: a.x)
    if not vas:
        return {}
    left = _capture_view_ui(vas[0])
    right = _capture_view_ui(vas[-1]) if len(vas) >= 2 else left
    return {"left": left, "right": right}


def _deferred_restore_workview_ui(win_ptr, snap):
    """退出工作视图后延迟一帧还原叠加层，避免在区域关闭的同一算子内改动界面状态"""
    win = _find_window(win_ptr)
    if win is None or not snap:
        return None
    try:
        sess = _load_session(win.scene)
        if sess is not None and sess.get("workview_active"):
            return None
        vas = sorted([a for a in win.screen.areas
                      if a.type == 'VIEW_3D' and a.width > 2 and a.height > 2], key=lambda a: a.x)
        if vas:
            if len(vas) >= 2:
                _apply_view_ui(vas[0], snap.get("left"))
                _apply_view_ui(vas[-1], snap.get("right"))
            else:
                _apply_view_ui(vas[0], snap.get("left") or snap.get("right"))
            _redraw_all()
    except Exception:
        traceback.print_exc()
    return None


def _setup_work_space(area, side):
    sp = area.spaces.active
    if getattr(sp, "type", "") != 'VIEW_3D':
        return
    _set_if_has(sp, "show_region_ui", side == 'tgt')
    ov = getattr(sp, "overlay", None)
    if ov is not None:
        for attr in ("show_floor", "show_axis_x", "show_axis_y", "show_extras", "show_cursor",
                     "show_relationship_lines", "show_text", "show_stats", "show_outline_selected"):
            _set_if_has(ov, attr, False)
    for r in area.regions:
        if r.type == 'UI':
            with suppress(Exception):
                r.active_panel_category = 'XQFA'


def _deferred_workview_enter(win_ptr, attempt=0):
    win = _find_window(win_ptr)
    if win is None:
        return None
    ok = _apply_workview_layout(win)
    if not ok and attempt < 10:
        _defer(_deferred_workview_enter, win_ptr, attempt + 1, interval=0.12)
        return None
    _start_tool(win)
    return None


def _start_tool(win):
    if _TOOL.get("instance") is not None:
        if _TOOL.get("stop"):
            _TOOL["stop"] = False
        return True
    if win is None:
        return False
    scene = getattr(win, "scene", None)
    if scene is None:
        return False
    sess = _load_session(scene)
    if sess is None or not sess.get("workview_active"):
        return False
    area, reg = _view_window_region(win)
    try:
        with _override_win(win, area, reg):
            res = bpy.ops.xqfa.uv_align_island_tool('INVOKE_DEFAULT')
        return 'RUNNING_MODAL' in res
    except Exception:
        traceback.print_exc()
        return False


def _restore_isolated_objects(scene, sess):
    if scene is None or sess is None:
        return
    for name in list(sess.get("hidden_others", []) or []):
        o = bpy.data.objects.get(name)
        if o is not None:
            with suppress(Exception):
                o.hide_set(False)
    sess["hidden_others"] = []


def _main_area_candidates(win, left, right, above=None, include_views=False):
    """主区 x 范围内的候选项：可选限定在 top 视图下方（above）或要求 y>=20"""
    res = []
    for a in win.screen.areas:
        if a.width < 120 or a.height < 80:
            continue
        if not include_views and a.type == 'VIEW_3D':
            continue
        if a.x < left - 4 or a.x + a.width > right + 8:
            continue
        if above is not None and a.y + a.height > above + 8:
            continue
        if above is None and a.y < 20:
            continue
        res.append(a)
    res.sort(key=lambda a: a.x)
    return res


def _find_bottom_areas(win, top_views=None, include_views=False):
    """找到主 3D 视图正下方、位于同一主区域内的面板（通常左下 Image Editor + 右下 Node Editor）"""
    if win is None:
        return []
    if not top_views:
        top_views = _visible_main_views(win)
    if not top_views:
        return []
    return _main_area_candidates(
        win, min(a.x for a in top_views), max(a.x + a.width for a in top_views),
        above=min(a.y for a in top_views), include_views=include_views)


def _capture_bottom_ui(area):
    """记录底部面板的编辑器类型与显示状态，退出工作视图时恢复"""
    data = {"type": area.type}
    sp = getattr(area.spaces, "active", None)
    if sp is None:
        return data
    data.update({k: bool(getattr(sp, k, False)) for k in _REGION_ATTRS})
    if area.type == 'IMAGE_EDITOR':
        data.update({
            "mode": str(sp.mode),
            "image": sp.image,
            "image_name": sp.image.name if sp.image is not None else "",
            "use_image_pin": bool(getattr(sp, "use_image_pin", False)),
            "show_gizmo": bool(getattr(sp, "show_gizmo", False)),
            "zoom_percentage": float(getattr(sp, "zoom_percentage", 1.0)),
        })
    elif area.type == 'NODE_EDITOR':
        data.update({
            "node_tree": getattr(sp, "node_tree", None),
            "tree_type": str(getattr(sp, "tree_type", "")),
            "shader_type": str(getattr(sp, "shader_type", "")),
            "pin": bool(getattr(sp, "pin", False)),
        })
    return data


def _snapshot_bottom_ui(areas):
    return [{"x": int(a.x), "width": int(a.width), "data": _capture_bottom_ui(a)} for a in areas]


def _configure_uv_work_area(area):
    """把底部面板临时变成无图片的空白 UV 观察区（实际 UV 由插件自绘）"""
    if area is None:
        return False
    try:
        if area.type != 'IMAGE_EDITOR':
            area.type = 'IMAGE_EDITOR'
        sp = area.spaces.active
        sp.mode = 'VIEW'
        sp.image = None
        for attr, val in (
            ("use_image_pin", False), ("show_region_ui", False),
            ("show_region_toolbar", False), ("show_region_tool_header", False),
            ("show_region_asset_shelf", False), ("show_region_header", True),
            ("show_gizmo", False),
        ):
            _set_if_has(sp, attr, val)
        with suppress(Exception):
            area.tag_redraw()
        return True
    except Exception:
        traceback.print_exc()
        return False


def _apply_bottom_ui(area, data):
    """把单条底部面板快照应用到指定 area（恢复类型与显示状态）"""
    if area is None:
        return
    data = data or {}
    typ = data.get("type")
    try:
        if typ == 'NODE_EDITOR':
            if area.type != 'NODE_EDITOR':
                area.type = 'NODE_EDITOR'
            sp = area.spaces.active
            for key, cast in (("tree_type", str), ("shader_type", str),
                              ("node_tree", None), ("pin", bool)):
                if key in data and data[key] is not None:
                    _set_if_has(sp, key, data[key], cast)
            _copy_flag_attrs(sp, data, _REGION_ATTRS)
        elif typ == 'IMAGE_EDITOR':
            if area.type != 'IMAGE_EDITOR':
                area.type = 'IMAGE_EDITOR'
            sp = area.spaces.active
            img = data.get("image")
            if img is None and data.get("image_name"):
                img = bpy.data.images.get(data.get("image_name"))
            with suppress(Exception):
                sp.mode = data.get("mode", 'UV')
            with suppress(Exception):
                sp.image = img
            _copy_flag_attrs(sp, data, ("use_image_pin", "show_gizmo") + _REGION_ATTRS)
            if "zoom_percentage" in data:
                with suppress(Exception):
                    sp.zoom_percentage = float(data["zoom_percentage"])
        else:
            if area.type != typ:
                area.type = typ
            _copy_flag_attrs(area.spaces.active, data, ("show_region_ui",))
        with suppress(Exception):
            area.tag_redraw()
    except Exception:
        traceback.print_exc()


def _restore_bottom_ui_ordered(win, areas):
    """按 x 顺序把快照恢复到新生成的底部 area（左→IMAGE 快照，右→NODE 快照）"""
    global _UVWORK_SNAPSHOT
    snap = _UVWORK_SNAPSHOT
    _UVWORK_SNAPSHOT = None
    if win is None or not snap or not areas:
        return
    items = sorted(snap, key=lambda it: it.get("x", 0))
    ordered = sorted(areas, key=lambda a: a.x)
    for i, area in enumerate(ordered):
        data = items[i].get("data") if i < len(items) else {}
        _apply_bottom_ui(area, data)


def _set_area_localview(win, area, objs=None, enable=True):
    """在单个 3D 视图中进入/退出局部视图；进入时只选中给定物体，使其只显示这些物体"""
    if win is None or area is None:
        return False
    sp = area.spaces.active
    reg = next((r for r in area.regions if r.type == 'WINDOW'), None)
    if reg is None:
        return False
    try:
        with _override_win(win, area, reg):
            if not enable:
                if getattr(sp, "local_view", None) is not None:
                    bpy.ops.view3d.localview()
            else:
                vl = win.view_layer
                for o in vl.objects:
                    with suppress(Exception):
                        o.select_set(False)
                for o in (objs or []):
                    try:
                        if o.hide_get():
                            o.hide_set(False)
                        o.hide_viewport = False
                        o.select_set(True)
                    except Exception:
                        pass
                if objs:
                    with suppress(Exception):
                        vl.objects.active = objs[0]
                if getattr(sp, "local_view", None) is None:
                    bpy.ops.view3d.localview()
        return (getattr(area.spaces.active, "local_view", None) is not None) == bool(enable)
    except Exception:
        traceback.print_exc()
        return False


def _workview_local_isolate(win, left, right, src, tgt):
    """左右视图分别进入局部视图：左只显示源模型（内部 tgt），右只显示目标模型（内部 src）"""
    if win is None or left is None or right is None or left is right:
        return False
    ok = True
    for a in (left, right):
        ok = _set_area_localview(win, a, enable=False) and ok
    ok_l = _set_area_localview(win, left, objs=[tgt], enable=True)
    ok_r = _set_area_localview(win, right, objs=[src], enable=True)
    return ok and ok_l and ok_r


def _restore_work_selection(win, src, tgt):
    """恢复选择：源/目标都选中，活动物体为目标模型（内部 src）"""
    try:
        vl = win.view_layer
        for o in vl.objects:
            with suppress(Exception):
                o.select_set(False)
        for o in (tgt, src):
            if o is not None:
                with suppress(Exception):
                    o.select_set(True)
        if src is not None:
            with suppress(Exception):
                vl.objects.active = src
    except Exception:
        traceback.print_exc()


def _area_window_region(area):
    return next((r for r in area.regions if r.type == 'WINDOW'), None)


def _visible_main_views(win):
    return [a for a in win.screen.areas
            if a.type == 'VIEW_3D' and a.width > 2 and a.height > 2]


def _main_x_bounds(win):
    views = _visible_main_views(win)
    if not views:
        return None
    return min(a.x for a in views), max(a.x + a.width for a in views)


def _work_columns(win):
    """识别左右两列工作 3D 视图（UV 由插件绘制在各自 3D 视口正下方 1/3）"""
    views = sorted(_visible_main_views(win), key=lambda a: a.x)
    if len(views) < 2:
        return None
    return {"left3d": views[0], "right3d": views[-1]}


def _join_area_into(win, src, tgt):
    """合并两个相邻区域：src 保留并扩张，tgt 被吸收（实测 area_join 保留 source）。坐标用窗口像素中心。"""
    if src is None or tgt is None or src is tgt:
        return False
    reg = _area_window_region(src)
    if reg is None:
        return False
    sc = (int(src.x + src.width // 2), int(src.y + src.height // 2))
    tc = (int(tgt.x + tgt.width // 2), int(tgt.y + tgt.height // 2))
    try:
        with _override_win(win, src, reg):
            res = bpy.ops.screen.area_join(source_xy=sc, target_xy=tc)
        return 'FINISHED' in res
    except Exception:
        traceback.print_exc()
        return False


def _split_area(win, area, direction, factor):
    reg = _area_window_region(area)
    if reg is None:
        return False
    try:
        with _override_win(win, area, reg):
            res = bpy.ops.screen.area_split(direction=direction, factor=float(factor))
        return 'FINISHED' in res
    except Exception:
        traceback.print_exc()
        return False


def _capture_workview_layout(win):
    """从原始布局（单 3D + 底部双面板）提取竖向/横向拆分比例"""
    views = sorted(_visible_main_views(win), key=lambda a: a.x)
    bottom = _find_bottom_areas(win, views)
    if len(views) != 1 or len(bottom) < 2:
        return None
    main = views[0]
    b0, b1 = bottom[0], bottom[-1]
    main_left = min(main.x, b0.x)
    main_right = max(main.x + main.width, b1.x + b1.width)
    main_w = float(main_right - main_left)
    if main_w <= 100.0:
        return None
    col_factor = max(0.2, min(0.8, float(b0.width) / main_w))
    bottom_h = float(max(b0.y + b0.height, b1.y + b1.height) - min(b0.y, b1.y))
    total_h = float(max(main.y + main.height, b0.y + b0.height, b1.y + b1.height)
                    - min(main.y, b0.y, b1.y))
    if total_h <= 100.0:
        return None
    h_factor = max(0.2, min(0.8, bottom_h / total_h))
    return {"col_factor": col_factor, "h_factor": h_factor}


def _apply_workview_columns(win, cols, sess):
    """左右两列就位后：配置空间/局部视图/缓存，并延迟启动工具"""
    global _LAYOUT_BUILDING
    left, right = cols["left3d"], cols["right3d"]
    _WORKVIEW["left_ptr"] = left.as_pointer()
    _WORKVIEW["right_ptr"] = right.as_pointer()
    _WORKVIEW["uv_src_ptr"] = None
    _WORKVIEW["uv_tgt_ptr"] = None
    _setup_work_space(left, 'src')
    _setup_work_space(right, 'tgt')
    with suppress(Exception):
        win.scene.active_xbone_subpanels[SUBPANEL_INDEX['UVMap']] = True
    src = bpy.data.objects.get(sess.get("src_obj", ""))
    tgt = bpy.data.objects.get(sess.get("tgt_obj", ""))
    _workview_local_isolate(win, left, right, src, tgt)
    _restore_work_selection(win, src, tgt)
    try:
        _get_side_mesh(src, sess.get("src_uv"))
        _get_side_mesh(tgt, sess.get("tgt_uv"))
    except Exception:
        traceback.print_exc()
    _update_filter_masks(win.scene)
    _redraw_all()
    _defer(_deferred_workview_enter, win.as_pointer(), interval=0.15)
    _LAYOUT_BUILDING = False


def _enter_layout_phase(win_ptr, phase, attempt=0):
    """分步重建「左右两列」工作视图拓扑（UV 绘制在各自 3D 视口下方 1/3）。"""
    global _LAYOUT_BUILDING
    win = _find_window(win_ptr)
    layout = _UVWORK_LAYOUT
    if win is None or layout is None:
        _LAYOUT_BUILDING = False
        return None

    def retry(next_phase, a=0):
        if not _defer(_enter_layout_phase, win_ptr, next_phase, a):
            _LAYOUT_BUILDING = False

    try:
        if attempt > 20:
            _LAYOUT_BUILDING = False
            return None
        if phase == 0:
            views = _visible_main_views(win)
            cols = _work_columns(win) if len(views) >= 2 else None
            if cols is not None:
                sess = _load_session(win.scene)
                if sess is not None:
                    sess["workview_active"] = True
                    _save_session(win.scene, sess)
                    _apply_workview_columns(win, cols, sess)
                return None
            bottom = _find_bottom_areas(win, views)
            if len(bottom) >= 2:
                _join_area_into(win, bottom[0], bottom[-1])
                retry(1)
            elif len(views) == 1:
                retry(1)
            else:
                retry(0, attempt + 1)
        elif phase == 1:
            views = _visible_main_views(win)
            if len(views) != 1:
                retry(1, attempt + 1)
                return None
            bottom = _find_bottom_areas(win, views)
            if len(bottom) == 1:
                # area_join 保留 source、吸收 target：以 3D 为 source，吸收底部，得到整块主区 3D
                _join_area_into(win, views[0], bottom[0])
                retry(2)
            else:
                retry(1, attempt + 1)
        elif phase == 2:
            views = _visible_main_views(win)
            if len(views) != 1:
                retry(2, attempt + 1)
                return None
            _split_area(win, views[0], 'VERTICAL', layout["col_factor"])
            retry(3)
        elif phase == 3:
            cols = _work_columns(win)
            if cols is None:
                retry(3, attempt + 1)
                return None
            sess = _load_session(win.scene)
            if sess is None:
                _LAYOUT_BUILDING = False
                return None
            sess["workview_active"] = True
            _save_session(win.scene, sess)
            _apply_workview_columns(win, cols, sess)
    except Exception:
        traceback.print_exc()
        _LAYOUT_BUILDING = False
    return None


def _enter_work_view(context, sess):
    """把工作区重建为「左右两列」：左源 3D、右目标 3D，各自下方 1/3 自绘 UV"""
    win = _get_window(context)
    scene = getattr(context, "scene", None) or (win.scene if win is not None else None)
    if win is None or scene is None:
        return False, "没有可用窗口或场景"
    _request_stop_tool()
    _exit_edit_mode(win)
    src = bpy.data.objects.get(sess.get("src_obj", ""))
    tgt = bpy.data.objects.get(sess.get("tgt_obj", ""))
    if src is None or tgt is None:
        return False, "源或目标物体不存在，请重新初始化"
    for o in (src, tgt):
        try:
            if o.hide_get():
                o.hide_set(False)
            o.hide_viewport = False
        except Exception:
            pass
    global _UVWORK_SNAPSHOT, _UVWORK_LAYOUT, _LAYOUT_BUILDING
    views = _visible_main_views(win)
    if not views:
        return False, "当前窗口没有 3D 视图，请切换到含 3D 视图的工作区"
    if not sess.get("ui_snapshot"):
        sess["ui_snapshot"] = _snapshot_workview_ui(win)
    cols = _work_columns(win) if len(views) >= 2 else None
    if cols is not None:
        # 已是左右工作视图拓扑，直接复用
        sess["workview_active"] = True
        _save_session(scene, sess)
        _apply_workview_columns(win, cols, sess)
        return True, ""
    if _UVWORK_LAYOUT is None:
        layout = _capture_workview_layout(win)
        bottom = _find_bottom_areas(win, views)
        if layout is None or len(bottom) < 2:
            return False, "无法识别底部面板布局，需单 3D 视图 + 底部 Image/Node 双面板"
        _UVWORK_LAYOUT = layout
        _UVWORK_SNAPSHOT = _snapshot_bottom_ui(bottom)
    _LAYOUT_BUILDING = True
    if not _defer(_enter_layout_phase, win.as_pointer(), 0, interval=0.0):
        _LAYOUT_BUILDING = False
    sess["workview_active"] = True
    _save_session(scene, sess)
    return True, ""


# ---------------------------------------------------------------------------
# 工作视图绘制：孤岛高亮 + HUD + 悬浮求解按钮
# ---------------------------------------------------------------------------

def _fill_rect(shader, x, y, w, h, color):
    verts = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
    batch = batch_for_shader(shader, 'TRIS', {"pos": verts}, indices=[(0, 1, 2), (0, 2, 3)])
    shader.bind()
    shader.uniform_float("color", color)
    batch.draw(shader)


def _draw_work_highlight(scene, side):
    sess = _load_session(scene)
    if sess is None:
        return
    if side == 'src':
        # 左视图：源模型（参考 UV，内部 tgt_* 字段）
        obj = bpy.data.objects.get(sess.get("tgt_obj", ""))
        uv = sess.get("tgt_uv")
        sel_list = [int(sess.get("tgt_island", -1))]
        fill = (1.0, 0.52, 0.10, 0.30)
        edge = (1.0, 0.66, 0.16, 1.0)
        hfill = (1.0, 0.64, 0.22, 0.15)
        hedge = (1.0, 0.74, 0.30, 0.55)
    else:
        # 右视图：目标模型（活动物体，其活动 UV 将被直接修改，内部 src_* 字段）
        obj = bpy.data.objects.get(sess.get("src_obj", ""))
        uv = sess.get("src_uv")
        sel_list = _target_island_list(sess)
        fill = (0.05, 0.72, 1.0, 0.28)
        edge = (0.20, 0.86, 1.0, 1.0)
        hfill = (0.25, 0.82, 1.0, 0.15)
        hedge = (0.36, 0.86, 1.0, 0.55)
    entry = _get_side_mesh(obj, uv)
    if entry is None:
        return
    sel_list = [i for i in sel_list if 0 <= i < len(entry["islands"])]
    sel_list = [i for i in sel_list if _island_visible(side, sess, scene, i)]
    hover = -1
    if _tool_running():
        hover = int(_TOOL["hover"].get(side, -1))
        if not (0 <= hover < len(entry["islands"])):
            hover = -1
    if not _island_visible(side, sess, scene, hover):
        hover = -1
    shader = _get_shader()
    gpu.state.blend_set('ALPHA')
    gpu.state.depth_test_set('NONE')
    try:
        with suppress(Exception):
            gpu.state.line_width_set(2.0)
        if hover >= 0 and hover not in sel_list:
            tb, eb = _highlight_batches(entry, hover, shader)
            if tb is not None:
                shader.bind()
                shader.uniform_float("color", hfill)
                tb.draw(shader)
            if eb is not None:
                shader.bind()
                shader.uniform_float("color", hedge)
                eb.draw(shader)
        for sel in sel_list:
            tb, eb = _highlight_batches(entry, sel, shader)
            if tb is not None:
                shader.bind()
                shader.uniform_float("color", fill)
                tb.draw(shader)
            if eb is not None:
                shader.bind()
                shader.uniform_float("color", edge)
                eb.draw(shader)
    finally:
        with suppress(Exception):
            gpu.state.line_width_set(1.0)
        try:
            gpu.state.depth_test_set('LESS_EQUAL')
            gpu.state.blend_set('NONE')
        except Exception:
            pass


def _draw_work_hud(context, area, side, region, space, shader):
    scene = getattr(context, "scene", None)
    if scene is None or region is None:
        return
    sess = _load_session(scene)
    if sess is None:
        return
    font = _hud_font()
    is_src = (side == 'src')
    accent = (1.0, 0.66, 0.20, 1.0) if is_src else (0.25, 0.86, 1.0, 1.0)
    name = sess.get("tgt_obj", "") if is_src else sess.get("src_obj", "")
    title = "源模型" if is_src else "目标模型"
    pad = 9.0
    blf.size(font, 16)
    dim = blf.dimensions(font, title)
    box_w = float(dim[0]) + pad * 2.0 + 6.0
    box_h = 16.0 + pad * 2.0
    left_inset = 0.0
    top_inset = 0.0
    try:
        win_top = region.y + region.height
        win_bottom = region.y
        for r in area.regions:
            if r is region or r.width <= 1 or r.height <= 1:
                continue
            if r.type == 'TOOLS' and r.y < win_top and (r.y + r.height) > win_bottom:
                left_inset = max(left_inset, float(r.x + r.width - region.x))
            elif r.type in ('HEADER', 'TOOL_HEADER'):
                top_inset = max(top_inset, float(win_top - r.y))
    except Exception:
        pass
    x0 = max(12.0, left_inset + 10.0)
    y_top = float(region.height) - top_inset - 10.0
    _fill_rect(shader, x0, y_top - box_h, box_w, box_h, (0.045, 0.055, 0.07, 0.74))
    _fill_rect(shader, x0, y_top - box_h, 3.0, box_h, accent)
    blf.size(font, 16)
    blf.color(font, accent[0], accent[1], accent[2], accent[3])
    blf.position(font, x0 + pad + 5.0, y_top - pad - 16.0, 0)
    blf.draw(font, title)


# ---------------------------------------------------------------------------
# ① 初始化叠合
# ---------------------------------------------------------------------------

class XQFA_OT_UVAlignInit(bpy.types.Operator):
    bl_idname = "xqfa.uv_align_init"
    bl_label = "确认并进入工作视图"
    bl_description = "按当前恰好选中的 2 个网格物体初始化（非活动=源模型参考其活动 UV，活动=目标模型直接修改其活动 UV），并把 3D 视图拆分为左（源）右（目标）两个局部视图（保持物体模式与工程着色设置）"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        core = _core()
        win = _get_window(context)
        sel = _selected_objects_global(context)
        active = context.view_layer.objects.active
        if len(sel) != 2 or any(o.type != 'MESH' for o in sel):
            self.report({'WARNING'}, "请恰好选择 2 个网格物体：另一个（非活动）作为源模型，活动物体作为目标模型")
            return {'CANCELLED'}
        if active is None or active not in sel:
            self.report({'WARNING'}, "需要有一个活动网格物体（活动物体 = 目标模型）")
            return {'CANCELLED'}
        # 用户语义：非活动选中物体 = 源模型（参考 UV）；活动物体 = 目标模型（其活动 UV 被直接修改）
        user_source = next(o for o in sel if o is not active)
        user_target = active
        source_uvl = user_source.data.uv_layers.active
        target_uvl = user_target.data.uv_layers.active
        if source_uvl is None:
            self.report({'WARNING'}, "源模型（%s）没有活动 UV 层" % user_source.name)
            return {'CANCELLED'}
        if target_uvl is None:
            self.report({'WARNING'}, "目标模型（%s）没有活动 UV 层" % user_target.name)
            return {'CANCELLED'}
        tgt_uv = source_uvl.name   # 内部 tgt_*：源模型活动 UV（参考形状，不改）
        src_uv = target_uvl.name   # 内部 src_*：目标模型活动 UV（求解后直接原位写入）

        # 内部算法角色：src_* = 被求解写入的网格（目标/活动物体），tgt_* = 提供 UV 形状参考的网格（源物体）
        src = user_target
        tgt = user_source
        work_uv = src_uv
        fm = src.data
        cm = tgt.data
        old_sess = _load_session(scene)
        ui_snapshot = dict(old_sess.get("ui_snapshot") or {}) if old_sess else {}
        if old_sess is not None:
            _restore_isolated_objects(scene, old_sess)
        _cleanup_filter_masks_all()
        _request_stop_tool()
        if win is not None:
            _exit_edit_mode(win)

        src_islands, _sf2i = core.uv_islands(fm, src_uv)
        tgt_islands, _tf2i = core.uv_islands(cm, tgt_uv)
        if not src_islands or not tgt_islands:
            self.report({'WARNING'}, "源或目标的活动 UV 层没有可用的 UV 孤岛")
            return {'CANCELLED'}

        arr_src = core.mesh_arrays(fm, src_uv)
        arr_tgt = core.mesh_arrays(cm, tgt_uv)
        sv = arr_src["verts"]
        tv = arr_tgt["verts"]
        sc3 = (sv.min(0) + sv.max(0)) / 2.0
        se3 = np.maximum(sv.max(0) - sv.min(0), 1e-9)
        tc3 = (tv.min(0) + tv.max(0)) / 2.0
        te3 = np.maximum(tv.max(0) - tv.min(0), 1e-9)
        scale = te3 / se3
        offset = tc3 - sc3 * scale

        sess = dict(
            version=3,
            src_obj=src.name, src_uv=src_uv,
            tgt_obj=tgt.name, tgt_uv=tgt_uv,
            work_uv=work_uv,
            src_island=-1, src_islands=[], tgt_island=-1,
            src_island_count=len(src_islands), tgt_island_count=len(tgt_islands),
            src_faces=0, tgt_faces=0,
            scale=[float(x) for x in scale],
            offset=[float(x) for x in offset],
            auto_anchors={}, auto_info="",
            manual_anchors={}, manual_order=[],
            solved=False, stats={},
            processed_src=[], processed_tgt=[],
            workview_split=bool(old_sess.get("workview_split", False)) if old_sess else False,
            workview_active=False,
            ui_snapshot=ui_snapshot,
            rev=0,
        )
        _clear_interaction()
        _clear_session_caches()
        _SIDE_CACHE.clear()
        _TOOL["hover"] = {"src": -1, "tgt": -1}
        _save_session(scene, sess)
        ok, msg = _enter_work_view(context, sess)
        if not ok:
            _redraw_all()
            self.report({'WARNING'}, "[UV对齐] 初始化完成，但进入工作视图失败：%s" % msg)
            return {'FINISHED'}
        if msg:
            self.report({'WARNING'}, "[UV对齐] 已进入工作视图，但%s" % msg)
        else:
            self.report({'INFO'}, "[UV对齐] 已进入工作视图：左=源模型 %s（UV %s），右=目标模型 %s（UV %s，将被直接修改）" % (
                user_source.name, tgt_uv, user_target.name, src_uv))
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# ② 孤岛配对（3D 点击源/目标面）
# ---------------------------------------------------------------------------

class XQFA_OT_UVAlignPair(bpy.types.Operator):
    bl_idname = "xqfa.uv_align_pair"
    bl_label = "② 孤岛配对"
    bl_description = "在 3D 视图依次点击源网格、目标叠合网格上的面，把两面所在的 UV 孤岛配为一对（右键/Esc 取消）"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _load_session(context.scene) is not None

    def invoke(self, context, event):
        with _EditModeGuard(_get_window(context), context.scene):
            sess, static, err = _session_ready(context, need_pair=False)
        if err:
            self.report({'WARNING'}, err)
            return {'CANCELLED'}
        self.window = context.window
        self.static = static
        self.stage = 'SRC'
        self.src_island = None
        self.tgt_island = None
        _PICK_STATE.update(active=True, stage='SRC', src_world=None, hover_world=None)
        _HUD.update(active=True, lines=[
            "孤岛配对 1/2：左键点击【源】网格上的面（右键/Esc 取消）",
            "把鼠标移到 3D 视图即可开始拾取",
        ])
        context.window_manager.modal_handler_add(self)
        _redraw_all()
        return {'RUNNING_MODAL'}

    def _hover(self, context, event):
        ray = _ray_from_mouse(self.static, self.window, event.mouse_x, event.mouse_y)
        if ray is None:
            return
        origin, direction = ray
        kind = 'src_full' if self.stage == 'SRC' else 'tgt_full'
        bvh, tri_face, _tri_verts, _tri_uvs = _get_bvh(self.static, kind)
        hit = _raycast(bvh, origin, direction)
        if hit is None:
            _PICK_STATE["hover_world"] = None
            return
        loc, idx = hit
        face = tri_face[idx]
        if self.stage == 'SRC':
            isl = self.static["src_f2i"].get(face, -1)
            label = "源孤岛 SRC%03d（%d 面）" % (isl, len(self.static["src_islands"][isl]) if isl >= 0 else 0)
        else:
            isl = self.static["tgt_f2i"].get(face, -1)
            label = "目标孤岛 TGT%03d（%d 面）" % (isl, len(self.static["tgt_islands"][isl]) if isl >= 0 else 0)
        _PICK_STATE["hover_world"] = tuple(self.static["M_cw"] @ loc)
        prefix = "孤岛配对 1/2：左键点击【源】网格上的面（右键/Esc 取消）" if self.stage == 'SRC' else (
            "孤岛配对 2/2：左键点击【目标叠合网格】上的对应面（当前源 SRC%03d）" % self.src_island)
        _HUD["lines"] = [prefix, "鼠标处：" + label]
        _redraw_all()

    def _click(self, context, event):
        ray = _ray_from_mouse(self.static, self.window, event.mouse_x, event.mouse_y)
        if ray is None:
            return False
        origin, direction = ray
        if self.stage == 'SRC':
            bvh, tri_face, _tv, _tu = _get_bvh(self.static, 'src_full')
            hit = _raycast(bvh, origin, direction)
            if hit is None:
                self.report({'WARNING'}, "未命中源网格表面，请点击源网格")
                return False
            face = tri_face[hit[1]]
            self.src_island = int(self.static["src_f2i"].get(face, -1))
            if self.src_island < 0:
                self.report({'WARNING'}, "无法识别源孤岛")
                return False
            self.stage = 'TGT'
            _PICK_STATE["stage"] = 'TGT'
            _PICK_STATE["hover_world"] = None
            _HUD["lines"] = [
                "孤岛配对 2/2：左键点击【目标叠合网格】上的对应面（当前源 SRC%03d）" % self.src_island,
                "目标主岛已用青色线框叠合显示",
            ]
            _redraw_all()
            return False

        bvh, tri_face, _tv, _tu = _get_bvh(self.static, 'tgt_full')
        hit = _raycast(bvh, origin, direction)
        if hit is None:
            self.report({'WARNING'}, "未命中目标网格表面，请点击目标叠合网格")
            return False
        face = tri_face[hit[1]]
        self.tgt_island = int(self.static["tgt_f2i"].get(face, -1))
        if self.tgt_island < 0:
            self.report({'WARNING'}, "无法识别目标孤岛")
            return False

        sess = _load_session(context.scene)
        if sess is None:
            return False
        old = (int(sess.get("src_island", -1)), int(sess.get("tgt_island", -1)))
        new = (self.src_island, self.tgt_island)
        sess["src_island"], sess["tgt_island"] = new
        sess["src_islands"] = [new[0]] if new[0] >= 0 else []
        sess["src_faces"] = len(self.static["src_islands"][new[0]])
        sess["tgt_faces"] = len(self.static["tgt_islands"][new[1]])
        sess["src_island_count"] = len(self.static["src_islands"])
        sess["tgt_island_count"] = len(self.static["tgt_islands"])
        if new != old:
            _invalidate_solution(sess, clear_anchors=True)
        _save_session(context.scene, sess)
        _redraw_all()
        self.report({'INFO'}, "[UV对齐] 已配对 SRC%03d(%d面) ↔ TGT%03d(%d面)" % (
            new[0], sess["src_faces"], new[1], sess["tgt_faces"]))
        return True

    def modal(self, context, event):
        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            self._hover(context, event)
            return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            if self._click(context, event):
                _finish_modal(context)
                return {'FINISHED'}
            return {'RUNNING_MODAL'}
        if event.type in {'RIGHTMOUSE', 'ESC'} or (event.type in {'RET', 'NUMPAD_ENTER'} and event.value == 'PRESS'):
            _finish_modal(context)
            return {'CANCELLED'}
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        _clear_interaction()


# ---------------------------------------------------------------------------
# 求解
# ---------------------------------------------------------------------------

class XQFA_OT_UVAlignSolve(bpy.types.Operator):
    bl_idname = "xqfa.uv_align_solve"
    bl_label = "求解并写入目标 UV"
    bl_description = "对当前选中的源/目标孤岛执行所选算法，直接写入目标物体的活动 UV 层"
    bl_options = {'REGISTER', 'UNDO'}

    mode: bpy.props.EnumProperty(
        name="求解算法",
        items=(
            ('HARMONIC', "谐波贴合", "自动锚点 + mean-value 谐波贴合，允许孤岛内部拉伸"),
            ('RIGID', "刚体对齐", "不拉伸内部顶点，仅旋转与位移对齐源 UV 孤岛"),
            ('FIT_INSIDE', "缩放适配", "不拉伸内部顶点，不旋转，仅平移与缩放至源 UV 孤岛内部"),
        ),
        default='HARMONIC',
    )

    @classmethod
    def poll(cls, context):
        sess = _load_session(context.scene)
        return (sess is not None and bool(_target_island_list(sess))
                and int(sess.get("tgt_island", -1)) >= 0)

    def execute(self, context):
        scene = context.scene
        win = _get_window(context)
        with _EditModeGuard(win, scene):
            sess, static, err = _session_ready(context, need_pair=True)
            if err:
                self.report({'WARNING'}, err)
                return {'CANCELLED'}

            if not sess.get("auto_anchors"):
                anchors_auto, info = _compute_auto_anchors(static, sess)
                if anchors_auto is None:
                    self.report({'WARNING'}, "[UV对齐] 自动锚点失败：%s" % info)
                    return {'CANCELLED'}
                sess["auto_anchors"] = {str(v): [float(uv[0]), float(uv[1])]
                                         for v, uv in sorted(anchors_auto.items())}
                sess["auto_info"] = info

            anchors = {}
            for key, uv in sess.get("auto_anchors", {}).items():
                anchors[int(key)] = (float(uv[0]), float(uv[1]))
            manual_keys = set()
            for key, uv in sess.get("manual_anchors", {}).items():
                vi = int(key)
                anchors[vi] = (float(uv[0]), float(uv[1]))
                manual_keys.add(vi)
            if not anchors:
                self.report({'WARNING'}, "[UV对齐] 没有可用锚点")
                return {'CANCELLED'}

            mode = self.mode
            if mode in ('RIGID', 'FIT_INSIDE'):
                loop_uvs, area_factor = _solve_rigid_or_fit(
                    static, anchors, fit_inside=(mode == 'FIT_INSIDE'),
                    work_name=sess.get("work_uv") or static.get("src_uv"))
                if loop_uvs is None:
                    self.report({'WARNING'}, "[UV对齐] 源孤岛边界缺失，无法执行该算法")
                    return {'CANCELLED'}
                ok = _write_work_uv_loops(static, sess, loop_uvs)
                if not ok:
                    self.report({'WARNING'}, "[UV对齐] 目标活动 UV 层不存在，请重新初始化")
                    return {'CANCELLED'}
                _SIDE_CACHE.clear()
                stats = _rigid_stats(static, area_factor)
                stats["free_interior"] = 0
                stats["manual_anchors"] = int(len(manual_keys))
            else:
                pos, _flips, free_interior = _solve_with_anchors(
                    static, anchors, manual_keys, boundary_shift=0.006)
                ok = _write_work_uv(static, sess, pos)
                if not ok:
                    self.report({'WARNING'}, "[UV对齐] 目标活动 UV 层不存在，请重新初始化")
                    return {'CANCELLED'}
                _SIDE_CACHE.clear()
                stats = _evaluate_solution(static, pos)
                stats["free_interior"] = int(free_interior)
                stats["manual_anchors"] = int(len(manual_keys))
            sess["stats"] = stats
            sess["solved"] = True
            src_vals = set(int(v) for v in (sess.get("processed_src") or []))
            for isl in _target_island_list(sess):
                src_vals.add(int(isl))
            sess["processed_src"] = sorted(src_vals)
            ti = int(sess.get("tgt_island", -1))
            if ti >= 0:
                tgt_vals = set(int(v) for v in (sess.get("processed_tgt") or []))
                tgt_vals.add(ti)
                sess["processed_tgt"] = sorted(tgt_vals)
            _save_session(scene, sess)
        _update_filter_masks(scene)
        _redraw_all()
        self.report({'INFO'}, "[UV对齐] 求解完成：翻面 %d/%d，面积比中位 %.3f，p90/p10 %.2f，手工锚点 %d" % (
            stats["flips"], stats["faces"], stats["med"], stats["spread"], len(manual_keys)))
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 工作视图算子：进入 / 退出 / UV 孤岛选择工具
# ---------------------------------------------------------------------------

class XQFA_OT_UVAlignEnter(bpy.types.Operator):
    bl_idname = "xqfa.uv_align_enter"
    bl_label = "进入工作视图"
    bl_description = "把 3D 视图拆成左右两个局部视图（左=源模型，右=目标模型），保持物体模式与工程着色设置并重新框紧两个模型"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return _load_session(context.scene) is not None

    def execute(self, context):
        sess = _load_session(context.scene)
        if sess is None:
            self.report({'WARNING'}, "请先确认源/目标模型并初始化")
            return {'CANCELLED'}
        ok, msg = _enter_work_view(context, sess)
        if not ok:
            self.report({'WARNING'}, "[UV对齐] 进入工作视图失败：%s" % msg)
            return {'CANCELLED'}
        if msg:
            self.report({'WARNING'}, "[UV对齐] %s" % msg)
        else:
            self.report({'INFO'}, "[UV对齐] 已进入工作视图：左=源模型，右=目标模型")
        return {'FINISHED'}


def _exit_layout_finalize(win):
    """退出布局重建完成：恢复底部面板、视角、选区与叠加层"""
    global _LAYOUT_BUILDING, _UVWORK_LAYOUT
    top_views = _visible_main_views(win)
    if not top_views:
        _LAYOUT_BUILDING = False
        return
    top = max(top_views, key=lambda a: (a.y, a.height))
    bots = _find_bottom_areas(win, [top], include_views=True)
    if len(bots) < 2 and _UVWORK_LAYOUT is not None and _UVWORK_SNAPSHOT:
        if not _defer(_exit_layout_phase, win.as_pointer(), 2):
            _LAYOUT_BUILDING = False
        return
    if len(bots) >= 2:
        _restore_bottom_ui_ordered(win, bots)
    scene = win.scene
    sess = _load_session(scene)
    if sess is not None:
        _restore_isolated_objects(scene, sess)
        src = bpy.data.objects.get(sess.get("src_obj", ""))
        tgt = bpy.data.objects.get(sess.get("tgt_obj", ""))
        r3d = getattr(top.spaces.active, "region_3d", None)
        if r3d is not None:
            rot = r3d.view_rotation.copy()
            persp = r3d.view_perspective
            if persp not in ('ORTHO', 'PERSP'):
                persp = 'ORTHO'
            _frame_objects(top, [o for o in (src, tgt) if o is not None], rot, persp)
        if src is not None and tgt is not None:
            _restore_work_selection(win, src, tgt)
        snap = sess.get("ui_snapshot") or {}
        sess["workview_active"] = False
        sess["workview_split"] = False
        sess["ui_snapshot"] = {}
        sess.pop("work_colors", None)
        _save_session(scene, sess)
        if snap:
            _defer(_deferred_restore_workview_ui, win.as_pointer(), snap, interval=0.2)
    _cleanup_filter_masks_all()
    _reset_workview_map()
    _UVWORK_LAYOUT = None
    _LAYOUT_BUILDING = False
    _redraw_all()


def _exit_layout_phase(win_ptr, phase, attempt=0):
    """分步把左右两列工作视图还原回「单 3D + 底部 Image/Node 双面板」"""
    global _LAYOUT_BUILDING
    win = _find_window(win_ptr)
    layout = _UVWORK_LAYOUT
    if win is None or layout is None:
        _LAYOUT_BUILDING = False
        return None

    def retry(next_phase, a=0):
        if not _defer(_exit_layout_phase, win_ptr, next_phase, a):
            _LAYOUT_BUILDING = False

    try:
        if attempt > 20:
            _LAYOUT_BUILDING = False
            return None
        if phase == 0:
            views = sorted(_visible_main_views(win), key=lambda a: a.x)
            if len(views) >= 2:
                _join_area_into(win, views[0], views[-1])
            retry(1)
        elif phase == 1:
            views = _visible_main_views(win)
            if len(views) != 1:
                retry(1, attempt + 1)
                return None
            _split_area(win, views[0], 'HORIZONTAL', layout["h_factor"])
            retry(2)
        elif phase == 2:
            views = _visible_main_views(win)
            if len(views) < 2:
                retry(2, attempt + 1)
                return None
            top = max(views, key=lambda a: (a.y, a.height))
            bots = _find_bottom_areas(win, [top], include_views=True)
            if not bots:
                retry(2, attempt + 1)
                return None
            _split_area(win, bots[0], 'VERTICAL', layout["col_factor"])
            retry(3)
        elif phase == 3:
            _exit_layout_finalize(win)
    except Exception:
        traceback.print_exc()
        _LAYOUT_BUILDING = False
    return None


class XQFA_OT_UVAlignExit(bpy.types.Operator):
    bl_idname = "xqfa.uv_align_exit"
    bl_label = "退出工作视图"
    bl_description = "停止孤岛选择工具、退出左右局部视图并合并回单个 3D 视图，恢复原叠加层与着色显示"
    bl_options = {'REGISTER'}

    def execute(self, context):
        win = _get_window(context)
        if win is None:
            return {'CANCELLED'}
        _request_stop_tool()
        _exit_edit_mode(win)
        scene = win.scene
        sess = _load_session(scene)
        for a in _visible_main_views(win):
            _set_area_localview(win, a, enable=False)
        _WORKVIEW["uv_src_ptr"] = None
        _WORKVIEW["uv_tgt_ptr"] = None
        if sess is not None:
            sess["workview_active"] = False
            _save_session(scene, sess)
        _redraw_all()
        cols = _work_columns(win)
        if cols is not None and _UVWORK_LAYOUT is not None:
            global _LAYOUT_BUILDING
            _LAYOUT_BUILDING = True
            if not _defer(_exit_layout_phase, win.as_pointer(), 0, interval=0.0):
                _LAYOUT_BUILDING = False
            self.report({'INFO'}, "[UV对齐] 正在恢复原工作区布局…")
            return {'FINISHED'}
        # 回退：无布局快照时仅关闭多余 3D 视图并恢复底部
        if sess is not None and sess.get("workview_split", True):
            vas = sorted(_visible_main_views(win), key=lambda a: a.x)
            if len(vas) >= 2:
                victim = vas[-1]
                reg = _area_window_region(victim)
                if reg is not None:
                    try:
                        with _override_win(win, victim, reg):
                            bpy.ops.screen.area_close()
                    except Exception:
                        traceback.print_exc()
        _exit_layout_finalize(win)
        self.report({'INFO'}, "[UV对齐] 已退出工作视图（恢复原视图显示）")
        return {'FINISHED'}


class XQFA_OT_UVAlignIslandTool(bpy.types.Operator):
    bl_idname = "xqfa.uv_align_island_tool"
    bl_label = "UV 孤岛选择"
    bl_description = ("工作视图中左键点击网格表面 = 选中该面所在的 UV 孤岛（左=源，右=目标；左右各只保留一个）；"
                      "中键/滚轮/右键导航照常可用；进入工作视图后始终开启，退出时自动关闭")
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return _load_session(context.scene) is not None

    def invoke(self, context, event):
        if _TOOL.get("instance") is not None:
            self.report({'INFO'}, "[UV对齐] 孤岛选择工具已在运行")
            return {'CANCELLED'}
        win = _get_window(context)
        if win is None:
            self.report({'WARNING'}, "没有可用窗口")
            return {'CANCELLED'}
        self.win = win
        self._swallow_release = False
        self._timer = None
        try:
            self._timer = win.event_timer_add(0.2, window=win)
        except Exception:
            self._timer = None
        _TOOL.update(instance=self, running=True, stop=False)
        _TOOL["hover"] = {"src": -1, "tgt": -1}
        context.window_manager.modal_handler_add(self)
        _redraw_all()
        return {'RUNNING_MODAL'}

    def _finish(self, context):
        was_requested = bool(_TOOL.get("stop"))
        timer = getattr(self, "_timer", None)
        win = getattr(self, "win", None)
        if timer is not None and win is not None:
            with suppress(Exception):
                win.event_timer_remove(timer)
        self._timer = None
        if _TOOL.get("instance") is self:
            _TOOL["instance"] = None
        _TOOL["running"] = False
        _TOOL["stop"] = False
        _TOOL["hover"] = {"src": -1, "tgt": -1}
        _redraw_all()
        # 非主动停止（意外结束/取消）且仍处于工作视图时自动恢复孤岛选择
        if not was_requested and win is not None:
            scene = getattr(context, "scene", None)
            sess = _load_session(scene) if scene is not None else None
            if sess is not None and sess.get("workview_active"):
                _defer(_start_tool, win, interval=0.1)

    def cancel(self, context):
        self._finish(context)

    def _on_move(self, context, event):
        win = self.win
        hit = _view_area_under_mouse(win, event.mouse_x, event.mouse_y)
        hover = {"src": -1, "tgt": -1}
        if hit is not None:
            _area, region, space, side = hit
            sess = _load_session(win.scene)
            if sess is not None:
                isl, _ent = _island_at_mouse(win.scene, space, region, side,
                                             event.mouse_x, event.mouse_y)
                if isl >= 0:
                    hover[side] = isl
        if hover != _TOOL["hover"]:
            _TOOL["hover"] = hover
            _redraw_all()

    def _click(self, context, event, hit):
        win = self.win
        area, region, space, side = hit
        scene = win.scene
        sess = _load_session(scene)
        if sess is None:
            return
        isl, entry = _island_at_mouse(scene, space, region, side, event.mouse_x, event.mouse_y)
        if isl < 0 or entry is None:
            return
        shift = bool(getattr(event, "shift", False))
        if side == 'tgt':
            # 右视图 = 目标模型（被修改，内部 src_*）：支持 Shift 多选，合并为同一组孤岛处理
            cur = _target_island_list(sess)
            if shift:
                if isl in cur:
                    new_list = [i for i in cur if i != isl]
                else:
                    new_list = sorted(cur + [int(isl)])
            else:
                new_list = [int(isl)]
            if new_list == cur:
                return
            sess["src_islands"] = new_list
            sess["src_island"] = new_list[0] if new_list else -1
            sess["src_faces"] = sum(len(entry["islands"][i]) for i in new_list)
            _invalidate_solution(sess, clear_anchors=True)
            _save_session(scene, sess)
            try:
                with _override_win(win, area, region):
                    bpy.ops.ed.undo_push(message="UV对齐：选择目标孤岛")
            except Exception:
                traceback.print_exc()
            _redraw_all()
            return
        # 左视图 = 源模型（参考，内部 tgt_*）：单选
        if int(sess.get("tgt_island", -1)) == isl:
            return
        old_state = (tuple(_target_island_list(sess)), int(sess.get("tgt_island", -1)))
        sess["tgt_island"] = int(isl)
        sess["tgt_faces"] = len(entry["islands"][isl])
        new_state = (tuple(_target_island_list(sess)), int(sess.get("tgt_island", -1)))
        if new_state != old_state:
            _invalidate_solution(sess, clear_anchors=True)
        _save_session(scene, sess)
        try:
            with _override_win(win, area, region):
                bpy.ops.ed.undo_push(message="UV对齐：选择源孤岛")
        except Exception:
            traceback.print_exc()
        _redraw_all()

    def modal(self, context, event):
        if _TOOL.get("instance") is not self:
            return {'FINISHED'}
        if _TOOL.get("stop"):
            self._finish(context)
            return {'FINISHED'}
        if event.type == 'TIMER':
            if _TOOL.get("stop"):
                self._finish(context)
                return {'FINISHED'}
            return {'RUNNING_MODAL'}
        if event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'}:
            try:
                self._on_move(context, event)
            except Exception:
                traceback.print_exc()
            return {'PASS_THROUGH'}
        if event.type == 'LEFTMOUSE':
            if event.value == 'PRESS':
                try:
                    hit = _view_area_under_mouse(self.win, event.mouse_x, event.mouse_y)
                except Exception:
                    traceback.print_exc()
                    hit = None
                if hit is not None:
                    self._swallow_release = True
                    try:
                        self._click(context, event, hit)
                    except Exception:
                        traceback.print_exc()
                    return {'RUNNING_MODAL'}
                self._swallow_release = False
                return {'PASS_THROUGH'}
            if event.value == 'RELEASE' and self._swallow_release:
                self._swallow_release = False
                return {'RUNNING_MODAL'}
            return {'PASS_THROUGH'}
        return {'PASS_THROUGH'}


# ---------------------------------------------------------------------------
# 界面
# ---------------------------------------------------------------------------

def _draw_uv_align_panel(layout, context):
    scene = context.scene
    if scene is None:
        return
    sess = _load_session(scene)
    col = layout.column(align=True)
    if sess is None:
        sel = _selected_objects_global(context)
        active = context.view_layer.objects.active
        valid = (len(sel) == 2 and all(o.type == 'MESH' for o in sel)
                 and active is not None and active in sel)
        if not valid:
            col.label(text="请恰好选择 2 个网格物体", icon='INFO')
        row = col.row(align=True)
        row.scale_y = 1.45
        row.enabled = valid
        row.operator("xqfa.uv_align_init", text="确认并进入工作视图", icon='UV')
        return

    ref_uv = sess.get("tgt_uv", "")
    target_uv = sess.get("work_uv", sess.get("src_uv", ""))
    workview_active = bool(sess.get("workview_active"))
    row = col.row(align=True)
    row.scale_y = 1.4
    if workview_active:
        row.operator("xqfa.uv_align_exit", text="退出工作视图", icon='LOOP_BACK')
    else:
        row.operator("xqfa.uv_align_enter", text="进入工作视图", icon='UV')
    row2 = col.row(align=True)
    row2.scale_y = 0.85
    row2.operator("xqfa.uv_align_init", text="重新初始化（清除结果）", icon='FILE_REFRESH')
    if not workview_active:
        return

    solved = bool(sess.get("solved"))
    # 内部映射：源（参考）孤岛 = tgt_*，目标（被修改）孤岛 = src_*（可 Shift 多选）
    tgt_isl_list = _target_island_list(sess)
    src_isl = int(sess.get("tgt_island", -1))
    ready = len(tgt_isl_list) > 0 and src_isl >= 0

    layout.separator()
    layout.label(text="孤岛显示过滤：")
    frow = layout.row(align=True)
    frow.prop(scene, "xqfa_uv_align_filter", expand=True)

    layout.separator()
    layout.label(text="求解算法")
    arow = layout.row(align=True)
    arow.scale_y = 1.45
    arow.enabled = ready
    arow.operator("xqfa.uv_align_solve", text="谐波贴合", icon='PLAY').mode = 'HARMONIC'
    arow.operator("xqfa.uv_align_solve", text="刚体对齐", icon='PLAY').mode = 'RIGID'
    arow.operator("xqfa.uv_align_solve", text="缩放适配", icon='PLAY').mode = 'FIT_INSIDE'

    layout.separator()
    show_details = bool(getattr(scene, "xqfa_uv_align_show_details", False))
    row = layout.row(align=True)
    row.scale_y = 0.85
    row.prop(scene, "xqfa_uv_align_show_details", text="详细信息", emboss=False,
             icon='TRIA_DOWN' if show_details else 'TRIA_RIGHT')
    if show_details:
        box = layout.box()
        col = box.column(align=True)
        col.label(text="源模型 UV：%s" % ref_uv)
        col.label(text="目标模型 UV：%s" % target_uv)
        col.separator()
        col.label(text="工作视图：左源 3D / 右目标 3D，各自下方 1/3 自绘 UV")
        if src_isl >= 0:
            col.label(text="源孤岛 #%03d · %d 面" % (src_isl, int(sess.get("tgt_faces", 0))), icon='CHECKMARK')
        else:
            col.label(text="源孤岛：未选择", icon='RADIOBUT_OFF')
        if tgt_isl_list:
            if len(tgt_isl_list) == 1:
                col.label(text="目标孤岛 #%03d · %d 面" % (
                    tgt_isl_list[0], int(sess.get("src_faces", 0))), icon='CHECKMARK')
            else:
                ids = " ".join("#%03d" % i for i in tgt_isl_list)
                col.label(text="目标孤岛 ×%d：%s · %d 面" % (
                    len(tgt_isl_list), ids, int(sess.get("src_faces", 0))), icon='CHECKMARK')
        else:
            col.label(text="目标孤岛：未选择", icon='RADIOBUT_OFF')
        col.label(text="孤岛选择：左键点面（目标模型可 Shift 多选）", icon='RESTRICT_SELECT_ON')
        col.separator()
        col.label(text="已处理：源 %d 个 · 目标 %d 个" % (
            len(sess.get("processed_tgt") or []), len(sess.get("processed_src") or [])))
        auto_n = len(sess.get("auto_anchors", {}))
        if auto_n or sess.get("auto_info"):
            col.separator()
            col.label(text="自动锚点 %d" % auto_n)
            if sess.get("auto_info"):
                col.label(text=sess["auto_info"])
        st = sess.get("stats", {})
        if solved:
            col.separator()
            col.label(text="已写入目标 UV：%s" % target_uv, icon='INFO')
            flips = int(st.get("flips", 0))
            faces = int(st.get("faces", 0))
            col.label(text="翻面 %d / %d 面" % (flips, faces), icon='ERROR' if flips else 'INFO')
            col.label(text="面积比 中位 %.2f  p90/p10 %.2f" % (
                float(st.get("med", 1.0)), float(st.get("spread", 1.0))))
            col.label(text="最小面积比 %.3g" % float(st.get("min_ratio", 1.0)))


class XQFA_PT_UVAlignImage(bpy.types.Panel):
    bl_label = "UV 对齐"
    bl_idname = "XQFA_PT_uv_align_image"
    bl_space_type = 'IMAGE_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'XQFA'

    def draw(self, context):
        _draw_uv_align_panel(self.layout, context)


class XQFA_PT_UVAlignView3D(bpy.types.Panel):
    bl_label = "UV 对齐"
    bl_idname = "XQFA_PT_uv_align_view3d"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 20

    @classmethod
    def poll(cls, context):
        return panel_is_visible(context, 'UVMap')

    def draw(self, context):
        _draw_uv_align_panel(self.layout, context)


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------

classes = (
    XQFA_OT_UVAlignInit,
    XQFA_OT_UVAlignEnter,
    XQFA_OT_UVAlignExit,
    XQFA_OT_UVAlignIslandTool,
    XQFA_OT_UVAlignPair,
    XQFA_OT_UVAlignSolve,
    XQFA_PT_UVAlignImage,
    XQFA_PT_UVAlignView3D,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.types.Scene.xqfa_uv_align_show_details = bpy.props.BoolProperty(
        name="显示详细信息", default=False,
        description="展开显示工作视图与求解的详细信息")
    bpy.types.Scene.xqfa_uv_align_filter = bpy.props.EnumProperty(
        name="孤岛显示",
        description="按处理状态隐藏显示 3D 视图与其下方自绘 UV 中的孤岛",
        items=(
            ('ALL', "全部", "显示全部 UV 孤岛"),
            ('UNPROCESSED', "未处理", "隐藏已处理孤岛，仅显示尚未处理的孤岛"),
            ('PROCESSED', "已处理", "隐藏未处理孤岛，仅显示已经处理过的孤岛"),
        ),
        default='ALL',
        update=_on_filter_update)

    # 清理上次注册残留的绘制处理器，避免重复注册时旧绘制叠加
    old_handles = None
    with suppress(Exception):
        old_handles = bpy.app.driver_namespace.pop("XQFA_UV_ALIGN_DRAW_HANDLES", None)
    for space_name, handle in (old_handles or []):
        space_cls = getattr(bpy.types, space_name, None)
        if space_cls is not None:
            with suppress(Exception):
                space_cls.draw_handler_remove(handle, 'WINDOW')
    _DRAW_HANDLES.clear()
    _DRAW_HANDLES.append((bpy.types.SpaceView3D, bpy.types.SpaceView3D.draw_handler_add(
        _draw_3d_overlay_view, (), 'WINDOW', 'POST_VIEW')))
    _DRAW_HANDLES.append((bpy.types.SpaceView3D, bpy.types.SpaceView3D.draw_handler_add(
        _draw_3d_overlay_pixel, (), 'WINDOW', 'POST_PIXEL')))
    with suppress(Exception):
        bpy.app.driver_namespace["XQFA_UV_ALIGN_DRAW_HANDLES"] = [
            (cls.__name__, handle) for cls, handle in _DRAW_HANDLES]

    # 启动时同步残留的隐藏蒙版：工作视图仍在则按过滤模式重建，否则清理
    # 插件注册阶段 bpy.data 可能处于受限状态，访问失败时忽略，待首次操作时再处理
    with suppress(Exception):
        has_active = False
        for sc in bpy.data.scenes:
            sess = _load_session(sc)
            if sess is not None and sess.get("workview_active"):
                has_active = True
                _update_filter_masks(sc)
        if not has_active:
            _cleanup_filter_masks_all()

    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        with suppress(Exception):
            if _on_undo_redo in handlers:
                handlers.remove(_on_undo_redo)
        with suppress(Exception):
            handlers.append(_on_undo_redo)


def unregister():
    global _UVWORK_SNAPSHOT, _UVWORK_LAYOUT, _LAYOUT_BUILDING
    _request_stop_tool()
    _cleanup_filter_masks_all()
    _SIDE_CACHE.clear()
    _reset_workview_map()
    _UVWORK_SNAPSHOT = None
    _UVWORK_LAYOUT = None
    _LAYOUT_BUILDING = False
    for space_cls, handle in _DRAW_HANDLES:
        with suppress(Exception):
            space_cls.draw_handler_remove(handle, 'WINDOW')
    _DRAW_HANDLES.clear()
    with suppress(Exception):
        bpy.app.driver_namespace.pop("XQFA_UV_ALIGN_DRAW_HANDLES", None)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        with suppress(Exception):
            if _on_undo_redo in handlers:
                handlers.remove(_on_undo_redo)

    for name in (
        'xqfa_uv_align_show_details',
        'xqfa_uv_align_filter',
    ):
        if hasattr(bpy.types.Scene, name):
            delattr(bpy.types.Scene, name)

    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

    _STATIC_CACHE["key"] = None
    _STATIC_CACHE["data"] = None
    _REV_CACHE["rev"] = None
    _GPU_CACHE["batch_key"] = None
    _GPU_CACHE["batch"] = None

