# type: ignore
import bpy
import bmesh
import numpy as np
import time
from mathutils import kdtree
from typing import Dict, Tuple, Set, List, Optional
from ..panel import panel_is_visible, panel_pin_sync


def _rename_vgs_safe(vgs: bpy.types.VertexGroups, renames: List[Tuple[str, str]]) -> Tuple[int, int]:
    """
    两阶段安全重命名顶点组，避免目标名冲突产生 .001 后缀。

    阶段1：把所有待改名顶点组（以及名字会阻碍目标名的保留组）改为唯一临时名；
    阶段2：再统一改回最终目标名。
    这样即使存在重命名循环（A→B 且 B→A），或目标名被某个未改名的保留组占用
    （例如空顶点组），也能在不触发 Blender 自动追加 .001 的情况下完成重命名：
    阻碍目标名的保留组会以“原名 + .001”的后缀让出目标名。

    返回 (renamed, skipped)：renamed 为找到并处理的组数，skipped 为未找到的组数。
    """
    renamed = 0
    skipped = 0
    to_rename: List[Tuple[bpy.types.VertexGroup, str]] = []
    target_names: Set[str] = set()

    for old, new in renames:
        vg = vgs.get(old)
        if vg is None:
            skipped += 1
            continue
        renamed += 1
        if old != new:
            to_rename.append((vg, new))
            target_names.add(new)

    if not to_rename:
        return renamed, skipped

    # 找出会阻碍阶段2的“保留组”：名字恰好是某个目标名，且自身不在待改名列表中
    renaming_names = {vg.name for vg, _ in to_rename}
    blockers = [
        vg for vg in vgs
        if vg.name in target_names and vg.name not in renaming_names
    ]

    # 阶段1：待改名组 + 阻碍组 -> 唯一临时名
    tmp_records: List[Tuple[bpy.types.VertexGroup, str]] = []
    used_tmp = {vg.name for vg in vgs}
    for vg, final_name in to_rename:
        tmp_name = f"__xqfa_tmp_{len(tmp_records)}__"
        while tmp_name in used_tmp:
            tmp_name += "_"
        used_tmp.add(tmp_name)
        vg.name = tmp_name
        tmp_records.append((vg, final_name))
    for vg in blockers:
        tmp_name = f"__xqfa_tmp_{len(tmp_records)}__"
        while tmp_name in used_tmp:
            tmp_name += "_"
        used_tmp.add(tmp_name)
        orig_name = vg.name
        vg.name = tmp_name
        # 阻碍组让出目标名：加 .001 后缀
        tmp_records.append((vg, orig_name + ".001"))

    # 阶段2：临时名 -> 最终目标名
    for vg, final_name in tmp_records:
        vg.name = final_name

    return renamed, skipped


class DATA_PT_vertex_group_tools(bpy.types.Panel):
    bl_label = "顶点组"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 10

    @classmethod
    def poll(cls, context):
        # 下拉列表选中“顶点组”，或该面板已被原生钉住时显示
        return panel_is_visible(cls, context, 'VertexGroups')

    def draw(self, context):
        panel_pin_sync(self, context)
        layout = self.layout

        col = layout.column(align=True)
        col.operator(O_VertexGroupsCleanZeroWeight.bl_idname, text=O_VertexGroupsCleanZeroWeight.bl_label, icon="GROUP_VERTEX")
        col.operator(O_VertexGroupsDelNoneSelected.bl_idname, text=O_VertexGroupsDelNoneSelected.bl_label, icon="GROUP_VERTEX")
        col.operator(O_VertexGroupsDelAllSelected.bl_idname, text=O_VertexGroupsDelAllSelected.bl_label, icon="GROUP_VERTEX")

        col = layout.column(align=True)
        col.operator(O_VertexGroupsRigidify.bl_idname, text=O_VertexGroupsRigidify.bl_label, icon="RIGID_BODY")

        col = layout.column(align=True)
        col.operator(O_VertexGroupsMatchRename.bl_idname, text=O_VertexGroupsMatchRename.bl_label, icon="SORTBYEXT")
        col.operator(O_VertexGroupsSortMatch.bl_idname, text=O_VertexGroupsSortMatch.bl_label, icon="SORTSIZE")

        self._draw_mappings(context)
        self._draw_weight_transfer(context)

    def _draw_weight_transfer(self, context):
        """集合自动匹配 + Robust Weight Transfer 权重传递"""
        props = getattr(context.scene, 'xqfa_weight_transfer', None)
        if props is None:
            return
        layout = self.layout
        layout.separator()
        box = layout.box()

        header = box.row(align=True)
        header.label(text="权重传递（Robust）", icon="MOD_VERTEX_WEIGHT")
        if len(props.results):
            header.operator(XQFA_OT_ClearWeightTransferResults.bl_idname, text="", icon="TRASH")

        # 集合选择 + 网格物体数量（与执行时的 all_objects 口径一致）
        col = box.column(align=True)
        for prop_name, label_text in (("source_collection", "源集合"), ("target_collection", "目标集合")):
            collection = getattr(props, prop_name)
            count = _wt_collection_mesh_count(collection)
            split = col.split(factor=0.35, align=True)
            left = split.column(align=True)
            left.label(text=f"{label_text} {count}" if collection else label_text)
            right = split.column(align=True)
            right.alert = bool(collection) and count == 0
            right.prop(props, prop_name, text="")

        if props.source_collection and props.source_collection == props.target_collection:
            warn = box.row()
            warn.alert = True
            warn.label(text="源集合与目标集合不能相同", icon="ERROR")

        robust_ready = hasattr(context.scene, "robust_weight_transfer_settings")
        if not robust_ready:
            warn = box.row()
            warn.alert = True
            warn.label(text="未检测到 Robust Weight Transfer 插件或依赖", icon="ERROR")
        else:
            row = box.row()
            row.scale_y = 1.4
            row.operator(
                XQFA_OT_MatchWeightTransfer.bl_idname,
                text=XQFA_OT_MatchWeightTransfer.bl_label,
                icon="MOD_VERTEX_WEIGHT",
            )

        if len(props.results):
            ok_count = sum(1 for item in props.results if item.success)
            summary = box.row(align=True)
            summary.label(
                text=f"匹配结果：成功 {ok_count} · 失败 {len(props.results) - ok_count}",
                icon="INFO",
            )
            box.template_list(
                "XQFA_UL_WeightTransferResults", "",
                props, "results",
                props, "active_result_index",
                item_dyntip_propname="message",
                rows=min(len(props.results), 5),
            )

    def _draw_mappings(self, context):
        scene = context.scene
        mappings = getattr(scene, 'xqfa_vertex_group_mappings', None)
        if mappings is None:
            return
        if len(mappings) == 0:
            return
        layout = self.layout
        layout.separator()
        box = layout.box()
        box.label(text="映射记录", icon="COLLAPSEMENU")
        for idx, item in enumerate(mappings):
            row = box.row(align=True)
            icon = "TRIA_DOWN" if item.expanded else "TRIA_RIGHT"
            row.prop(item, "expanded", icon=icon, icon_only=True, emboss=False)
            if not item.label:
                item.label = f"映射 {idx + 1}"
            row.prop(item, "label", text="")
            row.label(text=f"({len(item.pairs)}项)")
            row.separator(factor=1.0)
            op_lr = row.operator(O_VertexGroupMappingApply.bl_idname, text="", icon="FORWARD")
            op_lr.index = idx
            op_lr.direction = "LEFT_TO_RIGHT"
            op_rl = row.operator(O_VertexGroupMappingApply.bl_idname, text="", icon="BACK")
            op_rl.index = idx
            op_rl.direction = "RIGHT_TO_LEFT"
            op_l_order = row.operator(O_VertexGroupMappingReorder.bl_idname, text="", icon="EVENT_L")
            op_l_order.index = idx
            op_l_order.direction = "LEFT"
            op_r_order = row.operator(O_VertexGroupMappingReorder.bl_idname, text="", icon="EVENT_R")
            op_r_order.index = idx
            op_r_order.direction = "RIGHT"
            row.operator(O_VertexGroupMappingRemove.bl_idname, text="", icon="X").index = idx
            if item.expanded:
                box.template_list(
                    "VGPairList",
                    f"vg_pairs_{idx}",
                    item,
                    "pairs",
                    item,
                    "active_pair_index",
                    type='DEFAULT',
                )


