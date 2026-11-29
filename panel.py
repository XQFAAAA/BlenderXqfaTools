# type: ignore
import bpy

# 下拉列表项：(标识符, 显示名称, 描述, 图标, 唯一编号)
# 唯一编号从 0 开始：旧版本存档里保存的枚举值 0 仍能匹配到有效项，避免
# "current value '0' matches no enum" 警告
SUBPANEL_ITEMS = (
    ('BoneVertexGroups', "骨骼与顶点组", "骨骼/顶点组清理、合并与 CSV 工具", 'BONE_DATA', 0),
    ('VertexGroups', "顶点组", "顶点组清理、匹配重命名与顺序复制", 'GROUP_VERTEX', 1),
    ('ShapeKeys', "形态键", "形态键匹配重命名、排序、清理与传递", 'SHAPEKEY_DATA', 2),
    ('UVMap', "UV贴图", "UV 贴图的增删与编辑工具", 'UV', 3),
    ('VertexColors', "顶点色", "顶点色属性的增删与转换", 'COLOR', 4),
    ('FaceGroups', "面组", "材质转面组与面组清理", 'FACE_MAPS', 5),
    ('Misc', "测试", "杂项测试工具", 'TOOL_SETTINGS', 6),
    ('Rename', "重命名", "物体/数据批量重命名", 'SORTALPHA', 7),
    ('WWMI', "WWMI", "WWMI mod 工作流工具", 'EXPORT', 8),
)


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
