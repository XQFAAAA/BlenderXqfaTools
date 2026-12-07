# type: ignore
import colorsys
import json
import math
import os
import random

import bmesh
import blf
import bpy
import gpu
from gpu_extras.batch import batch_for_shader


# ---------------------------------------------------------------------------
# 兼容 Blender 4.x / 5.x 的 UV 顶点选择读取
# 5.0+ 移除了 BMLoopUV.select，改用 BMLoop.uv_select_vert
# ---------------------------------------------------------------------------

def _uv_vert_selected(loop, uv_layer):
    """读取某个 loop 对应的 UV 顶点是否被选中"""
    if hasattr(loop, 'uv_select_vert'):
        return loop.uv_select_vert
    return loop[uv_layer].select


# ---------------------------------------------------------------------------
# 数据模型：吸附点保存在场景中（随 .blend 保存），全局可用
# 同一文件内的任意物体、任意 UV 贴图都能使用这些吸附点
# ---------------------------------------------------------------------------

_PALETTE_HUE_GAP = 0.12


def _largest_gap_hue(existing_hues):
    """在已有色相的最大空隙中间取一个新色相（带随机抖动）

    色相空间放不下更多间隔时用它兜底，保证层数再多也尽量分散。
    """
    if not existing_hues:
        return random.random()

    hues = sorted(existing_hues)
    best_gap = -1.0
    best_start = 0.0
    for i, start in enumerate(hues):
        end = hues[(i + 1) % len(hues)]
        gap = (end - start) % 1.0
        if gap > best_gap:
            best_gap, best_start = gap, start

    # 落在最大空隙的中间一半，避免贴近两侧已有色相
    jitter = random.uniform(0.25, 0.75) * best_gap
    return (best_start + jitter) % 1.0


def _random_distinct_color(existing_colors):
    """生成一个与新层「随机但能分辨」的颜色（RGBA）

    在 HSV 空间随机取色（高饱和、高亮度，避免灰暗难辨），并保证与已有
    层颜色的色相环形距离不小于 _PALETTE_HUE_GAP；色相空间被占满（层数
    较多）时退回最大空隙填充，让色相始终尽量均匀分散。
    """
    existing_hues = [
        colorsys.rgb_to_hsv(c[0], c[1], c[2])[0] for c in existing_colors
    ]

    def _far_enough(hue):
        return all(
            min(abs(hue - h), 1.0 - abs(hue - h)) >= _PALETTE_HUE_GAP
            for h in existing_hues
        )

    hue = random.random()
    for _ in range(24):
        if _far_enough(hue):
            break
        hue = random.random()
    else:
        hue = _largest_gap_hue(existing_hues)

    sat = random.uniform(0.65, 1.0)
    val = random.uniform(0.85, 1.0)
    r, g, b = colorsys.hsv_to_rgb(hue, sat, val)
    return (r, g, b, 1.0)


class XQFA_UVSnapPoint(bpy.types.PropertyGroup):
    u: bpy.props.FloatProperty(name="U", default=0.0)
    v: bpy.props.FloatProperty(name="V", default=0.0)


