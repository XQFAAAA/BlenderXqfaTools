# type: ignore
import bpy
import bmesh
import bisect
import mathutils
from mathutils import Vector
import math
from typing import Dict, List, Optional, Tuple
from ..panel import panel_is_visible

class DATA_PT_uv_map_tools(bpy.types.Panel):
    bl_label = "UV贴图"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 10

    @classmethod
    def poll(cls, context):
        # 分类按钮选中“UV贴图”时显示
        return panel_is_visible(context, 'UVMap')

    def draw(self, context):
        layout = self.layout
        obj = context.object

        if obj is not None and obj.type == 'MESH' and obj.data is not None:
            # 原生式UV贴图列表：行内改名 + 渲染标记，点击行切换活动UV
            _uv_sync_from_active(context)
            mesh = obj.data
            uv_layers = mesh.uv_layers

            row = layout.row()
            row.template_list(
                "XQFA_UL_UVMaps", "xqfa_uvmaps",
                mesh, "uv_layers",
                uv_layers, "active_index",
                rows=min(max(len(uv_layers), 2), 5),
            )
            side = row.column(align=True)
            side.operator(O_AddUVMaps.bl_idname, text="", icon='ADD')
            side.operator(O_RemoveUVMaps.bl_idname, text="", icon='REMOVE')

            selected_meshes = _uv_selected_meshes(context)
            if len(selected_meshes) > 1:
                layout.label(text=f"批量同步：{len(selected_meshes)} 个网格物体", icon='OBJECT_DATA')
        else:
            layout.label(text="请选择一个网格物体", icon='INFO')

        layout.separator()
        col = layout.column(align=True)
        col.operator(XQFA_OT_OctahedralUV.bl_idname, icon='UV')
        col.operator(XQFA_OT_ScaleUVIslands.bl_idname, icon='UV_DATA')
        col.operator(XQFA_OT_ProjectUVFromView.bl_idname, icon='UV_DATA')


# 原生式UV贴图列表：记录活动网格上一次的活动UV / 渲染UV，
# 面板绘制时检测变化并按名称批量同步到其他选中网格
_uv_state: Dict[str, Tuple[Optional[str], Optional[str]]] = {}


def _uv_selected_meshes(context) -> List[bpy.types.Object]:
    return [obj for obj in context.selected_objects if obj.type == 'MESH' and obj.data]


def _uv_state_of(mesh) -> Tuple[Optional[str], Optional[str]]:
    return (
        mesh.uv_layers.active.name if mesh.uv_layers.active else None,
        next((layer.name for layer in mesh.uv_layers if layer.active_render), None),
    )


def _uv_apply_state(state: Tuple[Optional[str], Optional[str]]) -> None:
    """按名称把活动UV与渲染UV同步到所有选中网格"""
    active_name, render_name = state
    context = bpy.context
    for obj in _uv_selected_meshes(context):
        uv_layers = obj.data.uv_layers
        if active_name in uv_layers and (uv_layers.active is None or uv_layers.active.name != active_name):
            uv_layers.active = uv_layers[active_name]
        if render_name in uv_layers and not uv_layers[render_name].active_render:
            uv_layers[render_name].active_render = True
    if context.screen:
        for area in context.screen.areas:
            area.tag_redraw()


def _uv_sync_from_active(context) -> None:
    """检测活动网格的活动/渲染UV变化，延迟批量同步到其他选中网格"""
    obj = context.object
    if obj is None or obj.type != 'MESH' or obj.data is None:
        return
    for name in [name for name in _uv_state if name not in bpy.data.meshes]:
        del _uv_state[name]
    mesh = obj.data
    current = _uv_state_of(mesh)
    previous = _uv_state.get(mesh.name)
    _uv_state[mesh.name] = current
    if previous is None or previous == current:
        return
    if len(_uv_selected_meshes(context)) <= 1:
        return
    bpy.app.timers.register(lambda: _uv_apply_state(current), first_interval=0)