class XqfaVertexGroupPairItem(bpy.types.PropertyGroup):
    left_name: bpy.props.StringProperty(name="左")
    right_name: bpy.props.StringProperty(name="右")
    similarity: bpy.props.StringProperty(name="相似度", default="")


class XqfaVertexGroupMappingItem(bpy.types.PropertyGroup):
    expanded: bpy.props.BoolProperty(name="展开", default=False)
    label: bpy.props.StringProperty(name="标题")
    pairs: bpy.props.CollectionProperty(type=XqfaVertexGroupPairItem)
    active_pair_index: bpy.props.IntProperty(default=0)


class VGPairList(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            row = layout.row(align=True)
            row.label(text=item.left_name)
            row.label(text="↔")
            row.label(text=item.right_name)
        elif self.layout_type in {'GRID'}:
            layout.alignment = 'CENTER'
            layout.label(text="")


class O_VertexGroupMappingRemove(bpy.types.Operator):
    bl_idname = "xqfa.vertex_group_mapping_remove"
    bl_label = "关闭映射"
    bl_description = "从列表中移除此映射记录"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty()

    def execute(self, context):
        scene = context.scene
        mappings = getattr(scene, 'xqfa_vertex_group_mappings', None)
        if mappings is None:
            return {'CANCELLED'}
        if self.index < 0 or self.index >= len(mappings):
            return {'CANCELLED'}
        mappings.remove(self.index)
        return {'FINISHED'}


def _rename_bones_safe(armature_obj: bpy.types.Object, renames: List[Tuple[str, str]]) -> Tuple[int, int]:
    """
    两阶段安全重命名骨架物体的骨骼（通过 pose.bones，可在对象模式下执行），
    逻辑与 _rename_vgs_safe 一致：先改为唯一临时名，再统一改为最终目标名，
    避免重命名循环或目标名被占用时产生 .001 后缀。

    返回 (renamed, skipped)：renamed 为找到并处理的骨骼数，skipped 为未找到的骨骼数。
    """
    renamed = 0
    skipped = 0
    pose_bones = armature_obj.pose.bones

    to_rename: List[Tuple[object, str]] = []
    target_names: Set[str] = set()

    for old, new in renames:
        pb = pose_bones.get(old)
        if pb is None:
            skipped += 1
            continue
        renamed += 1
        if old != new:
            to_rename.append((pb, new))
            target_names.add(new)

    if not to_rename:
        return renamed, skipped

    renaming_names = {pb.name for pb, _ in to_rename}
    blockers = [
        pb for pb in pose_bones
        if pb.name in target_names and pb.name not in renaming_names
    ]

    # 阶段1：待改名骨骼 + 阻碍骨骼 -> 唯一临时名
    tmp_records = []
    used_tmp = {pb.name for pb in pose_bones}
    for pb, final_name in to_rename:
        tmp_name = f"__xqfa_tmp_{len(tmp_records)}__"
        while tmp_name in used_tmp:
            tmp_name += "_"
        used_tmp.add(tmp_name)
        pb.name = tmp_name
        tmp_records.append((pb, final_name))
    for pb in blockers:
        tmp_name = f"__xqfa_tmp_{len(tmp_records)}__"
        while tmp_name in used_tmp:
            tmp_name += "_"
        used_tmp.add(tmp_name)
        orig_name = pb.name
        pb.name = tmp_name
        # 阻碍骨骼让出目标名：加 .001 后缀
        tmp_records.append((pb, orig_name + ".001"))

    # 阶段2：临时名 -> 最终目标名
    for pb, final_name in tmp_records:
        pb.name = final_name

    return renamed, skipped


class O_VertexGroupMappingApply(bpy.types.Operator):
    bl_idname = "xqfa.vertex_group_mapping_apply"
    bl_label = "应用映射"
    bl_description = "按映射关系重命名选中物体的顶点组（网格改顶点组，骨架改骨骼）"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty()
    direction: bpy.props.EnumProperty(
        name="方向",
        items=[
            ("LEFT_TO_RIGHT", "左→右", "用左物体的名称重命名右物体"),
            ("RIGHT_TO_LEFT", "右→左", "用右物体的原始名称重命名左物体"),
        ],
        default="LEFT_TO_RIGHT",
    )

    def execute(self, context):
        scene = context.scene
        mappings = getattr(scene, 'xqfa_vertex_group_mappings', None)
        if mappings is None or self.index < 0 or self.index >= len(mappings):
            return {'CANCELLED'}
        item = mappings[self.index]

        selected_objs = [o for o in context.selected_objects if o.type == 'MESH' and o.vertex_groups]
        selected_armatures = [o for o in context.selected_objects if o.type == 'ARMATURE' and o.pose and o.pose.bones]
        if not selected_objs and not selected_armatures:
            self.report({'ERROR'}, "请先选择有顶点组的网格物体或有骨骼的骨架物体")
            return {'CANCELLED'}

        if self.direction == "LEFT_TO_RIGHT":
            lookup = [(p.left_name, p.right_name) for p in item.pairs]
        else:
            lookup = [(p.right_name, p.left_name) for p in item.pairs]

        total_renamed = 0
        total_skipped = 0
        affected_objs = 0

        for obj in selected_objs:
            vgs = obj.vertex_groups
            obj_renamed, obj_skipped = _rename_vgs_safe(vgs, lookup)
            total_skipped += obj_skipped
            if obj_renamed > 0:
                total_renamed += obj_renamed
                affected_objs += 1

        for obj in selected_armatures:
            bone_renamed, bone_skipped = _rename_bones_safe(obj, lookup)
            total_skipped += bone_skipped
            if bone_renamed > 0:
                total_renamed += bone_renamed
                affected_objs += 1

        total_objs = len(selected_objs) + len(selected_armatures)
        self.report({'INFO'}, f"影响 {affected_objs}/{total_objs} 个物体：已重命名 {total_renamed} 项，跳过 {total_skipped} 项")
        return {'FINISHED'}


class O_VertexGroupMappingReorder(bpy.types.Operator):
    bl_idname = "xqfa.vertex_group_mapping_reorder"
    bl_label = "按映射顺序重排顶点组"
    bl_description = "按映射记录中左侧（或右侧）名称的顺序，重排活动物体顶点组（保留权重，缺失项放到末尾）"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty()
    direction: bpy.props.EnumProperty(
        name="顺序来源",
        items=[
            ("LEFT", "应用左侧顺序", "按映射中 left_name 的出现顺序排列"),
            ("RIGHT", "应用右侧顺序", "按映射中 right_name 的出现顺序排列"),
        ],
        default="LEFT",
    )

    def execute(self, context):
        scene = context.scene
        mappings = getattr(scene, 'xqfa_vertex_group_mappings', None)
        if mappings is None or self.index < 0 or self.index >= len(mappings):
            return {'CANCELLED'}

        item = mappings[self.index]
        if not item.pairs:
            self.report({'WARNING'}, "此映射记录为空")
            return {'CANCELLED'}

        target_objs = [o for o in context.selected_objects if o.type == 'MESH']
        if not target_objs:
            self.report({'ERROR'}, "请先选择网格物体")
            return {'CANCELLED'}

        desired_names = [p.left_name if self.direction == "LEFT" else p.right_name for p in item.pairs]

        total_matched = 0
        total_added = 0
        total_extra = 0
        for obj in target_objs:
            result = self._reorder_vertex_groups(obj, desired_names)
            total_matched += result['matched']
            total_added += result['added']
            total_extra += result['extra']

        self.report(
            {'INFO'},
            f"已在 {len(target_objs)} 个物体上调整顺序 (共 {total_matched} 匹配, {total_added} 新建空组, {total_extra} 保留到末尾)"
        )
        return {'FINISHED'}

    def _reorder_vertex_groups(self, target_obj: bpy.types.Object, desired_order: List[str]) -> Dict[str, any]:
        """按 desired_order 顺序重排顶点组（备份-清空-重建，未在 desired_order 中的组放到末尾）"""
        target_vgs = target_obj.vertex_groups
        mesh = target_obj.data

        weight_data: Dict[str, Dict[int, float]] = {}
        original_names = [vg.name for vg in target_vgs]

        for vert in mesh.vertices:
            for group in vert.groups:
                vg_name = original_names[group.group]
                if group.weight > 0:
                    if vg_name not in weight_data:
                        weight_data[vg_name] = {}
                    weight_data[vg_name][vert.index] = group.weight

        for i in range(len(target_vgs) - 1, -1, -1):
            target_vgs.remove(target_vgs[i])

        matched_count = 0
        added_count = 0
        used_names: Set[str] = set()

        for name in desired_order:
            if name in used_names:
                continue
            used_names.add(name)

            new_vg = target_vgs.new(name=name)
            if name in weight_data:
                vg_weights = weight_data.pop(name)
                for vert_index, weight in vg_weights.items():
                    new_vg.add([vert_index], weight, 'REPLACE')
                matched_count += 1
            else:
                added_count += 1

        extra_count = 0
        for extra_name in list(weight_data.keys()):
            if extra_name in used_names:
                extra_count += 1
                continue
            used_names.add(extra_name)
            new_vg = target_vgs.new(name=extra_name)
            vg_weights = weight_data.pop(extra_name)
            for vert_index, weight in vg_weights.items():
                new_vg.add([vert_index], weight, 'REPLACE')
            extra_count += 1

        return {
            'matched': matched_count,
            'added': added_count,
            'extra': extra_count,
            'original_total': len(original_names),
            'order_total': len(desired_order),
        }


class O_VertexGroupsDelAllSelected(bpy.types.Operator):
    bl_idname = "xqfa.vertex_groups_del_all_more"
    bl_label = "批量删除所有顶点组"
    bl_description = "删除选择物体的所有顶点组"
    bl_options = {'REGISTER', 'UNDO'}

    def invoke(self, context, event):
        wm = context.window_manager
        return wm.invoke_props_dialog(self, width=160)

    def execute(self, context):
        for obj in context.selected_objects:
            if obj.type == 'MESH':
                for group in obj.vertex_groups:
                    obj.vertex_groups.remove(group)
                obj.update_tag()
            else:
                print("不是网格对象")
        self.report({'INFO'}, "已删除选择物体的所有顶点组！")
        return {'FINISHED'}


class O_VertexGroupsCleanZeroWeight(bpy.types.Operator):
    """清理选中物体中顶点组的零权重"""
    bl_idname = "xqfa.vertex_groups_clean_zero_weight"
    bl_label = "批量清理零权重"
    bl_description = "对所有选中的网格物体清理顶点组中的零权重"
    bl_options = {'REGISTER', 'UNDO'}

    weight_limit: bpy.props.FloatProperty(
        name="权重阈值",
        description="低于此值的权重将被清理",
        default=0.01,
        min=0.0,
        max=1.0,
        step=0.01,
        precision=3,
    )

    @classmethod
    def poll(cls, context):
        return context.selected_objects is not None and any(obj.type == 'MESH' for obj in context.selected_objects)

    def invoke(self, context, event):
        wm = context.window_manager
        return wm.invoke_props_dialog(self, width=200)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "weight_limit")

    def execute(self, context):
        cleaned_count = 0
        for obj in context.selected_objects:
            if obj.type != 'MESH' or not obj.vertex_groups:
                continue
            bpy.ops.object.select_all(action='DESELECT')
            obj.select_set(True)
            context.view_layer.objects.active = obj
            bpy.ops.object.vertex_group_clean(group_select_mode='ALL', limit=self.weight_limit)
            cleaned_count += 1

        if cleaned_count > 0:
            self.report({'INFO'}, f"已清理 {cleaned_count} 个物体的零权重")
        else:
            self.report({'INFO'}, "未找到需要清理的物体")
        return {'FINISHED'}


