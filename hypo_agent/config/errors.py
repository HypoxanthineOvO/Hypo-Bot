"""把校验位置写进摘要，详细原因仍保留在错误正文中。"""


class ConfigLoadError(ValueError):
    def __init__(self, summary: str, detail: str):
        super().__init__(detail)
        self.summary = "配置没有换上，继续用旧的：" + summary


def field_error(filename: str, fields: list[str], detail: str) -> ConfigLoadError:
    fields = list(dict.fromkeys(fields))
    if not fields or fields == ["root"]:
        summary = f"{filename} 的内容不对"
    else:
        shown = "、".join(fields[:3])
        if len(fields) == 1:
            ending = " 这一项不对"
        else:
            ending = f" 等 {len(fields)} 项不对"
        summary = f"{filename} 的 {shown}{ending}"
    return ConfigLoadError(summary, detail)


def yaml_error(filename: str, line: int | None, detail: str) -> ConfigLoadError:
    position = f" 第 {line} 行" if line is not None else " 的 YAML"
    return ConfigLoadError(f"{filename}{position}格式不对", detail)
