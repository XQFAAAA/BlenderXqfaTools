# type: ignore
import bpy
import gpu
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatVectorProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy.types import PropertyGroup
from gpu_extras.batch import batch_for_shader
import json
import numpy as np
import os

# 新建打包图像的输出通道顺序
_CHANNEL_LEVELS = ('R', 'G', 'B', 'A')

_CHANNEL_ITEMS = (
    ('R', "R", "红色通道"),
    ('G', "G", "绿色通道"),
    ('B', "B", "蓝色通道"),
    ('A', "A", "透明通道"),
)

_CHANNEL_ICONS = ('COLOR_RED', 'COLOR_GREEN', 'COLOR_BLUE', 'IMAGE_ALPHA')


def _get_active_node(context):
    """安全获取节点编辑器中的活动节点；非节点编辑器上下文返回 None"""
    node = getattr(context, "active_node", None)
    if node is not None:
        return node
    space_data = getattr(context, "space_data", None)
    if getattr(space_data, "type", "") != 'NODE_EDITOR':
        return None
    nodes = getattr(getattr(space_data, "edit_tree", None), "nodes", None)
    return nodes.active if nodes is not None else None

def _deferred_add_tex_node(img_name):
    """延迟在节点编辑器中创建图像纹理节点并跟随鼠标
    （等 Operator 对话框关闭后 cursor_location 才会更新）。

    返回内层函数给 bpy.app.timers.register；内层返回 None 即自动取消计时器。
    """
    def _deferred():
        for area in bpy.context.screen.areas:
            if area.type != 'NODE_EDITOR':
                continue
            node_space = None
            node_region = None
            for space in area.spaces:
                if space.type == 'NODE_EDITOR':
                    node_space = space
            for region in area.regions:
                if region.type == 'WINDOW':
                    node_region = region
            if not node_space or not node_region:
                continue

            # 优先添加到当前正在编辑的节点树（支持节点组内）
            edit_tree = getattr(node_space, 'edit_tree', None) or getattr(node_space, 'node_tree', None)
            if edit_tree is None:
                cur_mat = bpy.context.active_object.active_material
                if not cur_mat or not cur_mat.use_nodes:
                    return None
                edit_tree = cur_mat.node_tree

            cur_mat_nodes = edit_tree.nodes
            tex_node = cur_mat_nodes.new('ShaderNodeTexImage')
            tex_node.image = bpy.data.images.get(img_name)
            tex_node.location = node_space.cursor_location

            for n in cur_mat_nodes:
                n.select = False
            tex_node.select = True
            cur_mat_nodes.active = tex_node

            with bpy.context.temp_override(
                area=area, region=node_region, space_data=node_space
            ):
                bpy.ops.node.translate_attach('INVOKE_DEFAULT')
            return None
        return None  # 取消注册计时器

    return _deferred


# ---------------------------------------------------------------- 节点交换
def _node_under_mouse(context, event, space=None, region=None):
    """返回节点编辑器中鼠标位置下的节点（忽略帧节点和隐藏节点）"""
    space = space or context.space_data
    tree = getattr(space, 'edit_tree', None)
    if tree is None:
        return None
    region = region or context.region
    if region is not None and region.type == 'WINDOW':
        # 直接由区域视图反算节点坐标，避免改动 space.cursor_location
        mx, my = region.view2d.region_to_view(event.mouse_region_x, event.mouse_region_y)
    else:
        try:
            space.cursor_location_from_region(event.mouse_region_x, event.mouse_region_y)
        except (AttributeError, RuntimeError):
            return None
        mx, my = space.cursor_location
    dpi = bpy.context.preferences.system.dpi / 72.0

    hits = []
    for node in tree.nodes:
        if node.type == 'FRAME' or node.hide:
            continue
        loc = getattr(node, 'location_absolute', node.location)
        dim_x = node.dimensions.x / dpi
        dim_y = node.dimensions.y / dpi
        if loc.x <= mx <= loc.x + dim_x and loc.y - dim_y <= my <= loc.y:
            # 多个节点重叠时取中心最近的一个
            dist = abs(mx - (loc.x + dim_x / 2)) + abs(my - (loc.y - dim_y / 2))
            hits.append((dist, node))
    if not hits:
        return None
    hits.sort(key=lambda item: item[0])
    return hits[0][1]


def _swap_nodes(tree, node_a, node_b):
    """交换两个节点的连接（连线按 socket 顺序对应到对方，节点位置不变）"""
    def snapshot(node, other):
        inputs = []
        outputs = []
        node_inputs = list(node.inputs)
        node_outputs = list(node.outputs)
        for link in tree.links:
            # 两节点之间的连线交换后含义不明确，直接丢弃
            if link.to_node == other or link.from_node == other:
                continue
            if link.to_node == node and link.to_socket in node_inputs:
                inputs.append((link.from_socket, node_inputs.index(link.to_socket)))
            elif link.from_node == node and link.from_socket in node_outputs:
                outputs.append((node_outputs.index(link.from_socket), link.to_socket))
        return inputs, outputs

    a_inputs, a_outputs = snapshot(node_a, node_b)
    b_inputs, b_outputs = snapshot(node_b, node_a)

    for link in list(tree.links):
        if link.from_node in (node_a, node_b) or link.to_node in (node_a, node_b):
            tree.links.remove(link)

    def restore(inputs, outputs, node):
        for from_socket, index in inputs:
            if index < len(node.inputs):
                tree.links.new(from_socket, node.inputs[index])
        for index, to_socket in outputs:
            if index < len(node.outputs):
                tree.links.new(node.outputs[index], to_socket)

    # B 原有的连接挪到 A 上，A 原有的连接挪到 B 上
    restore(b_inputs, b_outputs, node_a)
    restore(a_inputs, a_outputs, node_b)


# ---------------------------------------------------------------- 拖动高亮
_swap_draw_handle = None


def _draw_polyline_2d(points, width, color):
    shader = gpu.shader.from_builtin('POLYLINE_SMOOTH_COLOR')
    shader.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
    shader.uniform_float("lineWidth", width)
    batch = batch_for_shader(
        shader, 'LINE_STRIP',
        {"pos": points, "color": [color] * len(points)},
    )
    batch.draw(shader)


def _node_region_bounds(region, node):
    """节点外框在指定区域内的像素坐标"""
    dpi = bpy.context.preferences.system.dpi / 72.0
    loc = getattr(node, 'location_absolute', node.location)
    view2d = region.view2d
    x1, y1 = view2d.view_to_region((loc.x + 1.0) * dpi, (loc.y + 1.0) * dpi, clip=False)
    x2, y2 = view2d.view_to_region(
        (loc.x + 1.0) * dpi + node.dimensions.x,
        (loc.y + 1.0) * dpi - node.dimensions.y,
        clip=False,
    )
    pad = 4.0
    return (min(x1, x2) - pad, min(y1, y2) - pad, max(x1, x2) + pad, max(y1, y2) + pad)


def _draw_swap_overlay(op):
    """拖动时绘制高亮轨迹与起止节点边框"""
    area = getattr(op, '_area', None)
    region = getattr(op, '_region', None)
    if area is None or area.type != 'NODE_EDITOR' or region is None:
        return
    space = area.spaces.active
    tree = getattr(space, 'edit_tree', None)
    if tree is None or not hasattr(op, '_mouse_x'):
        return

    gpu.state.blend_set('ALPHA')
    color = (1.0, 0.55, 0.15, 0.9)

    start = tree.nodes.get(getattr(op, '_start_name', ''))
    target = tree.nodes.get(getattr(op, '_target_name', '') or '')
    for node in (start, target):
        if node is None:
            continue
        x1, y1, x2, y2 = _node_region_bounds(op._region, node)
        _draw_polyline_2d([(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)], 3.0, color)

    sx, sy = op._start_mouse
    _draw_polyline_2d([(sx, sy), (op._mouse_x, op._mouse_y)], 3.0, color)
    gpu.state.blend_set('NONE')


def _remove_swap_overlay():
    global _swap_draw_handle
    if _swap_draw_handle is not None:
        try:
            bpy.types.SpaceNodeEditor.draw_handler_remove(_swap_draw_handle, 'WINDOW')
        except (RuntimeError, ValueError):
            pass
        _swap_draw_handle = None


def _add_swap_overlay(op):
    global _swap_draw_handle
    _remove_swap_overlay()
    _swap_draw_handle = bpy.types.SpaceNodeEditor.draw_handler_add(
        _draw_swap_overlay, (op,), 'WINDOW', 'POST_PIXEL',
    )


class XQFA_OT_swap_nodes(bpy.types.Operator):
    """Shift+Ctrl+Alt+右键从一个节点拖到另一个节点，交换两者的连接（位置不变）"""
    bl_idname = "xqfa.swap_nodes"
    bl_label = "交换节点连接"
    bl_options = {'REGISTER', 'UNDO'}

    def invoke(self, context, event):
        space = context.space_data
        if space is None or space.type != 'NODE_EDITOR':
            return {'CANCELLED'}
        tree = space.edit_tree
        if tree is None or not tree.is_editable:
            return {'CANCELLED'}
        self._area = context.area
        self._region = context.region
        self._space = space
        node = _node_under_mouse(context, event, space, self._region)
        if node is None:
            return {'CANCELLED'}

        self._start_name = node.name
        self._target_name = ''
        self._start_mouse = (event.mouse_region_x, event.mouse_region_y)
        self._mouse_x, self._mouse_y = self._start_mouse
        _add_swap_overlay(self)
        context.window_manager.modal_handler_add(self)
        if context.window is not None:
            context.window.cursor_modal_set('CROSSHAIR')
        if context.area is not None:
            context.area.tag_redraw()
        return {'RUNNING_MODAL'}

    def _end_modal(self, context):
        if context.window is not None:
            context.window.cursor_modal_restore()
        _remove_swap_overlay()
        area = context.area or getattr(self, '_area', None)
        if area is not None:
            area.tag_redraw()

    def modal(self, context, event):
        if event.type == 'MOUSEMOVE':
            self._mouse_x = event.mouse_region_x
            self._mouse_y = event.mouse_region_y
            target = _node_under_mouse(context, event, self._space, self._region)
            self._target_name = (
                target.name if target is not None and target.name != self._start_name else ''
            )
            area = context.area or getattr(self, '_area', None)
            if area is not None:
                area.tag_redraw()
            return {'RUNNING_MODAL'}
        if event.type == 'ESC' or event.type == 'WINDOW_DEACTIVATE':
            self._end_modal(context)
            return {'CANCELLED'}
        if event.type in {'RIGHTMOUSE', 'LEFTMOUSE'} and event.value == 'RELEASE':
            self._end_modal(context)
            if event.type != 'RIGHTMOUSE':
                return {'CANCELLED'}
            tree = getattr(self._space, 'edit_tree', None)
            if tree is None or not tree.is_editable:
                return {'CANCELLED'}
            start = tree.nodes.get(getattr(self, '_start_name', ''))
            target = _node_under_mouse(context, event, self._space, self._region)
            if start is None or target is None or target == start:
                return {'CANCELLED'}
            _swap_nodes(tree, start, target)
            for node in tree.nodes:
                node.select = False
            start.select = True
            target.select = True
            tree.nodes.active = target
            return {'FINISHED'}
        return {'RUNNING_MODAL'}