class XQFA_UVSnapLayer(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(name="层名", default="吸附层")
    color: bpy.props.FloatVectorProperty(
        name="颜色", subtype='COLOR_GAMMA', size=4,
        default=(1.0, 0.5, 0.0, 1.0), min=0.0, max=1.0,
    )
    enabled: bpy.props.BoolProperty(
        name="启用", description="是否高亮显示并参与吸附", default=True,
    )
    points: bpy.props.CollectionProperty(type=XQFA_UVSnapPoint)


def _active_layer(scene, create_if_missing=False):
    """返回当前激活吸附层，索引越界时可选自动新建"""
    layers = scene.xqfa_uv_snap_layers
    idx = scene.xqfa_uv_snap_active_layer
    if 0 <= idx < len(layers):
        return layers[idx]
    if create_if_missing:
        existing_colors = [tuple(l.color) for l in layers]
        layer = layers.add()
        layer.name = f"吸附层 {len(layers)}"
        layer.color = _random_distinct_color(existing_colors)
        scene.xqfa_uv_snap_active_layer = len(layers) - 1
        return layer
    return None


def _add_point(layer, u, v, tol=1e-6):
    """向层中添加吸附点，重复位置返回 False"""
    for p in layer.points:
        if abs(p.u - u) <= tol and abs(p.v - v) <= tol:
            return False
    p = layer.points.add()
    p.u = u
    p.v = v
    return True


def _has_enabled_points(scene):
    """是否存在可参与吸附的吸附点（用于 poll 判断是否接管 G 键）"""
    for layer in scene.xqfa_uv_snap_layers:
        if layer.enabled and len(layer.points):
            return True
    return False


def _enabled_targets(scene):
    """所有启用层里的吸附点坐标"""
    return [
        (p.u, p.v)
        for layer in scene.xqfa_uv_snap_layers if layer.enabled
        for p in layer.points
    ]


def _selected_node_loops(bm, uv_layer, sync):
    """收集选中 UV 点，按 UV 坐标去重后返回 {坐标: [loop,...]}"""
    nodes = {}
    for f in bm.faces:
        if f.hide:
            continue
        for l in f.loops:
            if sync:
                if not l.vert.select:
                    continue
            elif not _uv_vert_selected(l, uv_layer):
                continue
            uv = l[uv_layer].uv
            key = (round(uv.x, 6), round(uv.y, 6))
            nodes.setdefault(key, []).append(l)
    return nodes


def _collect_selected_uv(bm, uv_layer, sync):
    """收集选中的 UV 点坐标（按 UV 坐标去重）"""
    return list(_selected_node_loops(bm, uv_layer, sync).keys())


def _uv_edge_key(uv_a, uv_b):
    """边两端角点 UV 组成的无序键，用于比较同一条边在两个面上的 UV 是否一致"""
    ka = (round(uv_a.x, 6), round(uv_a.y, 6))
    kb = (round(uv_b.x, 6), round(uv_b.y, 6))
    return (ka, kb) if ka <= kb else (kb, ka)


def _collect_island_border_uv(bm, uv_layer, sync):
    """收集选中 UV 所在孤岛的边缘角点 UV（按坐标去重）

    UV 空间的连通性：两个面共享一条边，且该边在两个面上的两个角点
    UV 一致（缝合边、UV 拆分处不一致）才算同一孤岛。从包含选中 UV
    的面出发 BFS 得到孤岛，孤岛边缘 = 开放边、非流形边或两侧 UV
    不一致的边；边缘角点即边界边在孤岛面一侧的两个角点 UV。
    """
    seed_loops = [
        l for loops in _selected_node_loops(bm, uv_layer, sync).values() for l in loops
    ]
    if not seed_loops:
        return []

    # 每条边在各面内的两个角点 UV：loop.edge == e，另一角为 loop.link_loop_next
    edge_face_uvs = {}
    for f in bm.faces:
        for l in f.loops:
            uv_a = l[uv_layer].uv
            uv_b = l.link_loop_next[uv_layer].uv
            edge_face_uvs.setdefault(l.edge, []).append((f, uv_a, uv_b))

    # UV 连通图 BFS
    seed_faces = {l.face for l in seed_loops}
    visited = set(seed_faces)
    adjacency = {}
    for entries in edge_face_uvs.values():
        if len(entries) != 2:
            continue  # 开放边 / 非流形边不参与连通
        (f1, a1, b1), (f2, a2, b2) = entries
        if _uv_edge_key(a1, b1) != _uv_edge_key(a2, b2):
            continue  # UV 拆分处不连通
        adjacency.setdefault(f1, []).append(f2)
        adjacency.setdefault(f2, []).append(f1)

    stack = list(seed_faces)
    while stack:
        f = stack.pop()
        for nf in adjacency.get(f, ()):
            if nf not in visited:
                visited.add(nf)
                stack.append(nf)

    # 收集孤岛边缘角点
    border = set()
    for entries in edge_face_uvs.values():
        in_island = [ent for ent in entries if ent[0] in visited]
        if not in_island:
            continue
        is_border = len(entries) != 2 or len(in_island) == 1
        if not is_border:
            # 两侧面都在孤岛内：UV 不一致说明 BFS 没穿过这条边，也是边界
            (f1, a1, b1), (f2, a2, b2) = entries
            is_border = _uv_edge_key(a1, b1) != _uv_edge_key(a2, b2)
        if is_border:
            for _f, a, b in in_island:
                border.add((round(a.x, 6), round(a.y, 6)))
                border.add((round(b.x, 6), round(b.y, 6)))
    return list(border)


def _loop_uv_records(bm, uv_layer, sync=None):
    """按 (面序号, 环序号) 记录 UV 坐标。

    - sync 为 True / False：只记录选中的 loop（分别是顶点选择 / UV 选择）
    - sync 为 None：记录全部 loop（用于取消时还原快照）

    面序号与环序号在 modal 期间保持稳定（拓扑不变），
    因此可以跨帧用 bm.faces[面序号] 重新定位 loop；
    BMLoop 引用在每次 update_edit_mesh 后失效，绝不能跨帧缓存。
    """
    records = []
    for fi, f in enumerate(bm.faces):
        if f.hide and sync is not None:
            continue
        for li, l in enumerate(f.loops):
            if sync is not None:
                if sync:
                    if not l.vert.select:
                        continue
                elif not _uv_vert_selected(l, uv_layer):
                    continue
            uv = l[uv_layer].uv
            records.append((fi, li, uv.x, uv.y))
    return records


# ---------------------------------------------------------------------------
# 实时展开相关的读取
# ---------------------------------------------------------------------------

def _has_live_unwrap_pins(bm, uv_layer):
    """是否存在足以驱动“实时展开”的固定点（pin）

    Blender 手册明确说明：实时展开需要“固定两个及以上 UV”才会起作用
    （见 4.5 / 5.2 手册 UV 编辑页的 Pinning 段落：
    “If you pin two or more UVs, with Live Unwrap on, moving or scaling the
    pinned UVs will interactively unwrap the model.”）。
    只有 1 个固定点时展开求解是欠定的（旋转/缩放自由），会来回漂移；
    而一个固定点都没有时，解算会把整块 UV 从零重算、丢失手动布局。
    因此这里统计被固定的不同 UV 顶点数，达到 2 个才返回 True。
    """
    pinned = set()
    for f in bm.faces:
        if f.hide:
            continue
        for l in f.loops:
            if getattr(l[uv_layer], 'pin_uv', False):
                uv = l[uv_layer].uv
                pinned.add((round(uv.x, 6), round(uv.y, 6)))
                if len(pinned) >= 2:
                    return True
    return False


# ---------------------------------------------------------------------------
# 触发一次「实时展开」
#
# 实时展开的解算器只存在于原生实现内部（begin / solve / end 都无法从 Python
# 直接调用），必须借一个原生算子「空转」把它跑一遍。可选入口有两个：
#   1) uv.move_on_axis：Blender 5.0 起提供。它内部先遍历一遍选中 UV
#      （distance=0 时不产生任何位移），随后直接调用
#      uvedit_live_unwrap_update()，也就是实时展开的 begin → solve → end，
#      与拖拽固定点时的解算完全一致，且不依赖 transform 的运行状态；
#   2) transform.translate(value=0)：老办法，靠 transform 执行阶段的
#      recalcData 间接驱动同一套解算，新版里已不再可靠，只给 4.x 兜底。
# 两者位移均为 0，不会移动任何 UV，UV 只会因解算器而改变。
# ---------------------------------------------------------------------------

def _uv_records_changed(obj, before):
    """对比当前 UV 与 before 快照，判断解算是否真的改动了 UV"""
    bm = bmesh.from_edit_mesh(obj.data)
    uv_layer = bm.loops.layers.uv.active
    if uv_layer is None:
        return False
    return _loop_uv_records(bm, uv_layer, None) != before


def _trigger_live_unwrap_move_on_axis():
    """用 uv.move_on_axis 空转，触发一次原生实时展开；算子不存在时返回 False"""
    try:
        bpy.ops.uv.move_on_axis(type='UDIM', axis='X', distance=0)
        return True
    except (AttributeError, RuntimeError, TypeError):
        return False


def _trigger_live_unwrap_translate():
    """退回原生的 0 单位移动，靠 transform 执行阶段触发实时展开"""
    try:
        bpy.ops.transform.translate(value=(0.0, 0.0, 0.0))
        return True
    except (AttributeError, RuntimeError, TypeError):
        return False


def _uv_scale_per_pixel(view2d):
    """1 像素对应的 (U, V) 距离，用于像素与 UV 距离的换算"""
    p0 = view2d.region_to_view(0.0, 0.0)
    p1 = view2d.region_to_view(1.0, 0.0)
    p2 = view2d.region_to_view(0.0, 1.0)
    if p0 is None or p1 is None or p2 is None:
        return (1e-4, 1e-4)
    return (max(abs(p1[0] - p0[0]), 1e-9), max(abs(p2[1] - p0[1]), 1e-9))


def _window_region(area):
    """取区域的 WINDOW 子区域（面板按钮触发时 context.region 是 UI 区域）"""
    if area is None:
        return None
    for region in area.regions:
        if region.type == 'WINDOW':
            return region
    return None


# ---------------------------------------------------------------------------
# 吸附层管理
# ---------------------------------------------------------------------------

class XQFA_OT_UVSnapAddLayer(bpy.types.Operator):
    """新建一个吸附层，用于分层管理吸附点"""
    bl_idname = "xqfa.uv_snap_add_layer"
    bl_label = "新建吸附层"
    bl_description = ("新建一个吸附层，用于分层管理吸附点\n"
                      "编辑模式下有选中 UV 时，会自动把选中 UV 所在孤岛的\n"
                      "边缘角点指定到新层（孤岛边界为缝合边/UV 拆分处/开放边）")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        layers = scene.xqfa_uv_snap_layers
        existing_colors = [tuple(l.color) for l in layers]
        layer = layers.add()
        layer.name = f"吸附层 {len(layers)}"
        layer.color = _random_distinct_color(existing_colors)
        scene.xqfa_uv_snap_active_layer = len(layers) - 1

        # 自动指定：编辑模式下有选中 UV 时，把所在孤岛边缘加入新层
        added = 0
        total = 0
        obj = context.active_object
        if obj is not None and obj.type == 'MESH' and obj.mode == 'EDIT':
            bm = bmesh.from_edit_mesh(obj.data)
            uv_layer = bm.loops.layers.uv.active
            if uv_layer is not None:
                sync = scene.tool_settings.use_uv_select_sync
                border = _collect_island_border_uv(bm, uv_layer, sync)
                total = len(border)
                added = sum(1 for (u, v) in border if _add_point(layer, u, v))

        if added:
            self.report({'INFO'}, f"已新建吸附层，自动添加 {added} 个孤岛边缘吸附点（边缘共 {total} 个角点）")
        return {'FINISHED'}


class XQFA_OT_UVSnapRemoveLayer(bpy.types.Operator):
    """删除当前吸附层及其所有吸附点"""
    bl_idname = "xqfa.uv_snap_remove_layer"
    bl_label = "删除吸附层"
    bl_description = "删除当前吸附层及其所有吸附点"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        layers = scene.xqfa_uv_snap_layers
        idx = scene.xqfa_uv_snap_active_layer
        if not (0 <= idx < len(layers)):
            self.report({'WARNING'}, "没有可删除的吸附层")
            return {'CANCELLED'}
        name = layers[idx].name
        layers.remove(idx)
        scene.xqfa_uv_snap_active_layer = max(0, min(idx, len(layers) - 1))
        self.report({'INFO'}, f"已删除吸附层“{name}”")
        return {'FINISHED'}


class XQFA_OT_UVSnapClearLayer(bpy.types.Operator):
    """删除当前吸附层中的所有吸附点（保留层）"""
    bl_idname = "xqfa.uv_snap_clear_layer"
    bl_label = "清空当前层"
    bl_description = "删除当前吸附层中的所有吸附点（保留层）"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        layer = _active_layer(context.scene)
        if layer is None:
            self.report({'WARNING'}, "没有可清空的吸附层")
            return {'CANCELLED'}
        count = len(layer.points)
        layer.points.clear()
        self.report({'INFO'}, f"已清空 {count} 个吸附点")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 添加吸附点
# ---------------------------------------------------------------------------

class XQFA_OT_UVSnapAddSelected(bpy.types.Operator):
    """把 UV 编辑器中选中的 UV 点位置添加为当前层的吸附点"""
    bl_idname = "xqfa.uv_snap_add_selected"
    bl_label = "从选中UV点添加"
    bl_description = "把 UV 编辑器中选中的 UV 点位置添加为当前层的吸附点"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and obj.mode == 'EDIT'

    def execute(self, context):
        obj = context.active_object
        bm = bmesh.from_edit_mesh(obj.data)
        uv_layer = bm.loops.layers.uv.active
        if uv_layer is None:
            self.report({'WARNING'}, "当前物体没有UV层")
            return {'CANCELLED'}

        sync = context.scene.tool_settings.use_uv_select_sync
        coords = _collect_selected_uv(bm, uv_layer, sync)
        if not coords:
            self.report({'WARNING'}, "没有选中的UV点")
            return {'CANCELLED'}

        layer = _active_layer(context.scene, create_if_missing=True)
        added = sum(1 for (u, v) in coords if _add_point(layer, u, v))
        self.report({'INFO'}, f"已添加 {added} 个吸附点（选中 {len(coords)} 个）")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 预设：保存 / 加载吸附层（文件存放在插件目录下的 uv_snap_presets 文件夹）
# ---------------------------------------------------------------------------

_PRESET_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "uv_snap_presets"
)
_INVALID_FILENAME_CHARS = '<>:"/\\|?*'


