# type: ignore
import bpy
import bmesh
from bpy.props import (StringProperty,
                       BoolProperty,
                       IntProperty,
                       FloatProperty,
                       FloatVectorProperty,
                       EnumProperty,
                       CollectionProperty)
from bpy.types import PropertyGroup
from typing import Dict, List, Optional, Tuple
from ..panel import panel_is_visible, panel_pin_sync


##########################
# Property Groups
##########################

class PaletteColorItem(PropertyGroup):
    color: FloatVectorProperty(
        name="颜色",
        subtype='COLOR_GAMMA',
        size=4,
        min=0.0,
        max=1.0,
        default=(1.0, 1.0, 1.0, 1.0)
    )


##########################
# Operators
##########################

# 原生式顶点色列表：记录活动网格上一次的活动色 / 渲染色，
# 面板绘制时检测变化并按名称批量同步到其他选中网格
_color_state: Dict[str, Tuple[Optional[str], Optional[str]]] = {}


def _color_selected_meshes(context) -> List[bpy.types.Object]:
    return [obj for obj in context.selected_objects if obj.type == 'MESH' and obj.data]


def _color_state_of(mesh) -> Tuple[Optional[str], Optional[str]]:
    color_attrs = mesh.color_attributes
    active_index = color_attrs.active_color_index
    render_index = color_attrs.render_color_index
    return (
        color_attrs[active_index].name if 0 <= active_index < len(color_attrs) else None,
        color_attrs[render_index].name if 0 <= render_index < len(color_attrs) else None,
    )


def _color_apply_state(state: Tuple[Optional[str], Optional[str]]) -> None:
    """按名称把活动顶点色与渲染顶点色同步到所有选中网格"""
    active_name, render_name = state
    context = bpy.context
    for obj in _color_selected_meshes(context):
        color_attrs = obj.data.color_attributes
        active_index = color_attrs.find(active_name) if active_name else -1
        if active_index != -1 and color_attrs.active_color_index != active_index:
            color_attrs.active_color_index = active_index
        render_index = color_attrs.find(render_name) if render_name else -1
        if render_index != -1 and color_attrs.render_color_index != render_index:
            color_attrs.render_color_index = render_index
    if context.screen:
        for area in context.screen.areas:
            area.tag_redraw()


def _color_sync_from_active(context) -> None:
    """检测活动网格的活动/渲染顶点色变化，延迟批量同步到其他选中网格"""
    obj = context.object
    if obj is None or obj.type != 'MESH' or obj.data is None:
        return
    for name in [name for name in _color_state if name not in bpy.data.meshes]:
        del _color_state[name]
    mesh = obj.data
    current = _color_state_of(mesh)
    previous = _color_state.get(mesh.name)
    _color_state[mesh.name] = current
    if previous is None or previous == current:
        return
    if len(_color_selected_meshes(context)) <= 1:
        return
    bpy.app.timers.register(lambda: _color_apply_state(current), first_interval=0)


class XQFA_UL_ColorAttributes(bpy.types.UIList):
    _DOMAIN_NAMES = {'POINT': "顶点", 'CORNER': "面角"}
    _DATA_TYPE_NAMES = {'BYTE_COLOR': "字节颜色", 'FLOAT_COLOR': "浮点颜色"}

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        if self.layout_type not in {'DEFAULT', 'COMPACT'}:
            return
        color_attrs = data.color_attributes
        render_index = color_attrs.render_color_index
        render_name = color_attrs[render_index].name if 0 <= render_index < len(color_attrs) else None
        domain_name = self._DOMAIN_NAMES.get(item.domain, item.domain)
        data_type_name = self._DATA_TYPE_NAMES.get(item.data_type, item.data_type)

        split = layout.split(factor=0.5)
        split.emboss = 'NONE'
        split.prop(item, "name", text="", icon='GROUP_VCOL')
        sub = split.row()
        sub.alignment = 'RIGHT'
        sub.active = False
        sub.label(text=f"{domain_name} - {data_type_name}")

        row = layout.row()
        row.emboss = 'NONE'
        op = row.operator(
            O_SetRenderColorAttribute.bl_idname,
            text="",
            icon='RESTRICT_RENDER_OFF' if item.name == render_name else 'RESTRICT_RENDER_ON',
        )
        op.layer_name = item.name