class XQFA_OT_detect_normal_format(bpy.types.Operator):
    """基于 Sobel 算子和全图向量化运算的法线格式诊断"""
    bl_idname = "xqfa.detect_normal_format"
    bl_label = "法线格式分析"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        node = _get_active_node(context)
        if not node or node.type != 'TEX_IMAGE' or not node.image:
            self.report({'ERROR'}, "请选择一个法线贴图节点")
            return {'CANCELLED'}

        img = node.image
        w, h = img.size
        
        # 1. 快速读取并重构数据
        pixels = np.empty(w * h * img.channels, dtype=np.float32)
        img.pixels.foreach_get(pixels)
        # 仅提取 R(0) 和 G(1) 通道，重映射到 [-1, 1]
        img_data = pixels.reshape((h, w, img.channels))
        R = img_data[:, :, 0] * 2.0 - 1.0
        G = img_data[:, :, 1] * 2.0 - 1.0

        # 2. 定义 Sobel 算子进行梯度提取
        # dx_kernel 捕捉水平边缘，dy_kernel 捕捉垂直边缘
        def sobel_v(a):
            """向量化 Sobel 计算"""
            # 计算 R 通道在 X 方向的梯度 (Horizontal)
            # 结果 (H-2, W-2)
            dx = (a[0:-2, 2:] + 2*a[1:-1, 2:] + a[2:, 2:]) - \
                 (a[0:-2, 0:-2] + 2*a[1:-1, 0:-2] + a[2:, 0:-2])
            # 计算 G 通道在 Y 方向的梯度 (Vertical)
            dy = (a[2:, 0:-2] + 2*a[2:, 1:-1] + a[2:, 2:]) - \
                 (a[0:-2, 0:-2] + 2*a[0:-2, 1:-1] + a[0:-2, 2:])
            return dx, dy

        # 3. 执行核心分析
        # 我们关注 R 通道的 X 变化与 G 通道的 Y 变化之间的相关性
        dR_dx, _ = sobel_v(R)
        _, dG_dy = sobel_v(G)

        # 核心逻辑：在 OpenGL 中，R+ 对应向右，G+ 对应向上。
        # 当表面凸起时，dR/dx 与 dG/dy 的乘积在特定光照模型下具有统计学特征。
        # 这里的判定逻辑基于切线空间坐标系的数学一致性。
        score_map = dR_dx * dG_dy
        
        # 过滤掉变化极小的平坦区域 (阈值控制)
        threshold = 0.01
        valid_mask = np.abs(score_map) > threshold
        valid_scores = score_map[valid_mask]

        if valid_scores.size == 0:
            self.report({'WARNING'}, "分析失败：贴图过于平滑，无法提取特征")
            return {'FINISHED'}

        # 4. 判定结果
        final_score = np.sum(valid_scores)
        
        # 根据统计概率，OpenGL 格式在 Blender 采样下通常呈现正相关性
        if final_score > 0:
            res_str = "OpenGL (Y+)"
            confidence = (np.sum(valid_scores > 0) / valid_scores.size) * 100
        else:
            res_str = "DirectX (Y-)"
            confidence = (np.sum(valid_scores < 0) / valid_scores.size) * 100

        # 5. 输出报告
        msg = f"判定结果: {res_str} | 置信度: {confidence:.1f}% | 有效像素占比: {(valid_scores.size / score_map.size)*100:.1f}%"
        self.report({'INFO'}, msg)
        
        print(f"--- Sobel 法线分析报告 ---")
        print(f"Score Sum: {final_score:.4f}")
        print(f"Valid Pixels: {valid_scores.size}")
        print(f"Format: {res_str}")
        
        return {'FINISHED'}

class XQFA_OT_ensure_material(bpy.types.Operator):
    """为所有选中的无材质物体创建同名材质"""
    bl_idname = "xqfa.ensure_material"
    bl_label = "批量创建材质"
    bl_description = "遍历选中物体：如果物体没有材质，则创建一个以物体名命名的材质"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.selected_objects is not None and any(
            hasattr(obj.data, 'materials') for obj in context.selected_objects
        )

    def execute(self, context):
        created_count = 0
        assigned_count = 0
        
        for obj in context.selected_objects:
            # 只处理数据块支持材质的物体类型（META 等数据块无 materials 属性）
            if obj.type not in {'MESH', 'CURVE', 'SURFACE', 'FONT'}:
                continue
                
            # 检查物体是否有材质槽且槽位中是否有材质
            has_material = False
            if obj.material_slots:
                for slot in obj.material_slots:
                    if slot.material:
                        has_material = True
                        break
            
            if not has_material:
                # 检查 Blender 数据中是否已经存在同名材质
                mat_name = obj.name
                mat = bpy.data.materials.get(mat_name)
                
                if mat is None:
                    # 创建新材质
                    mat = bpy.data.materials.new(name=mat_name)
                    mat.use_nodes = True  # 默认开启节点以便后续编辑
                    created_count += 1
                
                # 分配材质
                if not obj.data.materials:
                    obj.data.materials.append(mat)
                else:
                    obj.data.materials[0] = mat
                assigned_count += 1

        self.report({'INFO'}, f"材质补全完成：新建 {created_count} 个，分配给 {assigned_count} 个物体")
        return {'FINISHED'}


class XQFA_OT_viewer_to_material(bpy.types.Operator):
    """将合成器 Viewer Node 结果转为打包图片并添加到当前材质"""
    bl_idname = "xqfa.viewer_to_material"
    bl_label = "Viewer 转图像节点"
    bl_description = "执行合成器，将 Viewer Node 结果创建为打包图片，添加到当前活动材质编辑器中"
    bl_options = {'REGISTER', 'UNDO'}

    color_space: bpy.props.EnumProperty(
        name="色彩空间",
        items=[
            ('NON_COLOR', "Non-Color", "保持原始数据不变，适合法线/粗糙度等数据贴图"),
            ('SRGB', "sRGB", "应用 Linear→sRGB gamma 校正，适合颜色贴图"),
        ],
        default='NON_COLOR',
    )

    @classmethod
    def poll(cls, context):
        return (context.active_object is not None and
                context.active_object.active_material is not None)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=300)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, 'color_space', expand=True)

    def execute(self, context):
        scene = context.scene

        # 1. 检查合成器节点树（Blender 5.0+ 用 compositing_node_group，旧版用 node_tree）
        node_tree = getattr(scene, 'compositing_node_group', None) or getattr(scene, 'node_tree', None)
        if not scene.use_nodes or not node_tree:
            self.report({'ERROR'}, "场景未启用合成器节点")
            return {'CANCELLED'}
        viewer_nodes = [n for n in node_tree.nodes if n.type == 'VIEWER']
        if not viewer_nodes:
            self.report({'ERROR'}, "合成器中没有 Viewer Node")
            return {'CANCELLED'}

        # 2. 执行合成器
        bpy.ops.render.render(write_still=False)

        # 3. 获取 Viewer 结果图片
        viewer_img = bpy.data.images.get("Viewer Node")
        if not viewer_img or viewer_img.size[0] == 0:
            self.report({'ERROR'}, "Viewer Node 结果无效，请确保 Viewer 已连接输入并重新执行")
            return {'CANCELLED'}

        # 4. 创建新图片并打包
        new_name = "Viewer_Result"
        while bpy.data.images.get(new_name):
            if "." not in new_name:
                new_name = new_name + ".001"
            else:
                parts = new_name.rsplit(".", 2)
                base = ".".join(parts[:-1]) if len(parts) > 1 else parts[0]
                num = int(parts[-1]) + 1
                new_name = "{}.{:03d}".format(base, num)

        new_img = bpy.data.images.new(
            name=new_name,
            width=viewer_img.size[0],
            height=viewer_img.size[1],
            alpha=True,
        )
        if self.color_space == 'SRGB':
            # Linear → sRGB gamma 校正 (numpy 向量化)
            w, h = viewer_img.size
            pixels = np.empty(w * h * viewer_img.channels, dtype=np.float32)
            viewer_img.pixels.foreach_get(pixels)
            pixels = pixels.reshape(h, w, viewer_img.channels)
            rgb = pixels[:, :, :3]
            mask = rgb <= 0.0031308
            rgb[mask] *= 12.92
            rgb[~mask] = 1.055 * np.power(rgb[~mask], 1.0 / 2.4) - 0.055
            new_img.pixels.foreach_set(pixels.ravel())
        else:
            new_img.pixels.foreach_set(viewer_img.pixels[:])
        new_img.alpha_mode = 'CHANNEL_PACKED'
        new_img.pack()
        # 打包后再设色彩空间，避免像素数据被重新解释
        new_img.colorspace_settings.name = 'sRGB' if self.color_space == 'SRGB' else 'Non-Color'

        # 5. 延迟添加节点：等对话框关闭后 cursor_location 才会更新
        bpy.app.timers.register(_deferred_add_tex_node(new_img.name), first_interval=0.05)

        cs_label = "sRGB" if self.color_space == 'SRGB' else "Non-Color"
        self.report({'INFO'}, f"已创建打包图片 '{new_img.name}' ({new_img.size[0]}x{new_img.size[1]}, {cs_label})")
        return {'FINISHED'}


class XQFA_PackedImageSettings(PropertyGroup):
    """新建打包图像的当前参数（对话框与预设共用）"""
    image_name: StringProperty(
        name="图像名称",
        default="NewPacked",
        description="新建图像的名称",
    )

    width: IntProperty(
        name="宽度",
        default=1024,
        min=4,
        max=16384,
        description="图像宽度（像素）",
    )

    height: IntProperty(
        name="高度",
        default=1024,
        min=4,
        max=16384,
        description="图像高度（像素）",
    )

    default_color: FloatVectorProperty(
        name="默认颜色",
        subtype='COLOR',
        size=4,
        default=(0.5, 0.5, 0.5, 1.0),
        min=0.0,
        max=1.0,
        description="填充图像的 RGBA 默认颜色",
    )


class XQFA_PackedImagePresetRow(PropertyGroup):
    """打包图像预设中的一行通道设置"""
    image: PointerProperty(name="图像", type=bpy.types.Image)
    channel: EnumProperty(items=_CHANNEL_ITEMS, default='R')
    invert: BoolProperty(default=False)


class XQFA_PackedImagePreset(PropertyGroup):
    """新建打包图像的参数预设"""
    name: StringProperty(
        name="图像名称",
        default="NewPacked",
    )

    width: IntProperty(
        name="宽度",
        default=1024,
        min=4,
        max=16384,
    )

    height: IntProperty(
        name="高度",
        default=1024,
        min=4,
        max=16384,
    )

    color: FloatVectorProperty(
        name="颜色",
        subtype='COLOR',
        size=4,
        default=(0.5, 0.5, 0.5, 1.0),
        min=0.0,
        max=1.0,
    )

    rows: CollectionProperty(type=XQFA_PackedImagePresetRow)


# 新建打包图像的分辨率快捷按钮（边长, 显示文字）
_PACKED_IMAGE_RESOLUTIONS = ((256, "256"), (512, "512"), (1024, "1K"), (2048, "2K"), (4096, "4K"))

# 节点交换快捷键的 keymap 项（register 时创建，unregister 时移除）
_swap_keymap = None


def _ensure_packed_image_rows(scene):
    """保证场景中有固定的 R/G/B/A 四行通道来源"""
    rows = scene.xqfa_packed_image_rows
    if len(rows) != len(_CHANNEL_LEVELS):
        rows.clear()
        for level in _CHANNEL_LEVELS:
            row = rows.add()
            row.channel = level
    return rows


def _copy_rows_to_preset(rows, preset):
    preset.rows.clear()
    for row in rows:
        preset_row = preset.rows.add()
        preset_row.image = row.image
        preset_row.channel = row.channel
        preset_row.invert = row.invert


def _apply_preset_rows(preset, rows):
    # 旧版预设没有通道行数据，应用时保留当前行设置
    if len(preset.rows) == 0:
        return
    for index, row in enumerate(rows):
        if index < len(preset.rows):
            preset_row = preset.rows[index]
            row.image = preset_row.image
            row.channel = preset_row.channel
            row.invert = preset_row.invert
        else:
            row.image = None
            row.channel = _CHANNEL_LEVELS[index]
            row.invert = False


# 预设保存在插件目录，跨工程复用
_PRESETS_FILE = os.path.join(os.path.dirname(__file__), "packed_image_presets.json")