class O_VertexGroupsDelNoneSelected(bpy.types.Operator):
    bl_idname = "xqfa.vertex_groups_del_none_more"
    bl_label = "批量删除空顶点组"
    bl_description = "删除选择物体中没有顶点的顶点组"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        total_removed = 0
        removed_names = []

        # 统计所有选中网格的顶点总数，用一条进度条覆盖全部物体
        mesh_objs = [obj for obj in context.selected_objects if obj and obj.type == 'MESH']
        total_verts = sum(len(obj.data.vertices) for obj in mesh_objs)

        wm = context.window_manager
        wm.progress_begin(0, max(total_verts, 1))
        done = 0
        try:
            for obj in mesh_objs:
                vertex_groups = obj.vertex_groups
                mesh = obj.data

                vertex_group_info = {}
                for group in vertex_groups:
                    vertex_group_info[group.name] = []

                for vertex in mesh.vertices:
                    for group in vertex.groups:
                        group_index = group.group
                        group_name = vertex_groups[group_index].name
                        weight = group.weight
                        vertex_group_info[group_name].append((vertex.index, weight))
                    done += 1
                    if done % 1024 == 0:
                        wm.progress_update(done)

                for group_name, vertex_info in vertex_group_info.items():
                    if not vertex_info:
                        obj.vertex_groups.remove(obj.vertex_groups[group_name])
                        removed_names.append(f"[{obj.name}] {group_name}")
                        total_removed += 1
        finally:
            wm.progress_end()

        if total_removed > 0:
            detail = "; ".join(removed_names)
            self.report({'INFO'}, f"已删除 {total_removed} 个无权重顶点组: {detail}")
        else:
            self.report({'INFO'}, "未找到需要删除的无权重顶点组")
        return {'FINISHED'}


