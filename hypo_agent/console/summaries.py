"""供列表显示的结果和一句话摘要。"""
from hypo_agent.schema import NO_REPLY_ANOMALY, OWNER_ALREADY_REPLIED, TRACE_RESULT_NAMES
from .names import channel_name as name_of_channel
from .categories import category_of
from .internal import internal_text
from .wording import readable_text
from .spacing import generated_spacing

RESULTS = TRACE_RESULT_NAMES


def no_reply_anomaly(deliveries):
    return any((error := getattr(delivery, "last_error", None)) and error.message == NO_REPLY_ANOMALY
               and not getattr(delivery, "optional_chime_in", False)
               for delivery in deliveries)


def result_of(batch, deliveries, sends, asks, cap_calls):
    sends = [send for send in sends if not getattr(send, "id", "").startswith("snd_auto_sticker_")
             and getattr(getattr(send, "verdict", None), "reason", None) != OWNER_ALREADY_REPLIED]
    if no_reply_anomaly(deliveries) or batch.status == 'failed' or any(
            d.status in {'failed', 'cancelled'} for d in deliveries) or any(
            s.status in {'failed', 'unknown'} for s in sends) or any(
            c.status in {'failed', 'unknown'} for c in cap_calls):
        return 'failed'
    if any(s.status == 'blocked' for s in sends) or any(c.status == 'denied' for c in cap_calls):
        return 'blocked'
    if any(a.status == 'open' for a in asks) or any(s.status == 'waiting_ask' for s in sends) or any(
            c.status == 'waiting_ask' for c in cap_calls):
        return 'waiting_ask'
    if batch.status == 'waiting_judge':
        return 'waiting_judge'
    if batch.status != 'done' or any(d.status in {'queued', 'submitted'} for d in deliveries) or any(
            s.status in {'received', 'approved', 'sending'} for s in sends) or any(
            c.status in {'received', 'running'} for c in cap_calls):
        return 'in_progress'
    if sends and all(s.status == 'deferred' for s in sends):
        return 'deferred'
    if any(s.status == 'dry_run' for s in sends):
        return 'dry_run'
    if any(s.status == 'sent' for s in sends):
        return 'sent'
    return 'record_only'


def describe(ctx, view, batch, events, person_ids, result, deliveries=(), *, journal=None):
    result_text = RESULTS[result]
    if no_reply_anomaly(deliveries):
        result_text = "异常未回（需排查）"
    elif result == "record_only" and batch.tags and batch.tags.route.action == "record_only":
        result_text = view.text(f"有意不回（{batch.tags.route.reason}）")
    elif result == "record_only" and any(
            getattr(d, "optional_chime_in", False) and d.status == "finished" for d in deliveries):
        result_text = "处理了主动插话机会，本轮保持静默"
    internal = next((event for event in events if event.kind != 'message'), None)
    is_internal = bool(internal and not any(event.kind == 'message' for event in events))
    description = generated_spacing(internal_text(ctx, internal, journal)) if is_internal else ''
    events = [view.model(event) for event in events]
    names = list(dict.fromkeys(e.sender.display_name for e in events if e.sender))
    if not names:
        names = list(dict.fromkeys(view.people[id].name for id in person_ids if id in view.people))
    place = view.places.get(batch.place_key)
    place_name = place.title if place else next((e.place.title for e in events if e.place), '系统内部')
    if batch.place_key.startswith('console:'):
        place_name = '控制台'
    first = next((event for event in events if event.kind == 'message'), None)
    first_text = '\n'.join(c.text for c in first.content if c.text) if first else ''
    if first and not first_text:
        first_text = (first.enrich.transcript.text if first.enrich.transcript else '') or ' '.join(
            {'voice': '［语音］', 'image': '［图片］', 'file': '［文件］'}.get(part.type, '')
            for part in first.content
        ).strip()
    _, category_name = category_of(ctx, batch, events)
    channel_id = next((e.channel_id for e in events if e.channel_id), None)
    channel = next((c for c in ctx.config.current.channels.channels if c.id == channel_id), None)
    channel_name = '控制台' if channel_id == 'console' else name_of_channel(channel)
    subject = '、'.join(names) if names else '系统'
    excerpt = first_text.replace('\n', ' ').strip()
    excerpt = excerpt[:48] + ('…' if len(excerpt) > 48 else '')
    if excerpt:
        prefix = readable_text(ctx, view.text(f'{subject}在{place_name}说：'))
        summary = f'{prefix}“{excerpt}”；{result_text}'
    else:
        summary = readable_text(ctx, view.text(f'{subject}在{place_name}发来{category_name}；{result_text}'))
    if is_internal:
        names, first_text = [], description
        if internal.kind != 'member_joined':
            place_name = '系统内部'
        summary = readable_text(ctx, view.text(f'{description}；{result_text}'))
    return dict(person_names=names, place_name=view.text(place_name), category_name=category_name,
                first_text=view.text(first_text), channel_name=channel_name, result=result,
                summary=summary)
