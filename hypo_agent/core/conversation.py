"""Shared visibility rules for conversation history."""
from hypo_agent.archive.articles import ARTICLE, article_url, identifier
from hypo_agent.schema import ContextMessage
from hypo_agent.store.timeline import matches_query
from hypo_agent.store.labels import ask_labels, has_never_labels, late_file_refs, open_asks, registered_rule


def owner_place_visible_to_node(node, row, delivered_evt_ids, *, enforce_labels: bool = False):
    if not enforce_labels or node.kind == "director":
        return True
    if row.send is not None:
        return row.from_node == node.id
    return row.role != "assistant" and row.evt_id in delivered_evt_ids


def context_message(store, node, row, *, enforce_labels: bool = False, attachments=None,
                    rule_for=None, audience_for=None, query=""):
    if rule_for is None:
        def rule_for(label):
            return registered_rule(store, label)
    above_audience = False
    if enforce_labels and node.kind == "chat" and row.labels:
        if audience_for is None:
            place = store.places.get(row.place_key) if row.place_key else None
            audience = place.audience_level if place else 0
        else:
            audience = audience_for(row.place_key)
        above_audience = any(rule is None or rule.never or rule.min_level > audience
                             for rule in map(rule_for, row.labels))
    private = enforce_labels and row.from_node != node.id and any(
        rule.never for rule in map(rule_for, row.labels) if rule is not None)
    private_ask = private and row.ask_id is not None
    topic = None if above_audience else "请示" if private_ask else row.topic
    text = row.text
    if above_audience:
        text = "[消息超出本场所的可见等级，未展开正文]"
    elif private:
        sender = row.from_node_name or row.speaker
        handoff = f"，如需跟进请 route.handoff 给 {row.from_node}" if row.from_node else ""
        kind = "仅本人私密通知" if row.send else "含仅本人私密内容的消息"
        text = f"[{kind}，由{sender}发出，主题：{topic or '未标注'}；未展开正文以免跨节点标签污染{handoff}]"
    else:
        parts = row.send.content if row.send else row.event.content if row.event else ()
        files = store.files if attachments is None else attachments
        refs = [ref for part in parts if part.file_id and (ref := files.get(part.file_id))]
        if row.event:
            if url := article_url(row.event):
                card = store.objects.get(identifier(url))
                if card and card.type == ARTICLE and row.event.id in card.source_refs:
                    text += "\n公众号文章 " + card.body
            refs.extend(late_file_refs(store, row.event, attachments=attachments))
        if row.mirror_event:
            refs.extend(ref for part in row.mirror_event.content if part.file_id and (ref := files.get(part.file_id)))
            refs.extend(late_file_refs(store, row.mirror_event, attachments=attachments))
        files = [f"附件：{ref.name}（file_id：{ref.id}）" for ref in refs]
        if files:
            text = "\n".join([*dict.fromkeys(files), text]).rstrip()
    # Match only the visible view, including its attachment names and redactions.
    if query and not matches_query(query, text, row.speaker, topic):
        return None
    return ContextMessage(at=row.at, role=row.role, speaker=row.speaker, text=text, place_key=row.place_key,
        evt_id=row.evt_id, snd_id=row.snd_id, from_node=row.from_node, from_node_name=row.from_node_name,
        topic=topic, source_refs=[] if above_audience or private_ask or (private and row.mirror_event) else row.source_refs,
        ask_id=row.ask_id, ask_code=row.ask_code, redacted=above_audience or private)
