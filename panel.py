# type: ignore
import bpy

# 面板分类：(标识符, 显示名称, 图标)
# 顺序即分类按钮顺序，同时作为场景布尔数组 active_xbone_subpanels 的下标
SUBPANEL_ITEMS = (
    ('BoneVertexGroups', "骨骼", 'BONE_DATA'),
    ('VertexGroups', "顶点组", 'GROUP_VERTEX'),
    ('ShapeKeys', "形态键", 'SHAPEKEY_DATA'),
    ('UVMap', "UV贴图", 'UV'),
    ('VertexColors', "顶点色", 'COLOR'),
    ('Misc', "测试", 'TOOL_SETTINGS'),
    ('WWMI', "WWMI", 'EXPORT'),
)

SUBPANEL_INDEX = {identifier: i for i, (identifier, _name, _icon) in enumerate(SUBPANEL_ITEMS)}

# 分类按钮每行个数
_BUTTONS_PER_ROW = 4


def panel_is_visible(context, subpanel):
    """该分类处于选中状态时显示对应面板"""
    flags = getattr(context.scene, 'active_xbone_subpanels', None)
    if flags is None:
        return False
    return bool(flags[SUBPANEL_INDEX[subpanel]])


class XQFA_OT_toggle_subpanel(bpy.types.Operator):
    """切换工具分类面板的显示状态"""
    bl_idname = "xqfa.toggle_subpanel"
    bl_label = "切换工具分类"
    bl_description = "点击只显示该分类；Shift+点击可叠加或取消该分类"

    subpanel: bpy.props.StringProperty(
        name="分类标识",
        description="要切换显示状态的面板分类",
    )

    def invoke(self, context, event):
        scene = context.scene
        flags = scene.active_xbone_subpanels
        index = SUBPANEL_INDEX[self.subpanel]

        if event.shift:
            # Shift+点击：叠加或取消该分类，保留其他已选分类
            flags[index] = not flags[index]
        else:
            # 普通点击：只显示该分类
            for i in range(len(SUBPANEL_ITEMS)):
                flags[i] = (i == index)

        if context.area:
            context.area.tag_redraw()
        return {'FINISHED'}


class MAIN_PT_XBonePanel(bpy.types.Panel):
    bl_idname = "MAIN_PT_XBonePanel"
    bl_label = "XQFA 工具集"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 0

    def draw(self, context):
        layout = self.layout
        flags = context.scene.active_xbone_subpanels

        # 高亮的按钮即当前显示的面板分类
        col = layout.column(align=True)
        for start in range(0, len(SUBPANEL_ITEMS), _BUTTONS_PER_ROW):
            row = col.row(align=True)
            for identifier, name, icon in SUBPANEL_ITEMS[start:start + _BUTTONS_PER_ROW]:
                op = row.operator(XQFA_OT_toggle_subpanel.bl_idname, text=name, icon=icon,
                                  depress=flags[SUBPANEL_INDEX[identifier]])
                op.subpanel = identifier


def register():
    bpy.utils.register_class(XQFA_OT_toggle_subpanel)
    bpy.utils.register_class(MAIN_PT_XBonePanel)

    # 各分类面板的显示状态，下标对应 SUBPANEL_ITEMS 顺序，默认只显示第一个分类
    bpy.types.Scene.active_xbone_subpanels = bpy.props.BoolVectorProperty(
        name="工具分类显示状态",
        description="各工具分类面板是否显示，通过主面板的分类按钮切换",
        size=len(SUBPANEL_ITEMS),
        default=tuple(i == 0 for i in range(len(SUBPANEL_ITEMS))),
    )


def unregister():
    bpy.utils.unregister_class(MAIN_PT_XBonePanel)
    bpy.utils.unregister_class(XQFA_OT_toggle_subpanel)

    if hasattr(bpy.types.Scene, 'active_xbone_subpanels'):
        del bpy.types.Scene.active_xbone_subpanels