class XQFA_UL_UVMaps(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        if self.layout_type not in {'DEFAULT', 'COMPACT'}:
            return
        layout.prop(item, "name", text="", emboss=False, icon='GROUP_UVS')
        layout.prop(
            item,
            "active_render",
            text="",
            emboss=False,
            icon='RESTRICT_RENDER_OFF' if item.active_render else 'RESTRICT_RENDER_ON',
        )


class O_AddUVMaps(bpy.types.Operator):
    bl_idname = "xqfa.add_uv_map"
    bl_label = "新建UV贴图"
    bl_description = "为所有选中网格新建UV贴图，名称在各物体间唯一，并设为活动UV"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return any(obj.type == 'MESH' for obj in context.selected_objects)

    def execute(self, context):
        mesh_objs = _uv_selected_meshes(context)
        if not mesh_objs:
            self.report({'WARNING'}, "请先选择网格物体")
            return {'CANCELLED'}

        # 名称在所有选中物体间去重，保证批量操作后各物体的UV名称一致
        used_names = {layer.name for obj in mesh_objs for layer in obj.data.uv_layers}
        name = "UVMap"
        index = 1
        while name in used_names:
            name = f"UVMap.{index:03d}"
            index += 1

        added = 0
        for obj in mesh_objs:
            uv_layers = obj.data.uv_layers
            new_layer = uv_layers.new(name=name)
            if new_layer is None:
                self.report({'WARNING'}, f"物体 {obj.name} 新建UV失败：网格没有面或已达8个UV上限")
                continue
            uv_layers.active = new_layer
            added += 1

        for area in context.screen.areas:
            area.tag_redraw()
        context.view_layer.update()
        self.report({'INFO'}, f"已为 {added}/{len(mesh_objs)} 个物体新建UV贴图 {name}")
        return {'FINISHED'} if added else {'CANCELLED'}

class O_RemoveUVMaps(bpy.types.Operator):
    bl_idname = "xqfa.uv_map_remove"
    bl_label = "删除UV贴图"
    bl_description = "删除所有选中网格中与活动UV同名的UV贴图"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        obj = context.object
        return (obj is not None and obj.type == 'MESH'
                and obj.data is not None and obj.data.uv_layers.active is not None)

    def execute(self, context):
        active_obj = context.active_object
        if active_obj is None or active_obj.type != 'MESH' or not active_obj.data.uv_layers.active:
            self.report({'WARNING'}, "没有可删除的活动UV")
            return {'CANCELLED'}

        name = active_obj.data.uv_layers.active.name
        removed = 0

        for obj in _uv_selected_meshes(context):
            uv_layers = obj.data.uv_layers
            if name not in uv_layers:
                continue
            uv_layers.remove(uv_layers[name])
            removed += 1

            # 确保删除后仍有活动UV和渲染UV
            if len(uv_layers) > 0 and uv_layers.active is None:
                uv_layers.active = uv_layers[0]
            if len(uv_layers) > 0 and not any(layer.active_render for layer in uv_layers):
                uv_layers[0].active_render = True

        # 强制刷新所有区域
        for area in context.screen.areas:
            area.tag_redraw()
        context.view_layer.update()
        self.report({'INFO'}, f"已删除 {removed} 个UV贴图（{name}）")
        return {'FINISHED'} if removed else {'CANCELLED'}

class XQFA_OT_ProjectUVFromView(bpy.types.Operator):
    """将选中物体的活动UV设为TEXCOORD3.xy并按当前视角投影"""
    bl_idname = "xqfa.uv_project_from_view"
    bl_label = "视角投影UV"
    bl_description = ("对所有选中物体\n"
                      "将活动UV设置为TEXCOORD3.xy（没有则新建）\n"
                      "进入编辑模式全选面，并按当前视角投影UV\n"
                      "整体计算UV包围框，按高度等比缩放至0.95并移至UV中心(0.5, 0.5)")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.selected_objects is not None and len(context.selected_objects) > 0

    def execute(self, context):
        # 确保处于物体模式（数据一致）
        if context.object and context.object.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')

        target_name = "TEXCOORD3.xy"
        project_objs = []

        for obj in context.selected_objects:
            if obj.type != 'MESH':
                continue
            uv_layers = obj.data.uv_layers
            if target_name in uv_layers:
                uv_layers.active = uv_layers[target_name]
            else:
                new_layer = uv_layers.new(name=target_name)
                if new_layer is None:
                    self.report({'WARNING'}, f"物体 {obj.name} 新建 {target_name} 失败：网格没有面或已达8个UV上限")
                    continue
                uv_layers.active = new_layer
            project_objs.append(obj)

        if not project_objs:
            self.report({'WARNING'}, "没有可处理的网格物体")
            return {'CANCELLED'}

        # project_from_view 依赖3D视口的区域数据计算投影矩阵，
        # 面板按钮点击时 context.region 是UI区域，需临时覆盖为3D视口的WINDOW区域
        screen = context.screen
        area = context.area
        if area is None or area.type != 'VIEW_3D':
            area = next((a for a in screen.areas if a.type == 'VIEW_3D'), None) if screen else None
        if area is None:
            self.report({'WARNING'}, "找不到3D视口，无法按视角投影")
            return {'CANCELLED'}
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)

        # 进入（多物体）编辑模式，全选所有面，按当前视角投影UV
        context.view_layer.objects.active = project_objs[0]
        for obj in project_objs:
            obj.select_set(True)
        with context.temp_override(area=area, region=region):
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_all(action='SELECT')
            bpy.ops.uv.project_from_view()
            bpy.ops.object.mode_set(mode='OBJECT')

        # 整体计算UV包围框：按高度等比缩放至0.95，并把包围框中心移到UV中心(0.5, 0.5)
        if not self._fit_uv_joint(project_objs):
            self.report({'WARNING'}, "UV包围框高度为0或无UV数据，已跳过缩放居中")

        # 强制刷新所有区域
        for a in context.screen.areas:
            a.tag_redraw()
        context.view_layer.update()
        self.report({'INFO'}, f"处理完成: {len(project_objs)}个物体, 活动UV已设为{target_name}, 视角投影并缩放0.95居中")
        return {'FINISHED'}

    @staticmethod
    def _fit_uv_joint(objs, target_height=0.95, center=(0.5, 0.5)):
        """将多个物体的活动UV视为整体：等比缩放使包围框高度为target_height，并把包围框中心移到center"""
        flats = []
        for obj in objs:
            uv_data = obj.data.uv_layers.active.data
            count = len(uv_data)
            if count == 0:
                continue
            flat = [0.0] * (count * 2)
            uv_data.foreach_get("uv", flat)
            flats.append((uv_data, flat))

        if not flats:
            return False

        min_u = min_v = math.inf
        max_u = max_v = -math.inf
        for _, flat in flats:
            for i in range(0, len(flat), 2):
                u = flat[i]
                v = flat[i + 1]
                if u < min_u:
                    min_u = u
                if u > max_u:
                    max_u = u
                if v < min_v:
                    min_v = v
                if v > max_v:
                    max_v = v

        box_h = max_v - min_v
        if box_h < 1e-9:
            return False

        scale = target_height / box_h
        center_u = (min_u + max_u) * 0.5
        center_v = (min_v + max_v) * 0.5

        for uv_data, flat in flats:
            for i in range(0, len(flat), 2):
                flat[i] = (flat[i] - center_u) * scale + center[0]
                flat[i + 1] = (flat[i + 1] - center_v) * scale + center[1]
            uv_data.foreach_set("uv", flat)
        return True

