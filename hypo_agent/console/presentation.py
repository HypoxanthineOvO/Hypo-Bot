"""只转换响应副本，不改事件和流水账原件。"""
import re
from collections import defaultdict
from hypo_agent.store.privacy import replace_accounts
from .files import with_file_names
from .wording import _word_table, display_words
from .detail_names import DetailNames
from .readonly import directory_revision

_ID_RE = re.compile(r'(?<![A-Za-z0-9_])(evt|bat|snd|ask|tsk|cap|nd|ps)_[A-Za-z0-9_]+')
_ID_KINDS = {'evt': '相关消息', 'bat': '相关批次', 'snd': '相关发送申请', 'ask': '相关请示',
             'tsk': '相关任务', 'cap': '相关能力调用', 'nd': '相关节点', 'ps': '相关人物'}


def _directory(ctx):
    store = ctx.store
    revision = (store._console_directory_revision if hasattr(store, '_console_directory_revision')
                else directory_revision(store))
    key = ctx.config.version, revision
    cache = vars(store).setdefault('_console_presentation_cache', {})
    cached = cache.get('directory')
    if revision is not None and cached is not None and cached[0] == key:
        store._console_directory_used = True
        return cached[1]

    persons = store.persons.list(limit=None)
    nodes = store.nodes.list(limit=None)
    places = store.places.list(limit=None)
    people = {p.id: p for p in persons}
    node_map = {n.id: n for n in nodes}
    place_map = {p.place_key: p for p in places}
    accounts = {(a.channel_id, a.account): p.name for p in persons for a in p.accounts}
    account_people = defaultdict(list)
    for person in persons:
        for account in person.accounts:
            account_people[account.channel_id, account.account].append(person.id)
    names = {p.id: p.name for p in persons}
    names.update({n.id: n.name for n in nodes})
    names.update({p.place_key: p.title for p in places})
    names.update({a.account: p.name for p in persons for a in p.accounts})
    names.update({'console:owner': '控制台', 'core': '核心程序'})
    directory = (people, node_map, place_map, accounts, account_people, names,
                 DetailNames.prepare(ctx, persons, nodes, places), _word_table(ctx, nodes=nodes))
    if revision is not None:
        cache['directory'] = key, directory
    return directory


