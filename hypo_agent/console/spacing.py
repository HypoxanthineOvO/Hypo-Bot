"""只给生成的说明补中西文空格，引用部分逐字保留。"""
import re

CHINESE = r'\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff'
QUOTES = {'“': '”', '‘': '’', '"': '"', "'": "'"}


def plain_spacing(value):
    value = re.sub(f'([{CHINESE}])([A-Za-z0-9])', r'\1 \2', value)
    return re.sub(f'([A-Za-z0-9])([{CHINESE}])', r'\1 \2', value)


def quoted_end(value, start):
    stack = [QUOTES[value[start]]]
    for index in range(start + 1, len(value)):
        char = value[index]
        if char == stack[-1]:
            stack.pop()
            if not stack:
                return index + 1
        elif char in {'“', '‘'}:
            stack.append(QUOTES[char])
    return None


def generated_spacing(value):
    parts, start, index = [], 0, 0
    while index < len(value):
        if value[index] in QUOTES:
            end = quoted_end(value, index)
            if end is not None:
                parts.extend((plain_spacing(value[start:index]), value[index:end]))
                start = index = end
                continue
        index += 1
    parts.append(plain_spacing(value[start:]))
    return ''.join(parts)