def unit_vector_to_octahedron(n):
    """
    Converts a unit vector to octahedron coordinates.
    n is a mathutils.Vector
    """
    # 确保输入是单位向量
    if n.length_squared > 1e-10:
        n.normalize()
    else:
        return Vector((0.0, 0.0))
    
    # 计算L1范数
    l1_norm = abs(n.x) + abs(n.y) + abs(n.z)
    if l1_norm < 1e-10:
        return Vector((0.0, 0.0))
    
    # 投影到八面体平面
    x = n.x / l1_norm
    y = n.y / l1_norm
    
    # 负半球映射（仅在z<0时应用）
    if n.z < 0:
        # 使用精确的符号函数
        sign_x = math.copysign(1.0, x)
        sign_y = math.copysign(1.0, y)
        
        # 原始映射公式（保留在z=0处的良好行为）
        new_x = (1.0 - abs(y)) * sign_x
        new_y = (1.0 - abs(x)) * sign_y
        
        # 直接应用新坐标（移除过渡插值）
        x = new_x
        y = new_y
    
    return Vector((x, y))

def calc_smooth_normals(mesh):
    """计算平滑法线（角度加权平均）"""
    vertex_normals = {}
    
    # 使用顶点索引作为键（避免浮点精度问题）
    for i, vert in enumerate(mesh.vertices):
        vertex_normals[i] = Vector((0, 0, 0))
    
    # 计算每个面的法线并加权累加到顶点
    for poly in mesh.polygons:
        verts = [mesh.vertices[i] for i in poly.vertices]
        face_normal = poly.normal
        
        for i, vert in enumerate(verts):
            # 获取相邻边向量
            v1 = verts[(i+1) % len(verts)].co - vert.co
            v2 = verts[(i-1) % len(verts)].co - vert.co
            
            # 计算角度权重
            v1_len = v1.length
            v2_len = v2.length
            if v1_len > 1e-6 and v2_len > 1e-6:
                v1.normalize()
                v2.normalize()
                weight = math.acos(max(-1.0, min(1.0, v1.dot(v2))))
            else:
                weight = 0.0
            
            # 累加加权法线
            vertex_normals[vert.index] += face_normal * weight
    
    # 归一化法线
    for idx in vertex_normals:
        if vertex_normals[idx].length > 1e-6:
            vertex_normals[idx].normalize()
    
    return vertex_normals

def calc_loop_tangents(mesh):
    """计算每个loop的切线空间基，返回按loop索引排列的 (tangent, bitangent, normal) 列表

    mesh.calc_tangents() 只支持三角形/四边形，遇到N-gon会抛出 RuntimeError；
    此时改为在仅三角化N-gon的副本网格上计算，再按角点累加平均后映射回原始loop，
    法线分量统一使用原网格的 loop.normal。
    """
    tangents = [None] * len(mesh.loops)

    try:
        mesh.calc_tangents()
    except RuntimeError:
        mesh.free_tangents()
    else:
        for loop in mesh.loops:
            tangents[loop.index] = (loop.tangent.copy(), loop.bitangent.copy(), loop.normal.copy())
        mesh.free_tangents()
        return tangents

    # N-gon回退方案：只三角化N-gon，三角形/四边形保持原生结果
    bm = bmesh.new()
    bm.from_mesh(mesh)
    face_layer = bm.faces.layers.int.new("xqfa_tangent_orig_face")
    for face in bm.faces:
        face[face_layer] = face.index
    ngons = [face for face in bm.faces if len(face.verts) > 4]
    if ngons:
        bmesh.ops.triangulate(bm, faces=ngons, quad_method='BEAUTY', ngon_method='BEAUTY')
    # 记录三角化后每个面的原始面索引（bmesh写出网格时保持面顺序）
    tri_face_orig = [face[face_layer] for face in bm.faces]

    tmp_mesh = bpy.data.meshes.new("XQFA_TMP_TANGENTS")
    try:
        bm.to_mesh(tmp_mesh)
        bm.free()
        bm = None

        if len(tmp_mesh.uv_layers) > 0:
            tmp_mesh.uv_layers.active_index = 0
        tmp_mesh.calc_tangents()

        # 原loop索引 -> [切线累加, 副切线累加, 样本数]
        accum = {}
        for poly in tmp_mesh.polygons:
            orig_poly = mesh.polygons[tri_face_orig[poly.index]] if poly.index < len(tri_face_orig) else None
            if orig_poly is None:
                continue
            # 原始面内 顶点索引 -> 原始loop索引
            orig_loop_of_vert = {}
            for li in range(orig_poly.loop_start, orig_poly.loop_start + orig_poly.loop_total):
                orig_loop_of_vert[mesh.loops[li].vertex_index] = li
            for li in range(poly.loop_start, poly.loop_start + poly.loop_total):
                loop = tmp_mesh.loops[li]
                target = orig_loop_of_vert.get(loop.vertex_index)
                if target is None:
                    continue
                acc = accum.get(target)
                if acc is None:
                    acc = accum[target] = [Vector((0.0, 0.0, 0.0)), Vector((0.0, 0.0, 0.0)), 0]
                acc[0] += loop.tangent
                acc[1] += loop.bitangent
                acc[2] += 1

        # 按角点平均：同一原角点被多个三角形共享时先累加再归一化，避免"最后写入者胜出"；
        # 法线统一取原网格的 loop.normal，与非回退路径保持同一来源
        for target, (tangent_sum, bitangent_sum, _count) in accum.items():
            if tangent_sum.length_squared < 1e-12 or bitangent_sum.length_squared < 1e-12:
                continue
            tangents[target] = (
                tangent_sum.normalized(),
                bitangent_sum.normalized(),
                mesh.loops[target].normal.copy(),
            )
    finally:
        if bm is not None:
            bm.free()
        bpy.data.meshes.remove(tmp_mesh)

    return tangents

