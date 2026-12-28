# type: ignore
import bpy
import math
from mathutils import Euler, Matrix, Vector, Quaternion

from ..common.bone_utils import (
    order_selected_bones,
    snap_matrix_to_orthogonal,
    make_transform_prop_funcs,
)
from ..common.bone_copypaste import BoneTransformCopyPasteBase

########################## Divider ##########################

# 操作骨骼归类的骨架骨骼集合名（模块级常量）
XQFA_COLLECTION_NAME = "骨骼操作"

# 编辑骨骼变换数据剪贴板（模块级，无需注册）
# 形如 {'POSITION': Vector, 'EULER': Euler, 'QUATERNION': Quaternion, 'MATRIX': Matrix}
_bone_edit_clipboard = {}

_edit_transform_funcs = make_transform_prop_funcs(lambda: bpy.context.active_bone)

class PG_BoneEditWorldProps(bpy.types.PropertyGroup):
    #注册切换矩阵显示的布尔值
    edit_matrix: bpy.props.BoolProperty(
        name="矩阵", 
        default=False,
        description="基于骨架坐标系"
    )
    #编辑模式（getter/setter 复用 common.bone_utils.make_transform_prop_funcs）
    edit_position: bpy.props.FloatVectorProperty(
        name="Edit Position",
        get=_edit_transform_funcs['get_position'],
        set=_edit_transform_funcs['set_position'],
        subtype='TRANSLATION',
        unit='LENGTH',
        size=3,
        precision=3,
    )
    
    edit_euler_rotation: bpy.props.FloatVectorProperty(
        name="Edit Euler Rotation",
        get=_edit_transform_funcs['get_euler_rotation'],
        set=_edit_transform_funcs['set_euler_rotation'],
        subtype='EULER',
        unit='ROTATION',
        size=3,
        precision=3,
    )
    
    edit_quaternion_rotation: bpy.props.FloatVectorProperty(
        name="Edit Quaternion Rotation",
        get=_edit_transform_funcs['get_quaternion_rotation'],
        set=_edit_transform_funcs['set_quaternion_rotation'],
        subtype='QUATERNION',
        unit='NONE',
        size=4,  # 四元数具有四个分量
        precision=3,
    ) 

class O_BoneEditUpRight(bpy.types.Operator):
    bl_idname = "xqfa.edit_upright"
    bl_label = "自动摆正"
    bl_description = "选择当前朝向相近的正交方向 by 夜曲"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not obj or obj.type != 'ARMATURE' or context.mode != 'EDIT_ARMATURE':
            cls.poll_message_set("需在骨骼编辑模式下使用")
            return False
        return bool(context.selected_bones)

    def execute(self, context):
        obj = context.active_object
        if obj and obj.type == 'ARMATURE': # 检查对象是否为骨骼对象
            if context.selected_bones: #有选择骨骼
                for bone in order_selected_bones(obj.data.bones,
                                                 context.selected_bones):
                    bone.matrix = snap_matrix_to_orthogonal(bone.matrix)
                    # 刷新
                    bpy.context.view_layer.update()

        return {"FINISHED"}

########################## Divider ##########################

class O_BoneConnect(bpy.types.Operator):
    bl_idname = "xqfa.connect"
    bl_label = "选中取消相连"
    bl_description = ""
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not obj or obj.type != 'ARMATURE' or context.mode != 'EDIT_ARMATURE':
            cls.poll_message_set("需在骨骼编辑模式下使用")
            return False
        return bool(context.selected_bones)

    def execute(self, context):

        obj = context.active_object
        if obj and obj.type == 'ARMATURE': # 检查对象是否为骨骼对象
            if context.selected_bones: #编辑模式有选择骨骼
                for bone in context.selected_bones:
                    bone.use_connect = False

        return {"FINISHED"}

class O_BoneAllConnect(bpy.types.Operator):
    bl_idname = "xqfa.all_connect"
    bl_label = "所有取消相连"
    bl_description = ""
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not obj or obj.type != 'ARMATURE' or context.mode != 'EDIT_ARMATURE':
            cls.poll_message_set("需在骨骼编辑模式下使用")
            return False
        return True

    def execute(self, context):

        obj = context.active_object
        if obj and obj.type == 'ARMATURE': # 检查对象是否为骨骼对象
            save_mode = context.mode
            if save_mode == "EDIT_ARMATURE": save_mode = "EDIT"
            bpy.ops.object.mode_set(mode = 'EDIT') #进入编辑模式
            bpy.ops.armature.select_all(action='SELECT') #取消选择
            for bone in context.selected_bones:
                bone.use_connect = False
            bpy.ops.armature.select_all(action='DESELECT') #取消选择
            bpy.ops.object.mode_set(mode = save_mode) #返回之前的模式
        else:
            self.report({'WARNING'}, "对象不是骨架")
        return {"FINISHED"}
         