def _ensure_preset_dir():
    os.makedirs(_PRESET_DIR, exist_ok=True)


def _safe_preset_name(name):
    """把用户输入的名称转成安全的文件名（去掉非法字符）"""
    cleaned = "".join(c for c in name if c not in _INVALID_FILENAME_CHARS).strip()
    return cleaned or "预设"


def _list_preset_files():
    """预设目录下所有 .json 预设文件名（已排序），目录不存在时返回空"""
    try:
        files = os.listdir(_PRESET_DIR)
    except OSError:
        return []
    return sorted(f for f in files if f.lower().endswith(".json"))


def _preset_enum_items(self, context):
    return [(f, os.path.splitext(f)[0], "") for f in _list_preset_files()]


def _serialize_layers(scene):
    return [
        {
            "name": layer.name,
            "color": list(layer.color),
            "enabled": layer.enabled,
            "points": [[p.u, p.v] for p in layer.points],
        }
        for layer in scene.xqfa_uv_snap_layers
    ]


def _apply_layers(scene, layers_data):
    """用预设数据整体替换场景里的吸附层"""
    layers = scene.xqfa_uv_snap_layers
    for i in range(len(layers) - 1, -1, -1):
        layers.remove(i)
    for data in layers_data:
        layer = layers.add()
        layer.name = data.get("name") or "吸附层"
        color = data.get("color") or (1.0, 0.5, 0.0, 1.0)
        layer.color = tuple(float(c) for c in color)
        layer.enabled = bool(data.get("enabled", True))
        for u, v in data.get("points", []):
            p = layer.points.add()
            p.u = float(u)
            p.v = float(v)
    scene.xqfa_uv_snap_active_layer = len(layers) - 1 if len(layers) else 0


