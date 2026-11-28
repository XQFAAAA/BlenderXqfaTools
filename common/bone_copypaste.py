# type: ignore
import bpy
from mathutils import Matrix


class BoneTransformCopyPasteBase(bpy.types.Operator):
    """复制/粘贴骨骼变换数据基类（姿态模式与编辑模式共用，不直接注册）。

    子类必须覆盖：
      clipboard               模块级剪贴板 dict
      data_type_items         数据类型 EnumProperty items 列表
      labels                  数据类型 -> 中文名（用于 report）
      poll_context(cls, ctx)  poll 实现
      get_active_bone(ctx)    活动骨骼
      get_selected_bones(ctx) 选中的骨骼列表
    """
    bl_label = "复制/粘贴"
    bl_description = "复制或粘贴骨骼变换数据"
    bl_options = {'REGISTER', 'UNDO'}

    clipboard = None
    data_type_items = None
    labels = None

    data_type: bpy.props.EnumProperty(
        name="数据类型",
        items=lambda self, context: type(self).data_type_items,
    )
    action: bpy.props.EnumProperty(
        name="操作",
        items=[
            ('COPY', "复制", ""),
            ('PASTE', "粘贴", ""),
        ],
    )
    paste_mode: bpy.props.EnumProperty(
        name="粘贴方式",
        description="直接粘贴或沿X轴对称粘贴（适用于左右对称绑定）",
        items=[
            ('DIRECT', "直接粘贴", "按原样粘贴矩阵"),
            ('MIRROR_X', "X轴对称", "绕X轴镜像粘贴（Y-Z平面镜像）"),
        ],
        default='DIRECT',
    )
    paste_order: bpy.props.EnumProperty(
        name="粘贴顺序",
        description="粘贴到多根骨骼时的应用顺序（父级到子级或子级到父级）",
        items=[
            ('NONE', "默认", "按选择顺序粘贴"),
            ('PARENT_TO_CHILD', "父到子", "先粘贴父级骨骼，再粘贴子级骨骼"),
            ('CHILD_TO_PARENT', "子到父", "先粘贴子级骨骼，再粘贴父级骨骼"),
        ],
        default='NONE',
    )

    @classmethod
    def poll(cls, context):
        return cls.poll_context(context)

    def invoke(self, context, event):
        # 粘贴矩阵时弹窗选择粘贴方式
        if self.action == 'PASTE' and self.data_type == 'MATRIX':
            return context.window_manager.invoke_props_dialog(self, width=260)
        return self.execute(context)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "paste_mode", expand=True)

    def execute(self, context):
        bone = self.get_active_bone(context)
        dt = self.data_type
        act = self.action
        label = self.labels[dt]

        if act == 'COPY':
            if dt == 'POSITION':
                self.clipboard['POSITION'] = bone.matrix.translation.copy()
            elif dt == 'EULER':
                self.clipboard['EULER'] = bone.matrix.to_euler().copy()
            elif dt == 'QUATERNION':
                self.clipboard['QUATERNION'] = bone.matrix.to_quaternion().copy()
            elif dt == 'MATRIX':
                self.clipboard['MATRIX'] = bone.matrix.copy()
            elif dt == 'MATRIX_BASIS':
                self.clipboard['MATRIX_BASIS'] = bone.matrix_basis.copy()
            self.report({'INFO'}, f"已复制{label}")
            return {'FINISHED'}

        # PASTE：对所有选中骨骼生效
        if dt not in self.clipboard:
            self.report({'WARNING'}, f"剪贴板中无{label}数据")
            return {'CANCELLED'}

        target_bones = self.get_selected_bones(context) or [bone]
        # 按父子级关系排序
        paste_order = self.paste_order
        if paste_order != 'NONE':
            selected_names = {b.name for b in target_bones}

            def selected_ancestor_count(tb):
                count = 0
                parent = tb.parent
                while parent is not None:
                    if parent.name in selected_names:
                        count += 1
                    parent = parent.parent
                return count

            target_bones = sorted(target_bones, key=selected_ancestor_count)
            if paste_order == 'CHILD_TO_PARENT':
                target_bones = list(reversed(target_bones))

        value = self.clipboard[dt]
        pasted_count = 0
        for tbone in target_bones:
            if dt == 'POSITION':
                new_matrix = tbone.matrix.copy()
                new_matrix.translation = value
                tbone.matrix = new_matrix
            elif dt == 'EULER':
                new_matrix = value.to_matrix().to_4x4()
                new_matrix.translation = tbone.matrix.translation
                tbone.matrix = new_matrix
            elif dt == 'QUATERNION':
                new_matrix = value.to_matrix().to_4x4()
                new_matrix.translation = tbone.matrix.translation
                tbone.matrix = new_matrix
            elif dt == 'MATRIX':
                if self.paste_mode == 'MIRROR_X':
                    s = Matrix.Diagonal((-1.0, 1.0, 1.0, 1.0))
                    tbone.matrix = s @ value @ s
                else:
                    tbone.matrix = value.copy()
            elif dt == 'MATRIX_BASIS':
                tbone.matrix_basis = value.copy()
            pasted_count += 1
            context.view_layer.update()

        self.report({'INFO'}, f"已粘贴{label}到 {pasted_count} 根骨骼")
        return {'FINISHED'}