########################## Divider ##########################

def _snap_direction_to_axis(direction):
    """把方向吸附到最近的坐标主轴（±X / ±Y / ±Z），与 UE Format 重定向的 make_axis_vector 一致"""
    vec = Vector((0.0, 0.0, 0.0))
    x, y, z = direction

    if abs(x) > abs(y):
        if abs(x) > abs(z):
            vec.x = 1.0 if x >= 0 else -1.0
        else:
            vec.z = 1.0 if z >= 0 else -1.0
    elif abs(y) > abs(z):
        vec.y = 1.0 if y >= 0 else -1.0
    else:
        vec.z = 1.0 if z >= 0 else -1.0

    return vec


def _bone_depth(bone):
    """骨骼在骨架中的层级深度（父骨先于子骨处理，叶子骨才能读到父骨重定向后的方向）"""
    depth = 0
    parent = bone.parent
    while parent:
        depth += 1
        parent = parent.parent
    return depth


def _rotate_bone_to_direction(bone, local_target):
    """只把骨骼 Y 轴旋到局部目标方向，保持头部位置与长度不变"""
    delta = Vector((0.0, 1.0, 0.0)).rotation_difference(local_target)
    bone.matrix = bone.matrix @ delta.to_matrix().to_4x4()


class O_BoneReorient(bpy.types.Operator):
    bl_idname = "xqfa.move_tail_to_child"
    bl_label = "重定向骨骼"
    bl_description = (
        "参考 UE Format 重定向：有子骨时朝子骨平均方向旋转并吸附到最近主轴，长度取子骨平均距离；"
        "叶子骨朝向对齐父骨；只旋转朝向，不移动头部"
    )
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not obj or obj.type != 'ARMATURE' or context.mode != 'EDIT_ARMATURE':
            cls.poll_message_set("需在骨骼编辑模式下使用")
            return False
        return bool(context.selected_bones)

    def execute(self, context):
        # 确保在编辑模式下
        if context.mode != 'EDIT_ARMATURE':
            self.report({'WARNING'}, "必须在骨骼编辑模式下运行此操作")
            return {'CANCELLED'}

        # 获取骨架对象
        armature_obj = context.object
        if not armature_obj or armature_obj.type != 'ARMATURE':
            self.report({'WARNING'}, "未选择骨架对象")
            return {'CANCELLED'}

        # 根据骨架名称生成1-9的数字
        def get_theme_number_from_name(name):
            # 计算名称的简单哈希值
            hash_value = 0
            for char in name:
                # 使用一个相对较小的乘数来避免溢出，并保持简单的分布
                hash_value = (hash_value * 31 + ord(char)) % 10000
            return (hash_value % 9) + 1  # 确保在1-9范围内

        theme_number = get_theme_number_from_name(armature_obj.name)
        theme_name = f"THEME0{theme_number}"

        # 获取当前选中的骨骼
        selected_bones = context.selected_editable_bones

        if not selected_bones:
            self.report({'WARNING'}, "没有选中任何骨骼")
            return {'CANCELLED'}

        # 创建选中骨骼名称的集合，用于快速查找
        selected_bone_names = {bone.name for bone in selected_bones}

        # 跳过 socket 骨，并按层级从浅到深处理（叶子骨需要读取父骨重定向后的方向）
        bones = sorted(
            (bone for bone in selected_bones if not bone.get("is_socket")),
            key=_bone_depth,
        )

        # 记录成功操作的骨骼
        reoriented_bones = []
        inherited_bones = []

        # 遍历所有选中的骨骼
        for bone in bones:
            # 排除 socket 子骨，与 UE Format 重定向保持一致
            children = [child for child in bone.children if not child.get("is_socket")]

            # --- 逻辑 1: 有子骨时，朝向子骨平均方向并吸附到最近主轴 ---
            if children:
                # 优先使用被选中的子骨，没有则使用全部子骨
                selected_children = [child for child in children if child.name in selected_bone_names]
                used_children = selected_children or children

                # 子骨头部在本骨局部坐标系下的平均位置（等价 UE Format 对 orig_loc 的平均）
                matrix_inv = bone.matrix.inverted()
                avg_child_pos = Vector((0.0, 0.0, 0.0))
                avg_child_length = 0.0
                for child in used_children:
                    local_child_pos = matrix_inv @ child.head
                    avg_child_pos += local_child_pos
                    avg_child_length += local_child_pos.length

                avg_child_pos /= len(used_children)
                avg_child_length /= len(used_children)

                if avg_child_pos.length < 1e-6:
                    continue

                _rotate_bone_to_direction(bone, _snap_direction_to_axis(avg_child_pos))
                bone.length = max(0.01, avg_child_length)
                reoriented_bones.append(bone)
                continue

            # --- 逻辑 2: 叶子骨，朝向对齐父骨（父骨方向已吸附） ---
            parent_bone = bone.parent
            if not parent_bone or parent_bone.get("is_socket"):
                continue

            parent_dir = parent_bone.tail - parent_bone.head
            if parent_dir.length < 1e-6:
                continue

            local_target = bone.matrix.to_3x3().inverted() @ parent_dir
            if local_target.length < 1e-6:
                continue

            _rotate_bone_to_direction(bone, local_target.normalized())
            inherited_bones.append(bone)

        # 将成功处理的骨骼添加到骨骼集合中
        all_operated_bones = reoriented_bones + inherited_bones
        if all_operated_bones:
            # get-or-create "骨骼操作"骨骼集合，避免集合不存在时报错
            operated_collection = armature_obj.data.collections.get(XQFA_COLLECTION_NAME)
            if not operated_collection:
                operated_collection = armature_obj.data.collections.new(XQFA_COLLECTION_NAME)

            # 将成功操作的骨骼添加到集合并设置颜色
            for bone in all_operated_bones:
                operated_collection.assign(bone)
                bone.color.palette = theme_name

            info_msg = (
                f"成功操作 {len(all_operated_bones)} 个骨骼。 "
                f"{len(reoriented_bones)} 个骨骼已按子骨平均方向重定向； "
                f"{len(inherited_bones)} 个叶子骨已对齐父骨朝向。"
            )
            self.report({'INFO'}, info_msg)
        else:
            self.report({'WARNING'}, "没有符合条件的骨骼可以操作")

        return {'FINISHED'}