class O_AddColorAttribute(bpy.types.Operator):
    bl_idname = "xqfa.color_attr_add"
    bl_label = "新建顶点色"
    bl_description = "为所有选中网格新建顶点色层（字节颜色 / 面角），名称在各物体间唯一，并设为活动层"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return any(obj.type == 'MESH' for obj in context.selected_objects)

    def execute(self, context):
        mesh_objs = _color_selected_meshes(context)
        if not mesh_objs:
            self.report({'WARNING'}, "请先选择网格物体")
            return {'CANCELLED'}

        # 名称在所有选中物体间去重，保证批量操作后各物体的层名一致
        used_names = {attr.name for obj in mesh_objs for attr in obj.data.color_attributes}
        name = "Color"
        index = 1
        while name in used_names:
            name = f"Color.{index:03d}"
            index += 1

        added = 0
        for obj in mesh_objs:
            color_attrs = obj.data.color_attributes
            new_attr = color_attrs.new(name=name, type='BYTE_COLOR', domain='CORNER')
            if new_attr is None:
                self.report({'WARNING'}, f"物体 {obj.name} 新建顶点色失败")
                continue
            color_attrs.active_color_index = color_attrs.find(name)
            added += 1

        for area in context.screen.areas:
            area.tag_redraw()
        context.view_layer.update()
        self.report({'INFO'}, f"已为 {added}/{len(mesh_objs)} 个物体新建顶点色 {name}")
        return {'FINISHED'} if added else {'CANCELLED'}


class O_RemoveColorAttribute(bpy.types.Operator):
    bl_idname = "xqfa.color_attr_remove"
    bl_label = "删除顶点色"
    bl_description = "删除所有选中网格中与活动顶点色同名的层"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.object
        return (obj is not None and obj.type == 'MESH' and obj.data is not None
                and 0 <= obj.data.color_attributes.active_color_index < len(obj.data.color_attributes))

    def execute(self, context):
        active_obj = context.active_object
        if active_obj is None or active_obj.type != 'MESH':
            self.report({'WARNING'}, "没有可删除的活动顶点色")
            return {'CANCELLED'}

        active_attrs = active_obj.data.color_attributes
        active_index = active_attrs.active_color_index
        if not (0 <= active_index < len(active_attrs)):
            self.report({'WARNING'}, "没有可删除的活动顶点色")
            return {'CANCELLED'}
        name = active_attrs[active_index].name

        removed = 0
        for obj in _color_selected_meshes(context):
            color_attrs = obj.data.color_attributes
            index = color_attrs.find(name)
            if index != -1:
                color_attrs.remove(color_attrs[index])
                removed += 1

            # 保证删除后活动/渲染索引仍然有效
            if len(color_attrs) > 0:
                if not (0 <= color_attrs.active_color_index < len(color_attrs)):
                    color_attrs.active_color_index = min(max(index, 0), len(color_attrs) - 1)
                if not (0 <= color_attrs.render_color_index < len(color_attrs)):
                    color_attrs.render_color_index = color_attrs.active_color_index

        for area in context.screen.areas:
            area.tag_redraw()
        context.view_layer.update()
        self.report({'INFO'}, f"已删除 {removed} 个顶点色（{name}）")
        return {'FINISHED'} if removed else {'CANCELLED'}


class O_SetRenderColorAttribute(bpy.types.Operator):
    bl_idname = "xqfa.color_attr_set_render_item"
    bl_label = "设为渲染顶点色"
    bl_description = "把该顶点色设为渲染顶点色（作用于所有选中网格）"
    bl_options = {'REGISTER', 'UNDO'}

    layer_name: StringProperty()

    @classmethod
    def poll(cls, context):
        return any(obj.type == 'MESH' for obj in context.selected_objects)

    def execute(self, context):
        if not self.layer_name:
            return {'CANCELLED'}
        for obj in _color_selected_meshes(context):
            color_attrs = obj.data.color_attributes
            index = color_attrs.find(self.layer_name)
            if index != -1 and color_attrs.render_color_index != index:
                color_attrs.render_color_index = index

        for area in context.screen.areas:
            area.tag_redraw()
        return {'FINISHED'}


