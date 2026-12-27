# type: ignore
import bpy
from mathutils import Matrix

from bpy_extras.io_utils import ImportHelper
from ..panel import panel_is_visible
from ..common.bone_utils import select_pose_bone as _select_pose_bone
from ..common.csv_io import (
    read_csv_file as _read_csv_file,
    draw_csv_import_ui as _draw_csv_import_ui,
    col_index as _col_index,
)

########################## Divider ##########################


def has_armature_poll(self, object):
    return object.type == "ARMATURE"


def get_armature_objects(context, armature):
    """获取场景中绑定到特定骨架的物体"""
    armature_objs = []
    for obj in context.scene.objects:
        if obj.type == 'MESH':
            # 遍历物体的修改器，寻找指向当前骨架的 Armature 修改器
            for mod in obj.modifiers:
                if mod.type == 'ARMATURE' and mod.object == armature:
                    armature_objs.append(obj)
                    break # 找到一个匹配的修改器即可
    return armature_objs

def _vg_vert_indices(vg, mesh):
    """获取顶点组中的顶点索引列表，兼容 Blender 5.2+（VertexGroup.vertices 被移除）"""
    if hasattr(vg, 'vertices'):
        return list(vg.vertices)
    # 兼容 Blender 5.2+：手动构建
    idx = vg.index
    return [v.index for v in mesh.vertices for g in v.groups if g.group == idx]

def merge_vertex_groups(obj, source_bone, target_bone):
    """将源顶点组的权重合并到目标顶点组"""
    if source_bone not in obj.vertex_groups or target_bone not in obj.vertex_groups:
        return
    
    mesh = obj.data
    vg_source = obj.vertex_groups[source_bone]
    vg_target = obj.vertex_groups[target_bone]
    src_idx = vg_source.index
    tgt_idx = vg_target.index
    
    # 只遍历源顶点组中的顶点，而非全部顶点
    src_verts = _vg_vert_indices(vg_source, mesh)
    if not src_verts:
        return
    
    replace_list = []  # (顶点索引, 叠加后权重) — 已在target中
    new_list = []      # (顶点索引, 源权重) — 不在target中
    
    for vi in src_verts:
        v = mesh.vertices[vi]
        src_w = None
        tgt_w = None
        # 单次遍历同时查找源权重和目标权重
        for g in v.groups:
            if g.group == src_idx:
                src_w = g.weight
            elif g.group == tgt_idx:
                tgt_w = g.weight
            if src_w is not None and tgt_w is not None:
                break
        if src_w is None:
            continue
        
        if tgt_w is not None:
            replace_list.append((vi, src_w + tgt_w))
        else:
            new_list.append((vi, src_w))
    
    # 批量更新已有顶点的权重
    for vi, w in replace_list:
        vg_target.add([vi], w, 'REPLACE')
    
    # 批量添加新顶点
    for vi, w in new_list:
        vg_target.add([vi], w, 'REPLACE')

def merge_vertex_groups_on_objects(objs, source_bone, target_bone):
    """把骨架所有绑定物体中 source_bone 顶点组的权重并入 target_bone，并删除源顶点组"""
    for obj in objs:
        if source_bone not in obj.vertex_groups:
            obj.vertex_groups.new(name=source_bone)
        if target_bone not in obj.vertex_groups:
            obj.vertex_groups.new(name=target_bone)
        merge_vertex_groups(obj, source_bone, target_bone)
        if source_bone in obj.vertex_groups:
            obj.vertex_groups.remove(obj.vertex_groups[source_bone])

########################## Divider ##########################

