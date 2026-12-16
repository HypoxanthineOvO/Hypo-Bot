"""发送与归档共用服务器已登记的上下文标签。"""
from collections import defaultdict
import json

from hypo_agent.schema import Ask, CapBlock, Label, OpenAskSummary, Rule, SendBlock
from hypo_agent.schema.base import READONLY_PRIVATE


def key(label):
    return label.info_class, label.node_id


def unique(labels):
    return list({key(label): label for label in labels}.values())


def registered_rule(store, label):
    if label.info_class == READONLY_PRIVATE:
        return Rule(info_class=label.info_class, min_level=4, scope="global", never=True)
    return store.rules.get(label.info_class)


ATTACHMENT_PREFIXES = ("[文件", "[图片", "[动画表情", "[表情", "[贴纸", "[语音", "[视频", "[音频", "[动图", "[附件")


def is_file_event(event):
    return not event.passive_system and any(
        part.type in ("file", "image", "voice") or (
            part.type == "text" and any(line.startswith(ATTACHMENT_PREFIXES)
                                        for line in (part.text or "").splitlines()))
        for part in event.content)


class TimelineAttachments:
    def __init__(self, store, rows=(), *, events=()):
        ids, origins = set(), set()
        for event in events:
            if not event.passive_system:
                origins.add(event.id)
            ids.update(part.file_id for part in event.content if part.file_id)
        for row in rows:
            for event in (row.event, row.mirror_event):
                if event and not event.passive_system:
                    origins.add(event.id)
            for message in (row.event, row.mirror_event, row.send):
                if message:
                    ids.update(part.file_id for part in message.content if part.file_id)

        self.by_id = {}
        self.by_origin = defaultdict(list)
        for field, keys in (('id', ids), ("json_extract(data,'$.origin')", origins)):
            if not keys:
                continue
            for (data,) in store.db.execute(f"SELECT data FROM files WHERE {field} "
                    "IN (SELECT value FROM json_each(?)) ORDER BY rowid", (json.dumps(sorted(keys)),)):
                ref = store.files.model.model_validate_json(data)
                self.by_id[ref.id] = ref
                if field != 'id':
                    self.by_origin[ref.origin].append(ref)

    def get(self, id):
        return self.by_id.get(id)


def late_file_refs(store, event, *, attachments=None):
    """Files discovered after ingestion are linked by origin, preserving the original event."""
    if event.passive_system:
        return []
    existing = {part.file_id for part in event.content if part.file_id}
    refs = (store.files.list(origin=event.id, limit=None) if attachments is None
            else attachments.by_origin.get(event.id, ()))
    return [ref for ref in refs if ref.id not in existing]


def event_labels(store, event, *, attachments=None):
    # Event 本身不存分类；其附件（包括语音和图像）使用核心登记的标签。
    labels = []
    for part in event.content:
        if part.file_id:
            ref = (store.files if attachments is None else attachments).get(part.file_id)
            labels.extend((ref.labels if ref else []) or [Label(info_class="unclassified")])
    for ref in late_file_refs(store, event, attachments=attachments):
        labels.extend(ref.labels or [Label(info_class="unclassified")])
    return labels


def delivery_groups(store, dlv_id):
    if not dlv_id:
        return [], []
    delivery = store.deliveries.get(dlv_id)
    labels = []
    if delivery:
        current = store.events.get_many(event.id for event in delivery.events)
        events = [*delivery.events, *(current[e.id] for e in delivery.events if e.id in current
                                      and current[e.id].content != e.content)]
        attachments = TimelineAttachments(store, events=events)
        for event in events:
            labels.extend(event_labels(store, event, attachments=attachments))
        if delivery.origin_snd_id:
            origin = store.sends.get(delivery.origin_snd_id)
            if origin:
                labels.extend(origin.labels)
    return store.get_delivery_labels(dlv_id), unique(labels)


def ask_labels(store, ask: Ask) -> list[Label]:
    node = store.nodes.get(ask.from_node) if ask.from_node != "core" else None
    labels = [*node.base_labels, *node.seen_labels] if node else []
    blocked = None
    if isinstance(ask.blocks, SendBlock):
        blocked = store.sends.get(ask.blocks.snd_id)
    elif isinstance(ask.blocks, CapBlock):
        blocked = store.cap_calls.get(ask.blocks.cap_id)
    reads, sources = delivery_groups(store, blocked.dlv_id) if blocked else ([], [])
    if blocked:
        labels.extend(blocked.labels)
    labels.extend([*reads, *sources])
    if not (reads or sources):
        for delivery in store.deliveries.list(trace_id=ask.trace_id, node_id=ask.from_node, limit=None):
            reads, sources = delivery_groups(store, delivery.id)
            labels.extend([*reads, *sources])
    return unique(labels)


def has_never_labels(store, labels):
    return any(rule.never for label in labels if (rule := registered_rule(store, label)) is not None)


def open_asks(store, node=None, *, from_node=None, enforce_labels: bool = False):
    asks = sorted(store.asks.list(status="open", from_node=from_node, limit=None),
                  key=lambda ask: (ask.urgency == "now", ask.code), reverse=True)
    names = {card.id: card.name for card in store.nodes.list(limit=None)} if asks else {}
    result = []
    for ask in asks:
        labels = ask_labels(store, ask)
        name = names.get(ask.from_node, "核心" if ask.from_node == "core" else ask.from_node)
        redacted = enforce_labels and node is not None and ask.from_node != node.id and has_never_labels(store, labels)
        question, options = ask.question, ask.options
        if redacted:
            question = (f"[来自{name}的仅本人私密请示 #{ask.code}；为避免跨节点标签污染未展开详情，"
                        f"如需跟进请 route.handoff 给 {ask.from_node}]")
            options = []
        result.append((OpenAskSummary(ask_id=ask.id, code=ask.code, from_node=ask.from_node,
            from_node_name=name, question=question, options=options, urgency=ask.urgency), labels, redacted))
    return result
