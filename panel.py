# type: ignore
import bpy

class MAIN_PT_XBonePanel(bpy.types.Panel):
    bl_idname = "MAIN_PT_XBonePanel"
    bl_label = "XQFA 工具集"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'

    def draw(self, context):
        layout = self.layout

        row = layout.row(align=True)

        # 使用 prop_enum 自动处理高亮状态
        row.prop_enum(context.scene, 'active_xbone_subpanel', 'BoneTools',
                     text="骨骼工具", icon='BONE_DATA')
        row.prop_enum(context.scene, 'active_xbone_subpanel', 'AttributeTools',
                     text="属性工具", icon='GROUP_VERTEX')
        row.prop_enum(context.scene, 'active_xbone_subpanel', 'OtherTools',
                     text="其他工具", icon='TOOL_SETTINGS')


def register():
    # 注册主面板
    bpy.utils.register_class(MAIN_PT_XBonePanel)

    # 添加场景属性来跟踪当前激活的子面板
    bpy.types.Scene.active_xbone_subpanel = bpy.props.EnumProperty(
        name="激活的子面板",
        description="当前激活的XBone子面板",
        items=[
            ('BoneTools', '骨骼与顶点组工具', ''),
            ('AttributeTools', '物体属性工具', ''),
            ('OtherTools', '其他工具', '')
        ],
        default='BoneTools'
    )


def unregister():
    # 注销所有类
    bpy.utils.unregister_class(MAIN_PT_XBonePanel)

    # 删除场景属性
    if hasattr(bpy.types.Scene, 'active_xbone_subpanel'):
        del bpy.types.Scene.active_xbone_subpanel