def _save_presets(scene):
    """把当前场景的预设写入插件目录的 JSON 文件"""
    payload = []
    for preset in scene.xqfa_packed_image_presets:
        payload.append({
            'name': preset.name,
            'width': preset.width,
            'height': preset.height,
            'color': list(preset.color),
            'rows': [
                {
                    'image': row.image.name if row.image is not None else "",
                    'channel': row.channel,
                    'invert': bool(row.invert),
                }
                for row in preset.rows
            ],
        })
    try:
        with open(_PRESETS_FILE, 'w', encoding='utf-8') as file:
            json.dump(payload, file, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _load_presets(scene):
    """从插件目录的 JSON 文件读取预设；文件不存在时先把当前预设导出"""
    if not os.path.exists(_PRESETS_FILE):
        _save_presets(scene)
        return
    try:
        with open(_PRESETS_FILE, 'r', encoding='utf-8') as file:
            payload = json.load(file)
    except (OSError, ValueError):
        return
    if not isinstance(payload, list):
        return

    presets = scene.xqfa_packed_image_presets
    presets.clear()
    for item in payload:
        if not isinstance(item, dict):
            continue
        preset = presets.add()
        preset.name = item.get('name') or "NewPacked"
        preset.width = item.get('width', 1024)
        preset.height = item.get('height', 1024)
        color = item.get('color')
        if isinstance(color, list) and len(color) == 4:
            preset.color = color
        for row_item in item.get('rows') or []:
            if not isinstance(row_item, dict):
                continue
            row = preset.rows.add()
            image_name = row_item.get('image') or ""
            # 跨工程时来源图像可能不存在，缺失则留空
            row.image = bpy.data.images.get(image_name) if image_name else None
            channel = row_item.get('channel')
            if channel in _CHANNEL_LEVELS:
                row.channel = channel
            row.invert = bool(row_item.get('invert'))


def _load_presets_all_scenes(dummy=None):
    """打开工程后把插件里的预设同步到各场景（load_post 处理函数）"""
    for scene in bpy.data.scenes:
        _load_presets(scene)


def _draw_preset_grid(layout, presets, active_index, node_name=""):
    """预设按钮固定每行 3 个，行与行之间紧凑（对话框与节点共用）"""
    col = layout.column(align=True)
    for start in range(0, len(presets), 3):
        preset_row = col.row(align=True)
        for index in range(start, min(start + 3, len(presets))):
            op = preset_row.operator(
                XQFA_OT_apply_packed_image_preset.bl_idname,
                text=presets[index].name,
                translate=False,
                depress=(index == active_index),
            )
            op.preset_index = index
            op.node_name = node_name


class XQFA_OT_create_packed_image(bpy.types.Operator):
    """创建指定颜色的纯色图片并打包到当前材质"""
    bl_idname = "xqfa.create_packed_image"
    bl_label = "新建打包图像"
    bl_description = "创建纯色图片，打包到 .blend 并添加到当前材质的图像纹理节点；可把当前参数保存为预设"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.active_object is not None and
                context.active_object.active_material is not None)

    def invoke(self, context, event):
        _ensure_packed_image_rows(context.scene)
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        settings = scene.xqfa_packed_image_settings
        presets = scene.xqfa_packed_image_presets

        layout.prop(settings, 'image_name', text="")

        rows = _ensure_packed_image_rows(scene)
        has_sources = any(row.image is not None for row in rows)

        # 有来源图像时分辨率由来源决定，按钮置灰
        res_row = layout.row(align=True)
        res_row.enabled = not has_sources
        for size, label in _PACKED_IMAGE_RESOLUTIONS:
            op = res_row.operator(
                XQFA_OT_set_packed_image_resolution.bl_idname,
                text=label,
                depress=(not has_sources and settings.width == size and settings.height == size),
            )
            op.size = size

        layout.prop(settings, 'default_color', text="")

        # 通道来源：默认折叠；四行可选图像与通道，未选图像时保留默认颜色
        header, panel = layout.panel("xqfa_packed_image_sources", default_closed=True)
        header.label(text="通道来源")
        if panel is not None:
            for index, row in enumerate(rows):
                row_ui = panel.row(align=True)
                row_ui.label(text="", icon=_CHANNEL_ICONS[index])
                op = row_ui.operator(XQFA_OT_pick_pack_row_image.bl_idname, text="", icon='EYEDROPPER')
                op.row_index = index
                row_ui.template_ID(row, 'image', text="")
                channel_col = row_ui.row(align=True)
                channel_col.ui_units_x = 4.5
                channel_col.prop(row, 'channel', text="")
                row_ui.prop(row, 'invert', text="")
            if has_sources:
                panel.label(text="有来源图像时，分辨率取来源图像最大值")

        # 预设以名称标识，名称与当前图像名称一致的视为选中
        active_index = -1
        for index, preset in enumerate(presets):
            if preset.name == settings.image_name:
                active_index = index
                break

        row = layout.row(align=True)
        row.label(text="预设")
        row.operator(XQFA_OT_add_packed_image_preset.bl_idname, text="", icon='ADD')
        remove_col = row.row(align=True)
        remove_col.enabled = active_index != -1
        remove_col.operator(XQFA_OT_remove_packed_image_preset.bl_idname, text="", icon='REMOVE')

        if len(presets) == 0:
            layout.label(text="点击 + 保存当前参数为预设", icon='INFO')
        else:
            _draw_preset_grid(layout, presets, active_index)

    def execute(self, context):
        settings = context.scene.xqfa_packed_image_settings

        # 1. 检查活动材质
        mat = context.active_object.active_material
        if not mat.use_nodes:
            mat.use_nodes = True

        # 2. 按通道行合成打包图像（无来源时使用分辨率按钮与默认颜色）
        rows = _ensure_packed_image_rows(context.scene)
        result = _build_packed_image(
            rows, settings.image_name or "NewPacked", settings.width, settings.default_color)
        if result is None:
            self.report({'ERROR'}, "无法创建图像：请检查分辨率设置")
            return {'CANCELLED'}
        name, w, h = result

        # 3. 延迟添加节点：等对话框关闭后 cursor_location 才会更新
        bpy.app.timers.register(_deferred_add_tex_node(name), first_interval=0.05)

        self.report({'INFO'}, f"已创建打包图像 '{name}' ({w}x{h})")
        return {'FINISHED'}


class XQFA_OT_add_packed_image_preset(bpy.types.Operator):
    """把当前参数保存为预设（同名预设会被更新）"""
    bl_idname = "xqfa.add_packed_image_preset"
    bl_label = "保存为预设"
    bl_description = "把当前名称、分辨率、颜色保存为预设；名称相同则更新该预设"
    bl_options = {'REGISTER'}

    node_name: StringProperty(default="")

    def execute(self, context):
        scene = context.scene
        presets = scene.xqfa_packed_image_presets
        if self.node_name:
            tree = _tree_containing_node(context, self.node_name)
            node = tree.nodes.get(self.node_name) if tree is not None else None
            if node is None:
                return {'CANCELLED'}
            name = node.image_name or "NewPacked"
            width = height = node.size
            color = node.color
            rows = _ensure_node_channel_rows(node)
        else:
            settings = scene.xqfa_packed_image_settings
            name = settings.image_name or "NewPacked"
            width = settings.width
            height = settings.height
            color = settings.default_color
            rows = _ensure_packed_image_rows(scene)

        # 以名称为唯一标识：同名预设直接更新
        for preset in presets:
            if preset.name == name:
                preset.width = width
                preset.height = height
                preset.color = color
                _copy_rows_to_preset(rows, preset)
                _save_presets(scene)
                self.report({'INFO'}, f"已更新预设 '{name}'")
                return {'FINISHED'}

        preset = presets.add()
        preset.name = name
        preset.width = width
        preset.height = height
        preset.color = color
        _copy_rows_to_preset(rows, preset)
        _save_presets(scene)
        self.report({'INFO'}, f"已添加预设 '{name}'")
        return {'FINISHED'}


class XQFA_OT_apply_packed_image_preset(bpy.types.Operator):
    """点击应用预设；Shift+点击删除该预设"""
    bl_idname = "xqfa.apply_packed_image_preset"
    bl_label = "应用预设"
    bl_description = "点击应用此预设；Shift+点击删除此预设"
    bl_options = {'REGISTER'}

    preset_index: IntProperty(default=-1)
    node_name: StringProperty(default="")

    def invoke(self, context, event):
        if event.shift:
            presets = context.scene.xqfa_packed_image_presets
            if 0 <= self.preset_index < len(presets):
                presets.remove(self.preset_index)
                _save_presets(context.scene)
                self.report({'INFO'}, "已删除预设")
            return {'FINISHED'}
        return self.execute(context)

    def execute(self, context):
        presets = context.scene.xqfa_packed_image_presets
        if not (0 <= self.preset_index < len(presets)):
            return {'CANCELLED'}
        preset = presets[self.preset_index]

        if self.node_name:
            tree = _tree_containing_node(context, self.node_name)
            node = tree.nodes.get(self.node_name) if tree is not None else None
            if node is None:
                return {'CANCELLED'}
            node.image_name = preset.name
            node.size = min(preset.width, preset.height)
            node.color = preset.color
            rows = _ensure_node_channel_rows(node)
        else:
            settings = context.scene.xqfa_packed_image_settings
            settings.image_name = preset.name
            settings.width = preset.width
            settings.height = preset.height
            settings.default_color = preset.color
            rows = _ensure_packed_image_rows(context.scene)

        _apply_preset_rows(preset, rows)
        return {'FINISHED'}


class XQFA_OT_set_packed_image_resolution(bpy.types.Operator):
    """把新建图像的分辨率设为该边长"""
    bl_idname = "xqfa.set_packed_image_resolution"
    bl_label = "分辨率"
    bl_options = {'REGISTER'}

    size: IntProperty(default=1024, min=4, max=16384)

    def execute(self, context):
        settings = context.scene.xqfa_packed_image_settings
        settings.width = self.size
        settings.height = self.size
        return {'FINISHED'}


class XQFA_OT_remove_packed_image_preset(bpy.types.Operator):
    """删除名称与当前一致的预设"""
    bl_idname = "xqfa.remove_packed_image_preset"
    bl_label = "删除预设"
    bl_description = "删除名称与当前图像名称一致的预设；也可以 Shift+点击预设按钮删除"
    bl_options = {'REGISTER'}

    node_name: StringProperty(default="")

    def execute(self, context):
        presets = context.scene.xqfa_packed_image_presets
        if self.node_name:
            tree = _tree_containing_node(context, self.node_name)
            node = tree.nodes.get(self.node_name) if tree is not None else None
            if node is None:
                return {'CANCELLED'}
            target_name = node.image_name
        else:
            target_name = context.scene.xqfa_packed_image_settings.image_name

        for index, preset in enumerate(presets):
            if preset.name == target_name:
                preset_name = preset.name
                presets.remove(index)
                _save_presets(context.scene)
                self.report({'INFO'}, f"已删除预设 '{preset_name}'")
                return {'FINISHED'}
        self.report({'WARNING'}, "当前名称没有对应的预设")
        return {'CANCELLED'}