########################## Divider ##########################

class O_BoneStraightenTwist(bpy.types.Operator):
    bl_idname = "xqfa.straighten_twist"
    bl_label = "摆正扭转"
    bl_description = "调整选中骨骼的扭转角度，使骨骼X轴与全局XY平面平行，且Z轴指向上方"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not obj or obj.type != 'ARMATURE' or context.mode != 'EDIT_ARMATURE':
            cls.poll_message_set("需在骨骼编辑模式下使用")
            return False
        return bool(context.selected_bones)

    def execute(self, context):
        if context.mode != 'EDIT_ARMATURE':
            self.report({'WARNING'}, "必须在骨骼编辑模式下运行此操作")
            return {'CANCELLED'}

        armature_obj = context.object
        if not armature_obj or armature_obj.type != 'ARMATURE':
            self.report({'WARNING'}, "未选择骨架对象")
            return {'CANCELLED'}

        selected_bones = context.selected_editable_bones
        if not selected_bones:
            self.report({'WARNING'}, "没有选中任何骨骼")
            return {'CANCELLED'}

        M = armature_obj.matrix_world.to_3x3()
        M_row2 = Vector((M[2][0], M[2][1], M[2][2]))

        count = 0
        for bone in selected_bones:
            bone_dir = bone.tail - bone.head
            if bone_dir.length < 1e-6:
                continue
            bone_dir.normalize()

            # 使 X_local 的全局 z 分量为 0，即 M_row2 · X_local = 0
            x_local = bone_dir.cross(M_row2)
            if x_local.length < 1e-6:
                x_local = Vector((0, 0, 1)).cross(bone_dir)
                if x_local.length < 1e-6:
                    x_local = Vector((1, 0, 0))
            x_local.normalize()

            z_local = x_local.cross(bone_dir)
            z_local.normalize()

            # 两种可能（X 翻转 ↔ Z 翻转），取 Z 全局 z > 0 的
            if M_row2.dot(z_local) < 0:
                x_local.negate()
                z_local = x_local.cross(bone_dir)
                z_local.normalize()

            # 计算当前 X 轴到目标 X 轴的绕 Y 轴旋转角，加到 roll
            current_x = bone.x_axis.normalized()
            cos_angle = current_x.dot(x_local)
            angle = math.acos(max(-1.0, min(1.0, cos_angle)))
            if current_x.cross(x_local).dot(bone_dir) < 0:
                angle = -angle

            bone.roll += angle
            count += 1

        self.report({'INFO'}, f"已摆正 {count} 个骨骼的扭转")
        return {'FINISHED'}


