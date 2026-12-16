"""摘要拼接时分开相邻的中文与西文字母、数字。"""
import re


_BOUNDARY = re.compile(r"[\u3400-\u9fff][A-Za-z0-9]|[A-Za-z0-9][\u3400-\u9fff]")


def join_summary(*parts):
    text = ""
    for part in parts:
        if text and part and _BOUNDARY.fullmatch(text[-1] + part[0]):
            text += " "
        text += part
    return text
