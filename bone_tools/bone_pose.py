# type: ignore
import bpy
import math
import re
from mathutils import Euler, Matrix, Vector, Quaternion

from ..common.bone_utils import (
    select_pose_bone as _select_pose_bone,
    order_selected_bones,
    snap_matrix_to_orthogonal,
    make_transform_prop_funcs,
)
from ..common.bone_copypaste import BoneTransformCopyPasteBase

########################## Divider ##########################

# 骨骼变换数据剪贴板（模块级，无需注册）
# 形如 {'POSITION': Vector, 'EULER': Euler, 'QUATERNION': Quaternion, 'MATRIX': Matrix, 'MATRIX_BASIS': Matrix}
_bone_pose_clipboard = {}

_pose_transform_funcs = make_transform_prop_funcs(lambda: bpy.context.active_pose_bone)


class PG_BonePoseWorldProps(bpy.types.PropertyGroup):
    #注册切换矩阵显示的布尔值
    pose_matrix: bpy.props.BoolProperty(
        name="矩阵", 
        default=False,
        description="基于骨架坐标系"
    )

    # 新增：用于控制移动操作的轴向开关
    move_x: bpy.props.BoolProperty(
        name="X轴", 
        default=True,
        description="启用X轴方向的移动"
    )
    move_y: bpy.props.BoolProperty(
        name="Y轴", 
        default=True,
        description="启用Y轴方向的移动"
    )
    move_z: bpy.props.BoolProperty(
        name="Z轴", 
        default=True,
        description="启用Z轴方向的移动"
    )

    apply_constraint: bpy.props.BoolProperty(
        name="应用约束",
        default=True,
        description="启用时将应用约束，禁用时只添加约束但不应用（如果骨骼轴向不对，局部Y轴不理想）"
    )

    #复制骨骼时的起始编号（记住上次输入的值，作为弹窗默认值）
    duplicate_start_number: bpy.props.IntProperty(
        name="起始编号",
        default=1,
        min=0,
        description="「复制骨骼(带姿态)」弹窗中起始编号的默认值",
    )

    rotate_mode: bpy.props.EnumProperty(
        name="旋转模式",
        description="选择旋转父级骨骼的轴向",
        items=[
            ('X_AXIS', "X", "绕世界坐标系X轴"),
            ('Y_AXIS', "Y", "绕世界坐标系Y轴"),
            ('Z_AXIS', "Z", "绕世界坐标系Z轴"),
        ],
        default='Y_AXIS',
    )

    # 新增：缩放操作的坐标系选择
    resize_orient: bpy.props.EnumProperty(
        name="缩放坐标系",
        description="选择缩放操作的坐标系",
        items=[
            ('GLOBAL', "全局", "使用全局坐标系进行缩放"),
            ('LOCAL', "局部", "使用局部坐标系进行缩放"),
        ],
        default='LOCAL',
    )
    
    # 新增：用于控制缩放操作的轴向开关
    resize_x: bpy.props.BoolProperty(
        name="X轴", 
        default=False,
        description="启用X轴方向的缩放"
    )
    resize_y: bpy.props.BoolProperty(
        name="Y轴", 
        default=True,
        description="启用Y轴方向的缩放"
    )
    resize_z: bpy.props.BoolProperty(
        name="Z轴", 
        default=False,
        description="启用Z轴方向的缩放"
    )


    #姿态全局（getter/setter 复用 common.bone_utils.make_transform_prop_funcs）
    position: bpy.props.FloatVectorProperty(
        name="Position",
        get=_pose_transform_funcs['get_position'],
        set=_pose_transform_funcs['set_position'],
        subtype='TRANSLATION',
        unit='LENGTH',
        size=3,
        precision=3,
    )
    
    euler_rotation: bpy.props.FloatVectorProperty(
        name="Euler Rotation",
        get=_pose_transform_funcs['get_euler_rotation'],
        set=_pose_transform_funcs['set_euler_rotation'],
        subtype='EULER',
        unit='ROTATION',
        size=3,
        precision=3,
    )
    
    quaternion_rotation: bpy.props.FloatVectorProperty(
        name="Quaternion Rotation",
        get=_pose_transform_funcs['get_quaternion_rotation'],
        set=_pose_transform_funcs['set_quaternion_rotation'],
        subtype='QUATERNION',
        unit='NONE',
        size=4,  # 四元数具有四个分量
        precision=3,
    )    


class O_BonePoseUpRight(bpy.types.Operator):
    bl_idname = "xqfa.pose_upright"
    bl_label = "自动摆正"
    bl_description = "选择当前朝向相近的正交方向 by 夜曲"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if context.mode != 'POSE':
            cls.poll_message_set("需在姿态模式下使用")
            return False
        return bool(context.selected_pose_bones)

    def execute(self, context):
        obj = context.active_object
        if obj and obj.type == 'ARMATURE':
            if context.selected_pose_bones:
                for bone in order_selected_bones(obj.pose.bones,
                                                 context.selected_pose_bones):
                    bone.matrix = snap_matrix_to_orthogonal(bone.matrix)
                    bpy.context.view_layer.update()

        return {"FINISHED"}

class O_BonePoseAutoStraighten(bpy.types.Operator):
    bl_idname = "xqfa.pose_auto_straighten"
    bl_label = "自动拉直"
    bl_description = "将选中骨骼按骨骼链分组，把每条链根骨骼的四元数粘贴到所有子级"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.object and
                context.object.type == 'ARMATURE' and
                context.mode == 'POSE' and
                context.selected_pose_bones)

    def execute(self, context):
        selected = set(context.selected_pose_bones)
        if not selected:
            self.report({'WARNING'}, "未选中骨骼")
            return {'CANCELLED'}

        # 构建子级映射（仅在选中集合内）
        children_map = {}
        for b in selected:
            p = b.parent
            if p in selected:
                children_map.setdefault(p, []).append(b)

        # 根骨骼：无父级或父级不在选中集合中
        roots = [b for b in selected if b.parent is None or b.parent not in selected]

        straightened_count = 0
        for root in roots:
            root_quat = root.matrix.to_quaternion()
            # 沿骨骼链向下传播根骨骼的四元数
            stack = [root]
            while stack:
                bone = stack.pop()
                for child in children_map.get(bone, []):
                    # 应用根骨骼四元数，保留子级原位置
                    new_matrix = root_quat.to_matrix().to_4x4()
                    new_matrix.translation = child.matrix.translation
                    child.matrix = new_matrix
                    straightened_count += 1
                    stack.append(child)
                    context.view_layer.update()

        self.report({'INFO'}, f"已拉直 {len(roots)} 条骨骼链，共 {straightened_count} 根子级骨骼")
        return {'FINISHED'}

