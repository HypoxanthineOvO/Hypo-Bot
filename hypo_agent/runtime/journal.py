"""派送流水账只记录真实派送；旧记录缺少入队时间时保留未知。"""
import json
from datetime import datetime
from heapq import heappop, heappush
from hypo_agent.schema import DeliverDetail, DetailEntity


def queue_delivery(ctx, delivery):
    if delivery.status == "queued":
        ctx.store.db.execute("INSERT OR IGNORE INTO meta VALUES(?,?)", (
            f"runtime_queue:{delivery.id}", json.dumps({"at": ctx.now().isoformat(), "queued_ms": None})))


def pending_nodes(ctx):
    return {node_id for (node_id,) in ctx.store.db.execute(
        """SELECT DISTINCT json_extract(data,'$.node_id') FROM deliveries
           WHERE json_extract(data,'$.status') IN ('queued', 'submitted')""")}


class DeliveryQueue:
    def __init__(self, ctx, node_id):
        self.ctx, self.node_id = ctx, node_id
        self.rowid = 0
        self.pending = []
        self.revision = None
        self.owner_places = {}

    def _refresh(self):
        ctx = self.ctx
        revision = (ctx.config.version, ctx.store.cache_revision("places"), ctx.store.cache_revision("persons"))
        if self.revision != revision:
            self.revision = revision
            self.rowid = 0
            self.pending.clear()
            self.owner_places.clear()

        # An event-loop turn owns both reads. Only rows inserted since the last
        # admission need to be ranked when new work arrives during a delivery.
        end, = ctx.store.db.execute("SELECT coalesce(max(rowid), 0) FROM deliveries").fetchone()
        if end <= self.rowid:
            return
        # The heap provides FIFO within each priority. On a cold start search
        # pending statuses only. A warm queue walks just the appended rowids.
        source = "deliveries INDEXED BY ix_deliveries_status" if not self.rowid else "deliveries"
        status = "json_extract(data,'$.status')" if not self.rowid else "+json_extract(data,'$.status')"
        rows = ctx.store.db.execute(f"""
            SELECT rowid, id, json_extract(data,'$.status'), json_extract(data,'$.reply_place'),
                   json_extract(data,'$.tags.from_owner') AND json_extract(data,'$.tags.to_assistant'),
                   json_extract(data,'$.events[#-1].seen_from'),
                   EXISTS (SELECT 1 FROM json_each(data,'$.events') e
                           WHERE json_extract(e.value,'$.kind') = 'message'),
                   EXISTS (SELECT 1 FROM json_each(data,'$.events') e
                           WHERE json_extract(e.value,'$.kind') = 'message'
                             AND json_extract(e.value,'$.seen_from') = 'owner')
            FROM {source}
            WHERE rowid > ? AND rowid <= ? AND +json_extract(data,'$.node_id') = ?
              AND {status} IN ('queued', 'submitted')
            """, (self.rowid, end, self.node_id))
        for ordinal, id_, status, place, addressed_owner, last_origin, has_message, owner_view in rows:
            priority = 3 if owner_view else 2
            if status == "submitted":
                priority = 0
            elif addressed_owner:
                priority = 1
            elif place and has_message and last_origin != "owner":
                if place not in self.owner_places:
                    self.owner_places[place] = place.startswith("comms:") or ctx.is_owner_place(place)
                if self.owner_places[place]:
                    priority = 1
            heappush(self.pending, (priority, ordinal, id_))
        self.rowid = end

    def take(self):
        self._refresh()
        while self.pending:
            _, _, id_ = heappop(self.pending)
            delivery = self.ctx.store.deliveries.get(id_)
            if delivery is None or delivery.node_id != self.node_id or delivery.status not in ("queued", "submitted"):
                continue
            if delivery.status == "queued" and not self.ctx.store.db.execute(
                    "SELECT 1 FROM meta WHERE key=?", (f"runtime_queue:{delivery.id}",)).fetchone():
                queue_delivery(self.ctx, delivery)
            return delivery
        return None


def queue_time(ctx, delivery):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (f"runtime_queue:{delivery.id}",)).fetchone()
    return datetime.fromisoformat(json.loads(row[0])["at"]) if row else delivery.submitted_at or ctx.now()


def delivery_detail(ctx, delivery):
    node = ctx.store.nodes.get(delivery.node_id)
    key = f"runtime_queue:{delivery.id}"
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    queued_ms = None
    if row:
        data = json.loads(row[0])
        queued_ms = data["queued_ms"]
        if queued_ms is None:
            until = delivery.submitted_at or delivery.finished_at or ctx.now()
            queued_ms = max(0, (until - datetime.fromisoformat(data["at"])).total_seconds() * 1000)
            if delivery.submitted_at or delivery.finished_at:
                data["queued_ms"] = queued_ms
                ctx.store.db.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(data), key))
    return DeliverDetail(node=DetailEntity(id=delivery.node_id, name=node.name if node else ""),
        dlv_id=delivery.id, expect=delivery.expect, queued_ms=queued_ms,
        origin_dlv_id=delivery.origin_dlv_id, status=delivery.status, error=delivery.last_error,
        impl=ctx.runtime.impl, backend=ctx.runtime.backend_name)


def delivery_entry(ctx, delivery, summary, *, outcome="ok"):
    return ctx.entry(delivery.trace_id, "D4", "deliver", summary, outcome=outcome,
        refs={"dlv_id": delivery.id, "node_id": delivery.node_id},
        detail=delivery_detail(ctx, delivery).model_dump(mode="json"))


def log_delivery(ctx, delivery, summary, *, outcome="ok"):
    entry = delivery_entry(ctx, delivery, summary, outcome=outcome)
    ctx.store.journal.put(entry)
    return entry


async def rebuild_delivery(self, node, bootstrap, delivery):
    log_delivery(self.ctx, delivery, "正在重建接收会话")
    self.ctx.log(delivery.trace_id, "D4", "error", "原会话已丢失，重建后按完整窗口重新注入上下文",
                 outcome="failed", refs={"dlv_id": delivery.id, "node_id": node.id},
                 detail={"reason": "session_missing", "old_ref": node.session_ref})
    try:
        ref = await self.rebuild(node, bootstrap)
    except Exception:
        log_delivery(self.ctx, delivery, "接收会话还没重建完成", outcome="failed")
        raise
    log_delivery(self.ctx, delivery, "接收会话已重建")
    return ref
