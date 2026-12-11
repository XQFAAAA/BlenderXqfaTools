# type: ignore
import bpy
import bmesh
import mathutils
from mathutils import Vector
import math
from typing import Dict, List, Optional, Tuple
from ..panel import panel_is_visible, panel_pin_sync

class DATA_PT_uv_map_tools(bpy.types.Panel):
    bl_label = "UV贴图"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'XQFA'
    bl_order = 10

    @classmethod
    def poll(cls, context):
        # 下拉列表选中“UV贴图”，或该面板已被原生钉住时显示
        return panel_is_visible(cls, context, 'UVMap')

    def draw(self, context):
        panel_pin_sync(self, context)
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

class XQFA_OT_ScaleUVIslands(bpy.types.Operator):
    """将选中物体的活动UV中每个孤岛缩放至0-1范围"""
    bl_idname = "xqfa.scale_uv_islands"
    bl_label = "UV孤岛归一化"
    bl_description = "将选中物体的活动UV中每个孤岛独立缩放至0-1范围"
    bl_options = {'REGISTER', 'UNDO'}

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

    def execute(self, context):
        selected_objects = [obj for obj in context.selected_objects if obj.type == 'MESH']

        if not selected_objects:
            self.report({'WARNING'}, "未选中任何网格物体")
            return {'CANCELLED'}

        total_islands = 0

        for obj in selected_objects:
            mesh = obj.data
            # 编辑模式下 mesh 的UV层数据为空（数据在BMesh中），需要使用bmesh访问
            use_edit = (obj.mode == 'EDIT')

            if use_edit:
                bm = bmesh.from_edit_mesh(mesh)
                uv_bm_layer = bm.loops.layers.uv.active
                if uv_bm_layer is None:
                    self.report({'WARNING'}, f"物体 {obj.name} 没有活动UV层，已跳过")
                    continue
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
                # 同一顶点的所有loop（用顶点索引作键）
                vert_loops = {}
                for i, loop in enumerate(all_loops):
                    vert_loops.setdefault(loop.vert.index, []).append(i)
                num_loops = len(all_loops)

                def uv_get(idx):
                    return all_loops[idx][uv_bm_layer].uv
            else:
                uv_layer = mesh.uv_layers.active
                if uv_layer is None:
                    self.report({'WARNING'}, f"物体 {obj.name} 没有活动UV层，已跳过")
                    continue

                def uv_get(idx):
                    return uv_layer.data[idx].uv

                face_loop_groups = []
                for poly in mesh.polygons:
                    face_loop_groups.append(list(range(poly.loop_start, poly.loop_start + poly.loop_total)))
                vert_loops = {}
                for loop in mesh.loops:
                    vert_loops.setdefault(loop.vertex_index, []).append(loop.index)
                num_loops = len(mesh.loops)

            # 收集UV孤岛：通过面的连接性分组
            # 使用并查集(Union-Find)来识别UV孤岛
            parent = list(range(num_loops))

            def find(x):
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            def union(a, b):
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[ra] = rb

            # 同一个面的loop属于同一孤岛
            for loops in face_loop_groups:
                for i in range(len(loops) - 1):
                    union(loops[i], loops[i + 1])

            # 共享相同UV坐标（同一顶点+相同UV位置）的loop也属于同一孤岛
            # 按顶点索引分组
            for vi, loop_ids in vert_loops.items():
                # 按UV位置分组（容差比较）
                groups = []
                for lid in loop_ids:
                    uv = uv_get(lid)
                    placed = False
                    for group in groups:
                        ref_uv = uv_get(group[0])
                        if abs(uv.x - ref_uv.x) < 1e-6 and abs(uv.y - ref_uv.y) < 1e-6:
                            group.append(lid)
                            placed = True
                            break
                    if not placed:
                        groups.append([lid])
                # 同一UV位置的loops属于同一孤岛
                for group in groups:
                    for i in range(len(group) - 1):
                        union(group[i], group[i + 1])

            # 按根节点分组得到孤岛
            islands = {}
            for i in range(num_loops):
                root = find(i)
                if root not in islands:
                    islands[root] = []
                islands[root].append(i)

            # 对每个孤岛计算边界框并缩放至0-1
            obj_island_count = 0
            for root, loop_indices in islands.items():
                min_u, min_v, max_u, max_v = self.get_uv_island_bbox(uv_get, loop_indices)
                # 跳过退化的孤岛
                if (max_u - min_u) < 1e-8 and (max_v - min_v) < 1e-8:
                    continue
                self.scale_island_to_01(uv_get, loop_indices, min_u, min_v, max_u, max_v)
                obj_island_count += 1

            total_islands += obj_island_count

            if use_edit:
                bmesh.update_edit_mesh(mesh)

        if total_islands > 0:
            self.report({'INFO'}, f"已将 {total_islands} 个UV孤岛缩放至0-1范围")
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