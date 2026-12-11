# type: ignore
import bpy
import numpy as np
import time
from dataclasses import dataclass
from typing import Dict, Tuple, Set, List, Optional
from bpy.props import IntProperty, FloatProperty, PointerProperty
from bpy_extras.io_utils import ImportHelper
from ..panel import panel_is_visible, panel_pin_sync

from ..common.csv_io import (
    read_csv_file as _read_csv_file,
    draw_csv_import_ui as _draw_csv_import_ui,
    col_index as _col_index,
)

class XQFA_Utils:
    @staticmethod
    def is_mesh(scene, obj):
        return obj.type == "MESH"
    
    @staticmethod
    def is_armature(scene, obj):
        return obj.type == "ARMATURE"


class XqfaShapeKeyPairItem(bpy.types.PropertyGroup):
    left_name: bpy.props.StringProperty(name="左")
    right_name: bpy.props.StringProperty(name="右")
    similarity: bpy.props.StringProperty(name="相似度", default="")


class XqfaShapeKeyMappingItem(bpy.types.PropertyGroup):
    expanded: bpy.props.BoolProperty(name="展开", default=False)
    label: bpy.props.StringProperty(name="标题")
    pairs: bpy.props.CollectionProperty(type=XqfaShapeKeyPairItem)
    active_pair_index: bpy.props.IntProperty(default=0)


