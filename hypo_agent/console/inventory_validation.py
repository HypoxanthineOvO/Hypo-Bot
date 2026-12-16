"""校验架构清单的引用和布局；错误指出字段，不返回空图。"""
from datetime import date
import re

ENUMS = {'类型': {'once', 'sess', 'code', 'store', 'ext'}, '性质': {'核心', '可插拔'},
         '状态': {'未开始', '进行中', '完成'}, '靠配置驱动': {'是', '否'},
         '所属程序': {'核心程序', '适配器', '底座', '盘上数据', '外部'}}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def strings(row, fields, owner):
    for field in fields:
        require(isinstance(row.get(field), str), f'{owner} 的 {field} 必须是文字')


def validate_inventory(data):
    require(isinstance(data, dict), '顶层必须是字段表')
    require(not data.keys() - {'标题', '角色', '分组', '模块', '连线'}, '清单存在未知字段')
    strings(data, ['标题'], '清单')
    require(bool(data['标题'].strip()), '标题不能为空')
    ids, groups = set(), {}
    for kind in ('角色', '分组', '模块', '连线'):
        require(isinstance(data.get(kind), list), f'{kind} 必须是列表')
        require(bool(data[kind]), f'{kind} 不能为空')
        for row in data[kind]:
            require(isinstance(row, dict), f'{kind} 中的条目必须是字段表')
            if kind == '连线':
                continue
            strings(row, ['id', '名称'], kind)
            require(bool(row['id'].strip()) and bool(row['名称'].strip()), f'{kind} 的 id、名称不能为空')
            require(row['id'] not in ids, f'{kind} 的 id {row["id"]} 重复')
            ids.add(row['id'])
            if kind == '分组':
                require(bool(re.fullmatch('[A-Z]', row['id'])), '分组 id 必须为一个大写字母')
                groups[row['id']] = row
                strings(row, ['注'], row['id'])
                require(row.get('栏') in ('中', '左上', '左下', '右'), f'{row["id"]} 的栏无效')
                require(type(row.get('列数')) is int and 1 <= row['列数'] <= 8, f'{row["id"]} 的列数须为 1–8')
            elif kind == '角色':
                strings(row, ['说明'], row['id'])
    for row in data['模块']:
        owner = row['id']
        require(bool(re.fullmatch('[A-Z][1-9][0-9]*', owner)) and owner[0] in groups,
                f'模块 {owner} 的编号必须属于已登记分组')
        allowed = {'id', '名称', '说明', '备注', 'bugs', '跨列', *ENUMS}
        require(not row.keys() - allowed, f'{owner} 存在未知字段')
        strings(row, ['说明', '备注'], owner)
        for field, choices in ENUMS.items():
            require(isinstance(row.get(field), str) and row[field] in choices, f'{owner} 的 {field} 无效')
        span = row.get('跨列', 1)
        require(type(span) is int and 1 <= span <= groups[owner[0]]['列数'], f'{owner} 的跨列超出本组列数')
        require(isinstance(row.get('bugs'), list), f'{owner} 的 bugs 必须是列表')
        for bug in row['bugs']:
            require(isinstance(bug, dict), f'{owner} 的 bug 必须是字段表')
            require(not bug.keys() - {'日期', '描述', '已解决'}, f'{owner} 的 bug 存在未知字段')
            strings(bug, ['描述'], owner + ' bug')
            require(bool(bug['描述'].strip()), f'{owner} 的 bug 描述不能为空')
            try:
                date.fromisoformat(str(bug.get('日期', '')))
            except ValueError as exc:
                raise ValueError(f'{owner} 的 bug 日期须为 YYYY-MM-DD') from exc
            require(type(bug.get('已解决', False)) is bool, f'{owner} 的 bug 已解决须为布尔值')
    require(any(group['栏'] == '中' for group in groups.values()), '分组至少需要一个中栏')
    for id in groups:
        require(any(module['id'].startswith(id) for module in data['模块']), f'分组 {id} 没有模块')
    for edge in data['连线']:
        require(edge.get('起点') in ids and edge.get('终点') in ids, '连线起点或终点不存在')
        strings(edge, ['文字'], '连线')
        require(edge.get('路径') in ('顶部', '向下', '左绕', '右绕', '水平'), '连线路径无效')
        require(type(edge.get('双向')) is bool, '连线双向须为布尔值')
