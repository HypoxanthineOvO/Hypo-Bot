"""预览按申请当前状态取数，不依赖出口是否已经清理旧条目。"""
import json


def pending_items(ctx):
    items = {}
    for (data,) in ctx.store.db.execute("""SELECT data FROM digest
            WHERE json_extract(data,'$.sent_at') IS NULL ORDER BY rowid"""):
        item = ctx.store.digest.model.model_validate_json(data)
        # 出口请示通知使用此稳定编号；请示统一从 open/nightly asks 展示一次。
        if not item.snd_id.startswith('snd_notice_ask_'):
            items.setdefault(item.snd_id, item)
    if not items:
        return
    rows = ctx.store.db.execute("""SELECT data FROM sends
        WHERE id IN (SELECT value FROM json_each(?))""", (json.dumps(list(items)),))
    requests = (ctx.store.sends.model.model_validate_json(data) for (data,) in rows)
    sends = {request.id: request for request in requests}
    for snd_id, item in items.items():
        request = sends.get(snd_id)
        if request is not None and request.status == 'deferred':
            yield item, request