########################## Divider ##########################

class O_BoneEditRotateLocal(bpy.types.Operator):
    bl_idname = "xqfa.edit_rotate_local"
    bl_label = "旋转骨骼"
    bl_description = "绕每根选中骨骼自身的局部坐标轴旋转指定角度（点击后可在左下角调整旋转轴与角度）"
    bl_options = {'REGISTER', 'UNDO'}

    axis: bpy.props.EnumProperty(
        name="旋转轴",
        description="绕骨骼局部坐标系的哪个轴旋转",
        items=[
            ('X', "X", "绕骨骼局部X轴旋转"),
            ('Y', "Y", "绕骨骼局部Y轴旋转"),
            ('Z', "Z", "绕骨骼局部Z轴旋转"),
        ],
        default='X',
    )
    angle: bpy.props.FloatProperty(
        name="角度",
        description="旋转角度",
        default=math.radians(90.0),
        subtype='ANGLE',
    )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not obj or obj.type != 'ARMATURE' or context.mode != 'EDIT_ARMATURE':
            cls.poll_message_set("需在骨骼编辑模式下使用")
            return False
        return bool(context.selected_bones)

    def execute(self, context):
        armature_obj = context.object
        if not armature_obj or armature_obj.type != 'ARMATURE':
            self.report({'WARNING'}, "未选择骨架对象")
            return {'CANCELLED'}

        selected_bones = context.selected_editable_bones
        if not selected_bones:
            self.report({'WARNING'}, "没有选中任何骨骼")
            return {'CANCELLED'}

        # 骨骼局部坐标系下的旋转（绕骨骼头部，即骨骼矩阵原点），仅作用于选中的骨骼本身
        local_rotation = Matrix.Rotation(self.angle, 4, self.axis)
        for bone in selected_bones:
            bone.matrix = bone.matrix @ local_rotation

        context.view_layer.update()
        self.report({'INFO'},
                    f"已绕局部{self.axis}轴旋转 {len(selected_bones)} 根骨骼 {math.degrees(self.angle):.2f}°")
        return {'FINISHED'}


########################## Divider ##########################

class O_BoneEditCopyPaste(BoneTransformCopyPasteBase):
    """复制/粘贴编辑骨骼变换数据（位置、欧拉、四元数、矩阵）"""
    bl_idname = "xqfa.edit_copy_paste"

    clipboard = _bone_edit_clipboard
    data_type: bpy.props.EnumProperty(
        name="数据类型",
        items=[
            ('POSITION', "位置", ""),
            ('EULER', "欧拉", ""),
            ('QUATERNION', "四元数", ""),
            ('MATRIX', "矩阵", ""),
        ],
    )
    labels = {
        'POSITION': '位置', 'EULER': '欧拉',
        'QUATERNION': '四元数', 'MATRIX': '矩阵',
    }

    @classmethod
    def poll_context(cls, context):
        return (context.object and
                context.object.type == 'ARMATURE' and
                context.mode == 'EDIT_ARMATURE' and
                context.active_bone)

    def get_active_bone(self, context):
        return context.active_bone

    def get_selected_bones(self, context):
        return context.selected_editable_bones