class XQFA_OT_UVSnapSavePreset(bpy.types.Operator):
    """把当前所有吸附层保存为插件目录下的预设文件"""
    bl_idname = "xqfa.uv_snap_save_preset"
    bl_label = "保存预设"
    bl_description = "把当前所有吸附层保存到插件目录（uv_snap_presets）"
    bl_options = {'REGISTER'}

    preset_name: bpy.props.StringProperty(name="预设名", default="预设")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=240)

    def execute(self, context):
        name = _safe_preset_name(self.preset_name)
        try:
            _ensure_preset_dir()
            path = os.path.join(_PRESET_DIR, f"{name}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"layers": _serialize_layers(context.scene)}, f,
                          ensure_ascii=False, indent=2)
        except OSError as e:
            self.report({'ERROR'}, f"保存预设失败：{e}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"已保存预设「{name}」")
        return {'FINISHED'}


class XQFA_OT_UVSnapLoadPreset(bpy.types.Operator):
    """从插件目录加载预设，替换当前所有吸附层"""
    bl_idname = "xqfa.uv_snap_load_preset"
    bl_label = "加载预设"
    bl_description = "从插件目录加载预设，替换当前所有吸附层"
    bl_options = {'REGISTER', 'UNDO'}

    preset: bpy.props.EnumProperty(name="预设", items=_preset_enum_items)

    def invoke(self, context, event):
        if not _list_preset_files():
            self.report({'WARNING'}, "插件目录下没有任何预设")
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self, width=240)

    def execute(self, context):
        path = os.path.join(_PRESET_DIR, self.preset)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            _apply_layers(context.scene, data.get("layers", []))
        except (OSError, ValueError, TypeError) as e:
            self.report({'ERROR'}, f"读取预设失败：{e}")
            return {'CANCELLED'}
        self.report({'INFO'}, f"已加载预设「{os.path.splitext(self.preset)[0]}」")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# 吸附移动（自建 modal）
