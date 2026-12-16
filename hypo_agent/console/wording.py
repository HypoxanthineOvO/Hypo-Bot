"""只整理给人看的说明，保留状态、事件 payload 和原话的结构字段。"""
from functools import lru_cache
import re
from hypo_agent.schema import TRACE_RESULT_NAMES
from .spacing import generated_spacing

WORDS = {**TRACE_RESULT_NAMES, 'queued': '排队中', 'submitted': '处理中', 'finished': '完成',
    'cancelled': '已取消', 'received': '已提交', 'relayed': '转给发言人', 'approved': '已放行',
    'sending': '发送中', 'unknown': '结果不明', 'running': '进行中', 'denied': '被拒绝',
    'waiting_owner': '等你答复', 'waiting_other': '等别人答复', 'timed_out': '超时',
    'answered': '已答复', 'expired': '已过期', 'open': '等待处理', 'closed': '待处理',
    'routed': '已分派', 'done': '已完成', 'ok': '成功', 'skipped': '跳过', 'hold': '暂缓',
    'direct': '直达', 'allow': '放行', 'block': '拦下', 'ask_owner': '请示你', 'defer': '留到晚间',
    'nightly': '晚间汇总', 'important': '重要', 'info': '信息', 'now': '现在就问',
    'timer': '定时到点', 'task_report': '执行者回报', 'digest': '晚间汇总',
    'ask_expire': '请示到期', 'task_due': '任务到期', 'system': '系统事件'}

_REF_RE = re.compile(
    r'(?<![A-Za-z0-9_])(evt|bat|jr|dlv|snd|ask|tsk|cap|nd|ps|qt|obj|fil)_[A-Za-z0-9_]+'
)
_REF_KINDS = {'evt': '相关消息', 'bat': '相关批次', 'jr': '相关记录', 'dlv': '相关派送',
              'snd': '相关发送申请', 'ask': '相关请示', 'tsk': '相关任务', 'cap': '相关能力调用',
              'nd': '相关节点', 'ps': '相关人物', 'qt': '相关原话', 'obj': '相关档案', 'fil': '相关文件'}


@lru_cache(maxsize=64)
def _word_pattern(keys: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(r'(?<![A-Za-z0-9_])(' + '|'.join(re.escape(key) for key in keys) + r')(?![A-Za-z0-9_])')


def _word_table(ctx, nodes=None):
    if nodes is None:
        nodes = ctx.store.nodes.list()
    names = {**ctx.config.current.judges.categories, **ctx.config.current.gate.info_class_names, **WORDS}
    names.update({item.id: item.title for item in ctx.config.current.capabilities.capabilities})
    director = next((node for node in nodes if node.kind == 'director'), None)
    names.update(core='核心程序', director=director.name if director else '办公室主任')
    keys = tuple(sorted(names, key=lambda key: (-len(key), key)))
    return names, _word_pattern(keys)


def readable_text(ctx, value, *, prepared=None):
    names, pattern = prepared if prepared is not None else _word_table(ctx)
    for source in ('尚未分类', '暂未分类', '尚未判断'):
        value = value.replace(source, '暂未判断')
    value = value.replace('尚未', '暂未').replace('尚无已启动会话', '暂未启动会话')
    value = pattern.sub(lambda match: names[match.group(1)], value)
    if '_' in value:
        def reference(match):
            id, prefix = match.group(0), match.group(1)
            repository = {'fil': ctx.store.files, 'nd': ctx.store.nodes, 'ps': ctx.store.persons}.get(prefix)
            item = repository.get(id) if repository else None
            return item.name if item else _REF_KINDS[prefix]
        value = _REF_RE.sub(reference, value)
    return generated_spacing(value)


def display_words(ctx, value, field='', human=False, *, prepared=None):
    if field == 'detail' and isinstance(value, dict):
        return value
    if prepared is None:
        prepared = _word_table(ctx)
    delivery_context = field == 'context' and isinstance(value, dict) and value.get('mode') in ('delta', 'window')
    human = human or field in {'context', 'detail'} and not delivery_context
    if isinstance(value, list):
        return [display_words(ctx, item, field, human, prepared=prepared) for item in value]
    if isinstance(value, dict):
        return {key: display_words(ctx, item, key, human, prepared=prepared) for key, item in value.items()}
    structural = {'id', 'status', 'type', 'action', 'outcome', 'kind', 'stage', 'from_node', 'source_refs', 'mode', 'role',
                  'owner_node', 'to', 'info_class', 'dedup_key'}
    if isinstance(value, str) and (field == 'quote' or field in structural or field.endswith(('_id', '_ids'))):
        return value
    if isinstance(value, str) and (human or field in {'summary', 'reason', 'message', 'question', 'brief', 'last_note'}):
        return readable_text(ctx, value, prepared=prepared)
    return value