class O_BonePoseApply(bpy.types.Operator):
    bl_idname = "xqfa.pose_apply"
    bl_label = "应用骨架和姿态"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not obj or obj.type != 'ARMATURE':
            return False
        if not hasattr(bpy.ops.sk, 'apply_mods_sk'):
            cls.poll_message_set("需要安装 SKkeeper 插件")
            return False
        return True
    bl_description = ""
    def execute(self, context):
        # 获取当前骨架的名称
        armature_name = bpy.context.active_object.name
        # 退出姿态模式，进入物体模式
        bpy.ops.object.mode_set(mode='OBJECT')
        # 获取当前骨架对象
        armature = bpy.data.objects[armature_name]

        # 检查 SKkeeper 插件是否可用
        if not hasattr(bpy.ops.sk, 'apply_mods_sk'):
            self.report({'ERROR'}, "需要安装 SKkeeper 插件")
            return {'CANCELLED'}

        # 创建一个列表来存储满足条件的对象
        objects_to_modify = []
        # 遍历骨架的子级物体
        for child in armature.children:
            # 检查子级物体上是否有骨架修改器
            if not any(
                mod.type == 'ARMATURE' and mod.object == armature
                for mod in child.modifiers
            ):
                continue

            # 将物体设为显示
            try:
                child.hide_set(False)
                child.hide_viewport = False
            except Exception:
                self.report({'WARNING'}, f"无法显示物体 {child.name}，已跳过")
                continue

            # 将子级物体设为活动对象
            try:
                bpy.context.view_layer.objects.active = child
            except Exception:
                self.report({'WARNING'}, f"无法设为活动物体 {child.name}，已跳过")
                continue

            # 记录原物体所在的集合，SKkeeper 重建物体后会丢失该归属
            original_collections = list(child.users_collection)

            # 调用 SKkeeper 应用所有修改器为形态键
            child_name = child.name
            try:
                bpy.ops.sk.apply_mods_sk()
            except Exception as e:
                self.report({'WARNING'}, f"SKkeeper 处理失败 [{child_name}]: {e}")
                continue

            # SKkeeper 会销毁原物体并创建新物体，需要通过名称重新获取
            child = bpy.data.objects.get(child_name)
            if child is None:
                self.report({'WARNING'}, f"SKkeeper 处理后找不到物体 {child_name}，已跳过")
                continue

            # 恢复物体原来的集合归属，并从多余集合中移除
            for coll in list(child.users_collection):
                if coll not in original_collections:
                    try:
                        coll.objects.unlink(child)
                    except Exception:
                        pass
            for coll in original_collections:
                try:
                    if child.name not in coll.objects:
                        coll.objects.link(child)
                except Exception:
                    pass

            objects_to_modify.append(child)


        # 将骨架设为活动对象，进入姿态模式 应用姿态
        bpy.context.view_layer.objects.active = armature
        bpy.ops.object.mode_set(mode='POSE')
        bpy.ops.pose.armature_apply(selected=False)
        
        # 回到物体模式
        bpy.ops.object.mode_set(mode='OBJECT')
        # 遍历满足条件的对象的列表，为它们添加骨架修改器
        for obj in objects_to_modify:
            bpy.context.view_layer.objects.active = obj
            modifier = obj.modifiers.new(name="Armature", type='ARMATURE')
            modifier.object = armature
            
        # 将骨架设为活动对象
        bpy.context.view_layer.objects.active = armature
        try:
            action = armature.animation_data.action
            for fc in list(action.fcurves):
                # 删除关键帧
                action.fcurves.remove(fc)
        except AttributeError:
            self.report({'INFO'}, "没有可删除的关键帧")
        # 进入姿态模式
        bpy.ops.object.mode_set(mode='POSE')

        return {"FINISHED"}

class O_SwapPoseRest(bpy.types.Operator):
    """交换所选骨骼的姿态位置和静置位置"""
    bl_idname = "xqfa.swap_pose_and_rest"
    bl_label = "交换姿态和静置"
    bl_description = "将当前姿态与静置位置交换\n如果已经在静置位置，就变成静置和静置交换了\n不选中为全选"
    bl_options = {'REGISTER', 'UNDO'}  # 注册操作并支持撤销
    
    @classmethod
    def poll(cls, context):
        """检查是否满足操作条件"""
        # 必须有一个选中的物体，且是骨架类型，并且当前处于姿态模式
        return (context.object and 
                context.object.type == 'ARMATURE' and 
                context.object.mode == 'POSE')
    
    def execute(self, context):
        """执行交换操作"""
        # 获取当前选中的骨架对象
        armature = context.object
        # context.selected_pose_bones 会带上场景中其它被选中骨架的骨骼，
        # 不同骨架的同名骨骼会互相覆盖，必须只保留当前骨架的骨骼
        selected_bones = [pbone for pbone in (context.selected_pose_bones or [])
                          if pbone.id_data == armature]
        # 获取选中的姿态骨骼，如果没有选中则使用所有姿态骨骼
        pose_bones = selected_bones or list(armature.pose.bones)
        
        # 存储原始姿态矩阵（骨架空间）
        original_transforms = {bone.name: bone.matrix.copy() for bone in pose_bones}

        def _rest_depth(name):
            # 沿父级链计算深度，父级优先处理
            depth = 0
            bone = armature.data.bones.get(name)
            while bone and bone.parent:
                depth += 1
                bone = bone.parent
            return depth

        ordered_names = sorted(original_transforms, key=_rest_depth)

        # 切换到编辑模式以修改静置位置
        bpy.ops.object.mode_set(mode='EDIT')
        # 获取编辑模式下的骨骼数据
        edit_bones = armature.data.edit_bones

        # 必须先保存全部原静置矩阵再统一写入：
        # 边读边写时，父级的静置改变会带走连接子级的头部，导致后续读到错误的原静置矩阵
        original_rest = {}
        for bone_name in ordered_names:
            edit_bone = edit_bones.get(bone_name)
            if edit_bone:
                original_rest[bone_name] = edit_bone.matrix.copy()

        # 父级优先写入姿态矩阵，避免父级写入后带走已写好的连接子级头部
        for bone_name in ordered_names:
            edit_bone = edit_bones.get(bone_name)
            if edit_bone:
                edit_bone.matrix = original_transforms[bone_name]

        # 一次性回到姿态模式，把姿态设置为原静置位置
        bpy.ops.object.mode_set(mode='POSE')

        # pose_bone.matrix 的赋值依赖父级已求值的姿态矩阵：
        # 每根骨骼赋值后必须刷新一次，否则子级会基于过期的父级矩阵反算局部变换而错位
        for bone_name in sorted(original_rest, key=_rest_depth):
            pose_bone = armature.pose.bones.get(bone_name)
            if pose_bone:
                pose_bone.matrix = original_rest[bone_name]
                context.view_layer.update()
        
        # 报告操作结果
        self.report({'INFO'}, f"已交换{len(original_rest)}根骨骼的姿态和静置位置")
        return {'FINISHED'}
    