#
# 为什么必须自建 modal：原生 UV Transform 每一帧都用“初始坐标 + 鼠标位移”
# 绝对重算 UV，任何外部写入下一帧就被覆盖，无法从外部注入吸附；
# 而“实时展开”的解算器只活在原生实现内部（C 层），Python 无入口。
# 所以这里接管 G 键，自己完成“移动 + 吸附”，并在确认吸附后借原生算子的
# 空转跑一次实时展开（见上方「触发一次实时展开」）。
#
# 坐标来源使用 event.mouse_x / mouse_y（屏幕坐标，与触发区域无关），
# 因此无论从 G 键还是面板按钮触发都能正确工作。
# ---------------------------------------------------------------------------


class XQFA_OT_UVSnapMove(bpy.types.Operator):
    """吸附移动：在 UV 编辑器里移动选中的 UV 点，自动磁吸到最近的吸附点"""
    bl_idname = "xqfa.uv_snap_move"
    bl_label = "UV 吸附移动"
    bl_description = ("移动选中的 UV 点，并在吸附距离内磁吸到最近的吸附点；"
                      "开启实时展开且固定了 2 个以上点时，确认吸附后重算展开")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        area = getattr(context, 'area', None)
        if area is None or area.type != 'IMAGE_EDITOR':
            return False
        scene = getattr(context, 'scene', None)
        if scene is None or not scene.xqfa_uv_snap_enabled:
            return False
        if not _has_enabled_points(scene):
            return False
        obj = getattr(context, 'edit_object', None)
        return obj is not None and obj.type == 'MESH' and obj.mode == 'EDIT'

    # -- 生命周期 ---------------------------------------------------------

    def invoke(self, context, event):
        self.area = context.area
        self.window = context.window
        self.scene = context.scene
        self.view_layer = context.view_layer
        self.region = _window_region(self.area)
        self.obj = context.edit_object
        if self.obj is None or self.region is None:
            return {'CANCELLED'}

        bm = bmesh.from_edit_mesh(self.obj.data)
        uv_layer = bm.loops.layers.uv.active
        if uv_layer is None:
            self.report({'WARNING'}, "当前物体没有UV层")
            return {'CANCELLED'}

        self.sync = context.scene.tool_settings.use_uv_select_sync
        self.selection = _loop_uv_records(bm, uv_layer, self.sync)
        if not self.selection:
            self.report({'WARNING'}, "没有选中的UV点")
            return {'CANCELLED'}
        # 取消时用整网格快照还原（实时展开会把未固定的 UV 一起改动）
        self.snapshot = _loop_uv_records(bm, uv_layer, None)

        self.live_unwrap = bool(
            getattr(getattr(context.space_data, 'uv_editor', None),
                    'use_live_unwrap', False))
        self.axis = None          # 轴向锁定：None / 'X'(U) / 'Y'(V)
        self.armed = False        # 首次鼠标移动时重新锚定，避免起点跳变
        self.mouse_start = (event.mouse_x, event.mouse_y)

        context.window_manager.modal_handler_add(self)
        self._apply(context, self.mouse_start)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type in ('MOUSEMOVE', 'INBETWEEN_MOUSEMOVE'):
            mouse = (event.mouse_x, event.mouse_y)
            if not self.armed:
                self.armed = True
                self.mouse_start = mouse
            self._apply(context, mouse)
            return {'RUNNING_MODAL'}

        if event.type in ('LEFTMOUSE', 'RETURN', 'SPACE') and event.value == 'PRESS':
            self._finish_unwrap(context)
            return {'FINISHED'}

        if event.type in ('RIGHTMOUSE', 'ESC'):
            self._restore()
            return {'CANCELLED'}

        if event.type in ('X', 'Y') and event.value == 'PRESS':
            self.axis = None if self.axis == event.type else event.type
            self._apply(context, (event.mouse_x, event.mouse_y))
            return {'RUNNING_MODAL'}

        return {'RUNNING_MODAL'}

    # -- 内部实现 ---------------------------------------------------------

    def _apply(self, context, mouse):
        obj = self.obj
        if obj is None or obj.mode != 'EDIT':
            return

        dx = mouse[0] - self.mouse_start[0]
        dy = mouse[1] - self.mouse_start[1]
        if self.axis == 'X':
            dy = 0.0
        elif self.axis == 'Y':
            dx = 0.0

        bm = bmesh.from_edit_mesh(obj.data)
        bm.faces.ensure_lookup_table()
        uv_layer = bm.loops.layers.uv.active
        if uv_layer is None:
            return

        sx, sy = _uv_scale_per_pixel(self.region.view2d)
        sx = max(sx, 1e-9)
        sy = max(sy, 1e-9)

        # 1) 由「初始坐标 + 鼠标位移」重算临时位置（绝对重算，不累积误差）
        tmp = [(iu + dx * sx, iv + dy * sy) for (_fi, _li, iu, iv) in self.selection]

        # 2) 磁吸：在「所有选中点 × 所有吸附点」中找像素距离最近的一对
        targets = _enabled_targets(self.scene)
        off_u = off_v = 0.0
        best = None
        for (u, v) in tmp:
            for (tu, tv) in targets:
                ddx = (tu - u) / sx
                ddy = (tv - v) / sy
                d2 = ddx * ddx + ddy * ddy
                if best is None or d2 < best[0]:
                    best = (d2, tu - u, tv - v)
        thr = self.scene.xqfa_uv_snap_distance
        if best is not None and best[0] <= thr * thr:
            off_u = best[1]
            off_v = best[2]

        # 3) 写回选中 UV 点
        face_count = len(bm.faces)
        for (fi, li, _iu, _iv), (u, v) in zip(self.selection, tmp):
            if fi >= face_count:
                continue
            for k, l in enumerate(bm.faces[fi].loops):
                if k == li:
                    luv = l[uv_layer].uv
                    luv.x = u + off_u
                    luv.y = v + off_v
                    break

        # 4) 写回并刷新（实时展开在确认吸附时统一解算，见 _finish_unwrap）
        bmesh.update_edit_mesh(obj.data)
        if self.area is not None:
            self.area.tag_redraw()

    def _finish_unwrap(self, context):
        """确认吸附后跑一次「实时展开」

        依次尝试两个空转入口（uv.move_on_axis → 原生 0 单位移动），
        位移都是 0，不会移动任何 UV，UV 只会因实时展开解算而改变，
        据此判断这一次是否真的解算成功，否则继续试下一个入口。

        仅在 UV 编辑器开启实时展开、且固定点 ≥2 时执行
        （与 Blender 手册的实时展开前提一致：固定两个及以上 UV 才有意义）。
        """
        if not self.live_unwrap:
            return
        obj = self.obj
        if obj is None or obj.mode != 'EDIT':
            return
        bm = bmesh.from_edit_mesh(obj.data)
        uv_layer = bm.loops.layers.uv.active
        if uv_layer is None or not _has_live_unwrap_pins(bm, uv_layer):
            return

        before = _loop_uv_records(bm, uv_layer, None)

        with context.temp_override(
            window=self.window, area=self.area, region=self.region,
            scene=self.scene, view_layer=self.view_layer,
        ):
            for trigger in (
                _trigger_live_unwrap_move_on_axis,
                _trigger_live_unwrap_translate,
            ):
                if trigger() and _uv_records_changed(obj, before):
                    bmesh.update_edit_mesh(obj.data)
                    if self.area is not None:
                        self.area.tag_redraw()
                    break

    def _restore(self):
        """取消：还原整网格 UV 到进入 modal 时的状态"""
        obj = self.obj
        if obj is None:
            return
        bm = bmesh.from_edit_mesh(obj.data)
        bm.faces.ensure_lookup_table()
        uv_layer = bm.loops.layers.uv.active
        if uv_layer is not None:
            face_count = len(bm.faces)
            for (fi, li, iu, iv) in self.snapshot:
                if fi >= face_count:
                    continue
                for k, l in enumerate(bm.faces[fi].loops):
                    if k == li:
                        luv = l[uv_layer].uv
                        luv.x = iu
                        luv.y = iv
                        break
        bmesh.update_edit_mesh(obj.data)
        if self.area is not None:
            self.area.tag_redraw()