class Presentation:
    def __init__(self, ctx, *, events=None):
        self.ctx, self.seen_traces = ctx, set()
        self.seen_events = set()
        self.events = {} if events is None else events
        (self.people, self.nodes, self.places, self.accounts, self.account_people, names,
         detail, self._word_prepared) = _directory(ctx)
        self.detail_names = DetailNames(ctx, prepared=detail)
        self.names = names.copy()

    def remember_trace(self, trace_id):
        if isinstance(trace_id, str) and trace_id not in self.seen_traces:
            self.names.update(self.detail_names.account_names(trace_id))
            self.seen_traces.add(trace_id)

    def remember_sender(self, channel_id, account):
        if isinstance(account, str) and account:
            name = self.accounts.get((channel_id, account)) if isinstance(channel_id, str) else None
            self.names[account] = name or '未登记的人'

    def remember_traces(self, value):
        if isinstance(value, list):
            for item in value:
                self.remember_traces(item)
        elif isinstance(value, dict):
            trace_id = value.get('trace_id') or value.get('bat_id')
            if not trace_id and 'event_ids' in value:
                trace_id = value.get('id')
            self.remember_trace(trace_id)
            sender = value.get('sender')
            if isinstance(sender, dict):
                self.remember_sender(value.get('channel_id'), sender.get('account'))
            evt_id = value.get('evt_id')
            if isinstance(evt_id, str) and evt_id not in self.seen_events:
                self.seen_events.add(evt_id)
                event = self.events[evt_id] if evt_id in self.events else self.ctx.store.events.get(evt_id)
                if event:
                    self.remember_trace(event.bat_id)
                    if event.sender:
                        self.remember_sender(event.channel_id, event.sender.account)
            for item in value.values():
                self.remember_traces(item)

    def text(self, value):
        value = replace_accounts(value, self.names)
        if '_' not in value:
            return value
        return _ID_RE.sub(lambda match: _ID_KINDS[match.group(1)], value)

    def hide_place_key(self, key):
        card = self.places.get(key)
        if card:
            return self.text(card.title)
        if key.startswith('console:'):
            return '控制台'
        return '未登记的群聊' if '@chatroom' in key or ':group:' in key else '未登记的场所'

    def human(self, value):
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.human(item) for item in value]
        if isinstance(value, dict):
            hidden = {'account', 'dedup_key', 'content_hash', 'channel_message_id',
                      'session_ref', 'executor_ref', 'token', 'authorization'}
            return {self.text(key): ('' if key.lower() in hidden else
                    self.hide_place_key(item) if key == 'place_key' and isinstance(item, str) else self.human(item))
                    for key, item in value.items()}
        return value

    def model(self, model):
        data = with_file_names(self.ctx, model.model_dump())
        self.remember_traces(data)

        def clean(value):
            if isinstance(value, list):
                return [clean(item) for item in value]
            if not isinstance(value, dict):
                return value
            result = {}
            for key, item in value.items():
                if key in {'account', 'content_hash', 'channel_message_id',
                           'session_ref', 'executor_ref', 'reply_to', 'ref'}:
                    result[key] = '' if item is not None else None
                elif key == 'detail' and isinstance(item, dict):
                    if item.get('tool_name') in ('context.messages', 'context.notices'):
                        item = {field: self.human(detail) if field in ('arguments', 'args', 'result') else detail
                                for field, detail in item.items()}
                    result[key] = self.detail_names.render(item, value.get('trace_id'))
                elif key == 'change' and isinstance(item, dict):
                    result[key] = self.detail_names.render(item, value.get('trace_id'))
                elif key == 'context' and 'expect' in value and 'events' in value:
                    result[key] = clean(item)
                elif key in {'context', 'payload', 'facts', 'args', 'result'}:
                    result[key] = self.human(item)
                elif key in {'place_key', 'reply_place'} and isinstance(item, str):
                    result[key] = self.hide_place_key(item)
                elif key == 'options' and isinstance(item, list):
                    result[key] = [self.text(option) if isinstance(option, str) else clean(option) for option in item]
                elif key in {'summary', 'question', 'reason', 'message', 'text', 'title', 'topic', 'speaker',
                             'brief', 'last_note', 'display_name', 'note', 'omitted_summary'} and isinstance(item, str):
                    result[key] = self.text(item)
                else:
                    result[key] = clean(item)
            if 'sender' in result and result['sender']:
                sender = value['sender']
                name = self.accounts.get((value.get('channel_id'), sender['account']))
                display = sender['display_name'].strip()
                if display == sender['account']:
                    display = ''
                result['sender']['display_name'] = name or self.text(display) or '未登记的人'
            if 'place' in result and isinstance(result['place'], dict):
                key = f"{value.get('channel_id')}:{value['place']['id']}"
                card = self.places.get(key)
                result['place']['id'] = ''
                title = value['place']['title']
                if title == value['place']['id']:
                    title = '未登记的群聊' if value['place']['kind'] == 'group' else '未登记的私聊'
                result['place']['title'] = card.title if card else self.text(title)
            return result
        return type(model).model_validate(display_words(self.ctx, clean(data), prepared=self._word_prepared))


def ordered(items):
    return sorted(items, key=lambda item: (item.at, item.id))


def asks(ctx, status=None):
    if status not in (None, 'open', 'answered', 'expired'):
        from hypo_agent.schema import AgentError
        raise AgentError('invalid_request', '请示状态不正确')
    view = Presentation(ctx)
    rows = ctx.store.asks.list(status=status, limit=None)
    return [view.model(a) for a in sorted(rows, key=lambda a: a.code, reverse=True)]
