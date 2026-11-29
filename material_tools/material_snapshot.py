# type: ignore
import re

import bpy


# --- 属性组 ---

class SnapshotLinkItem(bpy.types.PropertyGroup):
    """存储单条连接的信息"""
    from_node: bpy.props.StringProperty()
    from_socket: bpy.props.StringProperty()
    from_socket_index: bpy.props.IntProperty()
    to_node: bpy.props.StringProperty()
    to_socket: bpy.props.StringProperty()
    to_socket_index: bpy.props.IntProperty()
    is_muted: bpy.props.BoolProperty()


class SnapshotNodeItem(bpy.types.PropertyGroup):
    """存储节点静音状态"""
    node_name: bpy.props.StringProperty()
    is_muted: bpy.props.BoolProperty()


class SnapshotMaterialItem(bpy.types.PropertyGroup):
    """存储单个材质的连接快照"""
    material_name: bpy.props.StringProperty()
    links: bpy.props.CollectionProperty(type=SnapshotLinkItem)
    nodes_muted: bpy.props.CollectionProperty(type=SnapshotNodeItem)


class MaterialSnapshotItem(bpy.types.PropertyGroup):
    """存储一个快照（包含多个材质）"""
    name: bpy.props.StringProperty(name="快照名称")
    materials: bpy.props.CollectionProperty(type=SnapshotMaterialItem)


# --- 辅助函数 ---

AUTO_BACKUP_NAME = "恢复前自动备份"


def _next_snapshot_name(snapshots):
    """生成唯一快照名：解析现有"快照_N"格式，取最大数字后缀+1，
    避免删除中间快照后按数量命名造成重名"""
    max_num = 0
    existing_names = set()
    for s in snapshots:
        existing_names.add(s.name)
        m = re.fullmatch(r"快照_(\d+)", s.name)
        if m:
            max_num = max(max_num, int(m.group(1)))
    candidate = max_num + 1
    # 防御手动改名的快照占用同名
    while f"快照_{candidate}" in existing_names:
        candidate += 1
    return f"快照_{candidate}"


def _capture_material_links(mat, mat_snap):
    """记录单个材质当前的连接与节点静音状态到快照条目"""
    for link in mat.node_tree.links:
        item = mat_snap.links.add()
        item.from_node = link.from_node.name
        item.from_socket = link.from_socket.name
        item.from_socket_index = list(link.from_node.outputs).index(link.from_socket)
        item.to_node = link.to_node.name
        item.to_socket = link.to_socket.name
        item.to_socket_index = list(link.to_node.inputs).index(link.to_socket)
        item.is_muted = getattr(link, 'is_muted', False)

    for node in mat.node_tree.nodes:
        n_item = mat_snap.nodes_muted.add()
        n_item.node_name = node.name
        n_item.is_muted = node.mute


# --- 操作符 ---

class XQFA_OT_take_snapshot(bpy.types.Operator):
    """记录选中物体所有材质的连接状态"""
    bl_idname = "xqfa.take_material_snapshot"
    bl_label = "拍摄快照"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        selected = [obj for obj in context.selected_objects if obj.type in {'MESH', 'CURVE', 'SURFACE', 'META', 'FONT'}]
        if not selected:
            self.report({'WARNING'}, "未选中可用的物体")
            return {'CANCELLED'}

        snapshots = context.scene.material_snapshots
        snap = snapshots.add()

        # 生成快照名称：取现有"快照_N"后缀最大值+1，保证唯一
        snap.name = _next_snapshot_name(snapshots)

        collected_mats = set()
        for obj in selected:
            for slot in obj.material_slots:
                mat = slot.material
                if not mat or not mat.use_nodes or mat.name in collected_mats:
                    continue
                collected_mats.add(mat.name)

                mat_snap = snap.materials.add()
                mat_snap.material_name = mat.name
                _capture_material_links(mat, mat_snap)

        if not collected_mats:
            snapshots.remove(len(snapshots) - 1)
            self.report({'WARNING'}, "选中物体没有带节点树的材质")
            return {'CANCELLED'}

        self.report({'INFO'}, f"已拍摄快照: {snap.name}，包含 {len(collected_mats)} 个材质")
        return {'FINISHED'}