# ---------------------------------------------------------------------------
# 吸附点高亮叠加显示（在 UV 编辑器中绘制）
# ---------------------------------------------------------------------------

_draw_handle = None

# 吸附点圆点的固定显示半径（像素），不随任何设置变化
_POINT_DOT_RADIUS = 3.0


def _append_circle(coords, indices, cx, cy, radius, segments=14):
    """向顶点/索引列表追加一个实心圆（三角扇形）"""
    base = len(coords)
    coords.append((cx, cy))
    for i in range(segments):
        ang = (2.0 * math.pi * i) / segments
        coords.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
    for i in range(segments):
        nxt = (i + 1) % segments
        indices.append((base, base + 1 + i, base + 1 + nxt))


def _convex_hull(points):
    """Andrew monotone chain：返回 UV 空间的凸包顶点（逆时针，去掉共线点）"""
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)

    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)

    return lower[:-1] + upper[:-1]


# 凸包缓存：层指针 -> (点集签名, 凸包顶点)，避免每帧重算
_hull_cache = {}


def _layer_hull(layer):
    """取层的凸包（UV 坐标），按点集签名缓存

    签名用点数与坐标和，点被增删或移动后自动失效；凸包是相似变换不变量，
    所以视野缩放/平移时无需重算。
    """
    points = layer.points
    signature = (
        len(points),
        sum(p.u for p in points),
        sum(p.v for p in points),
    )
    key = layer.as_pointer()
    cached = _hull_cache.get(key)
    if cached is not None and cached[0] == signature:
        return cached[1]

    hull = _convex_hull([(p.u, p.v) for p in points])
    if len(_hull_cache) > 256:
        _hull_cache.clear()
    _hull_cache[key] = (signature, hull)
    return hull


