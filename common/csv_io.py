# type: ignore
import csv
import os


def read_csv_file(filepath):
    """读取CSV文件（自动尝试 utf-8/gbk/utf-16 编码），返回 (csv_data, error_message)"""
    if not filepath or not os.path.exists(filepath):
        return None, "请选择有效的CSV文件"

    encodings = ['utf-8', 'gbk', 'utf-16']
    for encoding in encodings:
        try:
            with open(filepath, 'r', newline='', encoding=encoding) as file:
                reader = csv.reader(file)
                csv_data = list(reader)
            return csv_data, None
        except UnicodeDecodeError:
            continue
        except Exception as e:
            return None, f"导入CSV文件时出现错误: {e}"

    return None, "无法解码CSV文件，请尝试转换为UTF-8编码"


# CSV 文件选择对话框的预览缓存（所有 CSV 导入算子共用）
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

    csv_data, err = read_csv_file(filepath)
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


def col_index(value):
    """界面上的1基列号 -> 表内0基索引；小于1时按第1列处理。"""
    return max(0, int(value) - 1)


def draw_csv_import_ui(layout, operator, role_props):
    """在文件选择对话框侧栏绘制CSV预览（选中列高亮+角色色标）、跳过首行开关与列号输入。

    operator 需提供 filepath、skip_first_row 以及 role_props 中列出的列号属性。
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