class XQFA_OT_OctahedralUV(bpy.types.Operator):
    """生成切线空间的八面体UV映射"""
    bl_idname = "xqfa.octahedral_uv"
    bl_label = "平滑法线-八面体UV"
    bl_description = ("对所有选中物体\n"
    "平滑法线在切线空间的坐标，投射八面体展开平面\n"
    "存储在TEXCOORD1\n"
    "为了计算切线空间，必须要有一个正常展开的uv")
    bl_options = {'REGISTER', 'UNDO'}
    
    
    @classmethod
    def poll(cls, context):
        """检查是否可以选择网格物体"""
        return context.selected_objects is not None and len(context.selected_objects) > 0
    
    def execute(self, context):
        """执行操作"""
        selected_objects = context.selected_objects
        processed_count = 0
        
        for obj in selected_objects:
            if self.process_object(obj):
                processed_count += 1
        
        # 更新显示
        context.view_layer.update()
        
        if processed_count > 0:
            self.report({'INFO'}, f"切线空间八面体UV映射完成！共处理 {processed_count} 个网格物体")
            return {'FINISHED'}
        else:
            self.report({'WARNING'}, "没有处理任何网格物体，请确保选中了网格物体")
            return {'CANCELLED'}
    
    def process_object(self, obj):
        """处理单个网格物体"""
        if obj.type != 'MESH':
            return False
            
        mesh = obj.data
        
        # 确保在对象模式（数据一致）
        if bpy.context.object.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        
        # 操作前将活动UV设置为第一个（索引0）
        if len(mesh.uv_layers) > 0:
            mesh.uv_layers.active_index = 0
        
        # 计算平滑法线
        smooth_normals = calc_smooth_normals(mesh)
        
        # 确保网格有UV层（计算切线需要）
        if len(mesh.uv_layers) == 0:
            mesh.uv_layers.new(name="UVMap")
        
        # 计算切线空间（TBN矩阵），兼容含N-gon的网格
        loop_tangents = calc_loop_tangents(mesh)
        
        # 创建/获取UV层
        uv_layer_name = "TEXCOORD1.xy"
        if uv_layer_name in mesh.uv_layers:
            uv_layer = mesh.uv_layers[uv_layer_name]
        else:
            uv_layer = mesh.uv_layers.new(name=uv_layer_name)
        
        # 处理每个面的每个顶点
        for poly in mesh.polygons:
            for loop_idx in range(poly.loop_start, poly.loop_start + poly.loop_total):
                loop = mesh.loops[loop_idx]
                vertex_idx = loop.vertex_index
                
                # 获取平滑法线
                normal = smooth_normals[vertex_idx]

                # 构建TBN矩阵（切线空间到模型空间的变换）
                basis = loop_tangents[loop_idx]
                if basis is None:
                    tangent, bitangent, loop_normal = Vector((1, 0, 0)), Vector((0, 1, 0)), poly.normal
                else:
                    tangent, bitangent, loop_normal = basis
                tbn_matrix = mathutils.Matrix((
                    tangent,
                    bitangent,
                    loop_normal
                )).transposed() # 转置以从行向量变为列向量
                
                # 检查矩阵是否可逆
                try:
                    # 尝试计算逆矩阵
                    tbn_inverse = tbn_matrix.inverted()
                    
                    # 将法线从模型空间转换到切线空间
                    tangent_normal = tbn_inverse @ normal
                    tangent_normal.normalize()
                except ValueError:
                    # 矩阵不可逆时的回退方案
                    print(f"警告: 顶点 {vertex_idx} 的TBN矩阵不可逆，使用默认法线")
                    
                    tangent_normal = Vector((0, 0, 1))  # 默认使用Z轴作为法线
                
                # 八面体投影
                oct_coords = unit_vector_to_octahedron(tangent_normal)
                
                # 设置UV
                u = oct_coords.x
                v = oct_coords.y + 1.0
                uv_layer.data[loop_idx].uv = (u, v)
        
        return True