def _draw_uv_snap_overlay():
    context = bpy.context
    scene = getattr(context, 'scene', None)
    region = getattr(context, 'region', None)
    space = getattr(context, 'space_data', None)
    view2d = getattr(region, 'view2d', None)

    if scene is None or not scene.xqfa_uv_snap_show_overlay:
        return

    layers = scene.xqfa_uv_snap_layers
    if not len(layers):
        return

    if region is None or space is None or getattr(space, 'type', '') != 'IMAGE_EDITOR':
        return
    if getattr(space, 'mode', 'UV') != 'UV':
        return

    if view2d is None:
        return

    show_names = scene.xqfa_uv_snap_show_names
    show_all_points = scene.xqfa_uv_snap_show_all_points
    text_size = scene.xqfa_uv_snap_text_size
    active_index = scene.xqfa_uv_snap_active_layer

    gpu.state.blend_set('ALPHA')
    try:
        shader = gpu.shader.from_builtin('UNIFORM_COLOR')

        # 第一遍：画完所有层的高亮区域（填充/描边/吸附点）。
        # 区域渲染只依赖层数据与当前层选择，与「显示层名」开关完全无关；
        # 层名放到第二遍统一绘制，不会打断或覆盖任何层的高亮。
        drawn_layers = []
        for layer_index, layer in enumerate(layers):
            if not layer.enabled or not len(layer.points):
                continue

            is_active = layer_index == active_index
            color = tuple(layer.color)
            rgba = (color[0], color[1], color[2], 1.0)

            # 凸包 -> 区域坐标；凸包对缩放/平移不变，无需每帧重算
            region_pts = []
            for u, v in _layer_hull(layer):
                pos = view2d.view_to_region(u, v, clip=False)
                if pos is None:
                    continue
                region_pts.append((pos[0], pos[1]))
            if not region_pts:
                continue

            fill_alpha = 0.30 if is_active else 0.14
            line_alpha = 1.0 if is_active else 0.55

            # 区域填充（凸多边形可直接扇形三角化）
            if len(region_pts) >= 3:
                indices = [(0, i, i + 1) for i in range(1, len(region_pts) - 1)]
                batch = batch_for_shader(shader, 'TRIS', {"pos": region_pts}, indices=indices)
                shader.uniform_float("color", (rgba[0], rgba[1], rgba[2], fill_alpha))
                batch.draw(shader)

            # 区域描边（闭合一周）
            if len(region_pts) >= 2:
                outline = region_pts + [region_pts[0]]
                batch = batch_for_shader(shader, 'LINE_STRIP', {"pos": outline})
                shader.uniform_float("color", (rgba[0], rgba[1], rgba[2], line_alpha))
                batch.draw(shader)

            # 吸附点：当前层总是显示，「显示全部点」开启时其他层也显示；
            # 固定像素大小，不随文字大小设置变化
            if is_active or show_all_points or len(layer.points) <= 2:
                dot_coords = []
                dot_indices = []
                for p in layer.points:
                    pos = view2d.view_to_region(p.u, p.v, clip=False)
                    if pos is None:
                        continue
                    _append_circle(dot_coords, dot_indices, pos[0], pos[1], _POINT_DOT_RADIUS, segments=10)
                if dot_indices:
                    batch = batch_for_shader(shader, 'TRIS', {"pos": dot_coords}, indices=dot_indices)
                    shader.uniform_float("color", (rgba[0], rgba[1], rgba[2], line_alpha))
                    batch.draw(shader)

            drawn_layers.append((layer, rgba, region_pts))

        # 第二遍：层名统一画在所有高亮之上（颜色同层色、不透明）。
        # 「显示层名」开关只增删这里的文字，对上面的高亮绘制零影响。
        if show_names:
            font_id = 0
            blf.size(font_id, text_size)
            for layer, rgba, region_pts in drawn_layers:
                cx = sum(x for x, _ in region_pts) / len(region_pts)
                cy = sum(y for _, y in region_pts) / len(region_pts)
                blf.color(font_id, rgba[0], rgba[1], rgba[2], 1.0)
                text_w, text_h = blf.dimensions(font_id, layer.name)
                blf.position(font_id, cx - text_w * 0.5, cy - text_h * 0.5, 0)
                blf.draw(font_id, layer.name)
    finally:
        gpu.state.blend_set('NONE')


# ---------------------------------------------------------------------------
# 界面
# ---------------------------------------------------------------------------