class SKPairList(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            row = layout.row(align=True)
            row.label(text=item.left_name)
            row.label(text="↔")
            row.label(text=item.right_name)
        elif self.layout_type in {'GRID'}:
            layout.alignment = 'CENTER'
            layout.label(text="")


class DATA_PT_shape_key_tools(bpy.types.Panel):
    bl_label = "形态键"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 10

    @classmethod
    def poll(cls, context):
        # 下拉列表选中“形态键”，或该面板已被原生钉住时显示
        return panel_is_visible(cls, context, 'ShapeKeys')

    def draw(self, context):
        panel_pin_sync(self, context)
        layout = self.layout
        col = layout.column(align=True)
        col.operator(O_ShapeKeysMatchRename.bl_idname, text=O_ShapeKeysMatchRename.bl_label, icon="SORTBYEXT")
        col.operator(O_ShapeKeysSortMatch.bl_idname, text=O_ShapeKeysSortMatch.bl_label, icon="SORTSIZE")
        col.operator(O_ShapeKeysRenameByOrder.bl_idname, text=O_ShapeKeysRenameByOrder.bl_label, icon="SORTALPHA")
        col.separator()
        col.operator(O_ShapeKeysSelectAffectedVertices.bl_idname, text=O_ShapeKeysSelectAffectedVertices.bl_label, icon="VERTEXSEL")
        col.operator(O_ShapeKeysClean.bl_idname, text=O_ShapeKeysClean.bl_label, icon="BRUSH_DATA")
        col.operator(O_ShapeKeysTransfer.bl_idname, text=O_ShapeKeysTransfer.bl_label, icon="SHAPEKEY_DATA")
        col.operator(O_ShapeKeysResetToZero.bl_idname, text=O_ShapeKeysResetToZero.bl_label, icon="IPO_CONSTANT")
        col.operator(O_ShapeKeysSplitLR.bl_idname, text=O_ShapeKeysSplitLR.bl_label, icon="MOD_MIRROR")
        
        row = col.row(align=True)
        row.prop(context.scene, "sk_source_mesh", text = "", icon="MESH_DATA")
        if context.scene.sk_source_mesh:
            armature_mod = None
            armature_modifiers = [mod for mod in context.scene.sk_source_mesh.modifiers if mod.type == 'ARMATURE']
            
            if armature_modifiers:
                if len(armature_modifiers) == 1:
                    armature_mod = armature_modifiers[0]
                    row.label(text=f"骨架: {armature_mod.object.name if armature_mod.object else '无'}", icon='ARMATURE_DATA')
                else:
                    row.label(text="错误: 物体有多个骨架修改器", icon='ERROR')
            else:
                row.label(text="错误: 物体没有骨架修改器", icon='ERROR')
        row.operator(XQFA_OT_ApplyAsShapekey.bl_idname, icon="SHAPEKEY_DATA")


        layout.separator()
        col = layout.column(align=True)
        col.operator(O_ShapeKeysCopyNames.bl_idname, text=O_ShapeKeysCopyNames.bl_label, icon="COPYDOWN")
        col.operator(O_ShapeKeysRenameByCSV.bl_idname, text=O_ShapeKeysRenameByCSV.bl_label, icon="PLAY")


        self._draw_pair_record(context)
        self._draw_mappings(context)

    def _draw_pair_record(self, context):
        """映射形态键：左右两列列出源/目标物体的形态键，对齐锁定后记录到映射"""
        scene = context.scene
        layout = self.layout
        layout.separator()
        box = layout.box()
        box.label(text="映射形态键", icon="SHAPEKEY_DATA")

        col = box.column(align=True)
        col.prop(scene, "sk_map_source_mesh", text="源物体", icon="MESH_DATA")
        col.prop(scene, "sk_map_target_mesh", text="目标物体", icon="MESH_DATA")

        # 绘制中禁止写场景数据：形态键集合或排序列不同步时延迟处理
        if _map_rows_out_of_sync(scene) or _map_row_names_stale(scene):
            _request_map_rows_sync(scene)

        for label, obj in (("源", scene.sk_map_source_mesh), ("目标", scene.sk_map_target_mesh)):
            if obj is None:
                continue
            if obj.type != 'MESH':
                box.label(text=f"{label}物体不是网格类型", icon="ERROR")
            elif not obj.data.shape_keys:
                box.label(text=f"{label}物体没有形态键: {obj.name}", icon="ERROR")

        if len(scene.sk_map_rows) > 0:
            box.template_list(
                "SKShapeKeyMapList",
                "sk_map_rows",
                scene,
                "sk_map_rows",
                scene,
                "sk_map_list_active",
                rows=6,
            )
            box.operator(O_ShapeKeyMapAlign.bl_idname, text=O_ShapeKeyMapAlign.bl_label, icon="ARROW_LEFTRIGHT")
        else:
            box.label(text="选择有形态键的源/目标物体后显示列表", icon="INFO")

        box.prop(scene, "sk_map_record", text="")
        row = box.row(align=True)
        row.operator(O_ShapeKeyMapRecordLocked.bl_idname, text=O_ShapeKeyMapRecordLocked.bl_label, icon="SHAPEKEY_DATA")
        row.operator(O_ShapeKeyMapRestoreLocks.bl_idname, text=O_ShapeKeyMapRestoreLocks.bl_label, icon="IMPORT")

    def _draw_mappings(self, context):
        scene = context.scene
        mappings = getattr(scene, 'xqfa_shape_key_mappings', None)
        if mappings is None:
            return
        layout = self.layout
        layout.separator()
        box = layout.box()
        row = box.row(align=True)
        row.label(text="映射记录", icon="COLLAPSEMENU")
        row.separator(factor=1.0)
        row.operator(O_ShapeKeyMappingAdd.bl_idname, text=O_ShapeKeyMappingAdd.bl_label, icon="ADD")
        if len(mappings) == 0:
            box.label(text="暂无映射记录", icon="INFO")
            return
        for idx, item in enumerate(mappings):
            row = box.row(align=True)
            icon = "TRIA_DOWN" if item.expanded else "TRIA_RIGHT"
            row.prop(item, "expanded", icon=icon, icon_only=True, emboss=False)
            if not item.label:
                item.label = f"映射 {idx + 1}"
            row.prop(item, "label", text="")
            row.label(text=f"({len(item.pairs)}项)")
            row.separator(factor=1.0)
            op_lr = row.operator(O_ShapeKeyMappingApply.bl_idname, text="", icon="FORWARD")
            op_lr.index = idx
            op_lr.direction = "LEFT_TO_RIGHT"
            op_rl = row.operator(O_ShapeKeyMappingApply.bl_idname, text="", icon="BACK")
            op_rl.index = idx
            op_rl.direction = "RIGHT_TO_LEFT"
            op_l_order = row.operator(O_ShapeKeyMappingReorder.bl_idname, text="", icon="EVENT_L")
            op_l_order.index = idx
            op_l_order.direction = "LEFT"
            op_r_order = row.operator(O_ShapeKeyMappingReorder.bl_idname, text="", icon="EVENT_R")
            op_r_order.index = idx
            op_r_order.direction = "RIGHT"
            row.operator(O_ShapeKeyMappingRemove.bl_idname, text="", icon="X").index = idx
            if item.expanded:
                box.template_list(
                    "SKPairList",
                    f"sk_pairs_{idx}",
                    item,
                    "pairs",
                    item,
                    "active_pair_index",
                    type='DEFAULT',
                )


@dataclass
class ShapeKeyMatchResult:
    """形态键匹配重命名的结果"""
    pairs: List[Tuple[str, str, str]]  # (B原始名称, 重命名后名称, 相似度字符串)
    total_a: int
    total_b: int

    @property
    def renamed_count(self) -> int:
        """实际发生重命名的数量（重命名后名称 != 原始名称）"""
        return sum(1 for left, right, _ in self.pairs if left != right)


class O_ShapeKeysMatchRename(bpy.types.Operator):
    bl_idname = "xqfa.shape_keys_match_rename"
    bl_label = "匹配重命名"
    bl_description = ("基于顶点平均位置匹配重命名活动物体的形态键（需选择2个网格物体）\n"
                     "用于按参考模型的形态键名称重命名当前模型的形态键")
    bl_options = {'REGISTER', 'UNDO'}

    similarity_threshold: bpy.props.FloatProperty(
        name="相似度",
        description="匹配形态键时的最小相似度(0-1)",
        default=0.94,
        min=0.5,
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
        start_time = time.time()

        try:
            obj_a, obj_b = self._validate_input(context)

            result = self._match_and_rename(obj_a, obj_b)

            self._print_detailed_results(obj_a, obj_b, result)

            self._store_mapping(context, obj_a, obj_b, result)

            elapsed_time = time.time() - start_time
            time_msg = f"总耗时: {elapsed_time:.2f}秒"

            if result.renamed_count > 0:
                self.report({'INFO'}, f"成功匹配重命名 {result.renamed_count} 个形态键 ({time_msg})")
            else:
                self.report({'WARNING'}, f"没有找到匹配的形态键 ({time_msg})")

            return {'FINISHED'}

        except Exception as e:
            elapsed_time = time.time() - start_time
            self.report({'ERROR'}, f"{str(e)} (耗时: {elapsed_time:.2f}秒)")
            return {'CANCELLED'}

    # ---------- 输入验证 ----------

    def _validate_input(self, context: bpy.types.Context) -> Tuple[bpy.types.Object, bpy.types.Object]:
        """验证输入并返回 (参考物体A, 活动物体B)"""
        selected_objs = context.selected_objects
        active_obj = context.active_object

        if len(selected_objs) != 2:
            raise ValueError("请选择2个网格物体")

        if active_obj not in selected_objs:
            raise ValueError("活动物体必须是选中的物体之一")

        obj_b = active_obj
        obj_a = next(obj for obj in selected_objs if obj != active_obj)

        if obj_a.type != 'MESH' or obj_b.type != 'MESH':
            raise ValueError("两个物体都必须是网格类型")

        if not obj_a.data.shape_keys or not obj_b.data.shape_keys:
            raise ValueError("两个物体都必须有形态键")

        return obj_a, obj_b

    # ---------- 特征提取 ----------

    def _get_shape_key_centers(self, obj: bpy.types.Object) -> Dict[str, np.ndarray]:
        """获取每个形态键位移顶点的平均全局位置（仅统计与基础形态键有差异的顶点）"""
        mesh = obj.data
        key_blocks = mesh.shape_keys.key_blocks
        num_verts = len(mesh.vertices)

        # 基础形态键顶点坐标（绝对坐标；foreach_get 需要一维连续数组，读取后再整形）
        base_verts = np.empty(num_verts * 3, dtype=np.float64)
        key_blocks[0].data.foreach_get('co', base_verts)
        base_verts = base_verts.reshape(-1, 3)

        # 物体世界变换矩阵（预计算）
        matrix = np.array(obj.matrix_world)
        rot = matrix[:3, :3].T
        trans = matrix[:3, 3]

        centers = {}
        for sk in key_blocks:
            if sk == sk.relative_key:  # 跳过基础形态键
                continue

            sk_verts = np.empty(num_verts * 3, dtype=np.float64)
            sk.data.foreach_get('co', sk_verts)
            sk_verts = sk_verts.reshape(-1, 3)

            # 位移量 = 相对基础形态键的坐标差（sk.data 存储绝对坐标，不能直接当作位移）
            displaced = np.linalg.norm(sk_verts - base_verts, axis=1) > 0.0
            if not np.any(displaced):
                # 无位移顶点，跳过
                continue

            # 位移顶点的绝对位置转世界坐标后取平均
            global_verts = np.dot(sk_verts[displaced], rot) + trans
            centers[sk.name] = np.mean(global_verts, axis=0)

        return centers

    # ---------- 匹配 ----------

    def _compute_match_lookup(self,
                              centers_a: Dict[str, np.ndarray],
                              centers_b: Dict[str, np.ndarray]) -> Dict[str, Tuple[Optional[str], float]]:
        """贪心匹配：为 B 的每个形态键寻找相似度最高且未被占用的 A 形态键"""
        names_a = list(centers_a.keys())
        names_b = list(centers_b.keys())

        if not names_a or not names_b:
            raise Exception("物体没有可用的形态键（只有基础形态键）")

        mat_a = np.stack([centers_a[n] for n in names_a])
        mat_b = np.stack([centers_b[n] for n in names_b])

        # 距离矩阵 (N_a, N_b)，相似度 = 1 / (1 + distance)
        distances = np.linalg.norm(mat_a[:, None, :] - mat_b[None, :, :], axis=2)
        similarity = 1.0 / (1.0 + distances)

        match_lookup: Dict[str, Tuple[Optional[str], float]] = {}
        matched_a: Set[str] = set()

        for j, b_name in enumerate(names_b):
            # 按相似度从高到低寻找未占用的 A 形态键
            best_a = None
            best_sim = 0.0
            for i in np.argsort(-similarity[:, j]):
                a_name = names_a[i]
                if a_name in matched_a:
                    continue
                sim = float(similarity[i, j])
                if sim >= self.similarity_threshold:
                    best_a, best_sim = a_name, sim
                    break

            if best_a:
                matched_a.add(best_a)
                match_lookup[b_name] = (best_a, best_sim)
            else:
                match_lookup[b_name] = (None, 0.0)

        return match_lookup

    # ---------- 重命名 ----------

    def _apply_renames(self,
                       key_blocks_b,
                       match_lookup: Dict[str, Tuple[Optional[str], float]]) -> int:
        """两遍法重命名形态键，避免目标名称与现有形态键同名时 Blender 自动追加 .001 后缀"""
        rename_map = [
            (orig_name, a_name)
            for orig_name, (a_name, _) in match_lookup.items()
            if a_name and a_name != orig_name
        ]
        if not rename_map:
            return 0

        # 第一遍：全部改名为唯一临时名称（持有 KeyBlock 引用，避免查找失败）
        renamed_blocks = []
        for i, (orig_name, a_name) in enumerate(rename_map):
            sk = key_blocks_b[orig_name]
            sk.name = f"__xqfa_tmp_{i:03d}"
            renamed_blocks.append((sk, a_name))

        # 第二遍：临时名称改为最终名称
        for sk, a_name in renamed_blocks:
            sk.name = a_name

        return len(rename_map)

    # ---------- 主流程 ----------

    def _match_and_rename(self,
                          obj_a: bpy.types.Object,
                          obj_b: bpy.types.Object) -> ShapeKeyMatchResult:
        """匹配两个物体的形态键并重命名 B 物体"""
        centers_a = self._get_shape_key_centers(obj_a)
        centers_b = self._get_shape_key_centers(obj_b)

        if not centers_a:
            raise Exception("A物体没有可用的形态键（只有基础形态键）")
        if not centers_b:
            raise Exception("B物体没有可用的形态键（只有基础形态键）")

        match_lookup = self._compute_match_lookup(centers_a, centers_b)

        self._apply_renames(obj_b.data.shape_keys.key_blocks, match_lookup)

        pair_items: List[Tuple[str, str, str]] = []
        for orig_name, (a_name, sim) in match_lookup.items():
            if a_name:
                pair_items.append((orig_name, a_name, f"{sim:.3f}"))
            else:
                pair_items.append((orig_name, orig_name, "no match"))

        return ShapeKeyMatchResult(
            pairs=pair_items,
            total_a=len(centers_a),
            total_b=len(centers_b)
        )

    # ---------- 结果记录与输出 ----------

    def _store_mapping(self, context, obj_a, obj_b, result: ShapeKeyMatchResult):
        scene = context.scene
        if not hasattr(scene, 'xqfa_shape_key_mappings'):
            return
        mappings = scene.xqfa_shape_key_mappings
        item = mappings.add()
        item.label = self.mapping_name if self.mapping_name else f"映射 {len(mappings)}"
        item.expanded = False
        for left_name, right_name, similarity in result.pairs:
            p = item.pairs.add()
            p.left_name = left_name
            p.right_name = right_name
            p.similarity = similarity

    def _print_detailed_results(self,
                                obj_a: bpy.types.Object,
                                obj_b: bpy.types.Object,
                                result: ShapeKeyMatchResult) -> None:
        """打印详细结果到控制台"""
        header = f"形态键匹配与重命名详细结果 (A物体: {obj_a.name}, B物体: {obj_b.name})"
        separator = "=" * len(header)

        print(f"\n{separator}")
        print(header)
        print(separator)
        print(f"相似度阈值: {self.similarity_threshold:.3f}")
        print(f"{'B物体原始名称':<30} {'重命名为':<30} {'相似度':<20}")
        print("-" * 80)

        matched = 0
        unmatched = 0

        for left_name, right_name, similarity_str in result.pairs:
            if left_name != right_name:
                matched += 1
                print(f"{left_name:<30} → {right_name:<30} {similarity_str:<20}")
            else:
                unmatched += 1
                print(f"{left_name:<30} → {'保留原名称':<30} {similarity_str:<20}")

        print(separator)
        print("总结:")
        print(f"  A物体形态键数量: {result.total_a}")
        print(f"  B物体形态键数量: {result.total_b}")
        print(f"  匹配数量: {matched}")
        print(f"  未匹配数量: {unmatched}")
        print(f"  总重命名数量: {result.renamed_count}")
        print(separator)

class O_ShapeKeyMappingRemove(bpy.types.Operator):
    bl_idname = "xqfa.shape_key_mapping_remove"
    bl_label = "关闭映射"
    bl_description = "从列表中移除此映射记录"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty()

    def execute(self, context):
        scene = context.scene
        mappings = getattr(scene, 'xqfa_shape_key_mappings', None)
        if mappings is None:
            return {'CANCELLED'}
        if self.index < 0 or self.index >= len(mappings):
            return {'CANCELLED'}
        mappings.remove(self.index)
        # 移除后修正下拉列表选中项，避免选中索引越界
        try:
            selected = int(scene.sk_map_record)
        except (TypeError, ValueError):
            selected = 0
        if selected >= len(mappings):
            scene.sk_map_record = str(max(0, len(mappings) - 1))
        return {'FINISHED'}


class O_ShapeKeyMappingApply(bpy.types.Operator):
    bl_idname = "xqfa.shape_key_mapping_apply"
    bl_label = "应用映射"
    bl_description = "按映射关系重命名两个物体的形态键"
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
        mappings = getattr(scene, 'xqfa_shape_key_mappings', None)
        if mappings is None or self.index < 0 or self.index >= len(mappings):
            return {'CANCELLED'}
        item = mappings[self.index]

        selected_objs = [o for o in context.selected_objects if o.type == 'MESH' and o.data.shape_keys]
        if not selected_objs:
            self.report({'ERROR'}, "请先选择有形态键的网格物体")
            return {'CANCELLED'}

        if self.direction == "LEFT_TO_RIGHT":
            lookup = [(p.left_name, p.right_name) for p in item.pairs]
        else:
            lookup = [(p.right_name, p.left_name) for p in item.pairs]

        total_renamed = 0
        total_skipped = 0
        affected_objs = 0

        for obj in selected_objs:
            sk_blocks = obj.data.shape_keys.key_blocks
            obj_renamed = 0
            for old_name, new_name in lookup:
                idx = sk_blocks.find(old_name)
                if idx == -1:
                    total_skipped += 1
                    continue
                try:
                    sk_blocks[idx].name = new_name
                    obj_renamed += 1
                except Exception:
                    total_skipped += 1
            if obj_renamed > 0:
                total_renamed += obj_renamed
                affected_objs += 1

        self.report({'INFO'}, f"影响 {affected_objs}/{len(selected_objs)} 个物体：已重命名 {total_renamed} 项，跳过 {total_skipped} 项")
        return {'FINISHED'}


class O_ShapeKeyMappingReorder(bpy.types.Operator):
    bl_idname = "xqfa.shape_key_mapping_reorder"
    bl_label = "按映射顺序重排形态键"
    bl_description = "按映射记录中左侧（或右侧）名称的顺序，重排选中物体的形态键（保留数据，缺失项新建空键，多余项放到末尾）"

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
        mappings = getattr(scene, 'xqfa_shape_key_mappings', None)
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
            result = self._reorder_shape_keys(obj, desired_names)
            total_matched += result['matched']
            total_added += result['added']
            total_extra += result['extra']

        self.report(
            {'INFO'},
            f"已在 {len(target_objs)} 个物体上调整顺序 (共 {total_matched} 匹配, {total_added} 新建空键, {total_extra} 保留到末尾)"
        )
        return {'FINISHED'}

    def _reorder_shape_keys(self, target_obj, desired_order):
        if not target_obj.data.shape_keys or len(target_obj.data.shape_keys.key_blocks) == 0:
            target_obj.shape_key_add(name="Basis", from_mix=False)

        key_blocks = target_obj.data.shape_keys.key_blocks
        num_verts = len(target_obj.data.vertices)

        shape_data = {}
        for sk in key_blocks:
            coords = np.empty(num_verts * 3, dtype=np.float32)
            sk.data.foreach_get('co', coords)
            shape_data[sk.name] = coords

        original_names = [sk.name for sk in key_blocks]
        basis_name = key_blocks[0].name

        for i in range(len(key_blocks) - 1, 0, -1):
            target_obj.shape_key_remove(key_blocks[i])

        matched = 0
        added = 0
        extra = 0
        used_names = {basis_name}

        for name in desired_order:
            if name in used_names:
                continue

            new_sk = target_obj.shape_key_add(name=name, from_mix=False)
            if name in shape_data:
                coords = shape_data.pop(name)
                new_sk.data.foreach_set('co', coords)
                new_sk.data.update()
                matched += 1
            else:
                added += 1
            used_names.add(name)

        for extra_name in list(shape_data.keys()):
            if extra_name == basis_name:
                continue
            if extra_name in used_names:
                continue
            new_sk = target_obj.shape_key_add(name=extra_name, from_mix=False)
            coords = shape_data.pop(extra_name)
            new_sk.data.foreach_set('co', coords)
            new_sk.data.update()
            extra += 1
            used_names.add(extra_name)

        return {
            'matched': matched,
            'added': added,
            'extra': extra,
            'original_total': len(original_names),
            'order_total': len(desired_order),
        }


def _sk_mapping_record_items(self, context):
    """映射记录下拉列表候选项（标识符为记录索引，空列表时给出占位项）"""
    mappings = getattr(self, 'xqfa_shape_key_mappings', None)
    if not mappings:
        return [("0", "（无映射记录）", "请先新建映射记录，或用匹配重命名/CSV 重命名生成", 'ERROR', 0)]
    return [
        (str(idx), item.label or f"映射 {idx + 1}", f"{len(item.pairs)} 项", 'COLLAPSEMENU', idx)
        for idx, item in enumerate(mappings)
    ]


class XqfaShapeKeyMapRow(bpy.types.PropertyGroup):
    # UIList 的名称排序/过滤依赖名为 name 的属性
    name: bpy.props.StringProperty(name="名称")
    index: bpy.props.IntProperty(default=0)
    left_name: bpy.props.StringProperty(name="源形态键")
    right_name: bpy.props.StringProperty(name="目标形态键")
    locked: bpy.props.BoolProperty(name="锁定", default=False)


class SKShapeKeyMapList(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        scene = context.scene
        src_name = _object_active_key_name(getattr(scene, 'sk_map_source_mesh', None))
        tgt_name = _object_active_key_name(getattr(scene, 'sk_map_target_mesh', None))

        row = layout.row(align=True)
        row.alert = bool(item.locked)

        # 外围左侧：同时设置左右两列的活动行
        both_active = bool(item.left_name and item.left_name == src_name
                           and item.right_name and item.right_name == tgt_name)
        sync = row.operator(
            O_ShapeKeyMapSyncRow.bl_idname,
            text="",
            icon='RADIOBUT_ON' if both_active else 'RADIOBUT_OFF',
        )
        sync.index = item.index

        if item.locked:
            row.label(text="", icon='LOCKED')

        left = row.operator(
            O_ShapeKeyMapSelectSide.bl_idname,
            text=item.left_name or "—",
            depress=bool(item.left_name and item.left_name == src_name),
        )
        left.index = item.index
        left.side = 'LEFT'

        right = row.operator(
            O_ShapeKeyMapSelectSide.bl_idname,
            text=item.right_name or "—",
            depress=bool(item.right_name and item.right_name == tgt_name),
        )
        right.index = item.index
        right.side = 'RIGHT'


def _shape_key_names(obj):
    """返回物体的形态键名称列表（无形态键时为空列表）"""
    if obj is None or obj.type != 'MESH' or not obj.data.shape_keys:
        return []
    return [sk.name for sk in obj.data.shape_keys.key_blocks]


def _object_active_key_name(obj):
    """物体当前活动形态键的名称（无则空字符串）"""
    if obj is None or obj.type != 'MESH' or not obj.data.shape_keys:
        return ""
    active = obj.active_shape_key
    return active.name if active is not None else ""


def _current_row_for_side(scene, side):
    """物体当前活动形态键在对应列中的行号，找不到返回 -1"""
    rows = getattr(scene, 'sk_map_rows', None)
    if not rows:
        return -1
    if side == 'LEFT':
        name = _object_active_key_name(getattr(scene, 'sk_map_source_mesh', None))
        attr = 'left_name'
    else:
        name = _object_active_key_name(getattr(scene, 'sk_map_target_mesh', None))
        attr = 'right_name'
    if not name:
        return -1
    for i, row in enumerate(rows):
        if getattr(row, attr) == name:
            return i
    return -1


def _set_active_key(obj, name):
    """把指定形态键设为物体的活动形态键"""
    if not name or obj is None or obj.type != 'MESH' or not obj.data.shape_keys:
        return
    key_index = obj.data.shape_keys.key_blocks.find(name)
    if key_index != -1 and obj.active_shape_key_index != key_index:
        obj.active_shape_key_index = key_index


def _rebuild_map_rows(scene, preserve=True):
    """按当前源/目标物体重建两列形态键行

    preserve 为真（形态键增删）时保留仍然有效的配对与锁定：
    左右名称都还存在则配对随左侧键一起保留，键被删除的锁定才丢弃。
    preserve 为假（切换物体）时全部重置。
    """
    left_names = _shape_key_names(getattr(scene, 'sk_map_source_mesh', None))
    right_names = _shape_key_names(getattr(scene, 'sk_map_target_mesh', None))
    left_set = set(left_names)
    right_set = set(right_names)
    rows = scene.sk_map_rows

    carried = {}
    if preserve:
        used_right = set()
        for row in rows:
            if (row.left_name in left_set and row.right_name in right_set
                    and row.left_name not in carried and row.right_name not in used_right):
                carried[row.left_name] = (row.right_name, row.locked)
                used_right.add(row.right_name)

    # 未被配对保留的右列键，按物体顺序补到空位
    remaining = [name for name in right_names if name not in {r for r, _ in carried.values()}]

    rows.clear()
    for i in range(max(len(left_names), len(right_names))):
        row = rows.add()
        row.index = i
        row.left_name = left_names[i] if i < len(left_names) else ""
        if row.left_name in carried:
            row.right_name, row.locked = carried[row.left_name]
        else:
            row.right_name = ""
            row.locked = False

    slot = 0
    for row in rows:
        if row.right_name:
            continue
        if slot >= len(remaining):
            break
        row.right_name = remaining[slot]
        slot += 1

    _refresh_row_names(scene)
    if preserve:
        scene.sk_map_list_active = max(0, min(scene.sk_map_list_active, len(rows) - 1))
    else:
        scene.sk_map_list_active = 0


def _refresh_row_names(scene):
    """同步行的排序列（UIList 按 name 属性排序/过滤）"""
    for row in scene.sk_map_rows:
        row.name = row.left_name or row.right_name


def _on_map_object_changed(self, context):
    _rebuild_map_rows(self, preserve=False)


_map_sync_pending = False


def _tag_view3d_redraw():
    try:
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
    except Exception:
        pass


def _request_map_rows_sync(scene):
    """绘制回调中不能写场景数据，改为在定时器中同步行列表"""
    global _map_sync_pending
    if _map_sync_pending:
        return
    _map_sync_pending = True

    def _deferred_sync():
        global _map_sync_pending
        _map_sync_pending = False
        try:
            if _map_rows_out_of_sync(scene):
                _rebuild_map_rows(scene)
            else:
                _refresh_row_names(scene)
        except Exception:
            return None
        _tag_view3d_redraw()
        return None  # 一次性定时器

    bpy.app.timers.register(_deferred_sync, first_interval=0.0)


def _map_row_names_stale(scene):
    """行的排序列尚未与左右名称同步（如旧存档或对齐后）"""
    rows = getattr(scene, 'sk_map_rows', None)
    if not rows:
        return False
    return any(row.name != (row.left_name or row.right_name) for row in rows)


def _map_rows_out_of_sync(scene):
    """物体的形态键集合与列表不一致（如外部增删、重命名形态键）"""
    rows = getattr(scene, 'sk_map_rows', None)
    if rows is None:
        return False
    left = sorted(r.left_name for r in rows if r.left_name)
    right = sorted(r.right_name for r in rows if r.right_name)
    return (left != sorted(_shape_key_names(scene.sk_map_source_mesh))
            or right != sorted(_shape_key_names(scene.sk_map_target_mesh)))


class O_ShapeKeyMappingAdd(bpy.types.Operator):
    bl_idname = "xqfa.shape_key_mapping_add"
    bl_label = "新建空映射"
    bl_description = "新建一条空的映射记录并选中它"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        scene = context.scene
        mappings = getattr(scene, 'xqfa_shape_key_mappings', None)
        if mappings is None:
            self.report({'ERROR'}, "映射记录集合不可用")
            return {'CANCELLED'}

        item = mappings.add()
        item.label = f"映射 {len(mappings)}"
        item.expanded = False
        scene.sk_map_record = str(len(mappings) - 1)

        self.report({'INFO'}, f"已新建空映射记录「{item.label}」")
        return {'FINISHED'}


class O_ShapeKeyMapSyncRow(bpy.types.Operator):
    bl_idname = "xqfa.shape_key_map_sync_row"
    bl_label = "同步活动行"
    bl_description = "同时把左右两列的活动行设置为本行"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty()

    def execute(self, context):
        scene = context.scene
        rows = getattr(scene, 'sk_map_rows', None)
        if not rows or not (0 <= self.index < len(rows)):
            return {'CANCELLED'}
        row = rows[self.index]
        _set_active_key(getattr(scene, 'sk_map_source_mesh', None), row.left_name)
        _set_active_key(getattr(scene, 'sk_map_target_mesh', None), row.right_name)
        scene.sk_map_list_active = self.index
        return {'FINISHED'}


class O_ShapeKeyMapSelectSide(bpy.types.Operator):
    bl_idname = "xqfa.shape_key_map_select_side"
    bl_label = "选择活动行"
    bl_description = "把该行的形态键设为对应物体的活动形态键"
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty()
    side: bpy.props.EnumProperty(
        name="列",
        items=[
            ("LEFT", "左", "左列（源物体）"),
            ("RIGHT", "右", "右列（目标物体）"),
        ],
        default="LEFT",
    )

    def execute(self, context):
        scene = context.scene
        rows = getattr(scene, 'sk_map_rows', None)
        if not rows or not (0 <= self.index < len(rows)):
            return {'CANCELLED'}
        row = rows[self.index]
        if self.side == 'LEFT':
            _set_active_key(getattr(scene, 'sk_map_source_mesh', None), row.left_name)
        else:
            _set_active_key(getattr(scene, 'sk_map_target_mesh', None), row.right_name)
        scene.sk_map_list_active = self.index
        return {'FINISHED'}


class O_ShapeKeyMapAlign(bpy.types.Operator):
    bl_idname = "xqfa.shape_key_map_align"
    bl_label = "对齐"
    bl_description = ("把右列活动项移动到左列活动行并锁定该行\n"
                      "右列该行原有项与右列活动项交换位置，其余行与锁定不受影响\n"
                      "再次对齐同一行会覆盖原有锁定")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        rows = getattr(context.scene, 'sk_map_rows', None)
        return bool(rows) and len(rows) > 0

    def execute(self, context):
        scene = context.scene
        rows = scene.sk_map_rows
        left_idx = _current_row_for_side(scene, 'LEFT')
        right_idx = _current_row_for_side(scene, 'RIGHT')
        left_row = rows[left_idx] if 0 <= left_idx < len(rows) else None
        right_row = rows[right_idx] if 0 <= right_idx < len(rows) else None
        if not left_row or not right_row or not left_row.left_name or not right_row.right_name:
            self.report({'ERROR'}, "请先在左右两列各选中一个形态键")
            return {'CANCELLED'}

        if left_idx != right_idx:
            # 交换右列两项，保持其余行与锁定不变
            left_row.right_name, right_row.right_name = right_row.right_name, left_row.right_name
            if right_row.locked:
                right_row.locked = False

        left_row.locked = True
        _refresh_row_names(scene)
        scene.sk_map_list_active = left_idx
        self.report({'INFO'}, f"已对齐并锁定: {left_row.left_name} ↔ {left_row.right_name}")
        return {'FINISHED'}


class O_ShapeKeyMapRecordLocked(bpy.types.Operator):
    bl_idname = "xqfa.shape_key_map_record_locked"
    bl_label = "记录"
    bl_description = "把列表中所有已锁定的行写入所选映射记录"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        rows = getattr(context.scene, 'sk_map_rows', None)
        return bool(rows) and any(r.locked and r.left_name and r.right_name for r in rows)

    def execute(self, context):
        scene = context.scene
        rows = scene.sk_map_rows
        pairs = [(r.left_name, r.right_name) for r in rows if r.locked and r.left_name and r.right_name]
        if not pairs:
            self.report({'ERROR'}, "没有已锁定的映射行，请先对齐")
            return {'CANCELLED'}

        mappings = getattr(scene, 'xqfa_shape_key_mappings', None)
        try:
            index = int(scene.sk_map_record)
        except (TypeError, ValueError):
            index = -1
        if mappings is None or not (0 <= index < len(mappings)):
            self.report({'ERROR'}, "请先选择有效的映射记录")
            return {'CANCELLED'}

        item = mappings[index]
        for left_name, right_name in pairs:
            pair = item.pairs.add()
            pair.left_name = left_name
            pair.right_name = right_name
            pair.similarity = ""
        item.active_pair_index = len(item.pairs) - 1

        record_label = item.label or f"映射 {index + 1}"
        self.report({'INFO'}, f"已向「{record_label}」记录 {len(pairs)} 条锁定映射")
        return {'FINISHED'}


class O_ShapeKeyMapRestoreLocks(bpy.types.Operator):
    bl_idname = "xqfa.shape_key_map_restore_locks"
    bl_label = "恢复锁定"
    bl_description = ("从所选映射记录恢复锁定行：\n"
                      "按左侧形态键名匹配，把记录中的右侧形态键移动到对应行并锁定\n"
                      "记录里没有的形态键行会解除锁定，右列顺序仍保持一一对应")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        scene = context.scene
        rows = getattr(scene, 'sk_map_rows', None)
        mappings = getattr(scene, 'xqfa_shape_key_mappings', None)
        return bool(rows) and bool(mappings)

    def execute(self, context):
        scene = context.scene
        rows = scene.sk_map_rows
        mappings = getattr(scene, 'xqfa_shape_key_mappings', None)
        try:
            index = int(scene.sk_map_record)
        except (TypeError, ValueError):
            index = -1
        if mappings is None or not (0 <= index < len(mappings)):
            self.report({'ERROR'}, "请先选择有效的映射记录")
            return {'CANCELLED'}

        left_rows = {row.left_name: row for row in rows if row.left_name}
        right_names = {row.right_name for row in rows if row.right_name}

        for row in rows:
            row.locked = False

        applied = 0
        skipped = 0
        claimed_right = set()
        for pair in mappings[index].pairs:
            row = left_rows.get(pair.left_name)
            if row is None or pair.right_name not in right_names or pair.right_name in claimed_right:
                skipped += 1
                continue
            claimed_right.add(pair.right_name)
            target_row = next((r for r in rows if r.right_name == pair.right_name), None)
            if target_row is not None and target_row != row:
                row.right_name, target_row.right_name = target_row.right_name, row.right_name
            row.locked = True
            applied += 1

        _refresh_row_names(scene)
        label = mappings[index].label or f"映射 {index + 1}"
        msg = f"已从「{label}」恢复 {applied} 条锁定"
        if skipped:
            msg += f"，跳过 {skipped} 条（形态键不存在或重复）"
        self.report({'INFO'}, msg)
        return {'FINISHED'}


class O_ShapeKeysSortMatch(bpy.types.Operator):
    bl_idname = "xqfa.shape_keys_sort_match"
    bl_label = "按名称排序"
    bl_description = ("严格按照选择物体的形态键名称顺序重新排列活动物体的形态键\n"
                    "操作逻辑:\n"
                    "1. 按选择物体的形态键顺序依次处理\n"
                    "2. 缺少的形态键会新建空键\n"
                    "3. 已有的形态键会移动到对应位置\n"
                    "4. 多余的形态键会保留在最后")
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        try:
            selected_objs = context.selected_objects
            active_obj = context.active_object
            
            # 验证选择
            if len(selected_objs) != 2:
                self.report({'ERROR'}, "请选择2个网格物体")
                return {'CANCELLED'}
                
            if active_obj not in selected_objs:
                self.report({'ERROR'}, "活动物体必须是选中的物体之一")
                return {'CANCELLED'}
                
            source_obj = next(obj for obj in selected_objs if obj != active_obj)
            target_obj = active_obj

            if source_obj.type != 'MESH' or target_obj.type != 'MESH':
                self.report({'ERROR'}, "两个物体都必须是网格类型")
                return {'CANCELLED'}
                
            if not source_obj.data.shape_keys:
                self.report({'ERROR'}, "源物体必须有形态键")
                return {'CANCELLED'}
                
            # 执行精确排序
            result = self._reorder_shape_keys_exact(source_obj, target_obj)
            
            self.report({'INFO'}, 
                       f"排序完成: 匹配 {result['matched']}个, "
                       f"添加 {result['added']}个, "
                       f"保留 {result['kept']}个")
            
            # 打印详细结果到控制台
            print(f"\n形态键排序结果 [{target_obj.name} → {source_obj.name}]:")
            for i, sk in enumerate(target_obj.data.shape_keys.key_blocks):
                prefix = "  ✓ " if sk.name in [x.name for x in source_obj.data.shape_keys.key_blocks] else "  + " if sk.name not in result['original_keys'] else "  ✕ "
                print(f"{i+1:2d}.{prefix}{sk.name}")
            
            return {'FINISHED'}
            
        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
    
    def _reorder_shape_keys_exact(self, source_obj, target_obj):
        source_sks = source_obj.data.shape_keys.key_blocks
        target_sks = target_obj.data.shape_keys.key_blocks if target_obj.data.shape_keys else None
        
        # 记录目标物体原有的形态键名称
        original_keys = set()
        if target_sks:
            original_keys = {sk.name for sk in target_sks}
        
        # 确保目标物体有形态键
        if not target_sks:
            target_obj.shape_key_add(name="Basis", from_mix=False)
            target_sks = target_obj.data.shape_keys.key_blocks
        
        # 我们需要知道每个形态键应该移动到的位置
        desired_order = []
        added_count = 0
        matched_count = 0
        
        # 首先处理基础形态键
        basis_sk = target_sks.get("Basis")
        if not basis_sk:
            basis_sk = target_sks[0] if len(target_sks) > 0 else target_obj.shape_key_add(name="Basis", from_mix=False)
        
        # 确保基础形态键在第一位
        if basis_sk != target_sks[0]:
            basis_idx = target_sks.find(basis_sk.name)
            target_obj.active_shape_key_index = basis_idx
            for _ in range(basis_idx):
                bpy.ops.object.shape_key_move(type='UP')
        
        # 遍历源物体的形态键顺序
        for src_sk in source_sks:
            if src_sk.name == "Basis":
                continue  # 基础形态键已经在第一位
            
            # 检查目标物体是否有该形态键
            if src_sk.name in target_sks:
                # 已有形态键，记录需要移动到的位置
                desired_order.append(src_sk.name)
                matched_count += 1
            else:
                # 没有该形态键，添加一个新的空形态键
                new_sk = target_obj.shape_key_add(name=src_sk.name, from_mix=False)
                desired_order.append(new_sk.name)
                added_count += 1
        
        # 添加目标物体独有的形态键到末尾
        kept_count = 0
        for tgt_sk in target_sks:
            if tgt_sk.name not in desired_order and tgt_sk.name != "Basis":
                desired_order.append(tgt_sk.name)
                kept_count += 1
        
        # 现在按照desired_order重新排列形态键
        # 由于Blender没有直接重排API，我们需要通过移动来实现
        for desired_index, sk_name in enumerate(desired_order):
            if desired_index == 0:
                continue  # 基础形态键已经在第一位
            
            current_index = target_sks.find(sk_name)
            if current_index == -1:
                continue  # 不应该发生
            
            # 计算需要移动的次数
            move_count = current_index - desired_index
            if move_count <= 0:
                continue  # 已经在正确位置或更靠前
            
            # 移动形态键到正确位置
            target_obj.active_shape_key_index = current_index
            for _ in range(move_count):
                bpy.ops.object.shape_key_move(type='UP')
        
        return {
            'matched': matched_count,
            'added': added_count,
            'kept': kept_count,
            'original_keys': original_keys
        }
    
class O_ShapeKeysRenameByOrder(bpy.types.Operator):
    bl_idname = "xqfa.shape_keys_rename_by_order"
    bl_label = "顺序重命名"
    bl_options = {'REGISTER', 'UNDO'}
    bl_description = ("按照选择物体A的形态键顺序重命名活动物体B的形态键名称\n"
                     "操作逻辑:\n"
                     "1. 跳过基础形态键('Basis')\n"
                     "2. 按顺序将B物体的形态键重命名为A物体的形态键名称\n"
                     "3. 如果B物体的形态键比A物体多，多余的保留原名\n"
                     "示例:\n"
                     "A物体: ['Basis','TT','XX','YY']\n"
                     "B物体: ['Basis','1','2','3','4']\n"
                     "结果: ['Basis','TT','XX','YY','4']")

    def execute(self, context):
        try:
            selected_objs = context.selected_objects
            active_obj = context.active_object
            
            # 验证选择
            if len(selected_objs) != 2:
                self.report({'ERROR'}, "请选择2个网格物体")
                return {'CANCELLED'}
                
            if active_obj not in selected_objs:
                self.report({'ERROR'}, "活动物体必须是选中的物体之一")
                return {'CANCELLED'}
                
            source_obj = next(obj for obj in selected_objs if obj != active_obj)
            target_obj = active_obj

            if source_obj.type != 'MESH' or target_obj.type != 'MESH':
                self.report({'ERROR'}, "两个物体都必须是网格类型")
                return {'CANCELLED'}
                
            if not source_obj.data.shape_keys:
                self.report({'ERROR'}, "源物体必须有形态键")
                return {'CANCELLED'}
                
            if not target_obj.data.shape_keys:
                self.report({'ERROR'}, "目标物体必须有形态键")
                return {'CANCELLED'}
                
            # 执行顺序重命名
            result = self._rename_shape_keys_by_order(source_obj, target_obj)
            
            self.report({'INFO'}, 
                       f"重命名完成: 已重命名 {result['renamed']}个, "
                       f"保留 {result['kept']}个")
            
            # 打印详细结果到控制台
            print(f"\n形态键顺序重命名结果 [{target_obj.name} → {source_obj.name}]:")
            source_names = [sk.name for sk in source_obj.data.shape_keys.key_blocks]
            for i, sk in enumerate(target_obj.data.shape_keys.key_blocks):
                if i == 0:
                    print(f"{i+1:2d}.   {sk.name} (Basis)")
                elif i-1 < len(source_names)-1:
                    renamed = sk.name in source_names
                    prefix = "  ✓ " if renamed else "  ✕ "
                    print(f"{i+1:2d}.{prefix}{sk.name}")
                else:
                    print(f"{i+1:2d}.  ✕ {sk.name} (保留)")
            
            return {'FINISHED'}
            
        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
    
    def _rename_shape_keys_by_order(self, source_obj, target_obj):
        source_sks = source_obj.data.shape_keys.key_blocks
        target_sks = target_obj.data.shape_keys.key_blocks
        
        renamed_count = 0
        kept_count = 0
        
        # 跳过基础形态键
        source_index = 1  # 从第二个形态键开始
        target_index = 1
        
        # 遍历目标物体的形态键(跳过基础形态键)
        while target_index < len(target_sks) and source_index < len(source_sks):
            target_sk = target_sks[target_index]
            source_name = source_sks[source_index].name
            
            # 重命名目标形态键
            target_sk.name = source_name
            renamed_count += 1
            
            source_index += 1
            target_index += 1
        
        # 计算保留的形态键数量
        kept_count = max(0, len(target_sks) - source_index)
        
        return {
            'renamed': renamed_count,
            'kept': kept_count
        }

class O_ShapeKeysSelectAffectedVertices(bpy.types.Operator):
    bl_idname = "xqfa.shape_keys_select_affected_vertices"
    bl_label = "选中影响顶点"
    bl_description = ("选中当前形态键影响的顶点\n"
                     "选中与基础形态键位置有差异的顶点")

    select_threshold: bpy.props.FloatProperty(
        name="阈值",
        description="顶点位置差异的最小阈值（米）",
        default=0.0001,
        min=0.0,
        step=0.0001,
        precision=5
    )

    def invoke(self, context, event):
        wm = context.window_manager
        return wm.invoke_props_dialog(self, width=200)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "select_threshold")

    def execute(self, context):
        try:
            obj = context.active_object
            
            if not obj or obj.type != 'MESH':
                self.report({'ERROR'}, "请选择一个网格物体")
                return {'CANCELLED'}
            
            if not obj.data.shape_keys:
                self.report({'ERROR'}, "物体没有形态键")
                return {'CANCELLED'}
            
            if not obj.data.shape_keys.use_relative:
                self.report({'ERROR'}, "仅支持相对形态键")
                return {'CANCELLED'}
            
            current_sk = obj.active_shape_key
            if not current_sk:
                self.report({'ERROR'}, "没有激活的形态键")
                return {'CANCELLED'}
            
            if current_sk == current_sk.relative_key:
                self.report({'ERROR'}, "当前是基础形态键，请选择其他形态键")
                return {'CANCELLED'}
            
            result = self._select_affected_vertices(obj, current_sk, self.select_threshold)
            
            self.report({'INFO'}, f"已选中 {result['count']} 个顶点")
            return {'FINISHED'}
            
        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
    
    def _select_affected_vertices(self, obj, shape_key, threshold):
        """选中与基础形态键有差异的顶点"""
        mesh = obj.data
        shape_keys = mesh.shape_keys
        base_key = shape_key.relative_key
        
        # 获取顶点总数
        total_verts = len(mesh.vertices)
        
        # 获取基础形态键顶点坐标
        base_coords = np.zeros(total_verts * 3)
        base_key.data.foreach_get('co', base_coords)
        base_coords = base_coords.reshape(-1, 3)
        
        # 获取当前形态键顶点坐标
        sk_coords = np.zeros(total_verts * 3)
        shape_key.data.foreach_get('co', sk_coords)
        sk_coords = sk_coords.reshape(-1, 3)
        
        # 计算差异距离
        diffs = np.linalg.norm(sk_coords - base_coords, axis=1)
        
        # 切换到编辑模式（如果还没在）
        if obj.mode != 'EDIT':
            bpy.ops.object.mode_set(mode='EDIT')
        
        # 首先取消所有选择
        bpy.ops.mesh.select_all(action='DESELECT')
        
        # 切换回对象模式来设置顶点选择
        bpy.ops.object.mode_set(mode='OBJECT')
        
        # 选中有差异的顶点
        affected_count = 0
        for i, diff in enumerate(diffs):
            if diff > threshold:
                mesh.vertices[i].select = True
                affected_count += 1
        
        # 回到编辑模式
        bpy.ops.object.mode_set(mode='EDIT')
        
        return {
            'count': affected_count,
            'total': total_verts
        }


class O_ShapeKeysClean(bpy.types.Operator):
    bl_idname = "xqfa.shape_keys_clean"
    bl_label = "清理形态键"
    bl_options = {'REGISTER', 'UNDO'}
    bl_description = ("删除所有不影响任何顶点的形态键（与基础形态键无差异的形态键）\n"
                     "仅保留有实际顶点偏移的形态键")

    clean_threshold: bpy.props.FloatProperty(
        name="阈值",
        description="顶点位置差异的最小阈值（米），低于此值视为无影响",
        default=0.0001,
        min=0.0,
        step=0.0001,
        precision=5
    )

    def invoke(self, context, event):
        wm = context.window_manager
        return wm.invoke_props_dialog(self, width=200)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "clean_threshold")

    def execute(self, context):
        try:
            selected_objs = [obj for obj in context.selected_objects if obj.type == 'MESH']

            if not selected_objs:
                self.report({'ERROR'}, "请选择至少一个网格物体")
                return {'CANCELLED'}

            total_removed = 0
            total_kept = 0
            processed = 0

            for obj in selected_objs:
                if not obj.data.shape_keys:
                    print(f"跳过 {obj.name}: 没有形态键")
                    continue

                if not obj.data.shape_keys.use_relative:
                    print(f"跳过 {obj.name}: 非相对形态键")
                    continue

                result = self._clean_empty_shape_keys(obj, self.clean_threshold)
                total_removed += result['removed']
                total_kept += result['kept']
                processed += 1

                if result['removed_names']:
                    print(f"\n形态键清理结果 [{obj.name}]:")
                    for name in result['removed_names']:
                        print(f"  ✕ {name} (已删除)")
                    for name in result['kept_names']:
                        print(f"  ✓ {name} (保留)")

            if processed == 0:
                self.report({'INFO'}, "没有可处理的物体")
            elif total_removed > 0:
                self.report({'INFO'},
                           f"已处理 {processed} 个物体，删除 {total_removed} 个无效形态键，保留 {total_kept} 个有效形态键")
            else:
                self.report({'INFO'}, f"已处理 {processed} 个物体，所有形态键均有效，无需清理")

            return {'FINISHED'}

        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}

    def _clean_empty_shape_keys(self, obj, threshold):
        """删除与基础形态键无差异的形态键"""
        mesh = obj.data
        shape_keys = mesh.shape_keys
        key_blocks = shape_keys.key_blocks
        base_key = key_blocks[0]  # Basis

        total_verts = len(mesh.vertices)

        # 获取基础形态键顶点坐标
        base_coords = np.zeros(total_verts * 3)
        base_key.data.foreach_get('co', base_coords)
        base_coords = base_coords.reshape(-1, 3)

        # 收集需要删除的形态键名称（从后往前收集，避免删除时索引变化）
        removed_names = []
        kept_names = []

        # 遍历形态键与基础形态键逐顶点比对（带进度反馈）
        wm = bpy.context.window_manager
        total_keys = len(key_blocks)
        wm.progress_begin(0, total_keys)
        try:
            step = max(1, total_keys // 20)
            for sk_index, sk in enumerate(key_blocks):
                if sk == sk.relative_key:
                    kept_names.append(sk.name)
                    continue

                sk_coords = np.zeros(total_verts * 3)
                sk.data.foreach_get('co', sk_coords)
                sk_coords = sk_coords.reshape(-1, 3)

                diffs = np.linalg.norm(sk_coords - base_coords, axis=1)
                max_diff = np.max(diffs)

                if max_diff <= threshold:
                    removed_names.append(sk.name)
                else:
                    kept_names.append(sk.name)

                if sk_index % step == 0:
                    wm.progress_update(sk_index)
        finally:
            wm.progress_end()

        # 从后往前删除，避免索引变化问题
        for name in reversed(removed_names):
            obj.shape_key_remove(key_blocks[name])

        return {
            'removed': len(removed_names),
            'kept': len(kept_names),
            'removed_names': removed_names,
            'kept_names': kept_names,
        }


class O_ShapeKeysTransfer(bpy.types.Operator):
    bl_idname = "xqfa.shape_keys_transfer"
    bl_label = "传递形态键"
    bl_options = {'REGISTER', 'UNDO'}
    bl_description = "将选择物体A的所有形态键传递给活动物体B（顶点ID需一致）"

    def execute(self, context):
        selected_objs = context.selected_objects
        active_obj = context.active_object

        if len(selected_objs) != 2:
            self.report({'ERROR'}, "请选择2个网格物体")
            return {'CANCELLED'}

        if active_obj not in selected_objs:
            self.report({'ERROR'}, "活动物体必须是选中的物体之一")
            return {'CANCELLED'}

        source_obj = next(obj for obj in selected_objs if obj != active_obj)
        target_obj = active_obj

        if source_obj.type != 'MESH' or target_obj.type != 'MESH':
            self.report({'ERROR'}, "两个物体都必须是网格类型")
            return {'CANCELLED'}

        if not source_obj.data.shape_keys:
            self.report({'ERROR'}, "源物体没有形态键")
            return {'CANCELLED'}

        src_verts_count = len(source_obj.data.vertices)
        tgt_verts_count = len(target_obj.data.vertices)
        if src_verts_count != tgt_verts_count:
            self.report({'ERROR'}, f"顶点数不一致: 源{src_verts_count} ≠ 目标{tgt_verts_count}")
            return {'CANCELLED'}

        # 确保目标物体有形态键基础
        if not target_obj.data.shape_keys:
            target_obj.shape_key_add(name="Basis", from_mix=False)

        source_sks = source_obj.data.shape_keys.key_blocks
        target_sks = target_obj.data.shape_keys.key_blocks

        transferred = 0
        for src_sk in source_sks:
            if src_sk.name == "Basis":
                continue

            # 检查目标是否已有同名形态键，没有则创建
            tgt_sk = target_sks.get(src_sk.name)
            if not tgt_sk:
                tgt_sk = target_obj.shape_key_add(name=src_sk.name, from_mix=False)

            # 获取源形态键顶点数据
            src_data = np.zeros(src_verts_count * 3, dtype=np.float32)
            src_sk.data.foreach_get('co', src_data)

            # 写入目标形态键
            tgt_sk.data.foreach_set('co', src_data)

            transferred += 1

        self.report({'INFO'}, f"已传递 {transferred} 个形态键: {source_obj.name} → {target_obj.name}")
        return {'FINISHED'}

class O_ShapeKeysResetToZero(bpy.types.Operator):
    bl_idname = "xqfa.shape_keys_reset_to_zero"
    bl_label = "形态键归零"
    bl_description = "将所有选择物体的所有形态键值归零"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        selected_objs = [obj for obj in context.selected_objects if obj.type == 'MESH']

        if not selected_objs:
            self.report({'ERROR'}, "请选择至少一个网格物体")
            return {'CANCELLED'}

        total_reset = 0
        processed = 0

        for obj in selected_objs:
            if not obj.data.shape_keys:
                continue

            key_blocks = obj.data.shape_keys.key_blocks
            obj_reset = 0
            for sk in key_blocks:
                if sk == sk.relative_key:
                    continue
                if sk.value != 0.0:
                    sk.value = 0.0
                    obj_reset += 1

            if obj_reset > 0:
                total_reset += obj_reset
                processed += 1
                print(f"形态键归零 [{obj.name}]: 已归零 {obj_reset} 个形态键")

        if total_reset == 0:
            self.report({'INFO'}, "所有形态键值已为0，无需处理")
        else:
            self.report({'INFO'}, f"已处理 {processed} 个物体，归零 {total_reset} 个形态键")

        return {'FINISHED'}


class O_ShapeKeysSplitLR(bpy.types.Operator):
    bl_idname = "xqfa.shape_keys_split_lr"
    bl_label = "左右拆分"
    bl_description = ("以活动形态键为基础，按顶点X坐标拆分成两个新形态键：\n"
                     "x>0 的顶点位移存入 {名称}_L，x<0 的存入 {名称}_R\n"
                     "左右判断基于基础形态键的顶点X坐标；x==0 的中心线顶点位移会同时保留在两个形态键中")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj and obj.type == 'MESH' and obj.data.shape_keys and obj.active_shape_key

    def execute(self, context):
        try:
            obj = context.active_object
            mesh = obj.data
            active_sk = obj.active_shape_key

            if active_sk == active_sk.relative_key:
                self.report({'ERROR'}, "基础形态键不能拆分，请选择其他形态键")
                return {'CANCELLED'}

            total_verts = len(mesh.vertices)

            # 基础形态键顶点坐标（绝对坐标；sk.data 存储绝对坐标，位移需减去基础坐标）
            basis_coords = np.zeros(total_verts * 3)
            active_sk.relative_key.data.foreach_get('co', basis_coords)
            basis_coords = basis_coords.reshape(-1, 3)

            # 活动形态键顶点坐标
            sk_coords = np.zeros(total_verts * 3)
            active_sk.data.foreach_get('co', sk_coords)
            sk_coords = sk_coords.reshape(-1, 3)

            # 位移 = 形态键坐标 - 基础坐标
            displacement = sk_coords - basis_coords

            # 按基础形态键的X坐标判断左右（用静止位置判断，避免顶点越过中线时左右颠倒）
            xs = basis_coords[:, 0]
            mask_left = xs > 0.0
            mask_right = xs < 0.0
            mask_center = xs == 0.0

            if not np.any(mask_left | mask_center):
                self.report({'ERROR'}, "没有X>0或X==0的顶点，无法创建左侧(_L)形态键")
                return {'CANCELLED'}
            if not np.any(mask_right | mask_center):
                self.report({'ERROR'}, "没有X<0或X==0的顶点，无法创建右侧(_R)形态键")
                return {'CANCELLED'}

            displaced = np.linalg.norm(displacement, axis=1) > 0.0
            left_affected = int(np.count_nonzero(displaced & mask_left))
            right_affected = int(np.count_nonzero(displaced & mask_right))
            center_affected = int(np.count_nonzero(displaced & mask_center))

            created = []
            key_blocks = mesh.shape_keys.key_blocks
            active_idx = key_blocks.find(active_sk.name)
            for offset, (suffix, mask) in enumerate(
                (("_L", mask_left | mask_center), ("_R", mask_right | mask_center)), start=1
            ):
                new_sk = obj.shape_key_add(name=f"{active_sk.name}{suffix}", from_mix=False)
                new_sk.value = 0.0  # 新建形态键默认值为1，这里归零避免改变当前显示
                new_coords = basis_coords.copy()
                new_coords[mask] += displacement[mask]
                new_sk.data.foreach_set('co', new_coords.flatten())
                new_sk.data.update()

                # 新形态键默认追加在末尾，这里上移放到活动形态键下方
                obj.active_shape_key_index = key_blocks.find(new_sk.name)
                while key_blocks.find(new_sk.name) > active_idx + offset:
                    bpy.ops.object.shape_key_move(type='UP')

                created.append(new_sk.name)

            # 开启"单独活动形态键"时，新建形态键可能导致原始活动形态键移到首位，移回原位
            current_idx = key_blocks.find(active_sk.name)
            if current_idx != active_idx:
                obj.active_shape_key_index = current_idx
                diff = current_idx - active_idx
                if diff > 0:
                    for _ in range(diff):
                        bpy.ops.object.shape_key_move(type='UP')
                else:
                    for _ in range(-diff):
                        bpy.ops.object.shape_key_move(type='DOWN')

            self.report(
                {'INFO'},
                f"已创建 {created[0]} 和 {created[1]}（位移顶点: 左{left_affected}, 右{right_affected}, 中心{center_affected}）"
            )
            return {'FINISHED'}

        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}