class XQFA_OT_apply_snapshot(bpy.types.Operator):
    """恢复选中快照的连接状态"""
    bl_idname = "xqfa.apply_material_snapshot"
    bl_label = "应用快照"
    bl_options = {'REGISTER', 'UNDO'}

    snapshot_name: bpy.props.StringProperty()

    def execute(self, context):
        scene = context.scene
        snapshots = scene.material_snapshots
        # 先将选中项移动到点击的项
        idx = next((i for i, s in enumerate(snapshots) if s.name == self.snapshot_name), -1)
        if idx < 0:
            self.report({'ERROR'}, "未找到快照")
            return {'CANCELLED'}
        scene.material_snapshot_index = idx

        snap = snapshots[idx]
        restored = 0
        failed = 0
        skipped = 0

        # 恢复前自动备份：对将被修改的材质先记录当前状态（替换上一个自动备份），
        # 这样用户误恢复后可再应用此备份回退。
        # 应用"恢复前自动备份"本身时不再重新备份，否则会覆盖真正的前置状态。
        if snap.name != AUTO_BACKUP_NAME:
            backup = None
            for s in snapshots:
                if s.name == AUTO_BACKUP_NAME:
                    backup = s
                    break
            if backup is None:
                backup = snapshots.add()
                backup.name = AUTO_BACKUP_NAME
            else:
                backup.materials.clear()
            for mat_snap in snap.materials:
                mat = bpy.data.materials.get(mat_snap.material_name)
                if not mat or not mat.use_nodes:
                    continue
                b_mat = backup.materials.add()
                b_mat.material_name = mat.name
                _capture_material_links(mat, b_mat)

        for mat_snap in snap.materials:
            mat = bpy.data.materials.get(mat_snap.material_name)
            if not mat or not mat.use_nodes:
                failed += 1
                continue

            nodes = mat.node_tree.nodes
            links = mat.node_tree.links

            # 清除所有现有连接
            for link in list(links):
                links.remove(link)

            # 重建连接
            for link_item in mat_snap.links:
                from_node = nodes.get(link_item.from_node)
                to_node = nodes.get(link_item.to_node)
                if not from_node or not to_node:
                    skipped += 1
                    continue

                # 优先用名称查找，回退用索引（索引越界或为负则跳过）
                from_socket = from_node.outputs.get(link_item.from_socket)
                if from_socket is None and 0 <= link_item.from_socket_index < len(from_node.outputs):
                    from_socket = from_node.outputs[link_item.from_socket_index]

                to_socket = to_node.inputs.get(link_item.to_socket)
                if to_socket is None and 0 <= link_item.to_socket_index < len(to_node.inputs):
                    to_socket = to_node.inputs[link_item.to_socket_index]

                if from_socket is None or to_socket is None:
                    skipped += 1
                    continue

                new_link = links.new(from_socket, to_socket)
                if hasattr(new_link, 'is_muted'):
                    new_link.is_muted = link_item.is_muted

            # 恢复节点静音状态
            for n_item in mat_snap.nodes_muted:
                node = nodes.get(n_item.node_name)
                if node:
                    node.mute = n_item.is_muted

            restored += 1

        msg = (f"已应用快照: {snap.name}，恢复 {restored} 个材质" +
               (f"，{failed} 个材质未找到" if failed else ""))
        if skipped:
            self.report({'WARNING'}, msg + f"，跳过 {skipped} 条无效连接")
        else:
            self.report({'INFO'}, msg)
        return {'FINISHED'}


class XQFA_OT_remove_snapshot(bpy.types.Operator):
    """删除选中的快照"""
    bl_idname = "xqfa.remove_material_snapshot"
    bl_label = "删除快照"
    bl_options = {'REGISTER', 'UNDO'}

    snapshot_name: bpy.props.StringProperty()

    def execute(self, context):
        scene = context.scene
        snapshots = scene.material_snapshots
        idx = next((i for i, s in enumerate(snapshots) if s.name == self.snapshot_name), -1)
        if idx < 0:
            return {'CANCELLED'}
        scene.material_snapshot_index = idx
        name = snapshots[idx].name
        snapshots.remove(idx)
        if scene.material_snapshot_index >= len(snapshots):
            scene.material_snapshot_index = max(0, len(snapshots) - 1)
        self.report({'INFO'}, f"已删除快照: {name}")
        return {'FINISHED'}


# --- UI 列表 ---

class XQFA_UL_material_snapshots(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname):
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False, icon='MATERIAL')
        op = row.operator(XQFA_OT_apply_snapshot.bl_idname, text="", icon='PLAY')
        op.snapshot_name = item.name
        op2 = row.operator(XQFA_OT_remove_snapshot.bl_idname, text="", icon='TRASH')
        op2.snapshot_name = item.name


# --- 面板 ---

class XQFA_PT_material_snapshot(bpy.types.Panel):
    bl_label = "材质连接快照"
    bl_space_type = 'NODE_EDITOR'
    bl_region_type = 'UI'
    bl_category = "XQFA"

    def draw(self, context):
        layout = self.layout
        scene = context.scene

        row = layout.row()
        row.template_list(
            "XQFA_UL_material_snapshots", "",
            scene, "material_snapshots",
            scene, "material_snapshot_index",
            rows=5
        )

        col = row.column(align=True)
        col.operator(XQFA_OT_take_snapshot.bl_idname, icon='ADD', text="")
        snap_idx = scene.material_snapshot_index
        if snap_idx < len(scene.material_snapshots):
            col.operator(XQFA_OT_remove_snapshot.bl_idname, icon='REMOVE', text="").snapshot_name = scene.material_snapshots[snap_idx].name

        # 选中快照信息
        if scene.material_snapshots and scene.material_snapshot_index < len(scene.material_snapshots):
            snap = scene.material_snapshots[scene.material_snapshot_index]
            box = layout.box()
            box.label(text=f"材质数: {len(snap.materials)}", icon='MATERIAL')
            total_links = sum(len(m.links) for m in snap.materials)
            box.label(text=f"连接数: {total_links}", icon='LINKED')


# --- 注册 ---

classes = (
    SnapshotLinkItem,
    SnapshotNodeItem,
    SnapshotMaterialItem,
    MaterialSnapshotItem,
    XQFA_OT_take_snapshot,
    XQFA_OT_apply_snapshot,
    XQFA_OT_remove_snapshot,
    XQFA_UL_material_snapshots,
    XQFA_PT_material_snapshot,
)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.material_snapshots = bpy.props.CollectionProperty(type=MaterialSnapshotItem)
    bpy.types.Scene.material_snapshot_index = bpy.props.IntProperty()


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    if hasattr(bpy.types.Scene, 'material_snapshots'):
        del bpy.types.Scene.material_snapshots
    if hasattr(bpy.types.Scene, 'material_snapshot_index'):
        del bpy.types.Scene.material_snapshot_index