class XQFA_OT_duplicate_packed_image(bpy.types.Operator):
    """复制活动图像节点的图像为打包图像"""
    bl_idname = "xqfa.duplicate_packed_image"
    bl_label = "复制为打包图像"
    bl_description = "复制活动图像节点的分辨率与像素数据，创建一张打包到 .blend 的新图像并添加到当前材质"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        node = _get_active_node(context)
        return (node is not None and
                node.type == 'TEX_IMAGE' and
                node.image is not None and
                context.active_object is not None and
                context.active_object.active_material is not None)

    def execute(self, context):
        # 1. 检查活动图像节点
        node = _get_active_node(context)
        if not node or node.type != 'TEX_IMAGE' or not node.image:
            self.report({'ERROR'}, "请先选择一个图像纹理节点")
            return {'CANCELLED'}
        src_img = node.image
        w, h = src_img.size
        if w <= 0 or h <= 0:
            self.report({'ERROR'}, "源图像无效")
            return {'CANCELLED'}

        # 2. 检查活动材质
        mat = context.active_object.active_material
        if not mat:
            self.report({'ERROR'}, "当前物体没有活动材质")
            return {'CANCELLED'}
        if not mat.use_nodes:
            mat.use_nodes = True

        # 3. 自动去重图像名称
        name = src_img.name
        base_name = name
        idx = 1
        while bpy.data.images.get(name):
            name = f"{base_name}.{idx:03d}"
            idx += 1

        # 4. 创建新图像并复制像素数据（统一转为4通道）
        # 新建图像的默认色彩空间可能被其他插件改写，这里先显式对齐源图像，
        # 避免像素写入与打包时按错误的色彩空间解释
        src_colorspace = src_img.colorspace_settings.name
        new_img = bpy.data.images.new(name=name, width=w, height=h, alpha=True)
        new_img.colorspace_settings.name = src_colorspace
        pixels = np.empty(w * h * src_img.channels, dtype=np.float32)
        src_img.pixels.foreach_get(pixels)
        data = pixels.reshape(h, w, src_img.channels)
        rgba = np.zeros((h, w, 4), dtype=np.float32)
        rgba[:, :, :3] = data[:, :, :3]
        if src_img.channels >= 4:
            rgba[:, :, 3] = data[:, :, 3]
        else:
            rgba[:, :, 3] = 1.0

        # 浮点图像的像素缓冲是场景线性的，而 8bit 缓冲按色彩空间编码存储（如 sRGB），
        # 直接照抄会被再次解码导致颜色变暗，需先做 Linear→sRGB 编码
        if src_img.is_float and 'srgb' in src_colorspace.lower():
            rgb = rgba[:, :, :3]
            mask = rgb <= 0.0031308
            rgb[mask] *= 12.92
            rgb[~mask] = 1.055 * np.power(np.maximum(rgb[~mask], 0.0), 1.0 / 2.4) - 0.055

        new_img.pixels.foreach_set(rgba.ravel())

        # 5. 打包后再对齐一次色彩空间，防止打包过程把它重置为默认值
        new_img.alpha_mode = 'CHANNEL_PACKED'
        new_img.pack()
        new_img.colorspace_settings.name = src_colorspace

        # 6. 延迟添加节点：等对话框关闭后 cursor_location 才会更新
        bpy.app.timers.register(_deferred_add_tex_node(name), first_interval=0.05)

        self.report({'INFO'}, f"已复制图像 '{src_img.name}' 为打包图像 '{name}' ({w}x{h})")
        return {'FINISHED'}


# ---------------------------------------------------------------- 通道合成


class XQFA_ChannelPackRow(PropertyGroup):
    """通道合成的一行：输出通道对应的来源图像节点与通道"""
    source_node: StringProperty(
        name="来源节点",
        default="",
        description="来源图像纹理节点的名称",
    )

    channel: EnumProperty(
        name="通道",
        items=_CHANNEL_ITEMS,
        default='R',
        description="从来源图像中取用的通道",
    )

    invert: BoolProperty(
        name="反转",
        default=False,
        description="反转该通道（通常用于反转法线 Y）",
    )


class XQFA_ChannelPackPresetRow(PropertyGroup):
    """通道合成预设中的一行"""
    source_node: StringProperty(default="")
    channel: EnumProperty(items=_CHANNEL_ITEMS, default='R')
    invert: BoolProperty(default=False)


class XQFA_ChannelPackPreset(PropertyGroup):
    """通道合成的参数预设"""
    name: StringProperty(
        name="图像名称",
        default="ChannelPack",
    )

    rows: CollectionProperty(type=XQFA_ChannelPackPresetRow)


class XQFA_ChannelPackSettings(PropertyGroup):
    """通道合成的当前参数"""
    image_name: StringProperty(
        name="图像名称",
        default="ChannelPack",
        description="合成图像的名称",
    )


def _ensure_channel_pack_rows(scene):
    """保证场景中有固定的 R/G/B/A 四行"""
    rows = scene.xqfa_channel_pack_rows
    if len(rows) != len(_CHANNEL_LEVELS):
        rows.clear()
        for level in _CHANNEL_LEVELS:
            row = rows.add()
            row.channel = level
    return rows


def _channel_pack_tree(context):
    """当前节点编辑器正在编辑的树，找不到时退回活动材质的节点树"""
    space = getattr(context, 'space_data', None)
    if space is not None and getattr(space, 'type', '') == 'NODE_EDITOR':
        tree = getattr(space, 'edit_tree', None)
        if tree is not None:
            return tree
    obj = getattr(context, 'active_object', None)
    mat = obj.active_material if obj is not None else None
    if mat is not None and mat.use_nodes:
        return mat.node_tree
    return None


def _image_source_nodes(tree):
    if tree is None:
        return []
    return [n for n in tree.nodes if n.type == 'TEX_IMAGE' and n.image is not None]


def _channel_pack_source_label(tree, row):
    if tree is not None and row.source_node:
        node = tree.nodes.get(row.source_node)
        if node is not None and node.type == 'TEX_IMAGE' and node.image is not None:
            return node.image.name
    return "选择图像"