# ----------------------------------------------------------------
# 刚体化：把选中顶点的权重全部替换为活动顶点的权重
# ----------------------------------------------------------------
class O_VertexGroupsRigidify(bpy.types.Operator):
    """将选中顶点的权重全部设置为与活动顶点一致"""
    bl_idname = "xqfa.vertex_groups_rigidify"
    bl_label = "刚体化"
    bl_description = "编辑模式下，把选中顶点的权重全部替换为活动顶点的权重\n活动顶点没有的顶点组会被清除，使这些顶点与活动顶点完全一致"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        if (context.mode != 'EDIT_MESH' or
                context.active_object is None or
                context.active_object.type != 'MESH'):
            cls.poll_message_set("需在网格物体的编辑模式下使用")
            return False
        return True

    def execute(self, context):
        obj = context.active_object
        mesh = obj.data
        bm = bmesh.from_edit_mesh(mesh)
        bm.verts.ensure_lookup_table()

        # 编辑模式下的活动顶点只能从选择历史里取（点选/框选的最后一个元素）
        active_vert = bm.select_history.active
        if not isinstance(active_vert, bmesh.types.BMVert) or not active_vert.select:
            self.report({'WARNING'}, "没有活动顶点：请先在顶点选择模式下点选或框选出一个顶点")
            return {'CANCELLED'}

        deform_layer = bm.verts.layers.deform.active
        if deform_layer is None:
            self.report({'WARNING'}, "活动物体没有任何顶点组权重")
            return {'CANCELLED'}

        active_weights = {group_index: weight
                          for group_index, weight in active_vert[deform_layer].items()
                          if weight > 0.0}

        changed = 0
        for vert in bm.verts:
            if not vert.select or vert is active_vert:
                continue
            deform = vert[deform_layer]
            # 先清空再写入，保证结果与活动顶点完全一致（多余的顶点组被去掉）
            deform.clear()
            for group_index, weight in active_weights.items():
                deform[group_index] = weight
            changed += 1

        bmesh.update_edit_mesh(mesh)
        self.report({'INFO'}, f"已将 {changed} 个选中顶点的权重刚体化为活动顶点权重")
        return {'FINISHED'}


