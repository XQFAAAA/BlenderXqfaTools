# type: ignore
import bpy
bl_info = {
    "name" : "XqfaTools",
    "author" : "xqfa",
    "description" : "角色骨骼/属性/材质批量操作工具集（WWMI mod 工作流）",
    "blender" : (4, 5, 0),
    "version" : (2, 0, 0),
    "location" : "3D视图侧栏 > XQFA / 节点编辑器侧栏",
    "warning" : "",
    "category" : "Generic"
}

########################## Divider ##########################
from . import panel
from .bone_tools import bone_and_vertex_groups, bone_pose, bone_edit
from .attribute_tools import vertex_groups, shapekey, uv, vertex_colors, face_bool
from .other_tools import misc, rename_tools, uv_tools, wwmi_tools
from .material_tools import material, material_snapshot

# 注册插件
def register():
    panel.register()
    bone_and_vertex_groups.register()
    bone_pose.register()
    bone_edit.register()
    vertex_groups.register()
    shapekey.register()
    uv.register()
    vertex_colors.register()
    face_bool.register()
    misc.register()
    rename_tools.register()
    uv_tools.register()
    wwmi_tools.register()
    material.register()
    material_snapshot.register()

# 注销插件
def unregister():
    panel.unregister()
    bone_and_vertex_groups.unregister()
    bone_pose.unregister()
    bone_edit.unregister()
    vertex_groups.unregister()
    shapekey.unregister()
    uv.unregister()
    vertex_colors.unregister()
    face_bool.unregister()
    rename_tools.unregister()
    uv_tools.unregister()
    wwmi_tools.unregister()
    misc.unregister()
    material.unregister()
    material_snapshot.unregister()


if __name__ == "__main__":
    register()