########################## Divider ##########################

_BONE_DUP_SUFFIX = re.compile(r"\.\d+$")


class O_BonePoseDuplicateWithPose(bpy.types.Operator):
    bl_idname = "xqfa.pose_duplicate_with_pose"
    bl_label = "复制骨骼(应用姿态)"
    bl_description = ("复制选中骨骼并复制其姿态，再把副本的这一姿态应用为静置姿态；"
                      "副本按「起始编号 copy 原名称」依次重命名，如 553 copy 67")
    bl_options = {'REGISTER', 'UNDO'}

    start_number: bpy.props.IntProperty(
        name="起始编号",
        default=1,
        min=0,
        description="副本按骨架顺序从这个编号开始，依次命名为「编号 copy 原名称」",
    )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not obj or obj.type != 'ARMATURE' or context.mode != 'POSE':
            cls.poll_message_set("需在姿态模式下使用")
            return False
        return bool(context.selected_pose_bones)

    def invoke(self, context, event):
        self.start_number = context.scene.bone_pose_world_props.duplicate_start_number
        return context.window_manager.invoke_props_dialog(self, width=240)

    def draw(self, context):
        self.layout.prop(self, "start_number")

    def execute(self, context):
        armature_obj = context.object
        if not armature_obj or armature_obj.type != 'ARMATURE':
            self.report({'WARNING'}, "未选择骨架对象")
            return {'CANCELLED'}

        # 1. 记录源骨骼（骨架顺序）及其当前姿态通道值
        src_bones = order_selected_bones(armature_obj.pose.bones,
                                        context.selected_pose_bones)
        if not src_bones:
            self.report({'WARNING'}, "没有选中任何骨骼")
            return {'CANCELLED'}

        src_names = [pbone.name for pbone in src_bones]
        src_pose = {}
        for pbone in src_bones:
            src_pose[pbone.name] = (
                pbone.location.copy(),
                pbone.rotation_mode,
                pbone.rotation_quaternion.copy(),
                pbone.rotation_euler.copy(),
                tuple(pbone.rotation_axis_angle),
                pbone.scale.copy(),
            )

        # 2. 复制只能在编辑模式完成，临时切换过去
        bpy.ops.object.mode_set(mode='EDIT')
        edit_bones = armature_obj.data.edit_bones
        src_name_set = set(src_names)
        for bone in edit_bones:
            bone.select = bone.name in src_name_set
        bpy.ops.armature.duplicate()

        dup_names = [bone.name for bone in edit_bones if bone.select]
        if len(dup_names) != len(src_names):
            bpy.ops.object.mode_set(mode='POSE')
            self.report({'WARNING'}, "复制失败")
            return {'CANCELLED'}

        # 3. 编辑模式下按「起始编号 copy 原名称」重命名副本
        renamed = []
        for index, (src_name, dup_name) in enumerate(zip(src_names, dup_names)):
            bone = edit_bones.get(dup_name)
            if not bone:
                renamed.append(dup_name)
                continue
            base_name = _BONE_DUP_SUFFIX.sub("", src_name) or src_name
            bone.name = f"{self.start_number + index} copy {base_name}"
            renamed.append(bone.name)

        # 4. 回到姿态模式，把源骨骼的姿态写到对应副本上
        bpy.ops.object.mode_set(mode='POSE')
        for src_name, dup_name in zip(src_names, renamed):
            data = src_pose.get(src_name)
            pbone = armature_obj.pose.bones.get(dup_name)
            if not data or not pbone:
                continue
            location, rot_mode, quaternion, euler, axis_angle, scale = data
            pbone.rotation_mode = rot_mode
            pbone.location = location
            if rot_mode == 'QUATERNION':
                pbone.rotation_quaternion = quaternion
            elif rot_mode == 'AXIS_ANGLE':
                pbone.rotation_axis_angle = axis_angle
            else:
                pbone.rotation_euler = euler
            pbone.scale = scale

        # 5. 只选中副本，把刚复制过来的姿态应用为静置姿态
        dup_name_set = set(renamed)
        for pbone in armature_obj.pose.bones:
            pbone.select = pbone.name in dup_name_set
        bpy.ops.pose.armature_apply(selected=True)

        # 6. 把副本放进一个骨骼集合，便于统一选择和管理
        number_range = (f"{self.start_number}-{self.start_number + len(renamed) - 1}"
                        if len(renamed) > 1 else f"{self.start_number}")
        collection_name = f"复制 {number_range}"
        collection = armature_obj.data.collections.get(collection_name)
        if collection is None:
            collection = armature_obj.data.collections.new(collection_name)
        for dup_name in renamed:
            bone = armature_obj.data.bones.get(dup_name)
            if not bone:
                continue
            # 先解除副本在其它骨骼集合中的归属，只保留目标集合
            for other in list(bone.collections):
                if other != collection:
                    other.unassign(bone)
            collection.assign(bone)

        # 7. 同时写一条映射记录（原骨骼名 -> 副本名），供顶点组面板的映射功能使用
        mapping_ok = False
        mappings = getattr(context.scene, 'xqfa_vertex_group_mappings', None)
        if mappings is not None:
            item = mappings.add()
            item.label = f"复制骨骼 {number_range}"
            item.expanded = False
            for src_name, dup_name in zip(src_names, renamed):
                pair = item.pairs.add()
                pair.left_name = src_name
                pair.right_name = dup_name
                pair.similarity = ""
            mapping_ok = True

        context.scene.bone_pose_world_props.duplicate_start_number = self.start_number
        msg = f"已复制 {len(renamed)} 个骨骼并应用姿态为静置（骨骼集合：{collection_name}）"
        if mapping_ok:
            msg += "，已生成映射记录"
        self.report({'INFO'}, msg)
        return {'FINISHED'}


