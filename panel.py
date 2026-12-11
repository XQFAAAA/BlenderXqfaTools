# type: ignore
import bpy

# 下拉列表项：(标识符, 显示名称, 描述, 图标, 唯一编号)
# 唯一编号从 0 开始：旧版本存档里保存的枚举值 0 仍能匹配到有效项，避免
# "current value '0' matches no enum" 警告
SUBPANEL_ITEMS = (
    ('BoneVertexGroups', "骨骼", "骨骼合并、权重选择与 CSV 工具", 'BONE_DATA', 0),
    ('VertexGroups', "顶点组", "顶点组清理、匹配重命名与顺序复制", 'GROUP_VERTEX', 1),
    ('ShapeKeys', "形态键", "形态键匹配重命名、排序、清理与传递", 'SHAPEKEY_DATA', 2),
    ('UVMap', "UV贴图", "UV 贴图的增删与编辑工具", 'UV', 3),
    ('VertexColors', "顶点色", "顶点色属性的增删与转换", 'COLOR', 4),
    ('Misc', "测试", "杂项测试工具", 'TOOL_SETTINGS', 6),
    ('WWMI', "WWMI", "WWMI mod 工作流工具", 'EXPORT', 8),
)


# 原生钉住（右键 Pin Panel / Shift+左键）状态只能在面板绘制时通过 Panel.use_pin 读取，
# 因此绘制时缓存下来，供 poll 在下拉切换到其他分类后继续显示钉住的面板
_PINNED_PANELS = {}


def _pin_key(panel_name, context):
    region = getattr(context, 'region', None)
    return (panel_name, region.as_pointer() if region else 0)


def panel_is_visible(cls, context, subpanel):
    """下拉选中该分类，或该面板已被原生钉住时显示"""
    if getattr(context.scene, 'active_xbone_subpanel', '') == subpanel:
        return True
    return _PINNED_PANELS.get(_pin_key(cls.__name__, context), False)


def panel_pin_sync(panel, context):
    """在 Panel.draw 开头调用，记录该面板当前的原生钉住状态"""
    _PINNED_PANELS[_pin_key(type(panel).__name__, context)] = bool(panel.use_pin)


class MAIN_PT_XBonePanel(bpy.types.Panel):
    bl_idname = "MAIN_PT_XBonePanel"
    bl_label = "XQFA 工具集"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 0

    def draw(self, context):
        layout = self.layout
        layout.prop(context.scene, 'active_xbone_subpanel', text="")


def register():
    # 注册主面板
    bpy.utils.register_class(MAIN_PT_XBonePanel)

    # 添加场景属性来跟踪当前激活的子面板（下拉列表）
    bpy.types.Scene.active_xbone_subpanel = bpy.props.EnumProperty(
        name="工具分类",
        description="选择要显示的工具面板",
        items=SUBPANEL_ITEMS,
        default='BoneVertexGroups',
    )


def unregister():
    # 注销所有类
    bpy.utils.unregister_class(MAIN_PT_XBonePanel)

    # 删除场景属性
    if hasattr(bpy.types.Scene, 'active_xbone_subpanel'):
        del bpy.types.Scene.active_xbone_subpanel