class XQFA_UL_UVSnapLayers(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        row = layout.row(align=True)
        row.prop(item, "enabled", text="")
        row.prop(item, "color", text="")
        row.prop(item, "name", text="", emboss=False)
        row.label(text=str(len(item.points)))


class XQFA_PT_UVSnapPoints(bpy.types.Panel):
    bl_label = "UV 吸附点"
    bl_idname = "XQFA_PT_uv_snap_points"
    bl_space_type = 'IMAGE_EDITOR'
    bl_region_type = 'UI'
    bl_category = 'XQFA'

    def draw(self, context):
        layout = self.layout
        scene = context.scene

        col = layout.column(align=True)
        col.prop(scene, "xqfa_uv_snap_show_overlay", text="高亮显示吸附区域")
        row = col.row(align=True)
        row.prop(scene, "xqfa_uv_snap_show_names", text="显示层名")
        row.prop(scene, "xqfa_uv_snap_text_size", text="文字大小")
        col.prop(scene, "xqfa_uv_snap_show_all_points", text="全部点")

        row = layout.row(align=True)
        row.prop(
            scene, "xqfa_uv_snap_enabled",
            text="启用吸附", toggle=True, icon='SNAP_ON',
        )
        row.prop(scene, "xqfa_uv_snap_distance", text="距离")

        row = layout.row()
        row.template_list(
            "XQFA_UL_UVSnapLayers", "",
            scene, "xqfa_uv_snap_layers",
            scene, "xqfa_uv_snap_active_layer",
            rows=4,
        )
        col2 = row.column(align=True)
        col2.operator(XQFA_OT_UVSnapAddLayer.bl_idname, icon='ADD', text="")
        col2.operator(XQFA_OT_UVSnapRemoveLayer.bl_idname, icon='REMOVE', text="")
        col2.separator()
        col2.operator(XQFA_OT_UVSnapLoadPreset.bl_idname, icon='IMPORT', text="")
        col2.operator(XQFA_OT_UVSnapSavePreset.bl_idname, icon='EXPORT', text="")

        row = layout.row(align=True)
        row.operator(XQFA_OT_UVSnapAddSelected.bl_idname, text="指定")
        row.operator(XQFA_OT_UVSnapClearLayer.bl_idname, text="清空")


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------

classes = (
    XQFA_UVSnapPoint,
    XQFA_UVSnapLayer,
    XQFA_OT_UVSnapAddLayer,
    XQFA_OT_UVSnapRemoveLayer,
    XQFA_OT_UVSnapClearLayer,
    XQFA_OT_UVSnapAddSelected,
    XQFA_OT_UVSnapSavePreset,
    XQFA_OT_UVSnapLoadPreset,
    XQFA_OT_UVSnapMove,
    XQFA_UL_UVSnapLayers,
    XQFA_PT_UVSnapPoints,
)

_addon_keymaps = []


def _register_keymaps():
    """把「吸附移动」绑到 UV 编辑器的 G 键

    UV 编辑器的原生键位表本身 space_type 就是 EMPTY，必须保持一致，
    否则会创建一个永远不会被查询到的孤儿键位表。
    本操作符的 poll 会在「未开启吸附 / 没有吸附点 / 非编辑模式」时返回 False，
    此时 Blender 会继续匹配下一个键位项，即原生 transform.translate。
    """
    wm = getattr(bpy.context, 'window_manager', None)
    if wm is None:
        return
    kc = getattr(wm, 'keyconfigs', None)
    addon_kc = getattr(kc, 'addon', None) if kc is not None else None
    if addon_kc is None:
        return
    km = addon_kc.keymaps.new(name='UV Editor', space_type='EMPTY')
    kmi = km.keymap_items.new(XQFA_OT_UVSnapMove.bl_idname, 'G', 'PRESS')
    _addon_keymaps.append((km, kmi))


def _unregister_keymaps():
    for km, kmi in _addon_keymaps:
        try:
            km.keymap_items.remove(kmi)
        except Exception:
            pass
    _addon_keymaps.clear()


def register():
    for cls in classes:
        bpy.utils.register_class(cls)

    # 场景级属性：数据随 .blend 保存，同一文件内所有物体/UV 共享
    bpy.types.Scene.xqfa_uv_snap_layers = bpy.props.CollectionProperty(type=XQFA_UVSnapLayer)
    bpy.types.Scene.xqfa_uv_snap_active_layer = bpy.props.IntProperty(default=0)
    bpy.types.Scene.xqfa_uv_snap_show_overlay = bpy.props.BoolProperty(
        name="高亮显示吸附点", default=True,
    )
    bpy.types.Scene.xqfa_uv_snap_show_names = bpy.props.BoolProperty(
        name="显示层名", default=True,
    )
    bpy.types.Scene.xqfa_uv_snap_show_all_points = bpy.props.BoolProperty(
        name="显示全部点",
        description="开启后所有启用层的吸附点都显示圆点；关闭时只有当前层显示",
        default=False,
    )
    bpy.types.Scene.xqfa_uv_snap_text_size = bpy.props.IntProperty(
        name="文字大小", default=14, min=6, max=48,
    )
    bpy.types.Scene.xqfa_uv_snap_enabled = bpy.props.BoolProperty(
        name="启用吸附",
        description="开启后，UV 编辑器中的 G 键为吸附移动；关闭时回退为原生移动",
        default=False,
    )
    bpy.types.Scene.xqfa_uv_snap_distance = bpy.props.FloatProperty(
        name="吸附距离",
        description="移动时距离吸附点多少像素以内即触发吸附",
        default=12.0, min=1.0, max=100.0,
    )

    global _draw_handle
    if _draw_handle is None:
        _draw_handle = bpy.types.SpaceImageEditor.draw_handler_add(
            _draw_uv_snap_overlay, (), 'WINDOW', 'POST_PIXEL'
        )

    _register_keymaps()


def unregister():
    global _draw_handle

    _unregister_keymaps()

    if _draw_handle is not None:
        bpy.types.SpaceImageEditor.draw_handler_remove(_draw_handle, 'WINDOW')
        _draw_handle = None

    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

    for name in (
        'xqfa_uv_snap_layers',
        'xqfa_uv_snap_active_layer',
        'xqfa_uv_snap_show_overlay',
        'xqfa_uv_snap_show_names',
        'xqfa_uv_snap_show_all_points',
        'xqfa_uv_snap_text_size',
        'xqfa_uv_snap_enabled',
        'xqfa_uv_snap_distance',
    ):
        if hasattr(bpy.types.Scene, name):
            delattr(bpy.types.Scene, name)