class O_BonePoseMoveToActive(bpy.types.Operator):
    '''
    骨骼移动工具代码说明
    1. 多骨架骨骼处理
    - **问题识别**：选中的骨骼可能来自不同的骨架对象
    - **解决方案**
    - 通过 `pose_bone.id_data` 获取每个骨骼所属的骨架对象
    - 为每个骨骼使用其所属骨架的正确变换矩阵计算世界坐标
    - 分别处理每个骨架中的骨骼移动操作
    2. 世界坐标直接移动：获得骨骼的世界坐标后，把轴向过滤后的平移写入骨骼世界矩阵，直接赋值 pose_bone.matrix
    '''
    bl_idname = "xqfa.pose_move_to_active"
    bl_label = "移动:选择-->活动"
    bl_description = "将选中的骨骼移动到活动骨骼的位置（支持多骨架）"
    bl_options = {'REGISTER', 'UNDO'}
    
    @classmethod
    def poll(cls, context):
        """检查是否满足操作条件"""
        return (context.object and 
                context.object.type == 'ARMATURE' and 
                context.object.mode == 'POSE' and
                len(context.selected_pose_bones) >= 2 and
                context.active_pose_bone)
    
    def execute(self, context):
        # 获取控制轴向移动的布尔属性
        props = context.scene.bone_pose_world_props
        move_x = props.move_x
        move_y = props.move_y
        move_z = props.move_z
        
        if not (move_x or move_y or move_z):
            self.report({'WARNING'}, "X, Y, Z 轴分量至少要选择一个才能移动")
            return {'CANCELLED'}
        
        # 获取当前选中的姿态骨骼
        selected_pose_bones = context.selected_pose_bones
        
        # 获取活动骨骼
        active_pose_bone = context.active_pose_bone
        
        # 获取活动骨骼所属的骨架对象
        active_armature_obj = active_pose_bone.id_data
        active_armature_matrix = active_armature_obj.matrix_world
        active_bone_matrix_world = active_armature_matrix @ active_pose_bone.matrix
        active_bone_location_world = active_bone_matrix_world.translation
        
        # 基于当前状态，为每根骨骼预先计算目标世界矩阵（世界空间轴向过滤平移）
        targets = []
        for pose_bone in selected_pose_bones:
            if pose_bone == active_pose_bone:
                continue  # 跳过活动骨骼本身

            # 获取当前骨骼所属的骨架对象
            bone_armature_obj = pose_bone.id_data

            # 获取当前骨骼的世界坐标位置
            bone_armature_matrix = bone_armature_obj.matrix_world
            bone_matrix_world = bone_armature_matrix @ pose_bone.matrix
            bone_location_world = bone_matrix_world.translation

            # 计算需要移动的完整向量（在世界坐标系中）
            move_vector_full_world = active_bone_location_world - bone_location_world

            # 根据轴向开关过滤移动向量
            move_vector_filtered_world = Vector((
                move_vector_full_world.x if move_x else 0.0,
                move_vector_full_world.y if move_y else 0.0,
                move_vector_full_world.z if move_z else 0.0
            ))

            # 如果过滤后的向量是零向量，则跳过移动
            if move_vector_filtered_world.length_squared < 1e-6:
                continue

            # 世界空间平移：直接加到骨骼世界矩阵的平移分量上
            new_world_matrix = bone_matrix_world.copy()
            new_world_matrix.translation += move_vector_filtered_world
            targets.append((pose_bone, bone_armature_matrix, new_world_matrix))

        # 按父级深度排序后赋值（父级优先），避免父级赋值带动子级破坏已对齐的结果
        def _parent_depth(pose_bone):
            depth = 0
            pb = pose_bone.parent
            while pb:
                depth += 1
                pb = pb.parent
            return depth

        targets.sort(key=lambda item: _parent_depth(item[0]))
        for pose_bone, bone_armature_matrix, new_world_matrix in targets:
            pose_bone.matrix = bone_armature_matrix.inverted() @ new_world_matrix

        # 更新场景
        context.view_layer.update()

        self.report({'INFO'}, f"已移动 {len(targets)} 个骨骼到活动骨骼位置（X:{move_x}, Y:{move_y}, Z:{move_z}）")
        return {'FINISHED'}
    