class _UnionFind:
    """并查集（路径压缩）"""

    __slots__ = ('_parent',)

    def __init__(self, items=()):
        self._parent = {item: item for item in items}

    def add(self, item):
        self._parent.setdefault(item, item)

    def find(self, item):
        parent = self._parent
        root = item
        while parent[root] != root:
            root = parent[root]
        while parent[item] != item:
            nxt = parent[item]
            parent[item] = root
            item = nxt
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[ra] = rb


def _collect_uv_islands(obj):
    """收集物体的活动UV访问器与UV孤岛分组

    返回 (uv_get, uv_set, loop_vert, loop_selected, islands, island_faces, commit)；
    没有活动UV层时返回 None。
    uv_get(loop_idx) 返回可读写的UV向量，uv_set(loop_idx, u, v) 写入UV，
    loop_vert(loop_idx) 返回loop所属顶点索引，loop_selected(loop_idx) 返回该UV点是否选中，
    islands 为 {根节点: [loop_idx, ...]}，island_faces 为 {根节点: [face_loops, ...]}，
    commit() 负责编辑模式下的数据写回。
    """
    mesh = obj.data
    # 编辑模式下 mesh 的UV层数据为空（数据在BMesh中），需要使用bmesh访问
    if obj.mode == 'EDIT':
        bm = bmesh.from_edit_mesh(mesh)
        uv_bm_layer = bm.loops.layers.uv.active
        if uv_bm_layer is None:
            return None
        # Blender 5.x 的 bm.loops 不可迭代，通过 face.loops 枚举所有loop
        bm.faces.ensure_lookup_table()
        bm.verts.ensure_lookup_table()
        all_loops = []
        face_loop_groups = []
        for face in bm.faces:
            ids = []
            for loop in face.loops:
                ids.append(len(all_loops))
                all_loops.append(loop)
            face_loop_groups.append(ids)
        num_loops = len(all_loops)

        def uv_get(idx):
            return all_loops[idx][uv_bm_layer].uv

        def uv_set(idx, u, v):
            all_loops[idx][uv_bm_layer].uv = (u, v)

        def loop_vert(idx):
            return all_loops[idx].vert.index

        def loop_selected(idx):
            loop = all_loops[idx]
            return loop.uv_select_vert or loop.uv_select_edge or loop.face.select or loop.vert.select

        # 默认参数持有 bm 引用，避免函数返回后 BMesh 被回收导致 BMLoop 引用失效
        def commit(bm=bm, mesh=mesh):
            bmesh.update_edit_mesh(mesh)
    else:
        uv_layer = mesh.uv_layers.active
        if uv_layer is None:
            return None
        uv_data = uv_layer.data

        def uv_get(idx):
            return uv_data[idx].uv

        def uv_set(idx, u, v):
            uv_data[idx].uv = (u, v)

        def loop_vert(idx):
            return mesh.loops[idx].vertex_index

        def loop_selected(idx):
            # 物体模式下没有UV选择状态
            return False

        def commit():
            pass

        face_loop_groups = [
            list(range(poly.loop_start, poly.loop_start + poly.loop_total))
            for poly in mesh.polygons
        ]
        num_loops = len(mesh.loops)

    # 同一顶点的所有loop（用顶点索引作键）
    vert_loops = {}
    for i in range(num_loops):
        vert_loops.setdefault(loop_vert(i), []).append(i)

    # 收集UV孤岛：通过面的连接性分组
    uf = _UnionFind(range(num_loops))
    # 同一个面的loop属于同一孤岛
    for loops in face_loop_groups:
        for a, b in zip(loops, loops[1:]):
            uf.union(a, b)

    # 共享相同UV坐标（同一顶点+相同UV位置）的loop也属于同一孤岛
    for loop_ids in vert_loops.values():
        groups = []
        for lid in loop_ids:
            uv = uv_get(lid)
            for group in groups:
                ref_uv = uv_get(group[0])
                if abs(uv.x - ref_uv.x) < 1e-6 and abs(uv.y - ref_uv.y) < 1e-6:
                    group.append(lid)
                    break
            else:
                groups.append([lid])
        for group in groups:
            for a, b in zip(group, group[1:]):
                uf.union(a, b)

    # 按根节点分组得到孤岛与孤岛内的面
    islands = {}
    for i in range(num_loops):
        islands.setdefault(uf.find(i), []).append(i)

    island_faces = {}
    for loops in face_loop_groups:
        if loops:
            island_faces.setdefault(uf.find(loops[0]), []).append(loops)

    return uv_get, uv_set, loop_vert, loop_selected, islands, island_faces, commit


