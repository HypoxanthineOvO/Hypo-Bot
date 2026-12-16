"""会话流水账的中西文间距。"""
import re

_BOUNDARY = re.compile(r"(?<=[\u3400-\u9fff])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[\u3400-\u9fff])")


def spaced(text):
    return _BOUNDARY.sub(" ", text)