class O_ShapeKeysCopyNames(bpy.types.Operator):
    bl_idname = "xqfa.shape_keys_copy_names"
    bl_label = "复制形态键名称"
    bl_description = "复制活动物体所有形态键名称到剪贴板"

    @classmethod
    def poll(cls, context):
        """检查是否满足操作条件"""
        obj = context.active_object
        return obj and obj.type == 'MESH' and obj.data.shape_keys

    def execute(self, context):
        obj = context.active_object
        key_blocks = obj.data.shape_keys.key_blocks
        if not key_blocks:
            self.report({'WARNING'}, "物体没有形态键")
            return {"CANCELLED"}

        # 收集所有形态键名称
        sk_names = [sk.name for sk in key_blocks]
        output_text = "\n".join(sk_names)

        # 打印到控制台
        print(f"物体 {obj.name} 的形态键名称:")
        print(output_text)

        # 复制到Blender剪贴板
        try:
            context.window_manager.clipboard = output_text
            self.report({'INFO'}, f"已复制 {len(sk_names)} 个形态键名称到剪贴板")
        except Exception as e:
            self.report({'ERROR'}, f"复制到剪贴板失败: {str(e)}")
            return {"CANCELLED"}

        return {"FINISHED"}


class O_ShapeKeysRenameByCSV(bpy.types.Operator, ImportHelper):
    bl_idname = "xqfa.shape_keys_rename_by_csv"
    bl_label = "CSV重命名"
    bl_description = "导入CSV并按对应关系重命名活动物体的形态键"
    bl_options = {'REGISTER', 'UNDO'}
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
        description="重命名前的形态键名称所在的列号（从1开始）",
        default=1,
        min=1,
    )
    col_dst: bpy.props.IntProperty(
        name="目标名称列",
        description="重命名后的形态键名称所在的列号（从1开始）",
        default=2,
        min=1,
    )

    def draw(self, context):
        _draw_csv_import_ui(self.layout, self, (
            ("col_src", "源", "源名称", 'COLLECTION_COLOR_03'),
            ("col_dst", "目", "目标名称", 'COLLECTION_COLOR_07'),
        ))

    def execute(self, context):
        target_obj = context.active_object
        if not target_obj or target_obj.type != 'MESH':
            self.report({'ERROR'}, "请先选中一个网格物体")
            return {'CANCELLED'}
        if not target_obj.data.shape_keys:
            self.report({'ERROR'}, "物体没有形态键")
            return {'CANCELLED'}

        csv_data, err = _read_csv_file(self.filepath)
        if err:
            self.report({'ERROR'}, err)
            return {'CANCELLED'}

        src_col = _col_index(self.col_src)
        dst_col = _col_index(self.col_dst)
        need_col = max(src_col, dst_col)
        sk_mapping = {}
        skipped_rows = 0
        for row in (csv_data[1:] if self.skip_first_row else csv_data):
            if len(row) <= need_col:
                skipped_rows += 1
                continue
            key = str(row[src_col]).strip()
            value = str(row[dst_col]).strip()
            if not key or not value or key == "None" or value == "None":
                continue
            sk_mapping[key] = value

        if not sk_mapping:
            self.report({'ERROR'}, "CSV中没有有效的重命名映射")
            return {'CANCELLED'}

        key_blocks = target_obj.data.shape_keys.key_blocks
        rename_count = 0
        for current_name, change_name in sk_mapping.items():
            try:
                key_blocks[current_name].name = change_name
                rename_count += 1
            except Exception:
                self.report({'WARNING'}, f"{current_name} 不存在，已跳过")

        # 存储映射记录
        scene = context.scene
        mappings = scene.xqfa_shape_key_mappings
        item = mappings.add()
        item.label = f"重命名映射 {len(mappings)}"
        item.expanded = False
        for current_name, change_name in sk_mapping.items():
            p = item.pairs.add()
            p.left_name = current_name
            p.right_name = change_name
            p.similarity = ""

        self.report({'INFO'}, f"已重命名 {rename_count} 个形态键")
        if skipped_rows:
            self.report({'WARNING'}, f"有 {skipped_rows} 行列宽不足已跳过")
        return {'FINISHED'}