# ----------------------------------------------------------------
# 3. 匹配重命名操作 (Match Rename Operator) - 💥 优化
# ----------------------------------------------------------------
class O_VertexGroupsMatchRename(bpy.types.Operator):
    """选择物体的顶点组名称-->活动物体的顶点组名称，按顶点平均位置匹配"""
    bl_idname = "xqfa.vertex_groups_match_rename"
    bl_label = "顶点组名称匹配重命名"
    bl_options = {'REGISTER', 'UNDO'}

    similarity_threshold: bpy.props.FloatProperty(
        name="相似度",
        description="匹配顶点组时的最小相似度(0-1)",
        default=0.94,
        min=0.9,
        max=1.0,
        step=0.01,
        precision=3
    )

    mapping_name: bpy.props.StringProperty(
        name="映射名称",
        description="存储映射记录时使用的标签名称",
        default=""
    )

    def invoke(self, context, event):
        wm = context.window_manager
        return wm.invoke_props_dialog(self, width=200)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "similarity_threshold")

    def execute(self, context: bpy.types.Context) -> Set[str]:
        """主执行函数"""
        start_time = time.time()

        try:
            obj_a, obj_b = self._validate_input(context)

            centers_a = self._get_vertex_group_centers(obj_a)
            centers_b = self._get_vertex_group_centers(obj_b)

            if not centers_a:
                raise Exception(f"源物体 ({obj_a.name}) 没有非空顶点组")
            if not centers_b:
                raise Exception(f"目标物体 ({obj_b.name}) 没有非空顶点组")

            result = self._rename_matching_vertex_groups(obj_a, obj_b, centers_a, centers_b)

            self._print_detailed_results(obj_a, obj_b, result)

            self._store_mapping(context, result)

            elapsed_time = time.time() - start_time
            time_msg = f"总耗时: {elapsed_time:.4f}秒"

            if result['renamed_count'] > 0:
                self.report({'INFO'}, f"成功匹配重命名 {result['renamed_count']} 个顶点组 ({time_msg})")
            else:
                self.report({'WARNING'}, f"没有找到匹配的顶点组 ({time_msg})")

            return {'FINISHED'}

        except Exception as e:
            elapsed_time = time.time() - start_time
            self.report({'ERROR'}, f"{str(e)} (耗时: {elapsed_time:.4f}秒)")
            return {'CANCELLED'}

    def _store_mapping(self, context, result):
        scene = context.scene
        if not hasattr(scene, 'xqfa_vertex_group_mappings'):
            return
        mappings = scene.xqfa_vertex_group_mappings
        item = mappings.add()
        item.label = self.mapping_name if self.mapping_name else f"映射 {len(mappings)}"
        item.expanded = False
        pair_items = result.get('pair_items', [])
        for left_name, right_name, similarity in pair_items:
            p = item.pairs.add()
            p.left_name = left_name
            p.right_name = right_name
            p.similarity = similarity
    
    def _validate_input(self, context: bpy.types.Context) -> Tuple[bpy.types.Object, bpy.types.Object]:
        """验证输入并返回两个网格物体"""
        selected_objs = context.selected_objects
        active_obj = context.active_object
        
        # 验证选择数量
        if len(selected_objs) != 2:
            raise ValueError("请选择2个网格物体")
            
        # 验证活动物体
        if active_obj not in selected_objs:
            raise ValueError("活动物体必须是选中的物体之一")
            
        # 获取两个物体
        # A物体: 源（提供名称的）
        # B物体: 目标（被重命名的，活动物体）
        obj_b = active_obj
        obj_a = next(obj for obj in selected_objs if obj != active_obj)
        
        # 验证物体类型
        if obj_a.type != 'MESH' or obj_b.type != 'MESH':
            raise ValueError("两个物体都必须是网格类型")
            
        # 验证模式 (重要：需要对象模式才能获取正确的矩阵和数据)
        if context.mode != 'OBJECT':
             raise ValueError("请切换到对象模式 (Object Mode) 以确保计算准确性")
            
        return obj_a, obj_b
    
    def _get_vertex_group_centers(self, obj: bpy.types.Object) -> Dict[str, np.ndarray]:
        """
        优化：向量化获取每个顶点组的中心位置（平均位置）。
        1. 获取所有顶点的全局坐标 (co * matrix_world)
        2. 获取所有顶点的所有顶点组权重（Blender API 相对高效的方式）
        3. 利用 NumPy 广播和求和计算加权平均中心点。
        """
        centers: Dict[str, np.ndarray] = {}
        mesh = obj.data
        
        if not obj.vertex_groups:
            return centers

        # 1. 获取所有顶点的全局坐标
        num_verts = len(mesh.vertices)
        verts_co = np.zeros((num_verts, 3))
        mesh.vertices.foreach_get('co', verts_co.ravel())
        
        matrix = np.array(obj.matrix_world)
        # 将局部坐标转换为全局坐标：V_global = V_local @ R.T + T
        global_verts = verts_co @ matrix[:3, :3].T + matrix[:3, 3]

        # 2. 获取所有顶点组的名称和索引映射
        vg_names = [vg.name for vg in obj.vertex_groups]
        vg_map = {name: i for i, name in enumerate(vg_names)}
        
        # 3. 获取所有顶点组的权重。
        # 使用 bmesh 或 foreach_get 无法直接高效获取所有顶点的所有权重。
        # 仍需遍历顶点，但可以批量处理，原始方法已是常见高效做法。
        # 为了进一步优化，我们直接从 Blender 的权重 API 获取并转换为 NumPy 矩阵。
        
        # 创建一个 Num_Verts x Num_Groups 的稀疏矩阵来存储权重 (如果大部分权重为0)
        # 但为了简单和通用性，我们先用一个稠密列表/字典来处理非零权重
        
        # 存储每个顶点组的 (总加权位置, 总权重)
        vg_data: Dict[str, Tuple[np.ndarray, float]] = {name: (np.zeros(3), 0.0) for name in vg_names}
        
        # 遍历所有顶点及其权重，计算加权和
        for i, vertex in enumerate(mesh.vertices):
            co = global_verts[i]
            for group in vertex.groups:
                group_index = group.group
                weight = group.weight
                
                if weight > 0:
                    group_name = obj.vertex_groups[group_index].name
                    
                    # 使用 NumPy 数组进行加法
                    current_sum, current_weight = vg_data[group_name]
                    vg_data[group_name] = (current_sum + co * weight, current_weight + weight)

        # 4. 计算平均中心点
        for name, (weighted_sum, total_weight) in vg_data.items():
            if total_weight > 0:
                # 平均位置 = 总加权位置 / 总权重
                centers[name] = weighted_sum / total_weight
                
        return centers

    def _calculate_similarity_vectorized(self, centers_a: Dict[str, np.ndarray], centers_b: Dict[str, np.ndarray], threshold: float) -> Tuple[List[Tuple[str, Optional[str], str]], int, int]:
        """
        优化: 向量化计算相似度矩阵并寻找最佳匹配。
        A: 源 (名称来源)
        B: 目标 (被重命名)
        """
        # 1. 准备数据：转换为 NumPy 数组
        a_names = list(centers_a.keys())
        b_names = list(centers_b.keys())
        a_centers = np.array(list(centers_a.values())) # N_a x 3
        b_centers = np.array(list(centers_b.values())) # N_b x 3
        
        if a_centers.size == 0 or b_centers.size == 0:
             return [], 0, 0
        
        # 2. 向量化计算所有距离 (欧几里得距离)
        # 使用 NumPy 广播计算距离：Distance Matrix M (N_b x N_a)
        # M[i, j] = ||b_centers[i] - a_centers[j]||
        
        # b_centers (N_b x 3)
        # a_centers (N_a x 3)
        
        # (b_i - a_j)^2 = b_i^2 - 2*b_i*a_j + a_j^2
        b_sq = np.sum(b_centers**2, axis=1, keepdims=True)  # N_b x 1
        a_sq = np.sum(a_centers**2, axis=1, keepdims=True).T # 1 x N_a
        
        # 2 * b_i * a_j
        b_dot_a = b_centers @ a_centers.T # N_b x N_a
        
        # 距离的平方
        dist_sq = b_sq - 2 * b_dot_a + a_sq
        # 避免浮点误差导致的微小负数
        dist_sq = np.maximum(dist_sq, 0)
        distances = np.sqrt(dist_sq) # N_b x N_a
        
        # 3. 将距离转换为相似度 (相似度 = 1 / (1 + 距离))
        similarity_matrix = 1.0 / (1.0 + distances) # N_b x N_a
        
        # 4. 寻找最佳匹配（贪婪匹配）
        renamed_count = 0
        matched_a_indices: Set[int] = set() # 已匹配的 A 组的索引
        matches: List[Tuple[str, Optional[str], str]] = []

        # 遍历 B 组 (目标组)
        for i, b_name in enumerate(b_names):
            best_match_index = -1
            best_similarity = 0.0
            
            # 获取 B 组 i 与所有 A 组的相似度行向量
            sim_row = similarity_matrix[i, :]

            # 寻找满足阈值的最佳匹配 A 组
            for j, a_name in enumerate(a_names):
                if j in matched_a_indices:
                    continue # 跳过已匹配的 A 组
                    
                similarity = sim_row[j]
                
                if similarity > best_similarity and similarity >= threshold:
                    best_similarity = similarity
                    best_match_index = j
            
            # 记录结果
            if best_match_index != -1:
                a_name = a_names[best_match_index]
                matched_a_indices.add(best_match_index) # 标记 A 组已使用
                renamed_count += 1
                matches.append((b_name, a_name, f"{best_similarity:.3f}"))
            else:
                matches.append((b_name, None, "no match"))
        
        return matches, len(a_names), len(b_names)

    def _rename_matching_vertex_groups(self,
                                     obj_a: bpy.types.Object,
                                     obj_b: bpy.types.Object,
                                     centers_a: Dict[str, np.ndarray],
                                     centers_b: Dict[str, np.ndarray]) -> Dict[str, any]:
        """匹配并重命名顶点组 (使用向量化匹配)"""

        matches, total_a, total_b = self._calculate_similarity_vectorized(
            centers_a,
            centers_b,
            self.similarity_threshold
        )

        match_lookup: Dict[str, Tuple[Optional[str], str]] = {b_name: (a_name, sim) for b_name, a_name, sim in matches}

        original_vg_names = [vg.name for vg in obj_b.vertex_groups]
        renamed_count = 0
        pair_items: List[Tuple[str, str, str]] = []

        # 先收集所有重命名计划，再统一两阶段安全执行，避免重名冲突产生 .001
        rename_plan: List[Tuple[str, str]] = []
        for orig_name in original_vg_names:
            match_info = match_lookup.get(orig_name, (None, "-"))
            a_name, similarity_str = match_info
            if a_name:
                rename_plan.append((orig_name, a_name))
                pair_items.append((orig_name, a_name, similarity_str))
                renamed_count += 1
            else:
                pair_items.append((orig_name, orig_name, similarity_str))

        _rename_vgs_safe(obj_b.vertex_groups, rename_plan)

        return {
            'renamed_count': renamed_count,
            'matches': matches,
            'pair_items': pair_items,
            'total_a': total_a,
            'total_b': total_b
        }
    
    def _print_detailed_results(self,
                              obj_a: bpy.types.Object,
                              obj_b: bpy.types.Object,
                              result: Dict[str, any]) -> None:
        """打印详细结果到控制台"""
        header = f"顶点组匹配与重命名详细结果 (源A: {obj_a.name}, 目标B: {obj_b.name})"
        separator = "=" * len(header)

        print(f"\n{separator}")
        print(header)
        print(separator)
        print(f"相似度阈值: {self.similarity_threshold:.3f}")
        print(f"{'B物体原始名称':<30} {'重命名为':<30} {'相似度':<20}")
        print("-" * 80)

        matched = 0
        unmatched = 0

        for left_name, right_name, similarity_str in result['pair_items']:
            if left_name != right_name:
                matched += 1
                print(f"{left_name:<30} → {right_name:<30} {similarity_str:<20}")
            else:
                unmatched += 1
                print(f"{left_name:<30} → {'保留原名称':<30} {similarity_str:<20}")

        print(separator)
        print("总结:")
        print(f"  源A物体非空顶点组数量: {result['total_a']}")
        print(f"  目标B物体非空顶点组数量: {result['total_b']}")
        print(f"  匹配数量: {matched}")
        print(f"  未匹配数量: {unmatched}")
        print(f"  总重命名数量: {result['renamed_count']}")
        print(separator)