class O_BonePoseRotateToActive(bpy.types.Operator):
    """
    旋转选中骨骼，使其指向活动骨骼。
    选中骨骼A，活动骨骼B。
    """
    bl_idname = "xqfa.pose_rotate_to_active"
    bl_label = "旋转:选择-->活动"
    bl_description = "使用阻尼追踪约束，旋转选中骨骼(A)，使A指向活动骨骼(B)的位置"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        """检查是否满足操作条件：姿态模式，选中骨骼（A），活动骨骼（B）"""
        if not (context.object and
                context.object.type == 'ARMATURE' and
                context.object.mode == 'POSE' and
                context.active_pose_bone and
                len(context.selected_pose_bones) == 2):
            return False

        return True

    def execute(self, context):
        # 获取是否应用约束的设置
        props = context.scene.bone_pose_world_props
        apply_constraint = props.apply_constraint

        # 1. 识别 A, B 骨骼
        selected_non_active_bones = [
            bone for bone in context.selected_pose_bones
            if bone != context.active_pose_bone
        ]
        pose_bone_A = selected_non_active_bones[0] # 选中骨骼 A（被旋转）
        pose_bone_B = context.active_pose_bone       # 活动骨骼 B（目标）

        # 保存当前活动骨架和选择状态
        original_active = context.view_layer.objects.active
        original_selected_objects = context.selected_objects.copy()

        # 必须设置pose_bone_A骨架骨骼为活动对象，不然无法应用约束
        bpy.ops.pose.select_all(action='DESELECT')
        context.view_layer.objects.active = pose_bone_A.id_data
        pose_bone_A.id_data.data.bones.active = pose_bone_A.bone

        # 添加阻尼追踪约束
        damped_track_constraint = pose_bone_A.constraints.new('DAMPED_TRACK')
        damped_track_constraint.name = "temp_rotate_to_active"
        damped_track_constraint.target = pose_bone_B.id_data
        damped_track_constraint.subtarget = pose_bone_B.name
        damped_track_constraint.track_axis = 'TRACK_Y'  # 可以根据需要调整跟踪轴

        # 根据设置决定是否应用约束
        if apply_constraint:
            # 应用约束
            bpy.ops.constraint.apply(constraint=damped_track_constraint.name, owner='BONE')
            action_text = "已应用"
        else:
            # 不应用约束，只添加约束
            action_text = "已添加"

        # 恢复原始选择状态
        context.view_layer.objects.active = original_active
        for obj in context.selected_objects:
            obj.select_set(False)
        for obj in original_selected_objects:
            obj.select_set(True)
        bpy.ops.pose.select_all(action='DESELECT')
        _select_pose_bone(pose_bone_B)
        _select_pose_bone(pose_bone_A)
        context.view_layer.objects.active = pose_bone_B.id_data
        pose_bone_B.id_data.data.bones.active = pose_bone_B.bone
        context.view_layer.update()
        self.report({'INFO'}, f"选中骨骼 '{pose_bone_A.name}' {action_text}阻尼追踪约束指向 '{pose_bone_B.name}'")
        return {'FINISHED'}

class O_BonePoseXYZRotateToActive(bpy.types.Operator):
    bl_idname = "xqfa.pose_xyz_rotate_to_active"
    bl_label = "旋转:选择-->活动"
    bl_description = "绕选定轴旋转选中骨骼(A)，使A的朝向指向活动骨骼(B)的位置"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        """检查是否满足操作条件：姿态模式，选中骨骼（A），活动骨骼（B）"""
        if not (context.object and
                context.object.type == 'ARMATURE' and
                context.object.mode == 'POSE' and
                context.active_pose_bone and
                len(context.selected_pose_bones) == 2):
            return False

        return True

    def execute(self, context):
        props = context.scene.bone_pose_world_props

        # 1. 识别 A, B 骨骼
        selected_non_active_bones = [
            bone for bone in context.selected_pose_bones
            if bone != context.active_pose_bone
        ]
        pose_bone_A = selected_non_active_bones[0] # 选中骨骼 A（被旋转，pivot=A头部）
        pose_bone_B = context.active_pose_bone       # 活动骨骼 B（目标）

        # 2. 获取世界坐标：pivot=A头，当前方向终点=A尾，目标=B头
        def get_bone_head_world(pose_bone):
            return (pose_bone.id_data.matrix_world @ pose_bone.matrix).translation

        loc_head_world = get_bone_head_world(pose_bone_A)  # pivot
        loc_tail_world = pose_bone_A.id_data.matrix_world @ pose_bone_A.tail  # 当前方向终点
        loc_B_world = get_bone_head_world(pose_bone_B)     # 目标

        # 检查目标距离是否过近
        if (loc_B_world - loc_head_world).length_squared < 1e-6:
            self.report({'WARNING'}, "活动骨骼与选中骨骼头部位置过于接近，无法确定方向")
            return {'CANCELLED'}

        rotate_mode = props.rotate_mode

         # 根据旋转模式计算投影向量（pivot 为 A 头部）
        if rotate_mode == 'Y_AXIS':
            # Y 模式：绕世界 Y 轴旋转（X-Z平面投影）
            axis_name = 'Y'
            vec_PA = Vector((loc_tail_world.x - loc_head_world.x, 0, loc_tail_world.z - loc_head_world.z))
            vec_PB = Vector((loc_B_world.x - loc_head_world.x, 0, loc_B_world.z - loc_head_world.z))
            axis_vector = Vector((0, 1, 0))

        elif rotate_mode == 'X_AXIS':
            # X 模式：绕世界 X 轴旋转（Y-Z平面投影）
            axis_name = 'X'
            vec_PA = Vector((0, loc_tail_world.y - loc_head_world.y, loc_tail_world.z - loc_head_world.z))
            vec_PB = Vector((0, loc_B_world.y - loc_head_world.y, loc_B_world.z - loc_head_world.z))
            axis_vector = Vector((1, 0, 0))

        elif rotate_mode == 'Z_AXIS':
            # Z 模式：绕世界 Z 轴旋转（X-Y平面投影）
            axis_name = 'Z'
            vec_PA = Vector((loc_tail_world.x - loc_head_world.x, loc_tail_world.y - loc_head_world.y, 0))
            vec_PB = Vector((loc_B_world.x - loc_head_world.x, loc_B_world.y - loc_head_world.y, 0))
            axis_vector = Vector((0, 0, 1))

        # 检查向量长度
        if vec_PA.length_squared < 1e-6 or vec_PB.length_squared < 1e-6:
            self.report({'WARNING'}, f"在{axis_name}模式投影后向量过短，无法旋转")
            return {'CANCELLED'}

        # 归一化向量
        vec_PA.normalize()
        vec_PB.normalize()

        # 计算角度（使用点积和叉积确定符号）
        dot = max(-1.0, min(1.0, vec_PA.dot(vec_PB)))  # 限制在[-1,1]范围内
        angle = math.acos(dot)

        # 使用叉积确定旋转方向
        cross = vec_PA.cross(vec_PB)
        if cross.dot(axis_vector) < 0:
            angle = -angle

        print(f"计算的角度: {math.degrees(angle):.2f}°")

        # 直接矩阵赋值实现旋转：绕世界轴 axis_vector、绕 pivot（A 头部）旋转骨骼 A
        arm_matrix = pose_bone_A.id_data.matrix_world
        bone_matrix_world = arm_matrix @ pose_bone_A.matrix

        rot_matrix = Quaternion(axis_vector, angle).to_matrix().to_4x4()
        pivot_matrix = Matrix.Translation(loc_head_world)
        # T(pivot) @ R @ T(-pivot)：pivot 固定，骨骼相对枢轴的偏移先减去、旋转后再还原
        world_transform = pivot_matrix @ rot_matrix @ pivot_matrix.inverted()

        pose_bone_A.matrix = arm_matrix.inverted() @ (world_transform @ bone_matrix_world)

        # 更新场景
        context.view_layer.update()
        self.report({'INFO'}, f"选中骨骼 '{pose_bone_A.name}' 绕世界{axis_name}轴旋转 {math.degrees(angle):.2f}°")
        return {'FINISHED'}


