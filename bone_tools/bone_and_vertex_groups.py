# type: ignore
import bpy 
import os
import re
from bpy_extras.io_utils import ImportHelper
from ..common.bone_utils import select_pose_bone as _select_pose_bone
from ..common.csv_io import read_csv_file as _read_csv_file

########################## Divider ##########################

def has_mesh_poll(self, object):
    return object.type == "MESH"


def has_armature_poll(self, object):
    return object.type == "ARMATURE"


class O_NoVgDelBone(bpy.types.Operator):
    bl_idname = "xqfa.vertex_groups_no_vg_del_bone"
    bl_label = "清理骨骼"
    bl_description = "删除选择的骨骼中无对应顶点组的骨骼"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if getattr(context.scene, 'vg_source_mesh', None) is None:
            cls.poll_message_set("请先选择网格源物体")
            return False
        if context.mode != 'POSE':
            cls.poll_message_set("需在姿态模式下使用")
            return False
        return True

    def execute(self, context):
        try:
            SourceMesh = bpy.data.objects.get(context.scene.vg_source_mesh.name)
            SourceArmature = bpy.data.objects.get(context.scene.vg_source_armature.name)
        except Exception:
            self.report({'ERROR'}, "似乎没有选择对象") 
            return {'FINISHED'}
        if not context.selected_pose_bones:
            self.report({'ERROR'}, "请进入姿态模式选择骨骼") 
            return {'FINISHED'}
        if SourceArmature != context.active_object:
            self.report({'ERROR'}, "选择的骨架与进入姿态模式的骨架不同") 
            return {'FINISHED'}
        
        del_bones = []
        bpy.ops.object.mode_set(mode='EDIT')
        for bone in context.selected_bones:
            for group in SourceMesh.vertex_groups:
                if bone.name == group.name:
                    break
            else:
                del_bones.append(bone.name)
        
        bpy.ops.armature.select_all(action='DESELECT')
        for bone_name in del_bones:
            bpy.ops.object.select_pattern(pattern=bone_name)
        bpy.ops.armature.delete()

        bpy.ops.object.mode_set(mode='POSE')
        self.report({'INFO'}, f"已删除{len(del_bones)}个无对应顶点组的骨骼！")
        return {'FINISHED'}

class O_NoBoneDelVg(bpy.types.Operator):
    bl_idname = "xqfa.vertex_groups_no_bone_del_vg"
    bl_label = "清理顶点组"
    bl_description = "删除顶点组中无对应骨骼的顶点组"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return getattr(context.scene, 'vg_source_mesh', None) is not None
    
    def execute(self, context):
        try:
            SourceMesh = bpy.data.objects.get(context.scene.vg_source_mesh.name)
            SourceArmature = bpy.data.objects.get(context.scene.vg_source_armature.name)
        except Exception:
            self.report({'ERROR'}, "似乎没有选择对象") 
            return {'FINISHED'}
        
        del_groups = []
        for group in SourceMesh.vertex_groups:
            for bone in SourceArmature.data.bones:
                if group.name == bone.name:
                    break
            else:
                del_groups.append(group.name)
                SourceMesh.vertex_groups.remove(group)
        
        self.report({'INFO'}, f"已删除{len(del_groups)}个无对应骨骼的顶点组！")
        return {'FINISHED'}

########################## Divider ##########################

class O_SelectWeightedBones(bpy.types.Operator):
    bl_idname = "xqfa.vertex_groups_add_bone_number"
    bl_label = "选择有权重骨骼"
    bl_description = "选择绑定到当前网格物体且有权重的骨骼"

    @classmethod
    def poll(cls, context):
        return getattr(context.scene, 'vg_source_mesh', None) is not None
    
    def execute(self, context):
        try:
            SourceMesh = bpy.data.objects.get(context.scene.vg_source_mesh.name)
            SourceArmature = bpy.data.objects.get(context.scene.vg_source_armature.name)
        except Exception:
            self.report({'ERROR'}, "似乎没有选择对象") 
            return {'FINISHED'}
        # 创建一个字典来存储顶点组的信息
        vertex_group_info = {}
        for group in SourceMesh.vertex_groups:
            vertex_group_info[group.name] = []

        # 遍历每个顶点（带进度反馈）
        wm = context.window_manager
        wm.progress_begin(0, len(SourceMesh.data.vertices))
        try:
            for vertex in SourceMesh.data.vertices:
                for group in vertex.groups: #遍历单个顶点的顶点组
                    group_index = group.group
                    group_name = SourceMesh.vertex_groups[group_index].name
                    weight = group.weight

                    # 将顶点和权重信息添加到字典中
                    vertex_group_info[group_name].append((vertex.index, weight))
                if vertex.index % 1024 == 0:
                    wm.progress_update(vertex.index)
        finally:
            wm.progress_end()

        bpy.ops.object.mode_set(mode='OBJECT')
        bpy.context.view_layer.objects.active = SourceArmature
        bpy.ops.object.mode_set(mode='EDIT')
        selected_count = 0
        for bone in SourceArmature.data.edit_bones:
            bone.select = False
            if bone.name in vertex_group_info and vertex_group_info[bone.name]:
                bone.select = True
                selected_count += 1
        bpy.ops.object.mode_set(mode='POSE')

        self.report({'INFO'}, f"已选择 {selected_count} 个有权重骨骼")
        return {'FINISHED'}
    