class O_VertexGroupsSortMatch(bpy.types.Operator):
    """活动物体的顶点组顺序-->选择物体的顶点组顺序"""
    bl_idname = "xqfa.vertex_groups_sort_match"
    bl_label = "顶点组顺序复制到选定项"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        start_time = time.time()  # 记录开始时间

        try:
            selected_objs = context.selected_objects
            active_obj = context.active_object

            # 验证选择
            if active_obj is None or active_obj not in selected_objs:
                raise ValueError("请确保活动物体在选中物体中")

            if len(selected_objs) < 2:
                raise ValueError("请至少选择2个网格物体")

            source_obj = active_obj
            target_objs = [obj for obj in selected_objs if obj != active_obj]

            if source_obj.type != 'MESH':
                raise ValueError("活动物体必须是网格类型")

            non_mesh = [obj.name for obj in target_objs if obj.type != 'MESH']
            if non_mesh:
                raise ValueError(f"以下目标物体不是网格类型: {', '.join(non_mesh)}")

            # 确保处于对象模式以操作顶点组
            if context.mode != 'OBJECT':
                 raise ValueError("请切换到对象模式 (Object Mode)")

            # 对每个目标物体执行排序
            total_matched = 0
            total_added = 0
            for target_obj in target_objs:
                result = self._sort_vertex_groups_optimized(target_obj, source_obj)
                total_matched += result['matched']
                total_added += result['added']
                self._print_detailed_results(source_obj, target_obj, result)

            # 计算总耗时
            elapsed_time = time.time() - start_time
            time_msg = f"总耗时: {elapsed_time:.4f}秒"

            self.report({'INFO'},
                       f"排序完成: {len(target_objs)}个目标物体, 匹配 {total_matched}个, 新建 {total_added}个 ({time_msg})")

            return {'FINISHED'}

        except Exception as e:
            elapsed_time = time.time() - start_time
            self.report({'ERROR'}, f"{str(e)} (耗时: {elapsed_time:.4f}秒)")
            return {'CANCELLED'}
    
    def _sort_vertex_groups_optimized(self, target_obj: bpy.types.Object, source_obj: bpy.types.Object) -> Dict[str, any]:
        """
        优化后的顶点组排序算法。
        1. 备份目标物体的所有权重数据。
        2. 清空目标物体的所有顶点组。
        3. 按照源物体的顺序，重建顶点组并恢复权重。
        """
        
        target_vgs = target_obj.vertex_groups
        source_vgs = source_obj.vertex_groups
        
        # 1. 备份目标物体的权重数据
        weight_data: Dict[str, Dict[int, float]] = {}
        original_vg_names = [vg.name for vg in target_vgs]
        
        mesh = target_obj.data
        
        # 遍历所有顶点，收集它们的权重
        for vert in mesh.vertices:
            for group in vert.groups:
                vg_name = original_vg_names[group.group]
                if group.weight > 0:
                    if vg_name not in weight_data:
                        weight_data[vg_name] = {}
                    # 存储 (顶点索引: 权重)
                    weight_data[vg_name][vert.index] = group.weight

        # 2. 清空目标物体的所有顶点组
        for i in range(len(target_vgs) - 1, -1, -1):
            target_vgs.remove(target_vgs[i])
            
        final_list: List[Tuple[str, str]] = [] # (最终名称, 状态)
        matched_count = 0
        added_count = 0
        
        # 3. 按照源物体的顺序，重建顶点组
        for desired_index, src_vg in enumerate(source_vgs):
            new_vg = target_vgs.new(name=src_vg.name)
            
            # 恢复权重（如果备份数据中存在）
            if src_vg.name in weight_data:
                vg_weights = weight_data.pop(src_vg.name)
                
                # 批量设置权重
                for vert_index, weight in vg_weights.items():
                    new_vg.add([vert_index], weight, 'REPLACE')
                
                matched_count += 1
                final_list.append((src_vg.name, '已匹配/移动'))
            else:
                added_count += 1
                final_list.append((src_vg.name, '新建空组'))
                
        # 4. 处理多余的顶点组
        extra_count = 0
        for extra_name, vg_weights in weight_data.items():
            new_vg = target_vgs.new(name=extra_name)
            
            # 恢复权重
            for vert_index, weight in vg_weights.items():
                new_vg.add([vert_index], weight, 'REPLACE')
            
            extra_count += 1
            final_list.append((extra_name, '多余/保留'))
            
        return {
            'matched': matched_count,
            'added': added_count,
            'extra': extra_count,
            'original_total': len(original_vg_names),
            'source_total': len(source_vgs),
            'final_list': final_list
        }

    def _print_detailed_results(self, 
                              source_obj: bpy.types.Object, 
                              target_obj: bpy.types.Object, 
                              result: Dict[str, any]) -> None:
        """打印详细结果到控制台"""
        header = f"顶点组排序详细结果 (源A: {source_obj.name}, 目标B: {target_obj.name})"
        separator = "=" * len(header)
        
        print(f"\n{separator}")
        print(header)
        print(separator)
        print(f"{'序号':<5} {'顶点组名称':<30} {'操作状态':<20}")
        print("-" * 55)
        
        # 打印排序后的最终列表
        for i, (name, status) in enumerate(result['final_list']):
            print(f"{i+1:<5} {name:<30} {status:<20}")

        
        print(separator)
        print("总结:")
        print(f"  源A物体顶点组数量: {result['source_total']}")
        print(f"  目标B物体原始数量: {result['original_total']}")
        print("-" * 15)
        print(f"  已匹配并移动数量: {result['matched']}")
        print(f"  新建空组数量: {result['added']}")
        print(f"  多余并保留数量: {result['extra']}")
        print(f"  最终顶点组总数: {len(result['final_list'])}")
        print(separator)