class O_BonePoseXYZResizeToActive(bpy.types.Operator):
    bl_idname = "xqfa.pose_xyz_resize_to_active"
    bl_label = "缩放:选择-->活动"
    bl_description = "缩放选中骨骼(A)，使A的尾部位置与活动骨骼(B)的位置在选定轴向上匹配\n仅推荐在骨骼朝向正确，使用局部"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        """检查是否满足操作条件：姿态模式，选中骨骼（A），活动骨骼（B）"""
        if not (context.object and
                context.object.type == 'ARMATURE' and
                context.object.mode == 'POSE' and
                context.active_pose_bone and
                len(context.selected_pose_bones) == 2):
            return False
        return True

    def execute(self, context):
        props = context.scene.bone_pose_world_props

        # 1. 识别 A, B 骨骼
        selected_non_active_bones = [
            bone for bone in context.selected_pose_bones
            if bone != context.active_pose_bone
        ]
        pose_bone_A = selected_non_active_bones[0]  # 选中骨骼 A（被缩放，pivot=A头部）
        pose_bone_B = context.active_pose_bone       # 活动骨骼 B（目标）

        # 2. 获取世界坐标：pivot=A头，当前方向终点=A尾，目标=B头
        def get_bone_head_world(pose_bone):
            return (pose_bone.id_data.matrix_world @ pose_bone.matrix).translation

        loc_head_world = get_bone_head_world(pose_bone_A)  # pivot
        loc_tail_world = pose_bone_A.id_data.matrix_world @ pose_bone_A.tail  # 当前方向终点
        loc_B_world = get_bone_head_world(pose_bone_B)     # 目标

        # 3. 计算 PA 和 PB 向量及其长度（pivot 为 A 头部）
        vec_PA = loc_tail_world - loc_head_world
        vec_PB = loc_B_world - loc_head_world

        # 检查向量长度，避免除零错误
        if vec_PA.length_squared < 1e-6:
            self.report({'WARNING'}, "选中骨骼的长度过小，无法计算缩放")
            return {'CANCELLED'}

        # 4. 计算缩放比例 S = |PB| / |PA|
        scale_factor = vec_PB.length / vec_PA.length

        # 5. 构建缩放因子向量
        scale_factors = Vector((1.0, 1.0, 1.0))

        # 根据选择的轴向应用统一的缩放比例
        if props.resize_x:
            scale_factors.x = scale_factor
        if props.resize_y:
            scale_factors.y = scale_factor
        if props.resize_z:
            scale_factors.z = scale_factor

        # 检查是否有有效的缩放轴向
        if not (props.resize_x or props.resize_y or props.resize_z):
            self.report({'WARNING'}, "X, Y, Z 轴分量至少要选择一个才能缩放")
            return {'CANCELLED'}

        # 6. 直接矩阵赋值实现缩放：pivot=A 头部
        arm_matrix = pose_bone_A.id_data.matrix_world
        bone_matrix_world = arm_matrix @ pose_bone_A.matrix

        # 7. 根据选择的坐标系构建世界空间缩放矩阵
        resize_orient = props.resize_orient

        if resize_orient == 'GLOBAL':
            # 全局坐标系缩放：沿世界轴缩放
            scale_matrix = Matrix.Diagonal(scale_factors).to_4x4()
        else:
            # 局部坐标系缩放：以骨骼 A 的局部轴（转到世界空间）为缩放轴
            local_axes = pose_bone_A.matrix.to_3x3()
            arm_rotation = arm_matrix.to_3x3()
            axes = Matrix((
                (arm_rotation @ local_axes.col[0]).normalized(),
                (arm_rotation @ local_axes.col[1]).normalized(),
                (arm_rotation @ local_axes.col[2]).normalized(),
            )).transposed()  # 列为 A 局部轴的世界方向
            scale_matrix = (axes @ Matrix.Diagonal(scale_factors) @ axes.inverted()).to_4x4()

        pivot_matrix = Matrix.Translation(loc_head_world)
        # T(pivot) @ S @ T(-pivot)：pivot 固定，骨骼相对枢轴的偏移先减去、缩放后再还原
        world_transform = pivot_matrix @ scale_matrix @ pivot_matrix.inverted()

        pose_bone_A.matrix = arm_matrix.inverted() @ (world_transform @ bone_matrix_world)

        # 8. 更新场景
        context.view_layer.update()

        # 报告操作结果
        axis_info = []
        if props.resize_x:
            axis_info.append("X")
        if props.resize_y:
            axis_info.append("Y")
        if props.resize_z:
            axis_info.append("Z")

        self.report({'INFO'}, f"选中骨骼 '{pose_bone_A.name}' 在{resize_orient}坐标系下缩放 {scale_factor:.3f}倍 (轴向: {', '.join(axis_info)})")
        return {'FINISHED'}

class O_BonePoseUnlockAll(bpy.types.Operator):
    """解除所有选中骨骼的变换锁定（位置、旋转、缩放）"""
    bl_idname = "xqfa.pose_unlock_all"
    bl_label = "解除所有锁定"
    bl_description = "解除选中骨骼的位置、旋转和缩放的全部锁定"
    bl_options = {'REGISTER', 'UNDO'}
    
    @classmethod
    def poll(cls, context):
        """检查是否满足操作条件"""
        # 必须有一个选中的物体，且是骨架类型，并且当前处于姿态模式
        return (context.object and 
                context.object.type == 'ARMATURE' and 
                context.object.mode == 'POSE' and
                context.selected_pose_bones)

    def execute(self, context):
        selected_bones = context.selected_pose_bones
        unlocked_count = 0
        
        for pbone in selected_bones:
            # 1. 解除位置锁定 (X, Y, Z)
            pbone.lock_location[0] = False
            pbone.lock_location[1] = False
            pbone.lock_location[2] = False
            
            # 2. 解除旋转锁定 (X, Y, Z)
            # 注意：如果使用四元数旋转，这三个可能无效
            pbone.lock_rotation[0] = False
            pbone.lock_rotation[1] = False
            pbone.lock_rotation[2] = False
            
            # 3. 解除四元数（W）的锁定（用于四元数模式）
            pbone.lock_rotation_w = False
            
            # 4. 解除缩放锁定 (X, Y, Z)
            pbone.lock_scale[0] = False
            pbone.lock_scale[1] = False
            pbone.lock_scale[2] = False
            
            unlocked_count += 1
            
        self.report({'INFO'}, f"已解除 {unlocked_count} 个骨骼的所有变换锁定")
        return {'FINISHED'}

