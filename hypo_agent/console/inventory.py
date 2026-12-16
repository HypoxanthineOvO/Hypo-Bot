"""每次请求重读架构清单，不依赖绘图脚本及其浏览器依赖。"""
from pathlib import Path
import yaml
from pydantic import ValidationError
from hypo_agent.schema import AgentError, ArchitectureResponse
from .inventory_validation import validate_inventory


class UniqueLoader(yaml.SafeLoader):
    pass


def unique_mapping(loader, node):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if key in result:
            raise ValueError(f'第 {key_node.start_mark.line + 1} 行字段 {key} 重复')
        result[key] = loader.construct_object(value_node)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def translate(data):
    modules = []
    for row in data['模块']:
        bugs = [dict(date=str(bug['日期']), description=bug['描述'], resolved=False)
                for bug in row['bugs'] if not bug.get('已解决', False)]
        modules.append(dict(id=row['id'], name=row['名称'], description=row['说明'],
            type=row['类型'], nature=row['性质'], program=row['所属程序'],
            config_driven=row['靠配置驱动'], group_id=row['id'][0], status=row['状态'],
            bug_count=len(bugs), bugs=bugs, note=row['备注'], span=row.get('跨列', 1)))
    return dict(title=data['标题'], modules=modules,
        groups=[dict(id=row['id'], name=row['名称'], note=row['注'], column=row['栏'], columns=row['列数'])
                for row in data['分组']],
        edges=[dict(source=row['起点'], target=row['终点'], label=row['文字'], path=row['路径'],
                    bidirectional=row['双向']) for row in data['连线']],
        roles=[dict(id=row['id'], name=row['名称'], description=row['说明']) for row in data['角色']])


def load_inventory(ctx):
    path = Path(ctx.config.current.runtime.modules_path)
    try:
        data = yaml.load(path.read_text(encoding='utf-8'), Loader=UniqueLoader)
        validate_inventory(data)
        return ArchitectureResponse.model_validate(translate(data), strict=True)
    except OSError as exc:
        raise AgentError('unavailable', f'架构清单 {path} 读取失败：{exc.strerror or type(exc).__name__}') from exc
    except yaml.YAMLError as exc:
        mark = getattr(exc, 'problem_mark', None)
        where = f'第 {mark.line + 1} 行' if mark else '文件内容'
        raise AgentError('invalid_request', f'架构清单 {path} 的 {where} 不是有效 YAML') from exc
    except ValidationError as exc:
        fields = '、'.join('.'.join(map(str, error['loc'])) for error in exc.errors())
        raise AgentError('invalid_request', f'架构清单 {path} 的字段不正确：{fields}') from exc
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise AgentError('invalid_request', f'架构清单 {path} 不正确：{exc}') from exc
