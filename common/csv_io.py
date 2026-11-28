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