class XQFA_OT_ApplyAsShapekey(bpy.types.Operator):
    bl_idname = "xqfa.apply_as_shapekey"
    bl_label = "应用为形态键"
    bl_description = "将当前骨架的姿态应用为目标物体的形态键"
    bl_options = {'REGISTER', 'UNDO'}
    
    def find_armature_modifier(self, obj):
        """查找物体的骨架修改器"""
        armature_modifiers = [mod for mod in obj.modifiers if mod.type == 'ARMATURE']
        
        if not armature_modifiers:
            self.report({'ERROR'}, "物体没有骨架修改器")
            return None
            
        if len(armature_modifiers) > 1:
            self.report({'ERROR'}, "物体有多个骨架修改器")
            return None
            
        return armature_modifiers[0]
    
    def execute(self, context):
        # 检查目标物体
        try:
            obj = bpy.data.objects.get(context.scene.sk_source_mesh.name)
        except Exception:
            self.report({'ERROR'}, "似乎没有选择对象") 
            return {'FINISHED'}
            
        
        # 查找骨架修改器
        armature_mod = self.find_armature_modifier(obj)
        if not armature_mod:
            return {'CANCELLED'}
            
        armature = armature_mod.object
        if not armature:
            self.report({'ERROR'}, "骨架修改器没有指定骨架")
            return {'CANCELLED'}
            
        # 切换到物体模式
        bpy.ops.object.mode_set(mode='OBJECT')
        bpy.context.view_layer.objects.active = obj

        # 确保物体有形态键
        if not obj.data.shape_keys:
            obj.shape_key_add(name="Basis", from_mix=False)
            
        # 使用骨架修改器的保存为形态键功能
        try:
            bpy.ops.object.modifier_apply_as_shapekey(keep_modifier=True, modifier=armature_mod.name)
            self.report({'INFO'}, f"已为 {obj.name} 从骨架修改器创建形态键")
        except Exception as e:
            self.report({'ERROR'}, f"应用形态键失败: {str(e)}")
            return {'CANCELLED'}
        finally:
            # 切换回姿态模式并清空变换
            bpy.context.view_layer.update()
            bpy.context.view_layer.objects.active = armature
            bpy.ops.object.mode_set(mode='POSE')
            bpy.ops.pose.select_all(action='SELECT')
            bpy.ops.pose.transforms_clear()
        
        return {'FINISHED'}