# ---------------------------------------------------------------------------
# 集合自动匹配 + Robust Weight Transfer 权重传递
#
# 匹配算法：对目标物体的世界空间采样顶点，计算其到每个源物体网格的最近距离
# （KDTree），以"平均最近距离 / 目标包围盒对角线"作为贴近程度，再乘尺寸差异
# 惩罚项，分数最小者为最佳匹配：
#
#     score = 平均最近距离 / 目标对角线 * (1 + |源对角线 / 目标对角线 - 1|)
#
# 纯表面距离可区分位置相近的不同部件；尺寸惩罚项可避免把"贴在目标附近的小
# 零件"误判为整体部件。
# ---------------------------------------------------------------------------

_WT_SAMPLE_LIMIT = 1200         # 每个目标物体用于打分的采样顶点上限
_WT_SOURCE_POINT_LIMIT = 60000  # 源物体建 KDTree 的采样顶点上限


class XQFAWeightTransferResultItem(bpy.types.PropertyGroup):
    target_name: bpy.props.StringProperty(name="目标")
    source_name: bpy.props.StringProperty(name="源")
    message: bpy.props.StringProperty(name="说明")
    success: bpy.props.BoolProperty(name="成功", default=False)


class XQFAWeightTransferSettings(bpy.types.PropertyGroup):
    source_collection: bpy.props.PointerProperty(
        name="源集合",
        description="提供权重的物体所在的集合",
        type=bpy.types.Collection,
    )
    target_collection: bpy.props.PointerProperty(
        name="目标集合",
        description="接收权重的物体所在的集合，每个物体会自动匹配源集合中最贴近的物体",
        type=bpy.types.Collection,
    )
    results: bpy.props.CollectionProperty(type=XQFAWeightTransferResultItem)
    active_result_index: bpy.props.IntProperty(default=0)