class O_BonePoseRemoveAllConstraints(bpy.types.Operator):
    """去除所有选中骨骼的约束"""
    bl_idname = "xqfa.pose_remove_all_constraints"
    bl_label = "去除所有约束"
    bl_description = "移除所有选中骨骼上的所有姿态约束"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        """检查是否满足操作条件"""
        # 必须有一个选中的物体，且是骨架类型，并且当前处于姿态模式
        return (context.object and 
                context.object.type == 'ARMATURE' and 
                context.object.mode == 'POSE' and
                context.selected_pose_bones)

    def execute(self, context):
        selected_bones = context.selected_pose_bones
        removed_count = 0
        
        for pbone in selected_bones:
            if pbone.constraints:
                # 遍历并移除所有约束
                # 注意：从后向前遍历列表并在循环中删除元素通常更安全
                for constraint in reversed(pbone.constraints):
                    pbone.constraints.remove(constraint)
                    removed_count += 1
            
        self.report({'INFO'}, f"已从 {len(selected_bones)} 根骨骼上移除 {removed_count} 个约束")
        return {'FINISHED'}

class O_BonePoseCopyPaste(BoneTransformCopyPasteBase):
    """复制/粘贴骨骼变换数据（位置、欧拉、四元数、矩阵、姿态变换矩阵）"""
    bl_idname = "xqfa.pose_copy_paste"

    clipboard = _bone_pose_clipboard
    data_type: bpy.props.EnumProperty(
        name="数据类型",
        items=[
            ('POSITION', "位置", ""),
            ('EULER', "欧拉", ""),
            ('QUATERNION', "四元数", ""),
            ('MATRIX', "矩阵", ""),
            ('MATRIX_BASIS', "姿态变换矩阵", ""),
        ],
    )
    labels = {
        'POSITION': '位置', 'EULER': '欧拉',
        'QUATERNION': '四元数', 'MATRIX': '矩阵',
        'MATRIX_BASIS': '姿态变换矩阵',
    }

    @classmethod
    def poll_context(cls, context):
        return (context.object and
                context.object.type == 'ARMATURE' and
                context.object.mode == 'POSE' and
                context.active_pose_bone)

    def get_active_bone(self, context):
        return context.active_pose_bone

    def get_selected_bones(self, context):
        return context.selected_pose_bones