class BONE_OT_merge_to_parent(bpy.types.Operator):
    """将选择的骨骼合并到它们的父级骨骼，影响顶点组"""
    bl_idname = "xqfa.merge_to_parent"
    bl_label = "将选择骨骼合并到父级"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.mode == 'POSE' and 
                context.active_object and 
                context.active_object.type == 'ARMATURE' and 
                context.selected_pose_bones)

    def execute(self, context):
        armature = context.active_object
        selected_bones = context.selected_pose_bones
        armature_objs = get_armature_objects(context, armature)
        
        # 按层级从高到低排序选择的骨骼，收集合并对
        sorted_bones = sorted(selected_bones, key=lambda b: len(b.parent_recursive), reverse=True)
        merge_pairs = []  # (bone_name, parent_name)
        for bone in sorted_bones:
            if bone.parent:
                merge_pairs.append((bone.name, bone.parent.name))
            else:
                self.report({'WARNING'}, f"骨骼 {bone.name} 没有父级，跳过")
        
        if not merge_pairs:
            return {'CANCELLED'}
        
        # 一次性切到 EDIT 模式处理所有骨骼关系
        bpy.ops.object.mode_set(mode='EDIT')
        bones_to_remove = []
        
        wm = context.window_manager
        wm.progress_begin(0, len(merge_pairs))
        try:
            step = max(1, len(merge_pairs) // 20)
            for pair_index, (bone_name, parent_name) in enumerate(merge_pairs):
                edit_bone = armature.data.edit_bones.get(bone_name)
                if not edit_bone:
                    continue

                # 将所有子骨骼的父级设置为当前骨骼的父级
                parent_eb = armature.data.edit_bones.get(parent_name)
                if parent_eb:
                    for child in edit_bone.children:
                        child.parent = parent_eb

                # 处理顶点组
                merge_vertex_groups_on_objects(armature_objs, bone_name, parent_name)

                bones_to_remove.append(edit_bone)
                if pair_index % step == 0:
                    wm.progress_update(pair_index)
        finally:
            wm.progress_end()

        # 批量删除骨骼
        for eb in bones_to_remove:
            armature.data.edit_bones.remove(eb)
        
        bpy.ops.object.mode_set(mode='POSE')
        return {'FINISHED'}

class BONE_OT_merge_to_active(bpy.types.Operator):
    """将选择的骨骼合并到活动骨骼，影响顶点组"""
    bl_idname = "xqfa.merge_to_active"
    bl_label = "将选择骨骼合并到活动骨骼"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.mode == 'POSE' and 
                context.active_object and 
                context.active_object.type == 'ARMATURE' and 
                context.selected_pose_bones and 
                context.active_pose_bone and 
                len(context.selected_pose_bones) > 1)

    def execute(self, context):
        armature = context.active_object
        selected_bones = context.selected_pose_bones
        active_bone = context.active_pose_bone
        armature_objs = get_armature_objects(context, armature)
        
        # 确保活动骨骼在选中的骨骼中
        if active_bone not in selected_bones:
            self.report({'ERROR'}, "活动骨骼必须在选择的骨骼中")
            return {'CANCELLED'}
            
        # 从选中的骨骼中移除活动骨骼，收集合并对
        active_bone_name = active_bone.name
        bones_to_merge = [b for b in selected_bones if b != active_bone]
        sorted_bones = sorted(bones_to_merge, key=lambda b: len(b.parent_recursive), reverse=True)
        
        if not sorted_bones:
            return {'CANCELLED'}
        
        # 一次性切到 EDIT 模式处理所有骨骼关系
        bpy.ops.object.mode_set(mode='EDIT')
        bones_to_remove = []
        
        wm = context.window_manager
        wm.progress_begin(0, len(sorted_bones))
        try:
            step = max(1, len(sorted_bones) // 20)
            for pair_index, bone in enumerate(sorted_bones):
                bone_name = bone.name
                edit_bone = armature.data.edit_bones.get(bone_name)
                if not edit_bone:
                    continue

                # 将所有子骨骼的父级设置为活动骨骼
                active_eb = armature.data.edit_bones.get(active_bone_name)
                if active_eb:
                    for child in edit_bone.children:
                        child.parent = active_eb

                # 处理顶点组
                merge_vertex_groups_on_objects(armature_objs, bone_name, active_bone_name)

                bones_to_remove.append(edit_bone)
                if pair_index % step == 0:
                    wm.progress_update(pair_index)
        finally:
            wm.progress_end()

        # 批量删除骨骼
        for eb in bones_to_remove:
            armature.data.edit_bones.remove(eb)
        
        bpy.ops.object.mode_set(mode='POSE')
        return {'FINISHED'}


########################## Divider ##########################

class VG_OT_merge_to_parent(bpy.types.Operator):
    """将选中骨骼对应的顶点组合并到其父级骨骼的顶点组（不删除骨骼）"""
    bl_idname = "xqfa.vg_merge_to_parent"
    bl_label = "顶点组合并到父级"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.mode == 'POSE' and
                context.active_object and
                context.active_object.type == 'ARMATURE' and
                context.selected_pose_bones)

    def execute(self, context):
        armature_objs = get_armature_objects(context, context.active_object)
        if not armature_objs:
            self.report({'WARNING'}, "骨架没有绑定任何网格物体")
            return {'CANCELLED'}

        sorted_bones = sorted(context.selected_pose_bones, key=lambda b: len(b.parent_recursive), reverse=True)

        merged_count = 0
        wm = context.window_manager
        wm.progress_begin(0, len(sorted_bones))
        try:
            step = max(1, len(sorted_bones) // 20)
            for pair_index, bone in enumerate(sorted_bones):
                parent_bone = bone.parent
                if not parent_bone:
                    self.report({'WARNING'}, f"骨骼 {bone.name} 没有父级，跳过")
                    continue

                merge_vertex_groups_on_objects(armature_objs, bone.name, parent_bone.name)

                merged_count += 1
                if pair_index % step == 0:
                    wm.progress_update(pair_index)
        finally:
            wm.progress_end()

        self.report({'INFO'}, f"已在 {len(armature_objs)} 个绑定物体中合并 {merged_count} 个顶点组到父级")
        return {'FINISHED'}


class VG_OT_merge_to_active(bpy.types.Operator):
    """将选中骨骼对应的顶点组合并到活动骨骼的顶点组（不删除骨骼）"""
    bl_idname = "xqfa.vg_merge_to_active"
    bl_label = "顶点组合并到活动"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.mode == 'POSE' and
                context.active_object and
                context.active_object.type == 'ARMATURE' and
                context.selected_pose_bones and
                context.active_pose_bone and
                len(context.selected_pose_bones) > 1)

    def execute(self, context):
        armature_objs = get_armature_objects(context, context.active_object)
        if not armature_objs:
            self.report({'WARNING'}, "骨架没有绑定任何网格物体")
            return {'CANCELLED'}

        selected_bones = context.selected_pose_bones
        active_bone = context.active_pose_bone

        if active_bone not in selected_bones:
            self.report({'ERROR'}, "活动骨骼必须在选择的骨骼中")
            return {'CANCELLED'}

        bones_to_merge = [b for b in selected_bones if b != active_bone]
        active_bone_name = active_bone.name
        sorted_bones = sorted(bones_to_merge, key=lambda b: len(b.parent_recursive), reverse=True)

        merged_count = 0
        wm = context.window_manager
        wm.progress_begin(0, len(sorted_bones))
        try:
            step = max(1, len(sorted_bones) // 20)
            for pair_index, bone in enumerate(sorted_bones):
                merge_vertex_groups_on_objects(armature_objs, bone.name, active_bone_name)

                merged_count += 1
                if pair_index % step == 0:
                    wm.progress_update(pair_index)
        finally:
            wm.progress_end()

        self.report({'INFO'}, f"已在 {len(armature_objs)} 个绑定物体中合并 {merged_count} 个顶点组到活动骨骼")
        return {'FINISHED'}


########################## Divider ##########################

def get_weighted_bone_names(context, armature_objs):
    """收集所有绑定物体上存在非零权重的顶点组名称"""
    names = set()
    wm = context.window_manager
    wm.progress_begin(0, len(armature_objs))
    try:
        for obj_index, obj in enumerate(armature_objs):
            index_to_name = {vg.index: vg.name for vg in obj.vertex_groups}
            for vertex in obj.data.vertices:
                for group in vertex.groups:
                    if group.weight > 0.0:
                        names.add(index_to_name[group.group])
            wm.progress_update(obj_index)
    finally:
        wm.progress_end()
    return names


def _select_bones_by_weight(operator, context, weighted):
    """按是否有权重选择骨架骨骼，weighted=False 时选择无权重骨骼"""
    armature = context.active_object
    armature_objs = get_armature_objects(context, armature)
    if not armature_objs:
        operator.report({'WARNING'}, "骨架没有绑定任何网格物体")
        return None

    weighted_names = get_weighted_bone_names(context, armature_objs)
    selected_count = 0
    for pose_bone in armature.pose.bones:
        is_selected = (pose_bone.name in weighted_names) == weighted
        _select_pose_bone(pose_bone, is_selected)
        if is_selected:
            selected_count += 1
    return selected_count


class O_SelectWeightedBones(bpy.types.Operator):
    bl_idname = "xqfa.vertex_groups_add_bone_number"
    bl_label = "选择有权重骨骼"
    bl_description = "选择骨架的绑定物体中带权重的骨骼"

    @classmethod
    def poll(cls, context):
        if context.mode != 'POSE':
            cls.poll_message_set("需在姿态模式下使用")
            return False
        obj = context.active_object
        if not obj or obj.type != 'ARMATURE':
            cls.poll_message_set("请选择一个骨架")
            return False
        return True

    def execute(self, context):
        selected_count = _select_bones_by_weight(self, context, weighted=True)
        if selected_count is None:
            return {'CANCELLED'}
        self.report({'INFO'}, f"已选择 {selected_count} 个有权重骨骼")
        return {'FINISHED'}


class O_SelectUnweightedBones(bpy.types.Operator):
    bl_idname = "xqfa.vertex_groups_remove_bone_number"
    bl_label = "选择无权重骨骼"
    bl_description = "选择骨架的绑定物体中不带权重的骨骼"

    @classmethod
    def poll(cls, context):
        if context.mode != 'POSE':
            cls.poll_message_set("需在姿态模式下使用")
            return False
        obj = context.active_object
        if not obj or obj.type != 'ARMATURE':
            cls.poll_message_set("请选择一个骨架")
            return False
        return True

    def execute(self, context):
        selected_count = _select_bones_by_weight(self, context, weighted=False)
        if selected_count is None:
            return {'CANCELLED'}
        self.report({'INFO'}, f"已选择 {selected_count} 个无权重骨骼")
        return {'FINISHED'}


########################## Divider ##########################

class O_BoneSimpleMapping(bpy.types.Operator, ImportHelper):
    bl_idname = "xqfa.simple_mapping"
    bl_label = "简化骨骼"
    bl_description = "根据CSV映射表保留主骨骼、处理合并逻辑并清理多余骨骼"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'ARMATURE'
    filename_ext = ".csv"
    filter_glob: bpy.props.StringProperty(
        default="*.csv",
        options={'HIDDEN'},
    )
    skip_first_row: bpy.props.BoolProperty(
        name="跳过首行",
        description="首行是表头/说明行时勾选，不参与数据处理",
        default=True,
    )
    col_main: bpy.props.IntProperty(
        name="主骨骼列",
        description="主要骨骼所在的列号（从1开始）",
        default=1,
        min=1,
    )
    col_save: bpy.props.IntProperty(
        name="保留骨列",
        description="可以后续调整物理的骨骼所在的列号（从1开始）",
        default=2,
        min=1,
    )
    col_active: bpy.props.IntProperty(
        name="指定骨列",
        description="合并目标的指定骨骼所在的列号（从1开始）\n设为 -1 关闭指定合并",
        default=-1,
        min=-1,
    )
    col_to_active: bpy.props.IntProperty(
        name="合并到指定列",
        description="会被合并至指定骨骼的骨骼所在的列号（从1开始）\n设为 -1 关闭指定合并",
        default=-1,
        min=-1,
    )

    def draw(self, context):
        _draw_csv_import_ui(self.layout, self, (
            ("col_main", "主", "主骨骼", 'COLLECTION_COLOR_01'),
            ("col_save", "保", "保留骨", 'COLLECTION_COLOR_04'),
            ("col_active", "指", "指定骨", 'COLLECTION_COLOR_06'),
            ("col_to_active", "合", "合并到指定", 'COLLECTION_COLOR_05'),
        ))

    def execute(self, context):
        target_obj = context.active_object
        if not target_obj or target_obj.type != 'ARMATURE':
            self.report({'ERROR'}, "请先选中一个骨架对象")
            return {'CANCELLED'}

        csv_data, err = _read_csv_file(self.filepath)
        if err:
            self.report({'ERROR'}, err)
            return {'CANCELLED'}

        # 2. 提取配置（列号为1基；指定/合并到指定 <=0 表示关闭该步骤）
        main_col = _col_index(self.col_main)
        save_col = _col_index(self.col_save)
        active_col = _col_index(self.col_active) if self.col_active > 0 else None
        to_active_col = _col_index(self.col_to_active) if self.col_to_active > 0 else None
        merge_enabled = active_col is not None and to_active_col is not None
        need_col = max([main_col, save_col] + [c for c in (active_col, to_active_col) if c is not None])

        bone_main = set()
        bone_save = set()
        bone_mapping = {}
        skipped_rows = 0

        # 3. 单次遍历解析 CSV 数据（无表头时全部行都参与）
        for row in (csv_data[1:] if self.skip_first_row else csv_data):
            row_len = len(row)
            if row_len <= need_col:
                skipped_rows += 1
                continue

            for idx, attr in ((main_col, bone_main), (save_col, bone_save)):
                val = str(row[idx]).strip()
                if val and val != "None":
                    attr.add(val)

            if merge_enabled:
                key_bone, val_bone = str(row[to_active_col]).strip(), str(row[active_col]).strip()
                if all([key_bone, val_bone, key_bone != "None", val_bone != "None"]):
                    bone_mapping[key_bone] = val_bone

        if not bone_main and not bone_save and not bone_mapping:
            self.report({'ERROR'}, "CSV中没有有效的骨骼映射数据")
            return {'CANCELLED'}

        # 4. 分配集合与颜色（预过滤不存在的骨骼名）
        pose_bone_names = set(target_obj.pose.bones.keys())
        valid_main = bone_main & pose_bone_names
        valid_save = bone_save & pose_bone_names
        
        def assign_bones_to_collection(armature, bone_names, coll_name, palette):
            if not bone_names: return
            coll = armature.data.collections.get(coll_name) or armature.data.collections.new(coll_name)
            for name in bone_names:
                p_bone = armature.pose.bones.get(name)
                if p_bone:
                    coll.assign(p_bone.bone)
                    p_bone.bone.color.palette = palette

        # 进入姿态模式
        bpy.ops.object.mode_set(mode='OBJECT')
        context.view_layer.objects.active = target_obj
        bpy.ops.object.mode_set(mode='POSE')
        bpy.ops.pose.reveal()

        # 5. 分配集合与颜色
        assign_bones_to_collection(target_obj, valid_main, "主骨骼", 'THEME02')
        assign_bones_to_collection(target_obj, valid_save, "保留骨骼", 'THEME09')

        # 6+7+8. 一次性切到 EDIT 模式，批量处理所有合并与删除
        armature_objs = get_armature_objects(context, target_obj)
        
        # 收集步骤6的合并对（特定合并），过滤不存在的骨骼
        mapping_pairs = [(src, tgt) for src, tgt in bone_mapping.items()
                         if src in pose_bone_names and tgt in pose_bone_names]
        
        # 收集步骤7的合并对（剩余骨骼合并至父级）
        keep_bones = bone_main.union(bone_save)
        bones_to_parent_names = pose_bone_names - keep_bones
        
        # 按层级从高到低排序，避免先删父级再处理子级的问题
        parent_pairs = []
        for b_name in bones_to_parent_names:
            pb = target_obj.pose.bones.get(b_name)
            if pb and pb.parent:
                parent_pairs.append((b_name, pb.parent.name))
        parent_pairs.sort(key=lambda p: len(target_obj.pose.bones[p[0]].parent_recursive), reverse=True)
        
        # 合并两组操作
        all_merge_pairs = mapping_pairs + parent_pairs
        bones_to_delete = set(b_name for b_name, _ in parent_pairs)
        
        if all_merge_pairs:
            bpy.ops.object.mode_set(mode='EDIT')
            edit_bones = target_obj.data.edit_bones

            # 遍历骨骼做合并/重定向（带进度反馈）
            wm = context.window_manager
            wm.progress_begin(0, len(all_merge_pairs))
            try:
                step = max(1, len(all_merge_pairs) // 20)
                for pair_index, (bone_name, target_name) in enumerate(all_merge_pairs):
                    edit_bone = edit_bones.get(bone_name)
                    if not edit_bone:
                        continue

                    # 将子骨骼的父级重指向目标骨骼
                    target_eb = edit_bones.get(target_name)
                    if target_eb:
                        for child in list(edit_bone.children):
                            child.parent = target_eb

                    # 处理顶点组
                    merge_vertex_groups_on_objects(armature_objs, bone_name, target_name)

                    bones_to_delete.add(bone_name)
                    if pair_index % step == 0:
                        wm.progress_update(pair_index)
            finally:
                wm.progress_end()
            
            # 批量删除骨骼
            for b_name in bones_to_delete:
                eb = edit_bones.get(b_name)
                if eb:
                    edit_bones.remove(eb)
            
            bpy.ops.object.mode_set(mode='POSE')

        # 9. 清理工作
        bpy.ops.pose.select_all(action='SELECT')
        bpy.ops.pose.constraints_clear()
        
        self.report({'INFO'}, "简化骨骼操作完成")
        if skipped_rows:
            self.report({'WARNING'}, f"有 {skipped_rows} 行列宽不足已跳过")
        return {'FINISHED'}


class O_BoneRenameMapping(bpy.types.Operator, ImportHelper):
    bl_idname = "xqfa.bone_rename_mapping"
    bl_label = "重命名"
    bl_description = "将源骨架骨骼按csv对应, 重命名"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'ARMATURE'
    filename_ext = ".csv"
    filter_glob: bpy.props.StringProperty(
        default="*.csv",
        options={'HIDDEN'},
    )
    skip_first_row: bpy.props.BoolProperty(
        name="跳过首行",
        description="首行是表头/说明行时勾选，不参与数据处理",
        default=True,
    )
    col_src: bpy.props.IntProperty(
        name="源名称列",
        description="重命名前的骨骼名称所在的列号（从1开始）",
        default=1,
        min=1,
    )
    col_dst: bpy.props.IntProperty(
        name="目标名称列",
        description="重命名后的骨骼名称所在的列号（从1开始）",
        default=2,
        min=1,
    )

    def draw(self, context):
        _draw_csv_import_ui(self.layout, self, (
            ("col_src", "源", "源名称", 'COLLECTION_COLOR_03'),
            ("col_dst", "目", "目标名称", 'COLLECTION_COLOR_07'),
        ))

    def execute(self, context):
        TargetArmature = context.active_object
        if not TargetArmature or TargetArmature.type != 'ARMATURE':
            self.report({'ERROR'}, "请先选中一个骨架对象")
            return {'CANCELLED'}

        csv_data, err = _read_csv_file(self.filepath)
        if err:
            self.report({'ERROR'}, err)
            return {'CANCELLED'}
        current_skel_column = _col_index(self.col_src)
        change_skel_column = _col_index(self.col_dst)
        need_col = max(current_skel_column, change_skel_column)
        bone_mapping = {}
        skipped_rows = 0
        for row in (csv_data[1:] if self.skip_first_row else csv_data):
            if len(row) <= need_col:
                skipped_rows += 1
                continue
            key = str(row[current_skel_column]).strip()
            value = str(row[change_skel_column]).strip()
            if not key or not value or key == "None" or value == "None":
                continue
            bone_mapping[key] = value

        if not bone_mapping:
            self.report({'ERROR'}, "CSV中没有有效的重命名映射")
            return {'CANCELLED'}

        bpy.ops.object.mode_set(mode='OBJECT')
        bpy.context.view_layer.objects.active = TargetArmature
        bpy.ops.object.mode_set(mode='POSE')
        rename_count = 0
        for current_bone_name, change_bone_name in bone_mapping.items():
            try:
                TargetArmature.data.bones[current_bone_name].name = change_bone_name
                rename_count += 1
            except Exception:
                self.report({'WARNING'}, f"{current_bone_name}不存在，已跳过")

        scene = context.scene
        if hasattr(scene, 'xqfa_vertex_group_mappings'):
            mappings = scene.xqfa_vertex_group_mappings
            item = mappings.add()
            item.label = f"重命名映射 {len(mappings)}"
            item.expanded = False
            for current_bone_name, change_bone_name in bone_mapping.items():
                p = item.pairs.add()
                p.left_name = current_bone_name
                p.right_name = change_bone_name
                p.similarity = ""

        self.report({'INFO'}, f"已重命名 {rename_count} 个骨骼")
        if skipped_rows:
            self.report({'WARNING'}, f"有 {skipped_rows} 行列宽不足已跳过")
        return {'FINISHED'}


class O_BoneAttachFromCSV(bpy.types.Operator, ImportHelper):
    bl_idname = "xqfa.bone_attach"
    bl_label = "附加骨骼"
    bl_description = "按CSV指定的骨骼列，将选择骨架中的骨骼附加到活动骨架；父级按原父级同名在活动骨架中查找，找不到则不设置父级"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        armatures = [obj for obj in context.selected_objects if obj.type == 'ARMATURE']
        if len(armatures) != 2:
            cls.poll_message_set("需要选择两个骨架")
            return False
        active = context.active_object
        if active is None or active.type != 'ARMATURE' or active not in armatures:
            cls.poll_message_set("请将接收骨骼的骨架设为活动对象")
            return False
        return True

    filename_ext = ".csv"
    filter_glob: bpy.props.StringProperty(
        default="*.csv",
        options={'HIDDEN'},
    )
    skip_first_row: bpy.props.BoolProperty(
        name="跳过首行",
        description="首行是表头/说明行时勾选，不参与数据处理",
        default=True,
    )
    col_bone: bpy.props.IntProperty(
        name="附加骨骼列",
        description="包含要附加的骨骼名称的列号（从1开始）",
        default=1,
        min=1,
    )

    def draw(self, context):
        _draw_csv_import_ui(self.layout, self, (("col_bone", "附", "附加骨骼", 'COLLECTION_COLOR_02'),))

    def execute(self, context):
        target_armature = context.active_object
        source_armature = next(
            obj for obj in context.selected_objects
            if obj.type == 'ARMATURE' and obj != target_armature
        )

        csv_data, err = _read_csv_file(self.filepath)
        if err:
            self.report({'ERROR'}, err)
            return {'CANCELLED'}

        bone_col = _col_index(self.col_bone)
        bone_names = []
        seen = set()
        skipped_rows = 0
        for row in (csv_data[1:] if self.skip_first_row else csv_data):
            if len(row) <= bone_col:
                skipped_rows += 1
                continue
            value = str(row[bone_col]).strip()
            if not value or value == "None" or value in seen:
                continue
            seen.add(value)
            bone_names.append(value)

        if not bone_names:
            self.report({'ERROR'}, "CSV中没有有效的骨骼名称")
            return {'CANCELLED'}

        source_bones = source_armature.data.bones
        if target_armature.mode == 'EDIT':
            existing_names = set(target_armature.data.edit_bones.keys())
        else:
            existing_names = set(target_armature.data.bones.keys())
        missing_names = [name for name in bone_names if name not in source_bones]
        attach_names = [name for name in bone_names
                        if name in source_bones and name not in existing_names]
        if not attach_names:
            self.report({'WARNING'}, "选择骨架中没有可附加的骨骼")
            return {'CANCELLED'}

        target_world_inv = target_armature.matrix_world.inverted()
        source_world = source_armature.matrix_world

        original_mode = target_armature.mode
        if original_mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        context.view_layer.objects.active = target_armature
        bpy.ops.object.mode_set(mode='EDIT')
        edit_bones = target_armature.data.edit_bones

        # 先创建全部骨骼，再统一设置父级（父级可能是本次同时附加的骨骼）
        for name in attach_names:
            src_bone = source_bones[name]
            new_bone = edit_bones.new(name)

            # 把源骨骼静置变换转到活动骨架的局部空间，保持世界位置与朝向
            src_matrix_world = source_world @ src_bone.matrix_local
            target_matrix = target_world_inv @ src_matrix_world
            head = target_matrix.translation
            tail = target_world_inv @ (source_world @ src_bone.tail_local)
            rot3 = target_matrix.to_3x3()
            col_x = rot3.col[0].normalized()
            col_y = rot3.col[1].normalized()
            col_z = rot3.col[2].normalized()
            rot3 = Matrix((col_x, col_y, col_z)).transposed()
            _axis, roll = bpy.types.Bone.AxisRollFromMatrix(rot3)

            new_bone.head = head
            new_bone.tail = tail
            new_bone.roll = roll
            new_bone.use_deform = src_bone.use_deform
            new_bone.head_radius = src_bone.head_radius
            new_bone.tail_radius = src_bone.tail_radius
            new_bone.envelope_distance = src_bone.envelope_distance

        for name in attach_names:
            src_bone = source_bones[name]
            new_bone = edit_bones.get(name)
            if new_bone is None:
                continue
            parent_name = src_bone.parent.name if src_bone.parent else None
            new_bone.parent = edit_bones.get(parent_name) if parent_name else None
            new_bone.use_connect = False

        bpy.ops.object.mode_set(mode='OBJECT')

        # 把附加的骨骼放进独立集合，便于在骨骼集合中筛选
        collection = target_armature.data.collections.get("附加骨骼")
        if collection is None:
            collection = target_armature.data.collections.new("附加骨骼")
        for name in attach_names:
            bone = target_armature.data.bones.get(name)
            if bone:
                collection.assign(bone)

        # 保留源骨骼的自定义骨骼形状设置
        source_pose_bones = source_armature.pose.bones
        target_pose_bones = target_armature.pose.bones
        for name in attach_names:
            src_pbone = source_pose_bones.get(name)
            dst_pbone = target_pose_bones.get(name)
            if not src_pbone or not dst_pbone:
                continue
            dst_pbone.custom_shape = src_pbone.custom_shape
            dst_pbone.custom_shape_scale_xyz = src_pbone.custom_shape_scale_xyz
            dst_pbone.custom_shape_translation = src_pbone.custom_shape_translation
            dst_pbone.custom_shape_rotation_euler = src_pbone.custom_shape_rotation_euler
            dst_pbone.use_custom_shape_bone_size = src_pbone.use_custom_shape_bone_size
            dst_pbone.custom_shape_wire_width = src_pbone.custom_shape_wire_width
            dst_pbone.use_transform_at_custom_shape = src_pbone.use_transform_at_custom_shape
            dst_pbone.use_transform_around_custom_shape = src_pbone.use_transform_around_custom_shape
            src_transform_bone = src_pbone.custom_shape_transform
            if src_transform_bone:
                dst_pbone.custom_shape_transform = target_pose_bones.get(src_transform_bone.name)
            else:
                dst_pbone.custom_shape_transform = None

        if original_mode != 'OBJECT':
            bpy.ops.object.mode_set(mode=original_mode)

        self.report({'INFO'}, f"已附加 {len(attach_names)} 根骨骼到 '{target_armature.name}'")
        if missing_names:
            self.report({'WARNING'}, f"选择骨架中未找到 {len(missing_names)} 根骨骼，已跳过")
        skipped_existing = len(bone_names) - len(missing_names) - len(attach_names)
        if skipped_existing:
            self.report({'WARNING'}, f"活动骨架中已存在 {skipped_existing} 根同名骨骼，已跳过")
        if skipped_rows:
            self.report({'WARNING'}, f"有 {skipped_rows} 行列宽不足已跳过")
        return {'FINISHED'}


class O_BoneCSVSelect(bpy.types.Operator, ImportHelper):
    bl_idname = "xqfa.csv_bone_sel"
    bl_label = "选择骨骼"
    bl_description = "导入CSV并按指定列选择骨骼"

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'ARMATURE'
    filename_ext = ".csv"
    filter_glob: bpy.props.StringProperty(
        default="*.csv",
        options={'HIDDEN'},
    )
    skip_first_row: bpy.props.BoolProperty(
        name="跳过首行",
        description="首行是表头/说明行时勾选，不参与数据处理",
        default=True,
    )
    col_bone: bpy.props.IntProperty(
        name="骨骼名列",
        description="包含要选择的骨骼名称的列号（从1开始）",
        default=1,
        min=1,
    )

    def draw(self, context):
        _draw_csv_import_ui(self.layout, self, (("col_bone", "选", "骨骼名", 'COLLECTION_COLOR_02'),))

    def execute(self, context):
        target_obj = context.active_object
        if not target_obj or target_obj.type != 'ARMATURE':
            self.report({'ERROR'}, "请先选中一个骨架对象")
            return {'CANCELLED'}
        if target_obj.mode != 'POSE':
            # 活动骨架已确认，自动进入姿态模式
            try:
                if target_obj.mode != 'OBJECT':
                    bpy.ops.object.mode_set(mode='OBJECT')
                context.view_layer.objects.active = target_obj
                if not target_obj.select_get():
                    target_obj.select_set(True)
                bpy.ops.object.mode_set(mode='POSE')
            except RuntimeError as ex:
                self.report({'ERROR'}, f"无法进入姿态模式：{ex}")
                return {'CANCELLED'}

        csv_data, err = _read_csv_file(self.filepath)
        if err:
            self.report({'ERROR'}, err)
            return {'CANCELLED'}

        bone_sel_col = _col_index(self.col_bone)
        bone_sel = []
        skipped_rows = 0

        for row in (csv_data[1:] if self.skip_first_row else csv_data):
            if len(row) <= bone_sel_col:
                skipped_rows += 1
                continue
            value = str(row[bone_sel_col]).strip()
            if not value or value == "None":
                continue
            bone_sel.append(value)

        if not bone_sel:
            self.report({'ERROR'}, "CSV中没有有效的骨骼名称")
            return {'CANCELLED'}

        # 选择骨骼
        bpy.ops.pose.select_all(action='DESELECT')
        selected_count = 0
        for bone_name in bone_sel:
            if bone_name in target_obj.pose.bones:
                _select_pose_bone(target_obj.pose.bones[bone_name])
                selected_count += 1

        self.report({'INFO'}, f"已选择 {selected_count}/{len(bone_sel)} 个骨骼")
        if skipped_rows:
            self.report({'WARNING'}, f"有 {skipped_rows} 行列宽不足已跳过")
        return {'FINISHED'}


class O_BonePosePrint(bpy.types.Operator):
    bl_idname = "xqfa.pose_print"
    bl_label = "复制选中骨骼名称"
    bl_description = "打印并复制选择的骨骼名称到剪贴板"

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
        if not selected_bones:
            self.report({'WARNING'}, "没有选择任何骨骼")
            return {"CANCELLED"}

        # 收集所有骨骼名称
        bone_names = [bone.name for bone in selected_bones]
        output_text = "\n".join(bone_names)

        # 打印到控制台
        print("选择的骨骼名称:")
        print(output_text)

        # 复制到Blender剪贴板
        try:
            context.window_manager.clipboard = output_text
            self.report({'INFO'}, f"已复制 {len(bone_names)} 个骨骼名称到剪贴板")
        except Exception as e:
            self.report({'ERROR'}, f"复制到剪贴板失败: {str(e)}")
            return {"CANCELLED"}

        return {"FINISHED"}


########################## Divider ##########################

class O_ClearArmatureModifiers(bpy.types.Operator):
    """清除选中物体的所有骨架修改器"""
    bl_idname = "xqfa.clear_armature_modifiers"
    bl_label = "清除骨架修改器"
    bl_description = "移除所有选中物体上的全部骨架修改器"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.selected_objects is not None and len(context.selected_objects) > 0

    def execute(self, context):
        removed_count = 0
        for obj in context.selected_objects:
            for mod in [m for m in obj.modifiers if m.type == 'ARMATURE']:
                obj.modifiers.remove(mod)
                removed_count += 1

        self.report({'INFO'}, f"已从选中物体移除 {removed_count} 个骨架修改器")
        return {'FINISHED'}


class O_AddArmatureModifier(bpy.types.Operator):
    """为选中的网格物体添加骨架修改器"""
    bl_idname = "xqfa.add_armature_modifier"
    bl_label = "添加骨架修改器"
    bl_description = "为所有选中的网格物体添加骨架修改器，弹出窗口选择骨架，默认开启维持体积"
    bl_options = {'REGISTER', 'UNDO'}

    # 注意：算子不支持数据块 PointerProperty，骨架选择使用场景属性 scene.add_armature_object

    preserve_volume: bpy.props.BoolProperty(
        name="维持体积",
        description="开启骨架修改器的维持体积选项（四元数绑定权重）",
        default=True,
    )

    @classmethod
    def poll(cls, context):
        return context.selected_objects is not None and any(
            obj.type == 'MESH' for obj in context.selected_objects
        )

    def invoke(self, context, event):
        scene = context.scene
        # 默认使用活动骨架或场景中已有的骨架选择
        if scene.add_armature_object is None:
            active = context.active_object
            if active and active.type == 'ARMATURE':
                scene.add_armature_object = active
        return context.window_manager.invoke_props_dialog(self, width=300)

    def draw(self, context):
        layout = self.layout
        layout.prop(context.scene, "add_armature_object", icon='ARMATURE_DATA')
        layout.prop(self, "preserve_volume")

    def execute(self, context):
        mesh_objs = [obj for obj in context.selected_objects if obj.type == 'MESH']

        if not mesh_objs:
            self.report({'WARNING'}, "未选中任何网格物体")
            return {'CANCELLED'}

        armature = context.scene.add_armature_object
        if armature is None:
            self.report({'WARNING'}, "请选择骨架对象")
            return {'CANCELLED'}

        added_count = 0
        for obj in mesh_objs:
            mod = obj.modifiers.new(name="Armature", type='ARMATURE')
            mod.object = armature
            mod.use_deform_preserve_volume = self.preserve_volume
            added_count += 1

        self.report({'INFO'}, f"已为 {added_count} 个物体添加骨架修改器（维持体积: {'开' if self.preserve_volume else '关'}）")
        return {'FINISHED'}


class P_VertexGroups(bpy.types.Panel):
    bl_idname = "X_PT_VertexGroups"
    bl_label = "骨骼"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 10

    @classmethod
    def poll(cls, context):
        # 分类按钮选中“骨骼”时显示
        return panel_is_visible(context, 'BoneVertexGroups')

    def draw(self, context):
        layout = self.layout

        col = layout.column(align=True)
        row = col.row(align=True)
        row.operator(BONE_OT_merge_to_parent.bl_idname, text="合并到父级", icon="BONE_DATA")
        row.operator(BONE_OT_merge_to_active.bl_idname, text="合并到活动", icon="BONE_DATA")
        row = col.row(align=True)
        row.operator(VG_OT_merge_to_parent.bl_idname, text=VG_OT_merge_to_parent.bl_label, icon="GROUP_VERTEX")
        row.operator(VG_OT_merge_to_active.bl_idname, text=VG_OT_merge_to_active.bl_label, icon="GROUP_VERTEX")
        row = col.row(align=True)
        row.operator(O_SelectWeightedBones.bl_idname, text=O_SelectWeightedBones.bl_label, icon="LINENUMBERS_ON")
        row.operator(O_SelectUnweightedBones.bl_idname, text=O_SelectUnweightedBones.bl_label, icon="LINENUMBERS_ON")

        layout.separator()

        col = layout.column(align=True)
        row = col.row(align=True)
        row.operator(O_AddArmatureModifier.bl_idname, text=O_AddArmatureModifier.bl_label, icon="ARMATURE_DATA")
        row.operator(O_ClearArmatureModifiers.bl_idname, text=O_ClearArmatureModifiers.bl_label, icon="TRASH")

        layout.separator()

        col = layout.column(align=True)
        col.operator(O_BonePosePrint.bl_idname, text=O_BonePosePrint.bl_label, icon='COPYDOWN')
        col.operator(O_BoneCSVSelect.bl_idname, text=O_BoneCSVSelect.bl_label, icon="PLAY")
        col.operator(O_BoneSimpleMapping.bl_idname, icon="PLAY")
        col.operator(O_BoneRenameMapping.bl_idname, icon="PLAY")
        col.operator(O_BoneAttachFromCSV.bl_idname, icon="PLAY")



########################## Divider ##########################

classes = (
    O_SelectWeightedBones,
    O_SelectUnweightedBones,
    BONE_OT_merge_to_parent,
    BONE_OT_merge_to_active,
    VG_OT_merge_to_parent,
    VG_OT_merge_to_active,
    O_BoneSimpleMapping,
    O_BoneRenameMapping,
    O_BoneAttachFromCSV,
    O_BoneCSVSelect,
    O_BonePosePrint,
    O_ClearArmatureModifiers,
    O_AddArmatureModifier,
    P_VertexGroups,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.types.Scene.add_armature_object = bpy.props.PointerProperty(type=bpy.types.Object, poll=has_armature_poll)

def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

    del bpy.types.Scene.add_armature_object