class O_SelectUnweightedBones(bpy.types.Operator):
    bl_idname = "xqfa.vertex_groups_remove_bone_number"
    bl_label = "选择无权重骨骼"
    bl_description = "选择绑定到当前网格物体且无权重的骨骼"

    @classmethod
    def poll(cls, context):
        return getattr(context.scene, 'vg_source_mesh', None) is not None
    
    def execute(self, context):
        try:
            SourceMesh = bpy.data.objects.get(context.scene.vg_source_mesh.name)
            SourceArmature = bpy.data.objects.get(context.scene.vg_source_armature.name)
        except Exception:
            self.report({'ERROR'}, "似乎没有选择对象") 
            return {'FINISHED'}
        # 创建一个字典来存储顶点组的信息
        vertex_group_info = {}
        for group in SourceMesh.vertex_groups:
            vertex_group_info[group.name] = []

        # 遍历每个顶点（带进度反馈）
        wm = context.window_manager
        wm.progress_begin(0, len(SourceMesh.data.vertices))
        try:
            for vertex in SourceMesh.data.vertices:
                for group in vertex.groups:
                    group_index = group.group
                    group_name = SourceMesh.vertex_groups[group_index].name
                    weight = group.weight
                    vertex_group_info[group_name].append((vertex.index, weight))
                if vertex.index % 1024 == 0:
                    wm.progress_update(vertex.index)
        finally:
            wm.progress_end()

        bpy.ops.object.mode_set(mode='OBJECT')
        bpy.context.view_layer.objects.active = SourceArmature
        bpy.ops.object.mode_set(mode='EDIT')
        selected_count = 0
        for bone in SourceArmature.data.edit_bones:
            bone.select = False
            if bone.name not in vertex_group_info or not vertex_group_info[bone.name]:
                bone.select = True
                selected_count += 1
        bpy.ops.object.mode_set(mode='POSE')

        self.report({'INFO'}, f"已选择 {selected_count} 个无权重骨骼")
        return {'FINISHED'}