class O_ConvertColorAttributeType(bpy.types.Operator):
    bl_idname = "xqfa.color_attr_convert_type"
    bl_label = "转换属性类型"
    bl_description = "根据名称识别并转换所有选中物体的顶点色层类型"
    bl_options = {'REGISTER', 'UNDO'}

    domain_enum: EnumProperty(
        name="域",
        items=[('POINT', "顶点 (Point)", ""), ('CORNER', "面角 (Face Corner)", "")],
        default='CORNER'
    )
    data_type_enum: EnumProperty(
        name="数据类型",
        items=[('FLOAT_COLOR', "颜色 (Linear)", ""), ('BYTE_COLOR', "字节颜色 (sRGB)", "")],
        default='BYTE_COLOR'
    )

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        original_active = context.view_layer.objects.active
        processed_objects = 0

        for obj in context.selected_objects:
            if obj.type != 'MESH':
                continue
            processed_objects += 1
            context.view_layer.objects.active = obj
            mesh = obj.data

            attr_names = [attr.name for attr in mesh.color_attributes]
            for name in attr_names:
                idx = mesh.color_attributes.find(name)
                if idx != -1:
                    attr = mesh.color_attributes[idx]
                    if attr.domain == self.domain_enum and attr.data_type == self.data_type_enum:
                        continue
                    mesh.color_attributes.active_color_index = idx
                    bpy.ops.geometry.color_attribute_convert(
                        domain=self.domain_enum,
                        data_type=self.data_type_enum
                    )

        context.view_layer.objects.active = original_active
        for area in context.screen.areas:
            area.tag_redraw()
        context.view_layer.update()
        self.report({'INFO'}, f"类型转换完成: {processed_objects}个物体")
        return {'FINISHED'}


class O_AddColor(bpy.types.Operator):
    bl_idname = "xqfa.color_attr_add_color"
    bl_label = "添加颜色"
    bl_description = "向调色板添加新颜色"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        new_color = scene.palette_colors.add()
        new_color.name = f"颜色 {len(scene.palette_colors)}"
        new_color.color = (1, 1, 1, 1)
        return {'FINISHED'}


class O_RemoveColor(bpy.types.Operator):
    bl_idname = "xqfa.color_attr_remove_color"
    bl_label = "删除颜色"
    bl_description = "从调色板中删除颜色"
    bl_options = {'REGISTER', 'UNDO'}

    color_index: IntProperty()

    def execute(self, context):
        scene = context.scene
        if scene.palette_colors:
            scene.palette_colors.remove(self.color_index)
        return {'FINISHED'}


class O_ApplyColor(bpy.types.Operator):
    bl_idname = "xqfa.color_attr_apply_color"
    bl_label = "应用颜色"
    bl_description = "将颜色应用到所有选中物体的活动顶点色层"
    bl_options = {'REGISTER', 'UNDO'}

    color_index: IntProperty()

    def execute(self, context):
        scene = context.scene

        if self.color_index >= len(scene.palette_colors):
            self.report({'ERROR'}, "调色板颜色索引无效")
            return {'CANCELLED'}

        color_item = scene.palette_colors[self.color_index]
        color = color_item.color

        processed_objects = 0
        applied_count = 0

        for obj in context.selected_objects:
            if obj.type != 'MESH':
                continue
            processed_objects += 1
            mesh = obj.data
            if not mesh.vertex_colors:
                self.report({'WARNING'}, f"物体 {obj.name} 没有顶点色层")
                continue
            if not mesh.vertex_colors.active:
                self.report({'WARNING'}, f"物体 {obj.name} 没有激活的顶点色层")
                continue

            bm = bmesh.new()
            bm.from_mesh(mesh)
            color_layer_bm = bm.loops.layers.color.get(mesh.vertex_colors.active.name)
            if not color_layer_bm:
                bm.free()
                self.report({'WARNING'}, f"无法访问物体 {obj.name} 的顶点色层数据")
                continue

            for face in bm.faces:
                for loop in face.loops:
                    loop[color_layer_bm] = color

            bm.to_mesh(mesh)
            bm.free()
            applied_count += 1

        for area in context.screen.areas:
            area.tag_redraw()
        context.view_layer.update()
        self.report({'INFO'},
                   f"颜色 '{color_item.name}' 应用到 {applied_count}/{processed_objects} 个物体的活动顶点色层")
        return {'FINISHED'}


