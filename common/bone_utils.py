# type: ignore
import bpy
import math
from mathutils import Euler, Matrix, Quaternion

# 摆正时吸附的目标角度
UPRIGHT_TARGET_ANGLES = [-180, -90, 0, 90, 180]


def select_pose_bone(pose_bone, select=True):
    """兼容 Blender 5.2+ 的骨骼选择函数。

    Blender 5.2 移除了 Bone.select 属性，改为使用 PoseBone.select。
    """
    if bpy.app.version >= (5, 2, 0):
        pose_bone.select = select
    else:
        pose_bone.bone.select = select


def order_selected_bones(all_bones, selected_bones):
    """按骨架中的骨骼顺序排列选中的骨骼（保证处理顺序稳定）"""
    selected = list(selected_bones)
    ordered = []
    for bone in all_bones:
        for sel in selected:
            if bone.name == sel.name:
                ordered.append(sel)
                break
    return ordered


def snap_matrix_to_orthogonal(matrix):
    """把矩阵的旋转分量吸附到最近的 90° 正交角，保留原缩放与位置"""
    target_angles = UPRIGHT_TARGET_ANGLES
    original_scale = matrix.to_scale()

    euler = matrix.to_euler()
    x, y, z = (math.degrees(euler.x), math.degrees(euler.y), math.degrees(euler.z))
    x = min(target_angles, key=lambda n: abs(n - x))
    y = min(target_angles, key=lambda n: abs(n - y))
    z = min(target_angles, key=lambda n: abs(n - z))

    new_matrix = Euler((math.radians(x), math.radians(y), math.radians(z)), 'XYZ').to_matrix().to_4x4()

    # 应用原始缩放
    new_matrix @= Matrix.Scale(original_scale[0], 4, (1, 0, 0))
    new_matrix @= Matrix.Scale(original_scale[1], 4, (0, 1, 0))
    new_matrix @= Matrix.Scale(original_scale[2], 4, (0, 0, 1))

    # 保持原始位置
    new_matrix.translation = matrix.translation
    return new_matrix


def make_transform_prop_funcs(get_active_bone):
    """为骨骼变换属性组生成 getter/setter。

    get_active_bone: 无参 callable，返回当前骨骼（姿态骨骼或编辑骨骼）或 None。
    返回 dict：get_position / set_position / get_euler_rotation /
    set_euler_rotation / get_quaternion_rotation / set_quaternion_rotation。
    """
    def get_position(self):
        bone = get_active_bone()
        if bone:
            return bone.matrix.translation
        return (0.0, 0.0, 0.0)

    def set_position(self, value):
        bone = get_active_bone()
        if bone:
            new_matrix = bone.matrix
            new_matrix.translation = value
            bone.matrix = new_matrix

    def get_euler_rotation(self):
        bone = get_active_bone()
        if bone:
            return bone.matrix.to_euler()
        return (0.0, 0.0, 0.0)

    def set_euler_rotation(self, value):
        bone = get_active_bone()
        if bone:
            new_matrix = Euler(value, 'XYZ').to_matrix().to_4x4()
            new_matrix.translation = bone.matrix.translation
            bone.matrix = new_matrix

    def get_quaternion_rotation(self):
        bone = get_active_bone()
        if bone:
            return bone.matrix.to_quaternion()
        return Quaternion()

    def set_quaternion_rotation(self, value):
        bone = get_active_bone()
        if bone:
            new_matrix = Quaternion(value).to_matrix().to_4x4()
            new_matrix.translation = bone.matrix.translation
            bone.matrix = new_matrix

    return {
        'get_position': get_position,
        'set_position': set_position,
        'get_euler_rotation': get_euler_rotation,
        'set_euler_rotation': set_euler_rotation,
        'get_quaternion_rotation': get_quaternion_rotation,
        'set_quaternion_rotation': set_quaternion_rotation,
    }
