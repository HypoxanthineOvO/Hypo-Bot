"""把内部事件的业务对象写成可直接展示的一句话。"""


def internal_text(ctx, event, journal=None):
    if event.kind == 'member_joined':
        if journal is None:
            journal = ctx.store.journal.list(trace_id=event.bat_id, limit=None)
        entries = [entry for entry in journal if entry.module == 'A3' and '新成员' in entry.summary]
        if entries:
            return max(entries, key=lambda entry: (entry.at, entry.id)).summary
        place_key = f'{event.channel_id}:{event.place.id}' if event.place else ''
        place = ctx.store.places.get(place_key)
        title = place.title if place else event.place.title if event.place else '这个群'
        return f'{title}有新成员加入，可见等级降为公开'
    payload = event.payload or {}
    kind = payload.get('type')
    if kind == 'digest':
        return '晚间汇总到点'
    if kind == 'ask_expire':
        ask = ctx.store.asks.get(payload.get('ask_id', ''))
        return f'请示 #{ask.code} 到期没有答复' if ask else '请示到期没有答复'
    if kind == 'task_due':
        task = ctx.store.tasks.get(payload.get('tsk_id', ''))
        return f'任务到期：{task.title}' if task else '任务到期'
    if event.kind == 'task_report':
        task = ctx.store.tasks.get(payload.get('tsk_id', ''))
        title = task.title if task else '任务'
        return f'{title}的回报：{payload["summary"]}' if payload.get('summary') else f'{title}有新回报'
    if event.kind != 'timer':
        return payload.get('summary') or payload.get('title') or '系统事件'
    schedule_id = payload.get('schedule_id') or payload.get('id')
    if not schedule_id and event.dedup_key.startswith('sched:'):
        schedule_id = event.dedup_key.split(':', 2)[1]
    schedule = next((item for item in ctx.config.current.schedule.items if item.id == schedule_id), None)
    configured = schedule.payload if schedule else {}
    name = payload.get('name') or payload.get('schedule_name') or payload.get('title')
    name = name or configured.get('name') or configured.get('title') or schedule_id
    return f'定时项到点：{name}' if name else '定时项到点'