classes = (
    XqfaShapeKeyPairItem,
    XqfaShapeKeyMappingItem,
    XqfaShapeKeyMapRow,
    SKPairList,
    SKShapeKeyMapList,
    DATA_PT_shape_key_tools,
    O_ShapeKeysMatchRename,
    O_ShapeKeyMappingRemove,
    O_ShapeKeyMappingApply,
    O_ShapeKeyMappingReorder,
    O_ShapeKeyMappingAdd,
    O_ShapeKeyMapSyncRow,
    O_ShapeKeyMapSelectSide,
    O_ShapeKeyMapAlign,
    O_ShapeKeyMapRecordLocked,
    O_ShapeKeyMapRestoreLocks,
    O_ShapeKeysSortMatch,
    O_ShapeKeysRenameByOrder,
    O_ShapeKeysSelectAffectedVertices,
    O_ShapeKeysClean,
    O_ShapeKeysTransfer,
    O_ShapeKeysResetToZero,
    O_ShapeKeysSplitLR,
    O_ShapeKeysCopyNames,
    O_ShapeKeysRenameByCSV,
    XQFA_OT_ApplyAsShapekey,
)

def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    
    bpy.types.Scene.xqfa_shape_key_mappings = bpy.props.CollectionProperty(
        type=XqfaShapeKeyMappingItem,
        name="形态键映射记录",
    )

    bpy.types.Scene.sk_source_mesh = PointerProperty(
        description="选择编辑形态键的物体",
        type=bpy.types.Object, 
        poll=XQFA_Utils.is_mesh
    )

    bpy.types.Scene.sk_map_rows = bpy.props.CollectionProperty(
        type=XqfaShapeKeyMapRow,
        name="映射形态键行",
    )

    bpy.types.Scene.sk_map_source_mesh = PointerProperty(
        description="映射形态键的源物体（左列形态键来源）",
        type=bpy.types.Object,
        poll=XQFA_Utils.is_mesh,
        update=_on_map_object_changed,
    )

    bpy.types.Scene.sk_map_target_mesh = PointerProperty(
        description="映射形态键的目标物体（右列形态键来源）",
        type=bpy.types.Object,
        poll=XQFA_Utils.is_mesh,
        update=_on_map_object_changed,
    )

    bpy.types.Scene.sk_map_list_active = bpy.props.IntProperty(
        name="列表活动行",
        default=0,
        min=0,
    )

    bpy.types.Scene.sk_map_record = bpy.props.EnumProperty(
        name="映射记录",
        description="选择要写入的映射记录",
        items=_sk_mapping_record_items,
        default=0,
    )


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    
    if hasattr(bpy.types.Scene, 'xqfa_shape_key_mappings'):
        del bpy.types.Scene.xqfa_shape_key_mappings

    if hasattr(bpy.types.Scene, 'sk_map_record'):
        del bpy.types.Scene.sk_map_record
    if hasattr(bpy.types.Scene, 'sk_map_list_active'):
        del bpy.types.Scene.sk_map_list_active
    # 清理旧版本遗留属性
    for legacy in ('sk_map_right_active', 'sk_map_left_active'):
        if hasattr(bpy.types.Scene, legacy):
            delattr(bpy.types.Scene, legacy)
    if hasattr(bpy.types.Scene, 'sk_map_target_mesh'):
        del bpy.types.Scene.sk_map_target_mesh
    if hasattr(bpy.types.Scene, 'sk_map_source_mesh'):
        del bpy.types.Scene.sk_map_source_mesh
    if hasattr(bpy.types.Scene, 'sk_map_rows'):
        del bpy.types.Scene.sk_map_rows

    del bpy.types.Scene.sk_source_mesh