##########################
# Panel
##########################

class DATA_PT_color_attribute_tools(bpy.types.Panel):
    bl_idname = "X_PT_ColorAttributeTools"
    bl_label = "顶点色"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 10

    @classmethod
    def poll(cls, context):
        # 下拉列表选中“顶点色”，或该面板已被原生钉住时显示
        return panel_is_visible(cls, context, 'VertexColors')

    def draw(self, context):
        panel_pin_sync(self, context)
        layout = self.layout
        scene = context.scene
        obj = context.object

        if obj is not None and obj.type == 'MESH' and obj.data is not None:
            # 原生式顶点色列表：行内改名 + 域/类型标注 + 渲染标记
            _color_sync_from_active(context)
            mesh = obj.data
            color_attrs = mesh.color_attributes

            row = layout.row()
            row.template_list(
                "XQFA_UL_ColorAttributes", "xqfa_color_attributes",
                mesh, "color_attributes",
                color_attrs, "active_color_index",
                rows=min(max(len(color_attrs), 2), 5),
            )
            side = row.column(align=True)
            side.operator(O_AddColorAttribute.bl_idname, text="", icon='ADD')
            side.operator(O_RemoveColorAttribute.bl_idname, text="", icon='REMOVE')

            selected_meshes = _color_selected_meshes(context)
            if len(selected_meshes) > 1:
                layout.label(text=f"批量同步：{len(selected_meshes)} 个网格物体", icon='OBJECT_DATA')

            layout.operator(O_ConvertColorAttributeType.bl_idname, icon='UV_SYNC_SELECT')
        else:
            layout.label(text="请选择一个网格物体", icon='INFO')

        col = layout.column(align=True)
        row = col.row(align=True)
        row.operator(O_AddColor.bl_idname, text="添加颜色", icon='ADD')

        for i, color_item in enumerate(scene.palette_colors):
            row = col.row(align=True)
            row.prop(color_item, "color", text="")
            op = row.operator(O_ApplyColor.bl_idname, text="", icon='BRUSH_DATA')
            op.color_index = i
            op = row.operator(O_RemoveColor.bl_idname, text="", icon='X')
            op.color_index = i


##########################
# Registration
##########################

classes = (
    PaletteColorItem,
    DATA_PT_color_attribute_tools,
    XQFA_UL_ColorAttributes,
    O_AddColorAttribute,
    O_RemoveColorAttribute,
    O_SetRenderColorAttribute,
    O_ConvertColorAttributeType,
    O_AddColor,
    O_RemoveColor,
    O_ApplyColor,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.types.Scene.palette_colors = CollectionProperty(type=PaletteColorItem)

    def add_default_colors():
        if hasattr(bpy.context, 'scene'):
            scene = bpy.context.scene
            if len(scene.palette_colors) == 0:
                green = scene.palette_colors.add()
                green.color = (0.0, 0.352, 0.0, 1.0)
                orange = scene.palette_colors.add()
                orange.color = (1.0, 0.352, 0.0, 1.0)
                black = scene.palette_colors.add()
                black.color = (0.0, 0.0, 0.0, 1.0)

    bpy.app.timers.register(add_default_colors, first_interval=0.1)


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

    del bpy.types.Scene.palette_colors