class XQFA_UL_WeightTransferResults(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        if self.layout_type not in {'DEFAULT', 'COMPACT'}:
            return
        row = layout.row(align=True)
        row.label(
            text=item.target_name,
            icon="CHECKMARK" if item.success else "CANCEL",
        )
        right = row.row(align=True)
        right.alignment = 'RIGHT'
        right.label(text=item.source_name if item.success else item.message)


class XQFA_OT_ClearWeightTransferResults(bpy.types.Operator):
    bl_idname = "xqfa.clear_weight_transfer_results"
    bl_label = "清空匹配结果"
    bl_description = "清空上一次权重传递的匹配结果"
    bl_options = {'REGISTER'}

    def execute(self, context):
        props = getattr(context.scene, 'xqfa_weight_transfer', None)
        if props is None:
            return {'CANCELLED'}
        props.results.clear()
        return {'FINISHED'}


def _wt_collection_mesh_count(collection) -> int:
    if collection is None:
        return 0
    return sum(1 for obj in collection.all_objects if obj.type == 'MESH')


def _wt_world_points(obj, depsgraph, limit):
    """返回物体在评估后网格上的世界坐标采样点，以及包围盒对角线长度。"""
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = eval_obj.data
    total = len(mesh.vertices)
    if total == 0:
        return [], 0.0
    step = max(1, total // limit)
    mat = eval_obj.matrix_world
    points = [mat @ mesh.vertices[i].co for i in range(0, total, step)]
    diag = max(eval_obj.dimensions.length, 1e-6)
    return points, diag


def _wt_build_kdtree(points):
    tree = kdtree.KDTree(len(points))
    for i, co in enumerate(points):
        tree.insert(co, i)
    tree.balance()
    return tree


def _wt_closest_score(target_points, target_diag, tree, source_diag):
    total = 0.0
    for co in target_points:
        total += tree.find(co)[2]
    rel_distance = (total / len(target_points)) / target_diag
    size_penalty = abs(source_diag / target_diag - 1.0)
    return rel_distance * (1.0 + size_penalty)


def _wt_select_only(context, obj):
    for other in context.view_layer.objects:
        if other.select_get():
            other.select_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj


def _wt_source_hint(robust_settings, source):
    """Robust 默认按变形骨骼组传递，源物体必须有一个有效的骨架修改器。"""
    if robust_settings.group_selection != 'DEFORM_POSE_BONES':
        return None
    armature_mods = [mod for mod in source.modifiers if mod.type == 'ARMATURE']
    if len(armature_mods) != 1:
        return "源物体需要且仅需要一个骨架修改器（Robust 默认只传递变形骨骼组）"
    if not armature_mods[0].object:
        return "源物体的骨架修改器未指定骨架"
    return None


def _wt_record_result(props, target_name, source_name, message, success) -> str:
    """记录单条匹配结果，返回用于控制台输出的整行文本。"""
    item = props.results.add()
    item.target_name = target_name
    item.source_name = source_name
    item.message = message
    item.success = success
    if success:
        return f"{target_name}  ←  {source_name}"
    if source_name:
        return f"{target_name}  ×  {source_name}：{message}"
    return f"{target_name}  ×  {message}"


class XQFA_OT_MatchWeightTransfer(bpy.types.Operator):
    bl_idname = "xqfa.match_weight_transfer"
    bl_label = "匹配并传递权重"
    bl_description = "为每个目标集合物体匹配源集合中最贴近的物体，并使用 Robust Weight Transfer 的默认设置传递权重"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        props = getattr(context.scene, "xqfa_weight_transfer", None)
        return bool(props and props.source_collection and props.target_collection)

    def execute(self, context):
        scene = context.scene
        props = scene.xqfa_weight_transfer

        if props.source_collection == props.target_collection:
            self.report({'ERROR'}, "源集合与目标集合不能相同")
            return {'CANCELLED'}

        if not hasattr(scene, "robust_weight_transfer_settings"):
            self.report({'ERROR'}, "未检测到 Robust Weight Transfer（插件未启用或依赖未安装）")
            return {'CANCELLED'}

        if context.mode != 'OBJECT':
            try:
                bpy.ops.object.mode_set(mode='OBJECT')
            except RuntimeError:
                self.report({'ERROR'}, "请先切换到物体模式")
                return {'CANCELLED'}

        sources = [obj for obj in props.source_collection.all_objects if obj.type == 'MESH']
        targets = [obj for obj in props.target_collection.all_objects if obj.type == 'MESH']
        if not sources or not targets:
            self.report({'ERROR'}, "源集合或目标集合中没有网格物体")
            return {'CANCELLED'}

        depsgraph = context.evaluated_depsgraph_get()
        source_entries = []
        for obj in sources:
            points, diag = _wt_world_points(obj, depsgraph, _WT_SOURCE_POINT_LIMIT)
            if points:
                source_entries.append((obj, _wt_build_kdtree(points), diag))
        if not source_entries:
            self.report({'ERROR'}, "源集合中没有可用的网格数据")
            return {'CANCELLED'}

        robust = scene.robust_weight_transfer_settings
        # 每次只把当前目标物体作为活动物体传递，其余设置保持 Robust 默认值
        robust.apply_to_selected = False

        view_layer_objects = context.view_layer.objects
        props.results.clear()
        result_lines = []
        ok_count = 0
        fail_count = 0

        for target in targets:
            if target.name not in view_layer_objects:
                fail_count += 1
                result_lines.append(_wt_record_result(props, target.name, "", "不在当前视图层", False))
                continue
            if target.hide_get():
                fail_count += 1
                result_lines.append(_wt_record_result(props, target.name, "", "物体已隐藏", False))
                continue

            target_points, target_diag = _wt_world_points(target, depsgraph, _WT_SAMPLE_LIMIT)
            if not target_points:
                fail_count += 1
                result_lines.append(_wt_record_result(props, target.name, "", "没有顶点", False))
                continue

            best_obj = None
            best_score = float("inf")
            for source_obj, tree, source_diag in source_entries:
                if source_obj is target:
                    continue
                score = _wt_closest_score(target_points, target_diag, tree, source_diag)
                if score < best_score:
                    best_obj = source_obj
                    best_score = score
            if best_obj is None:
                fail_count += 1
                result_lines.append(_wt_record_result(props, target.name, "", "无可匹配的源物体", False))
                continue

            hint = _wt_source_hint(robust, best_obj)
            if hint:
                fail_count += 1
                result_lines.append(_wt_record_result(props, target.name, best_obj.name, hint, False))
                continue

            robust.source_object = best_obj
            _wt_select_only(context, target)
            try:
                status = bpy.ops.object.skin_weight_transfer()
            except RuntimeError as ex:
                fail_count += 1
                result_lines.append(_wt_record_result(props, target.name, best_obj.name, str(ex), False))
                continue

            if 'FINISHED' in status:
                ok_count += 1
                result_lines.append(_wt_record_result(props, target.name, best_obj.name, "", True))
            else:
                fail_count += 1
                result_lines.append(_wt_record_result(props, target.name, best_obj.name, "传递被取消", False))

        print("[XQFA 权重传递]\n" + "\n".join(result_lines))
        self.report({'INFO'}, f"权重传递结束：成功 {ok_count} 个，失败 {fail_count} 个")
        return {'FINISHED'} if ok_count else {'CANCELLED'}


classes = (
    DATA_PT_vertex_group_tools,
    XQFAWeightTransferResultItem,
    XQFAWeightTransferSettings,
    XQFA_UL_WeightTransferResults,
    XQFA_OT_ClearWeightTransferResults,
    XQFA_OT_MatchWeightTransfer,
    XqfaVertexGroupPairItem,
    XqfaVertexGroupMappingItem,
    VGPairList,
    O_VertexGroupMappingRemove,
    O_VertexGroupMappingApply,
    O_VertexGroupMappingReorder,
    O_VertexGroupsDelAllSelected,
    O_VertexGroupsCleanZeroWeight,
    O_VertexGroupsDelNoneSelected,
    O_VertexGroupsRigidify,
    O_VertexGroupsMatchRename,
    O_VertexGroupsSortMatch,
)

def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.xqfa_vertex_group_mappings = bpy.props.CollectionProperty(type=XqfaVertexGroupMappingItem)
    bpy.types.Scene.xqfa_weight_transfer = bpy.props.PointerProperty(type=XQFAWeightTransferSettings)

def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    if hasattr(bpy.types.Scene, 'xqfa_vertex_group_mappings'):
        del bpy.types.Scene.xqfa_vertex_group_mappings
    if hasattr(bpy.types.Scene, 'xqfa_weight_transfer'):
        del bpy.types.Scene.xqfa_weight_transfer