def _read_source_channel(tree, row, width, height):
    """读取某一行来源图像指定通道的像素；无有效来源时返回 None"""
    node = tree.nodes.get(row.source_node) if (tree is not None and row.source_node) else None
    if node is None or node.type != 'TEX_IMAGE' or node.image is None:
        return None
    image = node.image
    src_w, src_h = image.size
    if src_w <= 0 or src_h <= 0:
        return None

    channels = image.channels
    buffer = np.empty(src_w * src_h * channels, dtype=np.float32)
    image.pixels.foreach_get(buffer)
    data = buffer.reshape(src_h, src_w, channels)

    level_index = {'R': 0, 'G': 1, 'B': 2, 'A': 3}.get(row.channel, 0)
    if level_index >= channels:
        # 来源没有该通道：RGB 补 0，A 补 1
        src = np.ones((src_h, src_w), dtype=np.float32) if level_index == 3 else \
            np.zeros((src_h, src_w), dtype=np.float32)
    else:
        src = data[:, :, level_index]

    if row.invert:
        src = 1.0 - src

    # 与输出分辨率不一致时用最近邻缩放
    if src_w != width or src_h != height:
        ys = (np.arange(height, dtype=np.int64) * src_h // height).clip(0, src_h - 1)
        xs = (np.arange(width, dtype=np.int64) * src_w // width).clip(0, src_w - 1)
        src = src[np.ix_(ys, xs)]
    return src.astype(np.float32, copy=False)


def _build_channel_pack_image(tree, rows, image_name):
    """按四行设置合成打包图像；成功返回 (图像名, 来源节点名列表)，否则 None"""
    sources = []
    for row in rows:
        node = tree.nodes.get(row.source_node) if row.source_node else None
        if (node is not None and node.type == 'TEX_IMAGE' and node.image is not None and
                node.image.size[0] > 0 and node.image.size[1] > 0):
            sources.append((row, node))
    if not sources:
        return None

    width = max(node.image.size[0] for _, node in sources)
    height = max(node.image.size[1] for _, node in sources)
    rgba = np.zeros((height, width, 4), dtype=np.float32)
    rgba[:, :, 3] = 1.0
    for index, row in enumerate(rows):
        data = _read_source_channel(tree, row, width, height)
        if data is not None:
            rgba[:, :, index] = data

    name = image_name or "ChannelPack"
    base_name = name
    idx = 1
    while bpy.data.images.get(name):
        name = f"{base_name}.{idx:03d}"
        idx += 1

    image = bpy.data.images.new(name=name, width=width, height=height, alpha=True)
    image.colorspace_settings.name = 'Non-Color'
    image.pixels.foreach_set(rgba.ravel())
    image.alpha_mode = 'CHANNEL_PACKED'
    image.pack()
    return name, [node.name for _, node in sources]


def _deferred_add_channel_pack_node(img_name, anchor_names):
    """延迟在节点编辑器中创建图像纹理节点，放在来源/活动节点的右侧"""
    def _deferred():
        for area in bpy.context.screen.areas:
            if area.type != 'NODE_EDITOR':
                continue
            node_space = None
            for space in area.spaces:
                if space.type == 'NODE_EDITOR':
                    node_space = space
            if node_space is None:
                continue

            tree = getattr(node_space, 'edit_tree', None)
            if tree is None:
                obj = bpy.context.active_object
                mat = obj.active_material if obj is not None else None
                if mat is None or not mat.use_nodes:
                    return None
                tree = mat.node_tree

            tex_node = tree.nodes.new('ShaderNodeTexImage')
            tex_node.image = bpy.data.images.get(img_name)

            # 位置：活动节点右侧；没有活动节点则放在最后一个来源节点右侧
            anchor = tree.nodes.active
            if anchor is None:
                for node_name in anchor_names:
                    anchor = tree.nodes.get(node_name)
                    if anchor is not None:
                        break
            dpi = bpy.context.preferences.system.dpi / 72.0
            if anchor is not None:
                loc = getattr(anchor, 'location_absolute', anchor.location)
                node_width = anchor.dimensions.x / dpi
                if node_width <= 0.0:
                    node_width = 160.0
                tex_node.location = (loc.x + node_width + 60.0, loc.y)
            else:
                tex_node.location = node_space.cursor_location

            for node in tree.nodes:
                node.select = False
            tex_node.select = True
            tree.nodes.active = tex_node
            area.tag_redraw()
            return None
        return None

    return _deferred


def _image_node_at_window_pos(context, mouse_x, mouse_y):
    """按窗口坐标查找节点编辑器中的图像纹理节点"""
    window = context.window
    if window is None:
        return None
    dpi = context.preferences.system.dpi / 72.0
    for area in window.screen.areas:
        if area.type != 'NODE_EDITOR':
            continue
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        space = next((s for s in area.spaces if s.type == 'NODE_EDITOR'), None)
        if region is None or space is None:
            continue
        if not (region.x <= mouse_x < region.x + region.width and
                region.y <= mouse_y < region.y + region.height):
            continue
        tree = getattr(space, 'edit_tree', None)
        if tree is None:
            continue
        try:
            space.cursor_location_from_region(mouse_x - region.x, mouse_y - region.y)
        except (AttributeError, RuntimeError):
            continue
        point_x, point_y = space.cursor_location

        hits = []
        for node in tree.nodes:
            if node.type != 'TEX_IMAGE' or node.hide or node.image is None:
                continue
            loc = getattr(node, 'location_absolute', node.location)
            width = node.dimensions.x / dpi
            height = node.dimensions.y / dpi
            if loc.x <= point_x <= loc.x + width and loc.y - height <= point_y <= loc.y:
                dist = abs(point_x - (loc.x + width / 2)) + abs(point_y - (loc.y - height / 2))
                hits.append((dist, node))
        if not hits:
            continue
        hits.sort(key=lambda item: item[0])
        return hits[0][1]
    return None


class XQFA_OT_pick_channel_pack_source(bpy.types.Operator):
    """用吸管在节点编辑器中点击一个图像纹理节点作为来源"""
    bl_idname = "xqfa.pick_channel_pack_source"
    bl_label = "吸取图像节点"
    bl_description = "在节点编辑器中点击一个带图像的纹理节点"
    bl_options = {'REGISTER'}

    row_index: IntProperty(default=0, min=0, max=3)

    def invoke(self, context, event):
        _ensure_channel_pack_rows(context.scene)
        context.window.cursor_modal_set('EYEDROPPER')
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type == 'ESC' or event.type == 'RIGHTMOUSE':
            context.window.cursor_modal_restore()
            return {'CANCELLED'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            node = _image_node_at_window_pos(context, event.mouse_x, event.mouse_y)
            context.window.cursor_modal_restore()
            if node is None:
                self.report({'WARNING'}, "请点击一个带图像的纹理节点")
                return {'CANCELLED'}
            rows = _ensure_channel_pack_rows(context.scene)
            if 0 <= self.row_index < len(rows):
                rows[self.row_index].source_node = node.name
            for area in context.window.screen.areas:
                area.tag_redraw()
            return {'FINISHED'}
        return {'RUNNING_MODAL'}


class XQFA_OT_set_channel_pack_source(bpy.types.Operator):
    """把某一行来源设为指定节点"""
    bl_idname = "xqfa.set_channel_pack_source"
    bl_label = "来源图像"
    bl_options = {'REGISTER'}

    row_index: IntProperty(default=0, min=0, max=3)
    node_name: StringProperty(default="")

    def execute(self, context):
        rows = _ensure_channel_pack_rows(context.scene)
        if not (0 <= self.row_index < len(rows)):
            return {'CANCELLED'}
        rows[self.row_index].source_node = self.node_name
        return {'FINISHED'}


class XQFA_OT_select_channel_pack_source(bpy.types.Operator):
    """下拉选择来源图像节点"""
    bl_idname = "xqfa.select_channel_pack_source"
    bl_label = "选择来源图像"
    bl_options = {'REGISTER'}

    row_index: IntProperty(default=0, min=0, max=3)

    def invoke(self, context, event):
        tree = _channel_pack_tree(context)
        nodes = _image_source_nodes(tree)
        row_index = self.row_index

        def draw_menu(menu, _context):
            layout = menu.layout
            if not nodes:
                layout.label(text="节点树中没有图像纹理节点", icon='INFO')
            for node in nodes:
                op = layout.operator(
                    XQFA_OT_set_channel_pack_source.bl_idname,
                    text=f"{node.image.name}  ({node.name})",
                )
                op.row_index = row_index
                op.node_name = node.name
            layout.separator()
            op = layout.operator(XQFA_OT_set_channel_pack_source.bl_idname, text="清除来源")
            op.row_index = row_index
            op.node_name = ""

        context.window_manager.popup_menu(draw_menu, title="选择图像节点")
        return {'FINISHED'}


class XQFA_OT_add_channel_pack_preset(bpy.types.Operator):
    """把当前通道合成参数保存为预设（同名预设会被更新）"""
    bl_idname = "xqfa.add_channel_pack_preset"
    bl_label = "保存为预设"
    bl_description = "保存当前的四行通道设置；名称相同则更新该预设"
    bl_options = {'REGISTER'}

    def execute(self, context):
        scene = context.scene
        settings = scene.xqfa_channel_pack_settings
        presets = scene.xqfa_channel_pack_presets
        rows = _ensure_channel_pack_rows(scene)
        name = settings.image_name or "ChannelPack"

        preset = None
        for item in presets:
            if item.name == name:
                preset = item
                break
        if preset is None:
            preset = presets.add()
            preset.name = name

        preset.rows.clear()
        for row in rows:
            preset_row = preset.rows.add()
            preset_row.source_node = row.source_node
            preset_row.channel = row.channel
            preset_row.invert = row.invert
        self.report({'INFO'}, f"已保存预设 '{name}'")
        return {'FINISHED'}


class XQFA_OT_apply_channel_pack_preset(bpy.types.Operator):
    """点击应用预设；Shift+点击删除该预设"""
    bl_idname = "xqfa.apply_channel_pack_preset"
    bl_label = "应用预设"
    bl_description = "点击应用此预设；Shift+点击删除此预设"
    bl_options = {'REGISTER'}

    preset_index: IntProperty(default=-1)

    def invoke(self, context, event):
        if event.shift:
            presets = context.scene.xqfa_channel_pack_presets
            if 0 <= self.preset_index < len(presets):
                presets.remove(self.preset_index)
                self.report({'INFO'}, "已删除预设")
            return {'FINISHED'}
        return self.execute(context)

    def execute(self, context):
        scene = context.scene
        presets = scene.xqfa_channel_pack_presets
        if not (0 <= self.preset_index < len(presets)):
            return {'CANCELLED'}
        preset = presets[self.preset_index]
        scene.xqfa_channel_pack_settings.image_name = preset.name
        rows = _ensure_channel_pack_rows(scene)
        for index, row in enumerate(rows):
            if index < len(preset.rows):
                preset_row = preset.rows[index]
                row.source_node = preset_row.source_node
                row.channel = preset_row.channel
                row.invert = preset_row.invert
            else:
                row.source_node = ""
                row.channel = _CHANNEL_LEVELS[index]
                row.invert = False
        return {'FINISHED'}


class XQFA_OT_remove_channel_pack_preset(bpy.types.Operator):
    """删除名称与当前一致的通道合成预设"""
    bl_idname = "xqfa.remove_channel_pack_preset"
    bl_label = "删除预设"
    bl_description = "删除名称与当前图像名称一致的预设；也可以 Shift+点击预设按钮删除"
    bl_options = {'REGISTER'}

    def execute(self, context):
        scene = context.scene
        settings = scene.xqfa_channel_pack_settings
        presets = scene.xqfa_channel_pack_presets
        for index, preset in enumerate(presets):
            if preset.name == settings.image_name:
                preset_name = preset.name
                presets.remove(index)
                self.report({'INFO'}, f"已删除预设 '{preset_name}'")
                return {'FINISHED'}
        self.report({'WARNING'}, "当前名称没有对应的预设")
        return {'CANCELLED'}


class XQFA_OT_channel_pack(bpy.types.Operator):
    """把多个图像节点的通道合成为一张打包图像"""
    bl_idname = "xqfa.channel_pack"
    bl_label = "通道合成"
    bl_description = "按 R/G/B/A 四行选取来源图像与通道，合成打包图像并在节点右侧生成图像纹理节点"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.active_object is not None and
                context.active_object.active_material is not None)

    def invoke(self, context, event):
        _ensure_channel_pack_rows(context.scene)
        return context.window_manager.invoke_props_dialog(self, width=400)

    def draw(self, context):
        layout = self.layout
        scene = context.scene
        settings = scene.xqfa_channel_pack_settings
        presets = scene.xqfa_channel_pack_presets
        rows = _ensure_channel_pack_rows(scene)
        tree = _channel_pack_tree(context)

        layout.prop(settings, 'image_name', text="")

        for index, row in enumerate(rows):
            row_ui = layout.row(align=True)
            row_ui.label(text=_CHANNEL_LEVELS[index])
            op = row_ui.operator(XQFA_OT_pick_channel_pack_source.bl_idname, text="", icon='EYEDROPPER')
            op.row_index = index
            op = row_ui.operator(
                XQFA_OT_select_channel_pack_source.bl_idname,
                text=_channel_pack_source_label(tree, row),
            )
            op.row_index = index
            row_ui.prop(row, 'channel', text="")
            row_ui.prop(row, 'invert', text="反转")

        # 输出分辨率提示（取来源图像的最大分辨率）
        sizes = []
        if tree is not None:
            for row in rows:
                node = tree.nodes.get(row.source_node) if row.source_node else None
                if node is not None and node.type == 'TEX_IMAGE' and node.image is not None:
                    sizes.append(tuple(node.image.size))
        sizes = [size for size in sizes if size[0] > 0 and size[1] > 0]
        if sizes:
            layout.label(text=f"输出分辨率: {max(s[0] for s in sizes)} x {max(s[1] for s in sizes)}")
        else:
            layout.label(text="请至少选择一个来源图像", icon='INFO')

        # 预设（与新建打包图像一致）
        active_index = -1
        for index, preset in enumerate(presets):
            if preset.name == settings.image_name:
                active_index = index
                break

        preset_row = layout.row(align=True)
        preset_row.label(text="预设")
        preset_row.operator(XQFA_OT_add_channel_pack_preset.bl_idname, text="", icon='ADD')
        remove_col = preset_row.row(align=True)
        remove_col.enabled = active_index != -1
        remove_col.operator(XQFA_OT_remove_channel_pack_preset.bl_idname, text="", icon='REMOVE')

        if len(presets) == 0:
            layout.label(text="点击 + 保存当前参数为预设", icon='INFO')
        else:
            grid = layout.grid_flow(row_major=True, columns=3, even_columns=True, even_rows=True, align=True)
            for index, preset in enumerate(presets):
                op = grid.operator(
                    XQFA_OT_apply_channel_pack_preset.bl_idname,
                    text=preset.name,
                    translate=False,
                    depress=(index == active_index),
                )
                op.preset_index = index

    def execute(self, context):
        scene = context.scene
        settings = scene.xqfa_channel_pack_settings
        rows = _ensure_channel_pack_rows(scene)
        tree = _channel_pack_tree(context)
        if tree is None:
            self.report({'ERROR'}, "找不到可用的节点树")
            return {'CANCELLED'}

        result = _build_channel_pack_image(tree, rows, settings.image_name)
        if result is None:
            self.report({'ERROR'}, "请至少选择一个来源图像节点")
            return {'CANCELLED'}
        name, anchor_names = result
        image = bpy.data.images.get(name)

        bpy.app.timers.register(
            _deferred_add_channel_pack_node(name, anchor_names), first_interval=0.05)

        self.report({'INFO'}, f"已合成打包图像 '{name}' ({image.size[0]}x{image.size[1]})")
        return {'FINISHED'}


# ---------------------------------------------------------------- 通道合成节点
def _ensure_node_channel_rows(node):
    rows = node.rows
    if len(rows) != len(_CHANNEL_LEVELS):
        rows.clear()
        for level in _CHANNEL_LEVELS:
            row = rows.add()
            row.channel = level
    return rows


def _default_tex_node_width():
    """图像纹理节点的默认宽度（用于让新建打包图像节点与其保持一致）"""
    tree = bpy.data.node_groups.new("XQFA 宽度参考", 'ShaderNodeTree')
    try:
        return tree.nodes.new('ShaderNodeTexImage').width
    finally:
        bpy.data.node_groups.remove(tree)


def _tree_containing_node(context, node_name):
    """找到包含指定节点的节点树"""
    space = getattr(context, 'space_data', None)
    if space is not None and getattr(space, 'type', '') == 'NODE_EDITOR':
        tree = getattr(space, 'edit_tree', None)
        if tree is not None and tree.nodes.get(node_name) is not None:
            return tree
    for tree in bpy.data.node_groups:
        if tree.nodes.get(node_name) is not None:
            return tree
    for mat in bpy.data.materials:
        if mat.use_nodes and mat.node_tree.nodes.get(node_name) is not None:
            return mat.node_tree
    return None


def _read_image_channel(image, channel, invert, width, height):
    """读取图像指定通道的像素；无有效图像时返回 None"""
    if image is None:
        return None
    src_w, src_h = image.size
    if src_w <= 0 or src_h <= 0:
        return None

    channels = image.channels
    buffer = np.empty(src_w * src_h * channels, dtype=np.float32)
    image.pixels.foreach_get(buffer)
    data = buffer.reshape(src_h, src_w, channels)

    level_index = {'R': 0, 'G': 1, 'B': 2, 'A': 3}.get(channel, 0)
    if level_index >= channels:
        # 来源没有该通道：RGB 补 0，A 补 1
        src = np.ones((src_h, src_w), dtype=np.float32) if level_index == 3 else \
            np.zeros((src_h, src_w), dtype=np.float32)
    else:
        src = data[:, :, level_index]

    if invert:
        src = 1.0 - src

    # 与输出分辨率不一致时用最近邻缩放
    if src_w != width or src_h != height:
        ys = (np.arange(height, dtype=np.int64) * src_h // height).clip(0, src_h - 1)
        xs = (np.arange(width, dtype=np.int64) * src_w // width).clip(0, src_w - 1)
        src = src[np.ix_(ys, xs)]
    return src.astype(np.float32, copy=False)


def _build_packed_image(rows, image_name, size, color):
    """按通道行合成打包图像（对话框与节点共用）。

    有来源图像时分辨率取来源最大宽高，否则使用 size×size；
    未被通道行覆盖的像素/通道使用 color 填充。
    成功返回 (图像名, 宽, 高)，否则 None。
    """
    used = [
        row for row in rows
        if row.image is not None and row.image.size[0] > 0 and row.image.size[1] > 0
    ]
    if used:
        width = max(row.image.size[0] for row in used)
        height = max(row.image.size[1] for row in used)
    elif size > 0:
        width = height = size
    else:
        return None

    rgba = np.empty((height, width, 4), dtype=np.float32)
    r, g, b, a = color
    srgb = np.array([r, g, b], dtype=np.float32)
    mask = srgb <= 0.0031308
    srgb[mask] *= 12.92
    srgb[~mask] = 1.055 * np.power(srgb[~mask], 1.0 / 2.4) - 0.055
    rgba[:, :, 0] = srgb[0]
    rgba[:, :, 1] = srgb[1]
    rgba[:, :, 2] = srgb[2]
    rgba[:, :, 3] = a

    for index, row in enumerate(rows):
        data = _read_image_channel(row.image, row.channel, row.invert, width, height)
        if data is not None:
            rgba[:, :, index] = data

    name = image_name or "NewPacked"
    base_name = name
    idx = 1
    while bpy.data.images.get(name):
        name = f"{base_name}.{idx:03d}"
        idx += 1

    image = bpy.data.images.new(name=name, width=width, height=height, alpha=True)
    image.pixels.foreach_set(rgba.ravel())
    image.alpha_mode = 'CHANNEL_PACKED'
    image.pack()
    return name, width, height


class XQFA_NodePackRow(PropertyGroup):
    """新建打包图像节点的一行：来源图像、取用通道、是否反转"""
    image: PointerProperty(name="图像", type=bpy.types.Image)
    channel: EnumProperty(
        name="通道",
        items=_CHANNEL_ITEMS,
        default='R',
        description="从来源图像中取用的通道",
    )
    invert: BoolProperty(
        name="反转",
        default=False,
        description="反转该通道（通常用于反转法线 Y）",
    )


class XQFA_NodeChannelPack(bpy.types.ShaderNodeCustomGroup):
    """新建打包图像节点：按 R/G/B/A 四行把图像的通道合成为打包图像"""
    bl_idname = "XQFA_NodeChannelPack"
    bl_label = "新建打包图像"
    bl_icon = 'NODE_COMPOSITING'

    image_name: StringProperty(name="图像名称", default="PackedImage")
    size: IntProperty(
        name="分辨率",
        default=1024,
        min=4,
        max=16384,
        description="没有来源图像时输出图像的边长",
    )
    color: FloatVectorProperty(
        name="颜色",
        subtype='COLOR',
        size=4,
        default=(0.5, 0.5, 0.5, 1.0),
        min=0.0,
        max=1.0,
        description="未被通道行覆盖的通道使用该颜色",
    )
    rows: CollectionProperty(type=XQFA_NodePackRow)

    show_sources: BoolProperty(
        name="通道来源",
        default=True,
        description="展开或折叠通道来源设置",
    )

    def init(self, context):
        tree = bpy.data.node_groups.new("XQFA 新建打包图像", 'ShaderNodeTree')
        self.node_tree = tree
        self.width = _default_tex_node_width()
        _ensure_node_channel_rows(self)

    def copy(self, node):
        if node.node_tree is not None:
            self.node_tree = node.node_tree.copy()
        _ensure_node_channel_rows(self)

    def draw_buttons(self, context, layout):
        rows = self.rows
        if len(rows) != len(_CHANNEL_LEVELS):
            layout.label(text="节点数据缺失，请重新添加节点", icon='ERROR')
            return

        layout.prop(self, 'image_name', text="")

        has_sources = any(row.image is not None for row in rows)

        # 分辨率快捷按钮（有来源图像时由来源决定，按钮置灰）
        res_row = layout.row(align=True)
        res_row.enabled = not has_sources
        for size_value, label in _PACKED_IMAGE_RESOLUTIONS:
            op = res_row.operator(
                XQFA_OT_set_node_pack_resolution.bl_idname,
                text=label,
                depress=(not has_sources and self.size == size_value),
            )
            op.node_name = self.name
            op.size = size_value

        layout.prop(self, 'color', text="")

        # 通道来源默认折叠（节点 UI 不支持 layout.panel，用属性控制）
        toggle = layout.row(align=True)
        toggle.prop(
            self, 'show_sources',
            text="通道来源",
            icon='TRIA_DOWN' if self.show_sources else 'TRIA_RIGHT',
            emboss=False,
        )
        if self.show_sources:
            for index, row in enumerate(rows):
                row_ui = layout.row(align=True)
                row_ui.label(text="", icon=_CHANNEL_ICONS[index])
                op = row_ui.operator(XQFA_OT_pick_pack_row_image.bl_idname, text="", icon='EYEDROPPER')
                op.row_index = index
                op.node_name = self.name
                row_ui.template_ID(row, 'image', text="")
                channel_col = row_ui.row(align=True)
                channel_col.ui_units_x = 4.5
                channel_col.prop(row, 'channel', text="")
                row_ui.prop(row, 'invert', text="")

            sizes = [
                tuple(row.image.size) for row in rows
                if row.image is not None and row.image.size[0] > 0 and row.image.size[1] > 0
            ]
            if sizes:
                layout.label(text=f"来源分辨率: {max(s[0] for s in sizes)} x {max(s[1] for s in sizes)}")
            else:
                layout.label(text=f"分辨率: {self.size} x {self.size}")

        # 预设（与对话框共用同一份预设数据）
        presets = context.scene.xqfa_packed_image_presets
        active_index = -1
        for index, preset in enumerate(presets):
            if preset.name == self.image_name:
                active_index = index
                break

        preset_row = layout.row(align=True)
        preset_row.label(text="预设")
        op = preset_row.operator(XQFA_OT_add_packed_image_preset.bl_idname, text="", icon='ADD')
        op.node_name = self.name
        remove_col = preset_row.row(align=True)
        remove_col.enabled = active_index >= 0
        op = remove_col.operator(XQFA_OT_remove_packed_image_preset.bl_idname, text="", icon='REMOVE')
        op.node_name = self.name

        if presets:
            _draw_preset_grid(layout, presets, active_index, self.name)

        btn = layout.row(align=True)
        btn.operator(
            XQFA_OT_cp_node_generate.bl_idname,
            text="生成图像节点",
            icon='IMAGE_DATA',
        ).node_name = self.name


class XQFA_OT_pick_pack_row_image(bpy.types.Operator):
    """用吸管在节点编辑器中点击图像纹理节点，取其图像作为来源"""
    bl_idname = "xqfa.pick_pack_row_image"
    bl_label = "吸取图像"
    bl_description = "在节点编辑器中点击一个带图像的纹理节点"
    bl_options = {'REGISTER'}

    row_index: IntProperty(default=0, min=0, max=3)
    node_name: StringProperty(default="")

    def invoke(self, context, event):
        context.window.cursor_modal_set('EYEDROPPER')
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type == 'ESC' or event.type == 'RIGHTMOUSE':
            context.window.cursor_modal_restore()
            return {'CANCELLED'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            picked = _image_node_at_window_pos(context, event.mouse_x, event.mouse_y)
            context.window.cursor_modal_restore()
            if picked is None or picked.image is None:
                self.report({'WARNING'}, "请点击一个带图像的纹理节点")
                return {'CANCELLED'}
            if self.node_name:
                tree = _tree_containing_node(context, self.node_name)
                node = tree.nodes.get(self.node_name) if tree is not None else None
                rows = node.rows if node is not None else None
            else:
                rows = _ensure_packed_image_rows(context.scene)
            if rows is not None and 0 <= self.row_index < len(rows):
                rows[self.row_index].image = picked.image
            for area in context.window.screen.areas:
                area.tag_redraw()
            return {'FINISHED'}
        return {'RUNNING_MODAL'}


class XQFA_OT_set_node_pack_resolution(bpy.types.Operator):
    """设置新建打包图像节点的分辨率（无来源图像时生效）"""
    bl_idname = "xqfa.set_node_pack_resolution"
    bl_label = "分辨率"
    bl_options = {'REGISTER'}

    node_name: StringProperty(default="")
    size: IntProperty(default=1024, min=4, max=16384)

    def execute(self, context):
        tree = _tree_containing_node(context, self.node_name)
        node = tree.nodes.get(self.node_name) if tree is not None else None
        if node is None:
            return {'CANCELLED'}
        node.size = self.size
        return {'FINISHED'}


class XQFA_OT_cp_node_generate(bpy.types.Operator):
    """按四行设置合成打包图像，并生成图像纹理节点"""
    bl_idname = "xqfa.cp_node_generate"
    bl_label = "生成图像"
    bl_description = "合成打包图像，并把图像纹理节点放在该节点右侧"
    bl_options = {'REGISTER', 'UNDO'}

    node_name: StringProperty(default="")

    def execute(self, context):
        tree = _tree_containing_node(context, self.node_name)
        node = tree.nodes.get(self.node_name) if tree is not None else None
        if node is None:
            self.report({'ERROR'}, "找不到新建打包图像节点")
            return {'CANCELLED'}

        rows = _ensure_node_channel_rows(node)
        result = _build_packed_image(rows, node.image_name, node.size, node.color)
        if result is None:
            self.report({'ERROR'}, "无法创建图像：请检查分辨率设置")
            return {'CANCELLED'}
        image_name, image_w, image_h = result
        image = bpy.data.images.get(image_name)

        # 外部图像纹理节点：放在该节点右侧
        tex_node = tree.nodes.new('ShaderNodeTexImage')
        tex_node.image = image
        dpi = context.preferences.system.dpi / 72.0
        loc = getattr(node, 'location_absolute', node.location)
        node_width = node.dimensions.x / dpi
        if node_width <= 0.0:
            node_width = _default_tex_node_width()
        tex_node.location = (loc.x + node_width + 80.0, loc.y)

        for other in tree.nodes:
            other.select = False
        tex_node.select = True
        tree.nodes.active = tex_node

        self.report({'INFO'}, f"已合成打包图像 '{image_name}' ({image.size[0]}x{image.size[1]})")
        return {'FINISHED'}


class XQFA_OT_add_channel_pack_node(bpy.types.Operator):
    """在当前材质节点树中添加新建打包图像节点"""
    bl_idname = "xqfa.add_channel_pack_node"
    bl_label = "新建打包图像（节点）"
    bl_description = "添加新建打包图像节点：按 RGBA 四行选择图像通道并生成打包图像"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        space = getattr(context, 'space_data', None)
        return (space is not None and getattr(space, 'type', '') == 'NODE_EDITOR' and
                getattr(space, 'tree_type', '') == 'ShaderNodeTree' and
                getattr(space, 'edit_tree', None) is not None)

    def execute(self, context):
        bpy.ops.node.add_node(
            'INVOKE_DEFAULT', type=XQFA_NodeChannelPack.bl_idname, use_transform=True)
        return {'FINISHED'}


def draw_channel_pack_add_menu(self, context):
    """在节点添加菜单中加入“新建打包图像”"""
    space = getattr(context, 'space_data', None)
    if space is None or getattr(space, 'type', '') != 'NODE_EDITOR':
        return
    if getattr(space, 'tree_type', '') != 'ShaderNodeTree':
        return
    layout = self.layout
    layout.separator()
    props = layout.operator("node.add_node", text="新建打包图像", icon='NODE_COMPOSITING')
    props.type = XQFA_NodeChannelPack.bl_idname
    props.use_transform = True


class XQFA_OT_extract_id_masks(bpy.types.Operator):
    """从活动图像节点分离 ID 遮罩"""
    bl_idname = "xqfa.extract_id_masks"
    bl_label = "分离ID遮罩"
    bl_description = ("以活动图像节点为目标，统计图片中各颜色占比，\n"
                     "按占比从高到低提取数量限制内的颜色，\n"
                     "为每种颜色生成纯黑白遮罩图片并放入当前材质（位置跟随鼠标）")
    bl_options = {'REGISTER', 'UNDO'}

    max_masks: IntProperty(
        name="遮罩数量",
        default=8,
        min=1,
        max=64,
        description="按颜色占比从高到低提取的遮罩数量上限",
    )

    quantize_levels: IntProperty(
        name="颜色量化",
        default=256,
        min=2,
        max=256,
        description="每通道颜色量化级数，256 为精确匹配，调低可合并相近颜色",
    )

    sort_mode: bpy.props.EnumProperty(
        name="排序方式",
        items=[
            ("RATIO", "按占比排序", "按颜色占比从高到低提取"),
            ("COLOR", "按颜色值排序", "按颜色值从小到大提取"),
        ],
        default="RATIO",
    )

    channels: bpy.props.BoolVectorProperty(
        name="通道",
        size=4,
        default=(True, True, True, True),
        description="参与计算与匹配的颜色通道（R/G/B/A），点击可关闭",
    )

    @classmethod
    def poll(cls, context):
        return (context.active_object is not None and
                context.active_object.active_material is not None)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=260)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "sort_mode", expand=True)
        row = layout.row(align=True)
        row.label(text="通道")
        row.prop(self, "channels", index=0, text="R", toggle=True)
        row.prop(self, "channels", index=1, text="G", toggle=True)
        row.prop(self, "channels", index=2, text="B", toggle=True)
        row.prop(self, "channels", index=3, text="A", toggle=True)
        layout.prop(self, "max_masks")
        layout.prop(self, "quantize_levels")

    def execute(self, context):
        node = _get_active_node(context)
        if not node or node.type != 'TEX_IMAGE' or not node.image:
            self.report({'ERROR'}, "请先选择一个图像节点")
            return {'CANCELLED'}

        mat = context.active_object.active_material
        if not mat:
            self.report({'ERROR'}, "当前物体没有活动材质")
            return {'CANCELLED'}

        img = node.image
        w, h = img.size
        if w <= 0 or h <= 0:
            self.report({'ERROR'}, "图像无效")
            return {'CANCELLED'}

        # 1. 读取像素并量化各通道（未启用的通道不参与计算）
        pixels = np.empty(w * h * img.channels, dtype=np.float32)
        img.pixels.foreach_get(pixels)
        data = pixels.reshape(h, w, img.channels)
        rgb = data[:, :, :3].astype(np.float32)
        has_alpha = img.channels >= 4
        alpha = data[:, :, 3].astype(np.float32) if has_alpha else np.ones((h, w), dtype=np.float32)

        q = self.quantize_levels
        q_rgb = (rgb * (q - 1)).round().astype(np.int32)
        q_a = (alpha * (q - 1)).round().astype(np.int32)

        ch = list(self.channels)
        if not has_alpha:
            ch[3] = False  # 图片无 alpha 通道时忽略 A
        if not any(ch):
            self.report({'ERROR'}, "至少需要开启一个通道")
            return {'CANCELLED'}
        r_k = q_rgb[:, :, 0] if ch[0] else np.zeros((h, w), dtype=np.int32)
        g_k = q_rgb[:, :, 1] if ch[1] else np.zeros((h, w), dtype=np.int32)
        b_k = q_rgb[:, :, 2] if ch[2] else np.zeros((h, w), dtype=np.int32)
        a_k = q_a if ch[3] else np.zeros((h, w), dtype=np.int32)

        # 组合成键（q 进制，高位优先即颜色值大小顺序）
        keys = (r_k.astype(np.int64) * q * q * q +
                g_k.astype(np.int64) * q * q +
                b_k.astype(np.int64) * q +
                a_k.astype(np.int64))

        unique_keys, counts = np.unique(keys, return_counts=True)
        if self.sort_mode == "COLOR":
            order = np.argsort(unique_keys)  # 按颜色值从小到大
        else:
            order = np.argsort(-counts)  # 按占比从高到低

        total_pixels = keys.size
        limit = min(self.max_masks, unique_keys.size)
        top_keys = unique_keys[order[:limit]]
        top_counts = counts[order[:limit]]

        # 解码各通道量化值
        r = top_keys // (q * q * q)
        g = (top_keys // (q * q)) % q
        b = (top_keys // q) % q
        a = top_keys % q
        colors = np.stack([r, g, b, a], axis=1).astype(np.float32) / (q - 1)

        mask_images = []
        hex_labels = []
        for i in range(limit):
            mask_px = np.zeros((h, w, 4), dtype=np.float32)
            mask_px[:, :, 3] = 1.0  # alpha 全 1
            match = keys == top_keys[i]
            mask_px[match, :3] = 1.0  # 目标颜色区域为白色，其余为黑色

            # 十六进制名只包含启用的通道，例如 tex_mask_FFA021
            color_255 = (colors[i] * 255.0).round().astype(np.int32)
            hex_str = "".join("{:02X}".format(color_255[ci]) for ci in range(4) if ch[ci])
            hex_labels.append(hex_str)
            mask_name = f"{img.name}_mask_{hex_str}"
            base_name = mask_name
            idx = 1
            while bpy.data.images.get(mask_name):
                mask_name = f"{base_name}.{idx:03d}"
                idx += 1

            mask_img = bpy.data.images.new(name=mask_name, width=w, height=h, alpha=True)
            mask_img.pixels.foreach_set(mask_px.ravel())
            mask_img.alpha_mode = 'CHANNEL_PACKED'
            mask_img.pack()
            # 打包后再设色彩空间，避免像素数据被重新解释
            mask_img.colorspace_settings.name = 'Non-Color'
            mask_images.append(mask_img)

            ratio = top_counts[i] / total_pixels * 100
            print(f"ID遮罩 {i + 1:2d}: {hex_str} 占比 {ratio:.2f}% -> {mask_name}")

        # 3. 创建节点组：图像遮罩经混合链合成，结果作为第一个输出
        # 先按名查找，存在则清空复用，避免重复执行堆积 .001 垃圾组
        group = bpy.data.node_groups.get(f"{img.name}_mask")
        if group is not None and getattr(group, 'type', '') != 'SHADER':
            group = None
        if group is None:
            group = bpy.data.node_groups.new(name=f"{img.name}_mask", type='ShaderNodeTree')
        else:
            group.nodes.clear()
            try:
                group.interface.clear()
            except AttributeError:
                group.inputs.clear()
                group.outputs.clear()
        # Blender 5.x 中组输入/输出节点为通用 NodeGroupInput/Output，旧版为 ShaderNode*
        try:
            group_output = group.nodes.new('NodeGroupOutput')
            group_input = group.nodes.new('NodeGroupInput')
        except RuntimeError:
            group_output = group.nodes.new('ShaderNodeGroupOutput')
            group_input = group.nodes.new('ShaderNodeGroupInput')
        group_output.location = (900, (limit - 1) * 100)
        group_input.location = (-400, (limit - 1) * 100)

        # 组输入接口：第一个混合节点的 A，默认值 000000FF（不透明黑色）
        try:
            base_sock = group.interface.new_socket(name='Base', in_out='INPUT', socket_type='NodeSocketColor')
            base_sock.default_value = (0.0, 0.0, 0.0, 1.0)
        except AttributeError:
            group.inputs.new('NodeSocketColor', 'Base')
            group.inputs[-1].default_value = (0.0, 0.0, 0.0, 1.0)

        # 输出接口：第一个为混合链最终结果，其后为各遮罩
        try:
            group.interface.new_socket(name='Mix', in_out='OUTPUT', socket_type='NodeSocketColor')
        except AttributeError:
            group.outputs.new('NodeSocketColor', 'Mix')
        for hex_str in hex_labels:
            try:
                group.interface.new_socket(name=hex_str, in_out='OUTPUT', socket_type='NodeSocketColor')
            except AttributeError:
                group.outputs.new('NodeSocketColor', hex_str)

        # 构建混合链：遮罩 → 系数，B=遮罩颜色，结果接下一个混合的 A
        prev_result = group_input.outputs['Base']
        for i, mask_img in enumerate(mask_images):
            y = (limit - 1 - i) * 300

            tex_node = group.nodes.new('ShaderNodeTexImage')
            tex_node.image = mask_img
            tex_node.location = (0, y)

            mix_node = group.nodes.new('ShaderNodeMix')
            mix_node.data_type = 'RGBA'
            mix_node.location = (300, y)
            mix_node.inputs['B'].default_value = tuple(float(c) for c in colors[i])
            group.links.new(tex_node.outputs['Color'], mix_node.inputs['Factor'])
            group.links.new(prev_result, mix_node.inputs['A'])
            prev_result = mix_node.outputs['Result']

            # 该遮罩自身的输出
            group.links.new(tex_node.outputs['Color'], group_output.inputs[hex_labels[i]])

        # 混合链最终结果连接到第一个输出
        group.links.new(prev_result, group_output.inputs['Mix'])

        # 4. 延迟创建节点组实例，位置跟随鼠标（与"新建打包图像"一致）
        def _deferred_add_group_node():
            for area in bpy.context.screen.areas:
                if area.type != 'NODE_EDITOR':
                    continue
                node_space = None
                node_region = None
                for space in area.spaces:
                    if space.type == 'NODE_EDITOR':
                        node_space = space
                for region in area.regions:
                    if region.type == 'WINDOW':
                        node_region = region
                if not node_space or not node_region:
                    continue

                cur_mat = bpy.context.active_object.active_material
                if not cur_mat:
                    return None
                if not cur_mat.use_nodes:
                    cur_mat.use_nodes = True
                mat_nodes = cur_mat.node_tree.nodes

                for n in mat_nodes:
                    n.select = False

                group_node = mat_nodes.new('ShaderNodeGroup')
                group_node.node_tree = group
                group_node.location = node_space.cursor_location
                group_node.select = True
                mat_nodes.active = group_node
                return None
            return None

        bpy.app.timers.register(_deferred_add_group_node, first_interval=0.05)

        self.report({'INFO'}, f"已分离 {limit} 个ID遮罩并创建节点组")
        return {'FINISHED'}


class XQFA_OT_set_image_rgba(bpy.types.Operator):
    """对活动图像节点按通道设置 RGBA 数值"""
    bl_idname = "xqfa.set_image_rgba"
    bl_label = "设置图像RGBA"
    bl_description = ("对当前活动图像节点按通道写入数值：\n"
                      "勾选的通道整体设置为指定值，未勾选的通道保持原样，\n"
                      "直接写入原始数值，不做任何色彩空间转换")
    bl_options = {'REGISTER', 'UNDO'}

    channels: bpy.props.BoolVectorProperty(
        name="通道",
        size=4,
        default=(False, False, False, False),
        description="勾选后该通道整体设置为右侧数值，未勾选则保持原样",
    )

    values: FloatVectorProperty(
        name="数值",
        size=4,
        default=(0.0, 0.0, 0.0, 1.0),
        min=0.0,
        max=1.0,
        description="勾选通道要写入的数值",
    )

    @classmethod
    def poll(cls, context):
        node = _get_active_node(context)
        return (node is not None and
                node.type == 'TEX_IMAGE' and
                node.image is not None)

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=260)

    def draw(self, context):
        layout = self.layout
        col = layout.column()
        for i, label in enumerate(("R", "G", "B", "A")):
            row = col.row(align=True)
            row.prop(self, "channels", index=i, text=label)
            sub = row.row()
            # 未勾选时数值禁用并置灰，无法更改
            sub.enabled = self.channels[i]
            sub.prop(self, "values", index=i, text="")

    def execute(self, context):
        node = _get_active_node(context)
        if not node or node.type != 'TEX_IMAGE' or not node.image:
            self.report({'ERROR'}, "请先选择一个图像纹理节点")
            return {'CANCELLED'}

        img = node.image
        w, h = img.size
        if w <= 0 or h <= 0:
            self.report({'ERROR'}, "图像无效")
            return {'CANCELLED'}

        enabled = [i for i in range(4) if self.channels[i]]
        if not enabled:
            self.report({'WARNING'}, "未勾选任何通道，未做修改")
            return {'CANCELLED'}

        nch = img.channels
        valid = [i for i in enabled if i < nch]
        if not valid:
            self.report({'ERROR'}, "图像不存在所选的通道")
            return {'CANCELLED'}

        # 读取像素后逐通道整体写入，直接写原始数值，不做色彩空间转换
        pixels = np.empty(w * h * nch, dtype=np.float32)
        img.pixels.foreach_get(pixels)
        for i in valid:
            pixels[i::nch] = self.values[i]
        img.pixels.foreach_set(pixels)
        img.update()

        applied = "/".join("RGBA"[i] for i in valid)
        self.report({'INFO'}, f"已设置 '{img.name}' 的 {applied} 通道")
        return {'FINISHED'}


class XQFA_OT_external_edit_image(bpy.types.Operator):
    """在图像节点上右键使用外部编辑器打开图片"""
    bl_idname = "xqfa.external_edit_image"
    bl_label = "外部编辑图像"
    bl_description = "使用外部图像编辑器打开当前图像节点中的图片"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        node = _get_active_node(context)
        return (node is not None and
                node.type == 'TEX_IMAGE' and
                node.image is not None)

    def execute(self, context):
        node = _get_active_node(context)
        img = node.image

        # 查找图像编辑器区域以提供正确的上下文
        image_area = None
        image_space = None
        image_region = None
        for area in context.screen.areas:
            if area.type == 'IMAGE_EDITOR':
                image_area = area
                for space in area.spaces:
                    if space.type == 'IMAGE_EDITOR':
                        image_space = space
                for region in area.regions:
                    if region.type == 'WINDOW':
                        image_region = region
                break

        if not image_area:
            self.report({'ERROR'}, "请先打开一个图像编辑器窗口")
            return {'CANCELLED'}

        image_space.image = img
        # 解析为绝对路径并传递，避免 "Image path not set" 错误
        filepath = bpy.path.abspath(img.filepath) if img.filepath else ""
        with context.temp_override(area=image_area, region=image_region, space_data=image_space):
            if filepath:
                bpy.ops.image.external_edit(filepath=filepath)
            else:
                bpy.ops.image.external_edit()
        self.report({'INFO'}, f"已在外部编辑器中打开 '{img.name}'")
        return {'FINISHED'}


class XQFA_OT_toggle_view_transform(bpy.types.Operator):
    """在渲染色彩管理的视图变换之间切换"""
    bl_idname = "xqfa.toggle_view_transform"
    bl_label = "切换视图变换"
    bl_description = "切换渲染色彩管理的视图变换：在 Standard 与 Raw 之间来回切换"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        view = context.scene.view_settings
        view.view_transform = 'Standard' if view.view_transform == 'Raw' else 'Raw'
        self.report({'INFO'}, f"视图变换已切换为 {view.view_transform}")
        return {'FINISHED'}


class XQFA_OT_toggle_image_colorspace(bpy.types.Operator):
    """切换活动图像节点的色彩空间：sRGB <-> Non-Color"""
    bl_idname = "xqfa.toggle_image_colorspace"
    bl_label = "切换图像色彩空间"
    bl_description = ("切换活动图像节点的色彩空间：\n"
                      "sRGB 切换为 Non-Color，其他格式（含 Non-Color）切换为 sRGB")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        node = _get_active_node(context)
        return (node is not None and
                node.type == 'TEX_IMAGE' and
                node.image is not None)

    def execute(self, context):
        node = _get_active_node(context)
        if not node or node.type != 'TEX_IMAGE' or not node.image:
            self.report({'ERROR'}, "请先选择一个图像纹理节点")
            return {'CANCELLED'}

        img = node.image
        current = img.colorspace_settings.name
        if current == 'sRGB':
            img.colorspace_settings.name = 'Non-Color'
        else:
            img.colorspace_settings.name = 'sRGB'

        self.report({'INFO'}, f"'{img.name}' 色彩空间: {current} -> {img.colorspace_settings.name}")
        return {'FINISHED'}


class XQFA_OT_set_all_images_channel_packed(bpy.types.Operator):
    """把 Blender 内所有图像的 Alpha 模式统一设为通道打包"""
    bl_idname = "xqfa.set_all_images_channel_packed"
    bl_label = "全部图像通道打包"
    bl_description = "遍历 Blender 内的所有图像，把 Alpha 模式统一设置为「通道打包」"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        changed = 0
        for img in bpy.data.images:
            if img.alpha_mode == 'CHANNEL_PACKED':
                continue
            try:
                img.alpha_mode = 'CHANNEL_PACKED'
                changed += 1
            except (AttributeError, TypeError):
                # 个别图像（如合成器结果）不允许修改 Alpha 模式
                continue

        self.report({'INFO'}, f"已将 {changed} 张图像的 Alpha 设为通道打包（共 {len(bpy.data.images)} 张）")
        return {'FINISHED'}


def draw_external_edit_menu(self, context):
    """在节点编辑器右键菜单中添加外部编辑选项"""
    node = _get_active_node(context)
    if node and node.type == 'TEX_IMAGE' and node.image:
        layout = self.layout
        layout.separator()
        layout.operator(XQFA_OT_external_edit_image.bl_idname, text="外部编辑", icon='IMAGE_DATA')


class XQFA_PT_material_tools(bpy.types.Panel):
    """在节点编辑器侧边栏中添加面板"""
    bl_label = "XQFA 材质工具"
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "XQFA"

    def draw(self, context):
        layout = self.layout

        col = layout.column()
        col.operator(XQFA_OT_detect_normal_format.bl_idname, icon='NODE_SEL')
        col.operator(XQFA_OT_ensure_material.bl_idname, icon='MATERIAL_DATA')
        col.operator(XQFA_OT_viewer_to_material.bl_idname, icon='IMAGE_DATA')
        col.operator(XQFA_OT_create_packed_image.bl_idname, icon='ADD')
        col.operator(XQFA_OT_add_channel_pack_node.bl_idname, icon='NODE_COMPOSITING')
        col.operator(XQFA_OT_duplicate_packed_image.bl_idname, icon='COPYDOWN')
        col.operator(XQFA_OT_extract_id_masks.bl_idname, icon='FILTER')
        col.operator(XQFA_OT_set_image_rgba.bl_idname, icon='COLOR')
        col.operator(XQFA_OT_toggle_image_colorspace.bl_idname, icon='MOD_COLOR_BALANCE')
        col.operator(XQFA_OT_set_all_images_channel_packed.bl_idname, icon='IMAGE_ALPHA')
        col.operator(XQFA_OT_toggle_view_transform.bl_idname, icon='MOD_TONEMAP')

classes = (
    XQFA_PackedImageSettings,
    XQFA_PackedImagePresetRow,
    XQFA_PackedImagePreset,
    XQFA_OT_detect_normal_format,
    XQFA_OT_ensure_material,
    XQFA_OT_viewer_to_material,
    XQFA_OT_create_packed_image,
    XQFA_OT_add_packed_image_preset,
    XQFA_OT_apply_packed_image_preset,
    XQFA_OT_remove_packed_image_preset,
    XQFA_OT_set_packed_image_resolution,
    XQFA_OT_swap_nodes,
    XQFA_OT_duplicate_packed_image,
    XQFA_ChannelPackRow,
    XQFA_ChannelPackPresetRow,
    XQFA_ChannelPackPreset,
    XQFA_ChannelPackSettings,
    XQFA_OT_pick_channel_pack_source,
    XQFA_OT_set_channel_pack_source,
    XQFA_OT_select_channel_pack_source,
    XQFA_OT_add_channel_pack_preset,
    XQFA_OT_apply_channel_pack_preset,
    XQFA_OT_remove_channel_pack_preset,
    XQFA_OT_channel_pack,
    XQFA_NodePackRow,
    XQFA_NodeChannelPack,
    XQFA_OT_cp_node_generate,
    XQFA_OT_pick_pack_row_image,
    XQFA_OT_set_node_pack_resolution,
    XQFA_OT_add_channel_pack_node,
    XQFA_OT_extract_id_masks,
    XQFA_OT_set_image_rgba,
    XQFA_OT_external_edit_image,
    XQFA_OT_toggle_image_colorspace,
    XQFA_OT_set_all_images_channel_packed,
    XQFA_OT_toggle_view_transform,
    XQFA_PT_material_tools,
)

def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.xqfa_packed_image_settings = PointerProperty(type=XQFA_PackedImageSettings)
    bpy.types.Scene.xqfa_packed_image_presets = CollectionProperty(type=XQFA_PackedImagePreset)
    bpy.types.Scene.xqfa_packed_image_rows = CollectionProperty(type=XQFA_NodePackRow)
    bpy.types.Scene.xqfa_channel_pack_settings = PointerProperty(type=XQFA_ChannelPackSettings)
    bpy.types.Scene.xqfa_channel_pack_rows = CollectionProperty(type=XQFA_ChannelPackRow)
    bpy.types.Scene.xqfa_channel_pack_presets = CollectionProperty(type=XQFA_ChannelPackPreset)

    # 预设来自插件目录的 JSON 文件：载入现有场景，并在打开工程后同步
    # 注册阶段 bpy.data 可能处于受限状态，访问失败时交由 load_post 或首次使用时处理
    try:
        for scene in bpy.data.scenes:
            _load_presets(scene)
    except Exception:
        pass
    if _load_presets_all_scenes not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_load_presets_all_scenes)
    try:
        bpy.types.NODE_MT_context_menu.append(draw_external_edit_menu)
    except RuntimeError:
        # 热重载时菜单项可能已存在
        pass
    try:
        bpy.types.NODE_MT_add.append(draw_channel_pack_add_menu)
    except RuntimeError:
        pass

    # Shift+Ctrl+Alt+右键拖动：交换两个节点
    global _swap_keymap
    keyconfig = getattr(bpy.context.window_manager, 'keyconfigs', None)
    keyconfig = keyconfig.addon if keyconfig is not None else None
    if keyconfig is not None:
        keymap = keyconfig.keymaps.new(name='Node Editor', space_type='NODE_EDITOR')
        # 移除旧项，避免热重载后出现重复或失效的快捷键项
        for item in list(keymap.keymap_items):
            if item.idname == XQFA_OT_swap_nodes.bl_idname:
                keymap.keymap_items.remove(item)
        keymap_item = keymap.keymap_items.new(
            XQFA_OT_swap_nodes.bl_idname, 'RIGHTMOUSE', 'PRESS',
            ctrl=True, shift=True, alt=True,
        )
        keymap_item.active = True
        _swap_keymap = (keymap, keymap_item)


def unregister():
    global _swap_keymap
    try:
        bpy.app.handlers.load_post.remove(_load_presets_all_scenes)
    except ValueError:
        pass
    _remove_swap_overlay()
    if _swap_keymap is not None:
        keymap, keymap_item = _swap_keymap
        try:
            keymap.keymap_items.remove(keymap_item)
        except (RuntimeError, ReferenceError):
            pass
        _swap_keymap = None
    try:
        bpy.types.NODE_MT_context_menu.remove(draw_external_edit_menu)
    except RuntimeError:
        # 热重载时菜单项可能已被移除
        pass
    try:
        bpy.types.NODE_MT_add.remove(draw_channel_pack_add_menu)
    except RuntimeError:
        pass
    try:
        del bpy.types.Scene.xqfa_packed_image_settings
    except AttributeError:
        pass
    try:
        del bpy.types.Scene.xqfa_packed_image_presets
    except AttributeError:
        pass
    try:
        del bpy.types.Scene.xqfa_packed_image_rows
    except AttributeError:
        pass
    try:
        del bpy.types.Scene.xqfa_channel_pack_settings
    except AttributeError:
        pass
    try:
        del bpy.types.Scene.xqfa_channel_pack_rows
    except AttributeError:
        pass
    try:
        del bpy.types.Scene.xqfa_channel_pack_presets
    except AttributeError:
        pass
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

