"""只补公共明细模型的显示名，业务输入和历史名字不做文案改写。"""
from pydantic import BaseModel, ValidationError
from hypo_agent.schema import (DetailEntity, DetailLabel, JudgeDetail, RouteDetail, LookupDetail,
    BatchDetail, DeliverDetail, ToolCallDetail, CapabilityDetail, GateDetail, SendDetail, AskDetail,
    SessionOutputDetail)
from hypo_agent.store.privacy import replace_values
from .names import channel_name

DETAIL_MODELS = {model.model_fields['kind'].default: model for model in (JudgeDetail, RouteDetail,
    LookupDetail, BatchDetail, DeliverDetail, ToolCallDetail, CapabilityDetail, GateDetail, SendDetail,
    AskDetail, SessionOutputDetail)}


class DetailNames:
    def __init__(self, ctx, *, persons=None, nodes=None, places=None, prepared=None):
        self.ctx = ctx
        if prepared is None:
            persons = ctx.store.persons.list(limit=None) if persons is None else persons
            nodes = ctx.store.nodes.list(limit=None) if nodes is None else nodes
            places = ctx.store.places.list(limit=None) if places is None else places
            prepared = self.prepare(ctx, persons, nodes, places)
        self.entities, self.labels, self._base_accounts = prepared
        self._trace_accounts = {}

    @staticmethod
    def prepare(ctx, persons, nodes, places):
        entities = {item.id: item.name for item in persons}
        entities.update({item.id: item.name for item in nodes})
        entities.update({item.place_key: item.title for item in places})
        entities.update({item.id: item.title for item in ctx.config.current.capabilities.capabilities})
        entities.update({item.id: channel_name(item) for item in ctx.config.current.channels.channels})
        entities.update({'core': '核心程序', 'console': '控制台', 'console:owner': '控制台'})
        director = next((node for node in nodes if node.kind == 'director'), None)
        if director:
            entities['director'] = director.name
        accounts = {
            account.account: person.name or '未登记的人'
            for person in persons
            for account in person.accounts
            if account.account
        }
        return entities, dict(ctx.config.current.gate.info_class_names), accounts

    def load_traces(self, trace_ids):
        missing = tuple(dict.fromkeys(id for id in trace_ids if id != 'system' and id not in self._trace_accounts))
        if not missing:
            return
        placeholders = ','.join('?' for _ in missing)
        accounts = {id: {} for id in missing}
        for trace_id, account in self.ctx.store.db.execute(
            f"SELECT json_extract(data,'$.bat_id'), json_extract(data,'$.sender.account') FROM events "
            f"WHERE json_extract(data,'$.bat_id') IN ({placeholders})", missing,
        ):
            if account and account not in self._base_accounts:
                accounts[trace_id][account] = '未登记的人'
        self._trace_accounts.update(accounts)

    def account_names(self, trace_id=None):
        if not trace_id or trace_id == 'system':
            return self._base_accounts
        self.load_traces((trace_id,))
        extra = self._trace_accounts[trace_id]
        return self._base_accounts | extra if extra else self._base_accounts

    def entity_name(self, id, field):
        fallback = {'person': '未登记的人', 'speaker': '未登记的人', 'node': '未登记的节点',
                    'relation_node': '未登记的节点', 'place': '未登记的场所', 'channel': '未登记的渠道',
                    'capability': '未登记的能力', 'target': '未登记的去向'}
        return self.entities.get(id, fallback.get(field, '未登记的对象'))

    def fill(self, value, parsed, field=''):
        if isinstance(parsed, DetailEntity):
            return {**value, 'name': value.get('name') or self.entity_name(parsed.id, field)}
        if isinstance(parsed, DetailLabel):
            result = dict(value)
            if not result.get('name'):
                result['name'] = self.labels.get(parsed.info_class, '未登记的类别')
            if parsed.node_id and not result.get('node_name'):
                result['node_name'] = self.entity_name(parsed.node_id, 'node')
            return result
        if isinstance(parsed, BaseModel) and isinstance(value, dict):
            return {key: self.fill(item, getattr(parsed, key), key) if key in type(parsed).model_fields
                    else item for key, item in value.items()}
        if isinstance(parsed, list) and isinstance(value, list):
            return [self.fill(item, model, field) for item, model in zip(value, parsed)]
        return value

    def render(self, value, trace_id=None):
        result = value
        kind = value.get('kind') if isinstance(value, dict) else None
        model = DETAIL_MODELS.get(kind) if isinstance(kind, str) else None
        if model:
            try:
                parsed = model.model_validate(value)
            except ValidationError:
                pass
            else:
                result = self.fill(value, parsed)
        result = replace_values(result, self.account_names(trace_id))
        return redact_sensitive(result)


def redact_sensitive(value):
    if isinstance(value, list):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, dict):
        hidden = {'account', 'content_hash', 'token', 'authorization', 'password', 'secret', 'api_key'}
        return {key: '' if isinstance(key, str) and key.lower() in hidden else redact_sensitive(item)
                for key, item in value.items()}
    return value