class XQFA_OT_ScaleUVIslands(bpy.types.Operator):
    """将选中物体的活动UV中每个孤岛归一化至0-1范围"""
    bl_idname = "xqfa.scale_uv_islands"
    bl_label = "UV孤岛归一化"
    bl_description = "将选中物体的活动UV中每个孤岛归一化至0-1范围，可选择不同归一化方式"
    bl_options = {'REGISTER', 'UNDO'}

    mode: bpy.props.EnumProperty(
        name="方式",
        items=[
            ('BBOX', "整体归一化", "将每个孤岛的UV包围框直接缩放至0-1范围"),
            ('BAND', "自适应条带聚类", "按UV面拓扑自适应划分水平微元，微元内归一化到0-1"),
            ('SECTION', "连续截面归一化", "按每个v高度的横向截面范围连续归一化到0-1"),
        ],
        default='SECTION',
    )

    uniform_x: bpy.props.BoolProperty(
        name="横向均匀分布",
        description="微元内横向均匀分布到0-1；取消勾选则保持微元内相对分布",
        default=False,
    )

    selected_only: bpy.props.BoolProperty(
        name="仅选中孤岛",
        description="仅处理UV编辑器中选中了UV点的孤岛，未选中的孤岛保持不变（仅编辑模式有效）",
        default=False,
    )

    @classmethod
    def poll(cls, context):
        return context.selected_objects is not None and len(context.selected_objects) > 0

    @staticmethod
    def get_uv_island_bbox(uv_get, loop_indices):
        """计算一个UV孤岛的边界框，返回(min_u, min_v, max_u, max_v)"""
        min_u = float('inf')
        min_v = float('inf')
        max_u = float('-inf')
        max_v = float('-inf')

        for loop_idx in loop_indices:
            uv = uv_get(loop_idx)
            if uv.x < min_u:
                min_u = uv.x
            if uv.y < min_v:
                min_v = uv.y
            if uv.x > max_u:
                max_u = uv.x
            if uv.y > max_v:
                max_v = uv.y

        return min_u, min_v, max_u, max_v

    @staticmethod
    def scale_island_to_01(uv_get, loop_indices, min_u, min_v, max_u, max_v):
        """将一个UV孤岛缩放并平移至0-1范围"""
        range_u = max_u - min_u
        range_v = max_v - min_v

        # 避免除以零
        if range_u < 1e-8:
            range_u = 1.0
        if range_v < 1e-8:
            range_v = 1.0

        for loop_idx in loop_indices:
            uv = uv_get(loop_idx)
            uv.x = (uv.x - min_u) / range_u
            uv.y = (uv.y - min_v) / range_v

    @staticmethod
    def _strip_rows(coords, loop_indices, face_loops, loop_vert, row_ratio=0.35):
        """按UV面拓扑自适应划分水平微元

        面内更偏横向的边（du-dv更大）视为同一微元的横边：三角形取最横向的一条边，
        四边形取两组对边中更横向的一组，因此可处理倾斜行而不依赖v坐标间隙；
        其他多边形回退到斜率比例判断。
        """
        uf = _UnionFind(loop_vert(idx) for idx in loop_indices)

        for loops in face_loops:
            count = len(loops)
            if count < 2:
                continue
            edges = []
            for k in range(count):
                a = loops[k]
                b = loops[(k + 1) % count]
                u0, v0 = coords[a]
                u1, v1 = coords[b]
                du = abs(u1 - u0)
                dv = abs(v1 - v0)
                edges.append((a, b, du, dv, du - dv))
            if count == 3:
                e = max(edges, key=lambda item: (item[4], -item[3]))
                selected = (e,)
            elif count == 4:
                score_a = edges[0][4] + edges[2][4]
                score_b = edges[1][4] + edges[3][4]
                selected = (edges[0], edges[2]) if score_a >= score_b else (edges[1], edges[3])
            else:
                max_dv = max(item[3] for item in edges)
                if max_dv <= 1e-9:
                    continue
                selected = [e for e in edges if e[3] <= row_ratio * max_dv and e[3] <= e[2]]
            for e in selected:
                uf.union(loop_vert(e[0]), loop_vert(e[1]))

        rows = {}
        for idx in loop_indices:
            rows.setdefault(uf.find(loop_vert(idx)), []).append(idx)
        return list(rows.values())

    @staticmethod
    def _section_map_u(coords, loop_indices, face_loops, eps=1e-9):
        """按每个v高度的横向截面范围连续映射到0-1"""
        v_levels = []
        for v in sorted({coords[i][1] for i in loop_indices}):
            if v_levels and v - v_levels[-1] <= eps:
                continue
            v_levels.append(v)

        def level_of(v):
            pos = bisect.bisect_left(v_levels, v)
            if pos >= len(v_levels):
                return len(v_levels) - 1
            if pos > 0 and abs(v - v_levels[pos - 1]) <= abs(v_levels[pos] - v):
                return pos - 1
            return pos

        left = [math.inf] * len(v_levels)
        right = [-math.inf] * len(v_levels)
        for idx in loop_indices:
            u, v = coords[idx]
            li = level_of(v)
            if u < left[li]:
                left[li] = u
            if u > right[li]:
                right[li] = u
        for loops in face_loops:
            count = len(loops)
            for k in range(count):
                u0, v0 = coords[loops[k]]
                u1, v1 = coords[loops[(k + 1) % count]]
                if abs(v1 - v0) <= eps:
                    continue
                vmin = min(v0, v1)
                vmax = max(v0, v1)
                start = bisect.bisect_left(v_levels, vmin - eps)
                end = bisect.bisect_right(v_levels, vmax + eps)
                for li in range(start, end):
                    t = (v_levels[li] - v0) / (v1 - v0)
                    t = max(0.0, min(1.0, t))
                    u = u0 + (u1 - u0) * t
                    if u < left[li]:
                        left[li] = u
                    if u > right[li]:
                        right[li] = u

        new_u = {}
        for idx in loop_indices:
            u, v = coords[idx]
            li = level_of(v)
            span = right[li] - left[li]
            new_u[idx] = 0.5 if span <= eps else (u - left[li]) / span
        return new_u

    @staticmethod
    def _uniform_grid_u(loop_indices, face_loops, rows, ref_coords, group_ratio=0.25, eps=1e-9):
        """按列对齐的全局均匀网格横向分布到0-1

        1. 行内按参考U排序，横向过近的点（间距不超过面参考宽度的group_ratio）合并为同一组，
           避免把原本挨在一起的点拆开；
        2. 只对UV面相邻的行做保序匹配（DP，跳过代价为典型列距的0.35倍），把对应点组连成列，
           避免不同分支的行之间错配或逐行累积出虚假列；
        3. 按列的平均参考U排序，列序均匀分布到0-1，相邻行同一列保持同一U，
           行内点不会相对邻行错位，窄分支也保持原有横向位置而不被强行拉满。
        """
        spans = []
        for loops in face_loops:
            us = [ref_coords[idx][0] for idx in loops]
            spans.append(max(us) - min(us))
        spans.sort()
        all_us = [ref_coords[idx][0] for idx in loop_indices]
        fallback_u = max(all_us) - min(all_us) if all_us else 0.0
        ref_u = spans[len(spans) // 2] if spans else fallback_u
        if ref_u <= eps:
            ref_u = fallback_u
        group_tol = ref_u * group_ratio

        loop_row = {}
        for ri, idxs in enumerate(rows):
            for idx in idxs:
                loop_row[idx] = ri

        row_groups = []
        group_u = []
        group_loops = []
        for idxs in rows:
            ordered = sorted(idxs, key=lambda i: ref_coords[i][0])
            groups = []
            for idx in ordered:
                u = ref_coords[idx][0]
                if groups and abs(u - groups[-1][-1][0]) <= group_tol:
                    groups[-1].append((u, idx))
                else:
                    groups.append([(u, idx)])
            ids = []
            for group in groups:
                group_u.append(sum(item[0] for item in group) / len(group))
                group_loops.append([item[1] for item in group])
                ids.append(len(group_u) - 1)
            row_groups.append(ids)

        # 行相邻关系由UV面决定，避免按v排序后不同分支的行被错配
        row_mean_v = [
            sum(ref_coords[i][1] for i in idxs) / len(idxs) if idxs else 0.0
            for idxs in rows
        ]
        adjacency = set()
        for loops in face_loops:
            rs = []
            for idx in loops:
                r = loop_row.get(idx)
                if r is not None and r not in rs:
                    rs.append(r)
            if len(rs) < 2:
                continue
            if len(rs) > 2:
                rs.sort(key=lambda ri: row_mean_v[ri])
            for k in range(len(rs) - 1):
                adjacency.add((rs[k], rs[k + 1]))

        spacings = []
        for ids in row_groups:
            for k in range(len(ids) - 1):
                spacings.append(group_u[ids[k + 1]] - group_u[ids[k]])
        spacings.sort()
        spacing = spacings[len(spacings) // 2] if spacings else 1.0
        skip_cost = spacing * 0.35

        uf = _UnionFind(range(len(group_u)))

        inf = float('inf')
        for r1, r2 in adjacency:
            ids1 = row_groups[r1]
            ids2 = row_groups[r2]
            n1, n2 = len(ids1), len(ids2)
            if n1 == 0 or n2 == 0:
                continue
            u1 = [group_u[g] for g in ids1]
            u2 = [group_u[g] for g in ids2]
            dp = [[inf] * (n2 + 1) for _ in range(n1 + 1)]
            choice = [[None] * (n2 + 1) for _ in range(n1 + 1)]
            dp[0][0] = 0.0
            for i in range(n1 + 1):
                for j in range(n2 + 1):
                    cur = dp[i][j]
                    if cur == inf:
                        continue
                    if i < n1 and j < n2:
                        cost = cur + abs(u1[i] - u2[j])
                        if cost < dp[i + 1][j + 1]:
                            dp[i + 1][j + 1] = cost
                            choice[i + 1][j + 1] = (i, j, True)
                    if i < n1:
                        cost = cur + skip_cost
                        if cost < dp[i + 1][j]:
                            dp[i + 1][j] = cost
                            choice[i + 1][j] = (i, j, False)
                    if j < n2:
                        cost = cur + skip_cost
                        if cost < dp[i][j + 1]:
                            dp[i][j + 1] = cost
                            choice[i][j + 1] = (i, j, False)
            i, j = n1, n2
            while i > 0 or j > 0:
                pi, pj, matched = choice[i][j]
                if matched:
                    uf.union(ids1[pi], ids2[pj])
                i, j = pi, pj

        columns = {}
        for g in range(len(group_u)):
            columns.setdefault(uf.find(g), []).append(g)
        col_mean = {root: sum(group_u[g] for g in gs) / len(gs) for root, gs in columns.items()}
        ordered = sorted(columns, key=col_mean.get)
        col_count = len(ordered)
        col_u = {
            root: 0.5 if col_count == 1 else ci / (col_count - 1)
            for ci, root in enumerate(ordered)
        }

        new_u = {}
        for g, loops in enumerate(group_loops):
            u_new = col_u[uf.find(g)]
            for idx in loops:
                new_u[idx] = u_new
        return new_u

    @staticmethod
    def normalize_island_by_mode(uv_get, uv_set, loop_vert, loop_indices, face_loops, mode='BAND', uniform_x=True, eps=1e-9):
        """按水平微元方式把一个UV孤岛归一化到0-1

        mode: BAND 自适应条带聚类 / SECTION 连续截面归一化。
        两种方式都按UV面拓扑划分水平微元；
        uniform_x 为True时使用列对齐的全局均匀网格分布（SECTION按连续截面归一化后的U确定列顺序），
        为False时BAND保持微元内相对分布线性归一化、SECTION直接使用连续截面归一化结果。
        最后按孤岛整体Y包围框把V归一化到0-1。退化的孤岛不处理，返回False。
        """
        coords = {}
        min_u = min_v = float('inf')
        max_u = max_v = float('-inf')
        for idx in loop_indices:
            uv = uv_get(idx)
            coords[idx] = (uv.x, uv.y)
            if uv.x < min_u:
                min_u = uv.x
            if uv.x > max_u:
                max_u = uv.x
            if uv.y < min_v:
                min_v = uv.y
            if uv.y > max_v:
                max_v = uv.y

        if (max_u - min_u) < 1e-8:
            # 没有横向宽度，无法横向展开
            return False

        rows = XQFA_OT_ScaleUVIslands._strip_rows(coords, loop_indices, face_loops, loop_vert)
        if mode == 'SECTION':
            section_u = XQFA_OT_ScaleUVIslands._section_map_u(coords, loop_indices, face_loops, eps)
            if uniform_x:
                ref_coords = {idx: (section_u[idx], coords[idx][1]) for idx in loop_indices}
                new_u = XQFA_OT_ScaleUVIslands._uniform_grid_u(loop_indices, face_loops, rows, ref_coords, eps=eps)
            else:
                new_u = section_u
        elif uniform_x:
            new_u = XQFA_OT_ScaleUVIslands._uniform_grid_u(loop_indices, face_loops, rows, coords, eps=eps)
        else:
            # BAND 且不勾选横向均匀分布：保持微元内相对分布线性归一化到0-1
            # 保持微元内相对分布，线性归一化到0-1
            new_u = {}
            for idxs in rows:
                row_us = [coords[idx][0] for idx in idxs]
                row_min = min(row_us)
                row_max = max(row_us)
                span = row_max - row_min
                for idx in idxs:
                    u = coords[idx][0]
                    new_u[idx] = 0.5 if span <= eps else (u - row_min) / span

        # 整体Y范围归一化到0-1
        range_v = max_v - min_v
        if range_v < 1e-8:
            range_v = 1.0

        for idx, (u, v) in coords.items():
            uv_set(idx, new_u[idx], (v - min_v) / range_v)
        return True

    def execute(self, context):
        selected_objects = [obj for obj in context.selected_objects if obj.type == 'MESH']

        if not selected_objects:
            self.report({'WARNING'}, "未选中任何网格物体")
            return {'CANCELLED'}

        total_islands = 0

        for obj in selected_objects:
            if self.selected_only and obj.mode != 'EDIT':
                self.report({'WARNING'}, f"物体 {obj.name} 不在编辑模式，无法获取UV选中状态，已跳过")
                continue
            collected = _collect_uv_islands(obj)
            if collected is None:
                self.report({'WARNING'}, f"物体 {obj.name} 没有活动UV层，已跳过")
                continue
            uv_get, uv_set, loop_vert, loop_selected, islands, island_faces, commit = collected

            obj_island_count = 0
            for root, loop_indices in islands.items():
                if self.selected_only and not any(loop_selected(idx) for idx in loop_indices):
                    continue
                if self.mode == 'BBOX':
                    # 对每个孤岛计算边界框并缩放至0-1
                    min_u, min_v, max_u, max_v = self.get_uv_island_bbox(uv_get, loop_indices)
                    # 跳过退化的孤岛
                    if (max_u - min_u) < 1e-8 and (max_v - min_v) < 1e-8:
                        continue
                    self.scale_island_to_01(uv_get, loop_indices, min_u, min_v, max_u, max_v)
                    obj_island_count += 1
                else:
                    face_loops = island_faces.get(root, [])
                    if self.normalize_island_by_mode(uv_get, uv_set, loop_vert, loop_indices, face_loops, mode=self.mode, uniform_x=self.uniform_x):
                        obj_island_count += 1

            total_islands += obj_island_count
            commit()

        if total_islands > 0:
            self.report({'INFO'}, f"已将 {total_islands} 个UV孤岛归一化到0-1范围（{self.mode}）")
            return {'FINISHED'}
        else:
            self.report({'WARNING'}, "未找到可处理的UV孤岛")
            return {'CANCELLED'}


classes = (
    DATA_PT_uv_map_tools,
    XQFA_UL_UVMaps,
    O_AddUVMaps,
    O_RemoveUVMaps,
    XQFA_OT_OctahedralUV,
    XQFA_OT_ScaleUVIslands,
    XQFA_OT_ProjectUVFromView,
)

def register():
    for cls in classes:
        bpy.utils.register_class(cls)

def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)