########################## Divider ##########################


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
    
    # 预构建目标顶点组的顶点集合，用于快速判断
    tgt_vert_set = set(_vg_vert_indices(vg_target, mesh))
    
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
                for obj in armature_objs:
                    if bone_name not in obj.vertex_groups:
                        obj.vertex_groups.new(name=bone_name)
                    if parent_name not in obj.vertex_groups:
                        obj.vertex_groups.new(name=parent_name)
                    merge_vertex_groups(obj, bone_name, parent_name)
                    if bone_name in obj.vertex_groups:
                        obj.vertex_groups.remove(obj.vertex_groups[bone_name])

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
                for obj in armature_objs:
                    if bone_name not in obj.vertex_groups:
                        obj.vertex_groups.new(name=bone_name)
                    if active_bone_name not in obj.vertex_groups:
                        obj.vertex_groups.new(name=active_bone_name)
                    merge_vertex_groups(obj, bone_name, active_bone_name)
                    if bone_name in obj.vertex_groups:
                        obj.vertex_groups.remove(obj.vertex_groups[bone_name])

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
        try:
            source_mesh = bpy.data.objects.get(context.scene.vg_source_mesh.name)
        except Exception:
            self.report({'ERROR'}, "请先选择网格对象")
            return {'CANCELLED'}

        if not source_mesh:
            self.report({'ERROR'}, "请先选择网格对象")
            return {'CANCELLED'}

        selected_bones = context.selected_pose_bones
        sorted_bones = sorted(selected_bones, key=lambda b: len(b.parent_recursive), reverse=True)

        merged_count = 0
        wm = context.window_manager
        wm.progress_begin(0, len(sorted_bones))
        try:
            step = max(1, len(sorted_bones) // 20)
            for pair_index, bone in enumerate(sorted_bones):
                bone_name = bone.name
                parent_bone = bone.parent

                if not parent_bone:
                    self.report({'WARNING'}, f"骨骼 {bone_name} 没有父级，跳过")
                    continue

                parent_name = parent_bone.name

                if bone_name not in source_mesh.vertex_groups:
                    source_mesh.vertex_groups.new(name=bone_name)
                if parent_name not in source_mesh.vertex_groups:
                    source_mesh.vertex_groups.new(name=parent_name)

                merge_vertex_groups(source_mesh, bone_name, parent_name)

                if bone_name in source_mesh.vertex_groups:
                    source_mesh.vertex_groups.remove(source_mesh.vertex_groups[bone_name])

                merged_count += 1
                if pair_index % step == 0:
                    wm.progress_update(pair_index)
        finally:
            wm.progress_end()

        self.report({'INFO'}, f"已合并 {merged_count} 个顶点组到父级")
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
        try:
            source_mesh = bpy.data.objects.get(context.scene.vg_source_mesh.name)
        except Exception:
            self.report({'ERROR'}, "请先选择网格对象")
            return {'CANCELLED'}

        if not source_mesh:
            self.report({'ERROR'}, "请先选择网格对象")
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
                bone_name = bone.name

                if bone_name not in source_mesh.vertex_groups:
                    source_mesh.vertex_groups.new(name=bone_name)
                if active_bone_name not in source_mesh.vertex_groups:
                    source_mesh.vertex_groups.new(name=active_bone_name)

                merge_vertex_groups(source_mesh, bone_name, active_bone_name)

                if bone_name in source_mesh.vertex_groups:
                    source_mesh.vertex_groups.remove(source_mesh.vertex_groups[bone_name])

                merged_count += 1
                if pair_index % step == 0:
                    wm.progress_update(pair_index)
        finally:
            wm.progress_end()

        self.report({'INFO'}, f"已合并 {merged_count} 个顶点组到活动骨骼")
        return {'FINISHED'}


class VG_OT_delete_corresponding(bpy.types.Operator):
    """删除选中骨骼对应的顶点组（不删除骨骼）"""
    bl_idname = "xqfa.vg_delete_corresponding"
    bl_label = "删除对应顶点组"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return (context.mode == 'POSE' and
                context.active_object and
                context.active_object.type == 'ARMATURE' and
                context.selected_pose_bones)

    def execute(self, context):
        try:
            source_mesh = bpy.data.objects.get(context.scene.vg_source_mesh.name)
        except Exception:
            self.report({'ERROR'}, "请先选择网格对象")
            return {'CANCELLED'}

        if not source_mesh:
            self.report({'ERROR'}, "请先选择网格对象")
            return {'CANCELLED'}

        deleted_count = 0
        for bone in context.selected_pose_bones:
            if bone.name in source_mesh.vertex_groups:
                source_mesh.vertex_groups.remove(source_mesh.vertex_groups[bone.name])
                deleted_count += 1

        self.report({'INFO'}, f"已删除 {deleted_count} 个对应顶点组")
        return {'FINISHED'}


########################## Divider ##########################

# CSV 文件选择对话框的预览缓存（三个CSV骨骼Operator的draw共用）
_CSV_PREVIEW_MAX_ROWS = 5      # 预览行数：表头行 + 最多4行数据
_CSV_PREVIEW_MAX_COLUMNS = 8   # 预览最多显示的列数
_CSV_CELL_MAX_CHARS = 12       # 预览单元格最大字符数

_csv_preview_cache = {
    "path": None,    # 上次读取的文件路径
    "mtime": None,   # 上次读取时的文件修改时间
    "columns": 0,    # 全表最大列数
    "width": [],     # 预览各行宽度
    "rows": [],      # 预览行（表头行 + 最多4行数据）
    "error": None,   # 读取失败原因
}


def _refresh_csv_preview(filepath):
    """按 filepath+mtime 判断是否需要重读CSV，刷新模块级预览缓存。"""
    try:
        mtime = os.stat(filepath).st_mtime if filepath else None
    except OSError:
        mtime = None

    if (_csv_preview_cache["path"] == filepath
            and _csv_preview_cache["mtime"] == mtime):
        return

    csv_data, err = _read_csv_file(filepath)
    _csv_preview_cache["path"] = filepath
    _csv_preview_cache["mtime"] = mtime
    _csv_preview_cache["width"] = []
    _csv_preview_cache["rows"] = []
    _csv_preview_cache["columns"] = 0
    if err or not csv_data:
        _csv_preview_cache["error"] = err or "CSV文件内容为空"
        return

    _csv_preview_cache["error"] = None
    _csv_preview_cache["columns"] = max(len(row) for row in csv_data)
    _csv_preview_cache["width"] = [len(row) for row in csv_data[:_CSV_PREVIEW_MAX_ROWS]]
    _csv_preview_cache["rows"] = [list(row) for row in csv_data[:_CSV_PREVIEW_MAX_ROWS]]


def _truncate_csv_cell(text):
    """预览单元格文本截断，避免拉宽对话框侧栏。"""
    return text if len(text) <= _CSV_CELL_MAX_CHARS else text[:_CSV_CELL_MAX_CHARS] + "…"


def _col_index(value):
    """界面上的1基列号 -> 表内0基索引；小于1时按第1列处理。"""
    return max(0, int(value) - 1)


def _draw_csv_import_ui(layout, operator, role_props):
    """在文件选择对话框侧栏绘制CSV预览（选中列高亮+角色色标）、跳过首行开关与列号输入。

    role_props: (IntProperty属性名, 预览标记, 角色名, 色标图标名) 元组的元组；列号均为1基。
    """
    _refresh_csv_preview(operator.filepath)
    cache = _csv_preview_cache

    # 计算选中列(0基) -> [(标记, 图标), ...]（同一列可被多个角色选中；<=0 视为关闭）
    col_tags = {}
    for prop_name, tag, _role, icon in role_props:
        value = int(getattr(operator, prop_name, 1))
        if value <= 0:
            continue
        col_tags.setdefault(value - 1, []).append((tag, icon))

    box = layout.box()
    box.label(text="CSV 预览", icon='TEXT')

    if cache["error"]:
        err_box = box.box()
        err_box.label(text="读取失败：", icon='ERROR')
        err_box.label(text=cache["error"], icon='BLANK1')
    elif not cache["rows"]:
        box.label(text="（无内容）", icon='BLANK1')

    for row in cache["rows"]:
        row_layout = box.row(align=True)
        cells = row[:_CSV_PREVIEW_MAX_COLUMNS]
        if not cells:
            row_layout.label(text="（空行）", icon='BLANK1')
            continue
        for col_idx, cell in enumerate(cells):
            text = _truncate_csv_cell(str(cell))
            tags = col_tags.get(col_idx)
            if not tags:
                row_layout.label(text=text)
                continue
            # label() 返回 None，alert 必须设在容器布局上
            cell_col = row_layout.column(align=True)
            cell_col.alert = True
            marks = "".join(tag for tag, _icon in tags)
            cell_col.label(text=f"{text}〔{marks}〕", icon=tags[0][1])

    columns = cache["columns"]
    if columns > _CSV_PREVIEW_MAX_COLUMNS:
        box.label(text=f"+{columns - _CSV_PREVIEW_MAX_COLUMNS} 列", icon='INFO')

    box.prop(operator, "skip_first_row")
    box.label(text="列号从 1 开始；填 -1 表示关闭该列", icon='INFO')
    for prop_name, tag, role, icon in role_props:
        row = box.row(align=True)
        row.label(text=f"〔{tag}〕{role}", icon=icon)
        row.prop(operator, prop_name, text="")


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
                    for obj in armature_objs:
                        if bone_name not in obj.vertex_groups:
                            obj.vertex_groups.new(name=bone_name)
                        if target_name not in obj.vertex_groups:
                            obj.vertex_groups.new(name=target_name)
                        merge_vertex_groups(obj, bone_name, target_name)
                        if bone_name in obj.vertex_groups:
                            obj.vertex_groups.remove(obj.vertex_groups[bone_name])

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
            elif scene.vg_source_armature:
                scene.add_armature_object = scene.vg_source_armature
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


def auto_set_vg_armature_handler(scene, depsgraph):
    """进入姿态模式时自动设置 vg_source_armature 为活动骨架"""
    if scene.vg_source_armature is not None:
        return

    # 早退：本次 depsgraph 更新全部是无关物体（非骨架）的纯几何更新时，
    # 跳过全场景扫描，避免每次场景更新都做重活
    # 注：DepsgraphUpdate 只有 id / is_updated_geometry 等属性，没有 object
    def _skippable(upd):
        uid = upd.id
        return (isinstance(uid, bpy.types.Object)
                and uid.type != 'ARMATURE'
                and bool(getattr(upd, "is_updated_geometry", False)))

    updates = getattr(depsgraph, 'updates', None)
    if updates and all(_skippable(upd) for upd in updates):
        return

    for obj in scene.objects:
        if obj.type == 'ARMATURE' and obj.mode == 'POSE':
            scene.vg_source_armature = obj
            break


class P_VertexGroups(bpy.types.Panel):
    bl_idname = "X_PT_VertexGroups"
    bl_label = "骨骼与顶点组"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 10

    @classmethod
    def poll(cls, context):
        # 只有下拉列表选中“骨骼与顶点组”时才显示
        return getattr(context.scene, 'active_xbone_subpanel', '') == 'BoneVertexGroups'

    def draw(self, context):
        layout = self.layout
        col = layout.column(align=True)
        row = col.row(align=True)
        row.operator(BONE_OT_merge_to_parent.bl_idname, text="合并到父级", icon="BONE_DATA")
        row.operator(BONE_OT_merge_to_active.bl_idname, text="合并到活动", icon="BONE_DATA")

        box = layout.box()

        col = box.column(align=True)
        col.prop(context.scene, "vg_source_armature", text="", icon="ARMATURE_DATA")
        col.prop(context.scene, "vg_source_mesh", text="", icon="MESH_DATA")
        row = col.row(align=True)
        row.operator(VG_OT_merge_to_parent.bl_idname, text=VG_OT_merge_to_parent.bl_label, icon="GROUP_VERTEX")
        row.operator(VG_OT_merge_to_active.bl_idname, text=VG_OT_merge_to_active.bl_label, icon="GROUP_VERTEX")
        col.operator(VG_OT_delete_corresponding.bl_idname, text=VG_OT_delete_corresponding.bl_label, icon="TRASH")
        row = col.row(align=True)
        row.operator(O_NoVgDelBone.bl_idname, text=O_NoVgDelBone.bl_label, icon="BONE_DATA")
        row.operator(O_NoBoneDelVg.bl_idname, text=O_NoBoneDelVg.bl_label, icon="GROUP_VERTEX")
        row = col.row(align=True)
        row.operator(O_SelectWeightedBones.bl_idname, text=O_SelectWeightedBones.bl_label, icon="LINENUMBERS_ON")
        row.operator(O_SelectUnweightedBones.bl_idname, text=O_SelectUnweightedBones.bl_label, icon="LINENUMBERS_ON")

        box = layout.box()
        col = box.column(align=True)
        row = col.row(align=True)
        row.operator(O_AddArmatureModifier.bl_idname, text=O_AddArmatureModifier.bl_label, icon="ARMATURE_DATA")
        row.operator(O_ClearArmatureModifiers.bl_idname, text=O_ClearArmatureModifiers.bl_label, icon="TRASH")


        box = layout.box()
        
        box.operator(O_BonePosePrint.bl_idname, text=O_BonePosePrint.bl_label, icon='COPYDOWN')

        col = box.column(align=True)
        col.operator(O_BoneCSVSelect.bl_idname, text=O_BoneCSVSelect.bl_label, icon="PLAY")
        col.operator(O_BoneSimpleMapping.bl_idname, icon="PLAY")
        col.operator(O_BoneRenameMapping.bl_idname, icon="PLAY")



########################## Divider ##########################

classes = (
    O_NoVgDelBone,
    O_NoBoneDelVg,
    O_SelectWeightedBones,
    O_SelectUnweightedBones,
    BONE_OT_merge_to_parent,
    BONE_OT_merge_to_active,
    VG_OT_merge_to_parent,
    VG_OT_merge_to_active,
    VG_OT_delete_corresponding,
    O_BoneSimpleMapping,
    O_BoneRenameMapping,
    O_BoneCSVSelect,
    O_BonePosePrint,
    O_ClearArmatureModifiers,
    O_AddArmatureModifier,
    P_VertexGroups,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)

    bpy.types.Scene.vg_source_mesh = bpy.props.PointerProperty(type=bpy.types.Object, poll=has_mesh_poll)
    bpy.types.Scene.vg_source_armature = bpy.props.PointerProperty(type=bpy.types.Object, poll=has_armature_poll)
    bpy.types.Scene.add_armature_object = bpy.props.PointerProperty(type=bpy.types.Object, poll=has_armature_poll)

    bpy.app.handlers.depsgraph_update_post.append(auto_set_vg_armature_handler)

def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

    if auto_set_vg_armature_handler in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(auto_set_vg_armature_handler)

    del bpy.types.Scene.vg_source_mesh
    del bpy.types.Scene.vg_source_armature
    del bpy.types.Scene.add_armature_object