class P_BoneEdit(bpy.types.Panel):
    bl_idname = "X_PT_BoneEdit"
    bl_label = "编辑模式"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 1

    @classmethod
    def poll(cls, context):
        # 进入骨架编辑模式时自动显示
        obj = context.active_object
        return (obj is not None
                and obj.type == 'ARMATURE'
                and context.mode == 'EDIT_ARMATURE')

    def draw(self, context):
        layout = self.layout
        props = context.scene.bone_edit_world_props # 获取属性组
        if context.mode == "EDIT_ARMATURE":
            col = layout.column(align=True)
            row = col.row(align=True)
            row.operator(O_BoneEditUpRight.bl_idname, text=O_BoneEditUpRight.bl_label)

            row = col.row(align=True)
            row.operator(O_BoneConnect.bl_idname, text=O_BoneConnect.bl_label)
            row.operator(O_BoneAllConnect.bl_idname, text=O_BoneAllConnect.bl_label)

            row = col.row(align=True)
            row.operator(O_BoneReorient.bl_idname, text=O_BoneReorient.bl_label, icon='BONE_DATA')

            row = col.row(align=True)
            row.operator(O_BoneStraightenTwist.bl_idname, text=O_BoneStraightenTwist.bl_label, icon='DRIVER_ROTATIONAL_DIFFERENCE')

            row = col.row(align=True)
            row.operator(O_BoneEditRotateLocal.bl_idname, text=O_BoneEditRotateLocal.bl_label, icon='CON_ROTLIKE')

            # 骨骼矩阵
            row = layout.row()
            active_object = context.active_object.name if context.active_object else "无活动对象"
            active_bone = context.active_bone.name if context.active_bone else "无活动骨骼"
            row.label(text=f"{active_object}: {active_bone}")
            row.prop(props, "edit_matrix", text="", icon='OBJECT_DATA', toggle=True)
            if props.edit_matrix:
                split = layout.split(align=True)
                col = split.column(align=True)
                row = col.row(align=True)
                row.label(text="位置")
                row.separator(factor=1.0)
                op = row.operator(O_BoneEditCopyPaste.bl_idname, text="", icon='COPYDOWN')
                op.data_type = 'POSITION'; op.action = 'COPY'
                op = row.operator(O_BoneEditCopyPaste.bl_idname, text="", icon='PASTEDOWN')
                op.data_type = 'POSITION'; op.action = 'PASTE'
                col.prop(props, "edit_position", text="")
                row = col.row(align=True)
                row.label(text="欧拉")
                row.separator(factor=1.0)
                op = row.operator(O_BoneEditCopyPaste.bl_idname, text="", icon='COPYDOWN')
                op.data_type = 'EULER'; op.action = 'COPY'
                op = row.operator(O_BoneEditCopyPaste.bl_idname, text="", icon='PASTEDOWN')
                op.data_type = 'EULER'; op.action = 'PASTE'
                col.prop(props, "edit_euler_rotation", text="")
                row = col.row(align=True)
                row.label(text="四元数")
                row.separator(factor=1.0)
                op = row.operator(O_BoneEditCopyPaste.bl_idname, text="", icon='COPYDOWN')
                op.data_type = 'QUATERNION'; op.action = 'COPY'
                op = row.operator(O_BoneEditCopyPaste.bl_idname, text="", icon='PASTEDOWN')
                op.data_type = 'QUATERNION'; op.action = 'PASTE'
                col.prop(props, "edit_quaternion_rotation", text="")
                #col.prop(context.active_bone, "matrix", text="矩阵")
                row = col.row(align=True)
                row.label(text="矩阵:")
                row.separator(factor=1.0)
                op = row.operator(O_BoneEditCopyPaste.bl_idname, text="", icon='COPYDOWN')
                op.data_type = 'MATRIX'; op.action = 'COPY'
                op = row.operator(O_BoneEditCopyPaste.bl_idname, text="", icon='PASTEDOWN')
                op.data_type = 'MATRIX'; op.action = 'PASTE'
                row = col.row(align=True) #align消除间距
                row.prop(context.active_bone, "matrix", index=0, text="")
                row.prop(context.active_bone, "matrix", index=4, text="")
                row.prop(context.active_bone, "matrix", index=8, text="")
                row.prop(context.active_bone, "matrix", index=12, text="")
                row = col.row(align=True)
                row.prop(context.active_bone, "matrix", index=1, text="")
                row.prop(context.active_bone, "matrix", index=5, text="")
                row.prop(context.active_bone, "matrix", index=9, text="")
                row.prop(context.active_bone, "matrix", index=13, text="")
                row = col.row(align=True)
                row.prop(context.active_bone, "matrix", index=2, text="")
                row.prop(context.active_bone, "matrix", index=6, text="")
                row.prop(context.active_bone, "matrix", index=10, text="")
                row.prop(context.active_bone, "matrix", index=14, text="")
                row = col.row(align=True)
                row.prop(context.active_bone, "matrix", index=3, text="")
                row.prop(context.active_bone, "matrix", index=7, text="")
                row.prop(context.active_bone, "matrix", index=11, text="")
                row.prop(context.active_bone, "matrix", index=15, text="")

# 注册插件
classes = (
    PG_BoneEditWorldProps,
    O_BoneEditUpRight,
    O_BoneConnect,
    O_BoneAllConnect,
    O_BoneReorient,
    O_BoneStraightenTwist,
    O_BoneEditRotateLocal,
    O_BoneEditCopyPaste,
    P_BoneEdit,
)

def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.bone_edit_world_props = bpy.props.PointerProperty(type=PG_BoneEditWorldProps)


def unregister():
    del bpy.types.Scene.bone_edit_world_props
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)