class P_BonePose(bpy.types.Panel):
    bl_idname = "X_PT_BonePose"
    bl_label = "姿态模式"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'  # 这里设置自定义标签的名称
    bl_order = 1

    @classmethod
    def poll(cls, context):
        # 进入骨架姿态模式时自动显示
        obj = context.active_object
        return (obj is not None
                and obj.type == 'ARMATURE'
                and context.mode == 'POSE')

    def draw(self, context):
        layout = self.layout
        props = context.scene.bone_pose_world_props # 获取属性组
        if context.mode == "POSE":
            col = layout.column(align=True)
            row = col.row(align=True)
            row.operator(O_BonePoseUpRight.bl_idname, text=O_BonePoseUpRight.bl_label)
            row.operator(O_BonePoseAutoStraighten.bl_idname, text=O_BonePoseAutoStraighten.bl_label)
            
            #快速应用为静止姿态，而物体不形变（先物体应用骨骼修改器）
            col = layout.column(align=True)
            col.operator(O_BonePoseApply.bl_idname, text=O_BonePoseApply.bl_label)
            col.operator(O_SwapPoseRest.bl_idname, text=O_SwapPoseRest.bl_label)
            col.operator(O_BonePoseDuplicateWithPose.bl_idname, text=O_BonePoseDuplicateWithPose.bl_label, icon='DUPLICATE')
            row = col.row(align=True)
            row.operator(O_BonePoseUnlockAll.bl_idname, text=O_BonePoseUnlockAll.bl_label, icon='UNLOCKED')
            row.operator(O_BonePoseRemoveAllConstraints.bl_idname, text=O_BonePoseRemoveAllConstraints.bl_label, icon='X')

            # 移动功能
            col = layout.column(align=True)
            row = col.row(align=True)
            # 将行分割为两部分，第一部分占50%，第二部分占50%
            split = row.split(factor=0.5, align=True)
            # 第一部分：操作符按钮，占一半宽度
            split.operator(O_BonePoseMoveToActive.bl_idname, text=O_BonePoseMoveToActive.bl_label, icon='CON_LOCLIKE')
            # 第二部分：三个轴向开关，平分另一半宽度
            row_axes = split.row(align=True)
            row_axes.prop(props, "move_x", text="X", toggle=True)
            row_axes.prop(props, "move_y", text="Y", toggle=True)
            row_axes.prop(props, "move_z", text="Z", toggle=True)
            
            # 旋转功能 (新增)
            row = col.row(align=True)
            row.operator(O_BonePoseRotateToActive.bl_idname, text=O_BonePoseRotateToActive.bl_label, icon='CON_ROTLIKE')
            row.prop(props, "apply_constraint", text="应用约束", toggle=True)
            row = col.row(align=True)
            split = row.split(factor=0.5, align=True)
            split.operator(O_BonePoseXYZRotateToActive.bl_idname, text=O_BonePoseXYZRotateToActive.bl_label, icon='CON_ROTLIKE')
            row_axes = split.row(align=True)
            row_axes.prop(props, "rotate_mode", expand=True)

            # 新增：缩放功能
            row = col.row(align=True)
            # 分割布局
            split = row.split(factor=0.5, align=True)
            # 主按钮
            split.operator(O_BonePoseXYZResizeToActive.bl_idname, text=O_BonePoseXYZResizeToActive.bl_label, icon='CON_STRETCHTO')
            split_coord = split.split(factor=0.5, align=True)
            # 坐标系选择
            row_coord = split_coord.row(align=True)
            row_coord.prop(props, "resize_orient", expand=True)
            
            
            # XYZ轴向选择
            row_axes = split_coord.row(align=True)
            row_axes.prop(props, "resize_x", text="X", toggle=True)
            row_axes.prop(props, "resize_y", text="Y", toggle=True)
            row_axes.prop(props, "resize_z", text="Z", toggle=True)



            # 骨骼矩阵
            row = layout.row()
            active_object = context.active_object.name if context.active_object else "无活动对象"
            active_pose_bone = context.active_pose_bone.name if context.active_pose_bone else "无活动骨骼"
            row.label(text=f"{active_object}: {active_pose_bone}")
            row.prop(props, "pose_matrix", text="", icon='OBJECT_DATA', toggle=True)
            if props.pose_matrix and context.active_pose_bone:
                split = layout.split(align=True)
                col = split.column(align=True)
                row = col.row(align=True)
                row.label(text="位置")
                row.separator(factor=1.0)
                op = row.operator(O_BonePoseCopyPaste.bl_idname, text="", icon='COPYDOWN')
                op.data_type = 'POSITION'; op.action = 'COPY'
                op = row.operator(O_BonePoseCopyPaste.bl_idname, text="", icon='PASTEDOWN')
                op.data_type = 'POSITION'; op.action = 'PASTE'
                col.prop(props, "position", text="")
                row = col.row(align=True)
                row.label(text="欧拉")
                row.separator(factor=1.0)
                op = row.operator(O_BonePoseCopyPaste.bl_idname, text="", icon='COPYDOWN')
                op.data_type = 'EULER'; op.action = 'COPY'
                op = row.operator(O_BonePoseCopyPaste.bl_idname, text="", icon='PASTEDOWN')
                op.data_type = 'EULER'; op.action = 'PASTE'
                col.prop(props, "euler_rotation", text="")
                row = col.row(align=True)
                row.label(text="四元数")
                row.separator(factor=1.0)
                op = row.operator(O_BonePoseCopyPaste.bl_idname, text="", icon='COPYDOWN')
                op.data_type = 'QUATERNION'; op.action = 'COPY'
                op = row.operator(O_BonePoseCopyPaste.bl_idname, text="", icon='PASTEDOWN')
                op.data_type = 'QUATERNION'; op.action = 'PASTE'
                col.prop(props, "quaternion_rotation", text="")
                #col.prop(context.active_pose_bone, "matrix", text="矩阵")
                #blender按列读取，但又按行填充，需要手动转置
                row = col.row(align=True)
                row.label(text="矩阵:")
                row.separator(factor=1.0)
                op = row.operator(O_BonePoseCopyPaste.bl_idname, text="", icon='COPYDOWN')
                op.data_type = 'MATRIX'; op.action = 'COPY'
                op = row.operator(O_BonePoseCopyPaste.bl_idname, text="", icon='PASTEDOWN')
                op.data_type = 'MATRIX'; op.action = 'PASTE'
                row = col.row(align=True) #align消除间距
                row.prop(context.active_pose_bone, "matrix", index=0, text="")
                row.prop(context.active_pose_bone, "matrix", index=4, text="")
                row.prop(context.active_pose_bone, "matrix", index=8, text="")
                row.prop(context.active_pose_bone, "matrix", index=12, text="")
                row = col.row(align=True)
                row.prop(context.active_pose_bone, "matrix", index=1, text="")
                row.prop(context.active_pose_bone, "matrix", index=5, text="")
                row.prop(context.active_pose_bone, "matrix", index=9, text="")
                row.prop(context.active_pose_bone, "matrix", index=13, text="")
                row = col.row(align=True)
                row.prop(context.active_pose_bone, "matrix", index=2, text="")
                row.prop(context.active_pose_bone, "matrix", index=6, text="")
                row.prop(context.active_pose_bone, "matrix", index=10, text="")
                row.prop(context.active_pose_bone, "matrix", index=14, text="")
                row = col.row(align=True)
                row.prop(context.active_pose_bone, "matrix", index=3, text="")
                row.prop(context.active_pose_bone, "matrix", index=7, text="")
                row.prop(context.active_pose_bone, "matrix", index=11, text="")
                row.prop(context.active_pose_bone, "matrix", index=15, text="")

                #局部矩阵
                #col.prop(context.active_pose_bone, "matrix_basis", text="矩阵")
                row = col.row(align=True)
                row.label(text="姿态变换矩阵:")
                row.separator(factor=1.0)
                op = row.operator(O_BonePoseCopyPaste.bl_idname, text="", icon='COPYDOWN')
                op.data_type = 'MATRIX_BASIS'; op.action = 'COPY'
                op = row.operator(O_BonePoseCopyPaste.bl_idname, text="", icon='PASTEDOWN')
                op.data_type = 'MATRIX_BASIS'; op.action = 'PASTE'
                row = col.row(align=True) #align消除间距
                row.prop(context.active_pose_bone, "matrix_basis", index=0, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=4, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=8, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=12, text="")
                row = col.row(align=True)
                row.prop(context.active_pose_bone, "matrix_basis", index=1, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=5, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=9, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=13, text="")
                row = col.row(align=True)
                row.prop(context.active_pose_bone, "matrix_basis", index=2, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=6, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=10, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=14, text="")
                row = col.row(align=True)
                row.prop(context.active_pose_bone, "matrix_basis", index=3, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=7, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=11, text="")
                row.prop(context.active_pose_bone, "matrix_basis", index=15, text="")



# 注册插件
classes = (
    PG_BonePoseWorldProps,
    O_BonePoseUpRight,
    O_BonePoseAutoStraighten,
    O_BonePoseApply,
    O_SwapPoseRest,
    O_BonePoseDuplicateWithPose,
    O_BonePoseMoveToActive,
    O_BonePoseRotateToActive,
    O_BonePoseXYZRotateToActive,
    O_BonePoseXYZResizeToActive,
    O_BonePoseUnlockAll,
    O_BonePoseRemoveAllConstraints,
    O_BonePoseCopyPaste,
    P_BonePose,
)

def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.bone_pose_world_props = bpy.props.PointerProperty(type=PG_BonePoseWorldProps)


def unregister():
    del bpy.types.Scene.bone_pose_world_props
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
