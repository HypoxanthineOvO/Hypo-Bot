"""攒批规则；窗口参数随开批存盘，恢复时不依赖内存计时器。

断线补收（积压，收到比原发晚过 lag_s）的切批策略：
- 新消息和本批里原发时间上相邻的那条比较（前一条和后一条取近者），间隔不超过 gap_s 就并入；
  不拿本批原发最晚的一条比较，否则两次推送原发乱序时，落在批中间的消息会被误切出去。
- 新消息落在本批之后且间隔超过 gap_s：照旧关闭本批（backfill_gap），另开新批。
- 新消息原发早于本批、或早于同一场所已关闭的历史批：属于迟到插入。已关闭的旧批一律不改，
  也不因此关闭当前的批；另开一个“插入批”，在节奏存盘里标 backfill_insert，明细标 backfill。
  后续迟到消息与某个插入批相邻（≤ gap_s）时并入该插入批。重启后标记随存盘恢复。
"""
import json
from copy import copy
from datetime import datetime
from hypo_agent.schema import Batch, BatchDetail, BatchRhythm, Error, new_id
from hypo_agent.voice_turn import is_voice_turn


def lag_s(event):
    return (event.received_at - event.occurred_at).total_seconds()


class Batching:
    def __init__(self, ctx):
        self.ctx = ctx

    def rhythm(self, key, *, place_kind=None):
        place = self.ctx.store.places.get(key)
        if place and place.rhythm:
            return place.rhythm
        routing = self.ctx.config.current.routing
        if (place.kind if place else place_kind) == "group" and routing.group_rhythm is not None:
            return routing.group_rhythm
        return routing.rhythm

    def last_spoke(self, key):
        channel, separator, place = key.partition(":")
        if not separator:
            return None
        # 在数据库里合并回显与实际发送记录，只取时间上真正最近的一次。
        row = self.ctx.store.db.execute("""
            WITH place_sends AS (
                SELECT s.id FROM sends s
                LEFT JOIN meta route ON route.key = 'send_route:' || s.id
                WHERE json_extract(s.data, '$.status') = 'sent'
                    AND json_extract(s.data, '$.target.place') = :key AND NULLIF(route.value, '') IS NULL
                UNION ALL
                SELECT s.id FROM meta route JOIN sends s ON s.id = substr(route.key, length('send_route:') + 1)
                WHERE route.key GLOB 'send_route:*' AND route.value = :key
                    AND json_extract(s.data, '$.status') = 'sent'
            )
            SELECT at FROM (
                SELECT at FROM (
                    SELECT json_extract(data, '$.received_at') AS at FROM events
                    WHERE json_extract(data, '$.seen_from') = 'assistant'
                        AND json_extract(data, '$.from_self') = 1
                        AND json_extract(data, '$.channel_id') = :channel
                        AND json_extract(data, '$.place.id') = :place
                    ORDER BY julianday(json_extract(data, '$.received_at')) DESC LIMIT 1
                )
                UNION ALL
                SELECT json_extract(j.data, '$.at') AS at FROM place_sends s
                CROSS JOIN journal j ON json_extract(j.data, '$.refs.snd_id') = +s.id
                WHERE json_extract(j.data, '$.module') = 'A4'
                    AND json_extract(j.data, '$.action') = 'send'
                    AND json_extract(j.data, '$.outcome') = 'ok'
            ) ORDER BY julianday(at) DESC LIMIT 1
        """, {"channel": channel, "place": place, "key": key}).fetchone()
        return datetime.fromisoformat(row[0]) if row and row[0] is not None else None

    def stored_batch_rhythm(self, batch):
        row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                                       (f"rhythm:{batch.id}",)).fetchone()
        return json.loads(row[0]) if row else None

    def batch_rhythm(self, batch, *, place_kind=None):
        if (stored := self.stored_batch_rhythm(batch)) is not None:
            return stored
        if place_kind is None and batch.event_ids:
            event = self.ctx.store.events.get(batch.event_ids[0])
            place_kind = event.place.kind if event and event.place else None
        rhythm = self.rhythm(batch.place_key, place_kind=place_kind).model_dump()
        spoke = self.last_spoke(batch.place_key)
        rhythm["cooldown_applied"] = bool(spoke and 0 <= (batch.opened_at - spoke).total_seconds() < rhythm["cooldown_s"])
        if rhythm["cooldown_applied"]:
            rhythm["window_s"] *= 2
        # 补收口径随批存盘：配置热换后，已开的批仍按开批时的口径切。
        rhythm["backfill"] = self.current_backfill_rule(rhythm)
        self.ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
                                 (f"rhythm:{batch.id}", json.dumps(rhythm)))
        return rhythm

    def current_backfill_rule(self, rhythm):
        cfg = self.ctx.config.current.routing.backfill
        return {"enabled": cfg.enabled, "lag_s": cfg.lag_s, "gap_s": max(cfg.gap_s, rhythm["window_s"])}

    def backfill_rule(self, rhythm):
        # 旧批次开批时还没有补收口径，按当前配置补上，不改存盘的节奏。
        return rhythm.get("backfill") or self.current_backfill_rule(rhythm)

    def backfill_info(self, batch, rhythm):
        rule = self.backfill_rule(rhythm)
        events = [e for id in batch.event_ids if (e := self.ctx.store.events.get(id))]
        late = [lag for e in events if e.kind == "message" and (lag := lag_s(e)) > rule["lag_s"]]
        insert = bool(rhythm.get("backfill_insert"))
        if not insert and (not rule["enabled"] or not late):
            return {}
        return {"backfill": True, "backfill_max_lag_s": max(late, default=0), "backfill_gap_s": rule["gap_s"],
                "backfill_insert": insert}

    def is_backfill(self, batch):
        """本批是否含断线补收的积压消息（收到比原发晚过阈值）。"""
        return bool(self.backfill_info(batch, self.batch_rhythm(batch)))

    def batch_events(self, batch):
        return [e for id in batch.event_ids if (e := self.ctx.store.events.get(id))]

    def neighbor_gap(self, batch, event):
        """与本批里原发时间上相邻的那条（前一条、后一条取近者）的间隔；返回 (间隔秒, 相邻那条, 是否在本批之后)。"""
        events = [e for e in self.batch_events(batch) if e.kind == "message"] or self.batch_events(batch)
        if not events:
            return None, None, True
        before = max((e for e in events if e.occurred_at <= event.occurred_at), key=lambda e: e.occurred_at, default=None)
        after = min((e for e in events if e.occurred_at > event.occurred_at), key=lambda e: e.occurred_at, default=None)
        near = min((e for e in (before, after) if e), key=lambda e: abs((event.occurred_at - e.occurred_at).total_seconds()))
        return abs((event.occurred_at - near.occurred_at).total_seconds()), near, after is None

    def backfill_break(self, batch, event):
        """积压消息按原发时间切：与本批原发上相邻那条的间隔超过阈值就不并入。

        只在任一侧是积压时生效；实时消息原发间隔超过窗口时本批早已到时关闭，行为不变。
        """
        rule = self.backfill_rule(self.batch_rhythm(batch))
        if event.kind != "message" or not rule["enabled"]:
            return False
        gap, near, _ = self.neighbor_gap(batch, event)
        if near is None or not (lag_s(event) > rule["lag_s"] or lag_s(near) > rule["lag_s"]):
            return False
        return gap > rule["gap_s"]

    def is_insert(self, batch):
        return bool(self.batch_rhythm(batch).get("backfill_insert"))

    def closed_after(self, key, event):
        """同一场所已关闭的批里有原发晚于这条的消息：这条是落在历史批之间的迟到消息。"""
        channel, _, place_id = key.partition(":")
        row = self.ctx.store.db.execute("""SELECT 1 FROM events e JOIN batches b ON b.id = json_extract(e.data,'$.bat_id')
            WHERE json_extract(e.data,'$.channel_id') = ? AND json_extract(e.data,'$.place.id') = ?
              AND julianday(json_extract(e.data,'$.occurred_at')) > julianday(?)
              AND json_extract(b.data,'$.status') <> 'open' LIMIT 1""",
            (channel, place_id, event.occurred_at.isoformat())).fetchone()
        return row is not None

    def late_insert(self, key, event, main):
        """迟到插入：积压消息原发早于当前批（且不相邻），或早于已关闭的历史批。"""
        rule = self.current_backfill_rule(self.rhythm(key, place_kind=event.place.kind).model_dump())
        if event.kind != "message" or not rule["enabled"] or lag_s(event) <= rule["lag_s"]:
            return False
        if main is not None:
            gap, near, later = self.neighbor_gap(main, event)
            if near is not None and gap <= rule["gap_s"]:
                return False  # 与当前批相邻，照常并入
            if near is not None and not later:
                return True   # 原发早于当前批又不相邻：不能关掉当前批，单独开批
        return self.closed_after(key, event)
    def batch_detail(self, batch):
        rhythm = self.batch_rhythm(batch)
        if "cooldown_applied" not in rhythm:
            return BatchDetail(event_count=len(batch.event_ids), close_reason=batch.close_reason,
                error=Error(code="unavailable", message="旧批次未记录冷却是否生效，节奏明细不完整")).model_dump(mode="json")
        return BatchDetail(event_count=len(batch.event_ids), close_reason=batch.close_reason,
            rhythm=BatchRhythm(window_s=rhythm["window_s"], max_size=rhythm["max_size"],
                max_wait_s=rhythm["max_wait_s"], cooldown_s=rhythm["cooldown_s"],
                cooldown_applied=rhythm["cooldown_applied"]),
            **self.backfill_info(batch, rhythm)).model_dump(mode="json")

    def due(self, batch, rhythm=None):
        if rhythm is None:
            rhythm = self.batch_rhythm(batch)
        last = self.ctx.store.events.require(batch.event_ids[-1])
        age = (self.ctx.now() - batch.opened_at).total_seconds()
        quiet = (self.ctx.now() - last.received_at).total_seconds()
        if age >= rhythm["max_wait_s"] and (age - rhythm["max_wait_s"] >= quiet - rhythm["window_s"]):
            return "max_wait"
        if quiet >= rhythm["window_s"]:
            return "window"
        return None

    def close(self, batch, reason):
        batch.status, batch.close_reason = "closed", reason
        batch.closed_at = self.ctx.now()
        batch.config_version = self.ctx.config.version
        self.ctx.store.batches.put(batch, self.ctx.entry(batch.id, "B5", "batch",
            "批次关闭", detail=self.batch_detail(batch), config_version=batch.config_version))

    async def tick(self):
        batches = self.ctx.store.batches.list(status="open", limit=None)
        if batches:
            view = copy(self.ctx)
            view.config = copy(view.config)
            await self.ctx.store.run_write(Batching(view)._close_due, batches)
        return bool(batches)

    def _close_due(self, store, batches):
        self.ctx.store = self.ctx.config.store = store
        for batch in batches:
            rhythm = self.stored_batch_rhythm(batch)
            if rhythm is not None and not self.due(batch, rhythm):
                continue
            # Inbox may append to or close the batch between the scan and this write.
            with store.transaction():
                current = store.batches.get(batch.id)
                if current is not None and current.status == "open" and (reason := self.due(current)):
                    self.close(current, reason)

    def insert_batch(self, key, event, inserts):
        """迟到插入：不改已关闭的旧批；并入相邻的插入批，否则另开一批并标 backfill_insert。"""
        gap_s = self.current_backfill_rule(self.rhythm(key, place_kind=event.place.kind).model_dump())["gap_s"]
        batch = next((b for b in inserts if not self.due(b)
                      and (gap := self.neighbor_gap(b, event)[0]) is not None and gap <= gap_s), None)
        if batch is None:
            batch = Batch(id=new_id("bat"), place_key=key, event_ids=[], opened_at=event.received_at, status="open")
            rhythm = self.batch_rhythm(batch, place_kind=event.place.kind)
            rhythm["backfill_insert"] = True
            self.ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
                                     (f"rhythm:{batch.id}", json.dumps(rhythm)))
        batch.event_ids.append(event.id)
        known = {id: self.ctx.store.events.require(id).occurred_at for id in batch.event_ids if id != event.id}
        batch.event_ids.sort(key=lambda id: event.occurred_at if id == event.id else known[id])
        if len(batch.event_ids) >= self.batch_rhythm(batch)["max_size"]:
            batch.closed_at, batch.config_version = self.ctx.now(), self.ctx.config.version
            batch.close_reason, batch.status = "max_size", "closed"
        return batch

    def assign(self, event):
        key = f"{event.channel_id}:{event.place.id}" if event.place else "internal"
        if is_voice_turn(event):
            batch = Batch(id=new_id("bat"), place_key=key, event_ids=[event.id], status="closed",
                          opened_at=event.received_at, closed_at=event.received_at,
                          close_reason="single", config_version=self.ctx.config.version)
            rhythm = {"window_s": 0, "max_wait_s": 0, "cooldown_s": 0, "max_size": 1,
                      "cooldown_applied": False, "backfill": {"enabled": False, "lag_s": 0, "gap_s": 0}}
            self.ctx.store.db.execute("INSERT INTO meta VALUES(?,?)",
                                      (f"rhythm:{batch.id}", json.dumps(rhythm)))
            return batch
        place_kind = event.place.kind if event.place else None
        rhythm_cfg = self.rhythm(key, place_kind=place_kind)
        mention = event.mentions_assistant
        single = (event.kind != "message" or not event.place
                  or (place_kind == "direct" and not rhythm_cfg.batch_direct)
                  or mention or event.disposition == "ignored")
        if not single and event.reply_to:
            channel = next((c for c in self.ctx.config.current.channels.channels if c.id == event.channel_id), None)
            assistant_sender = (event.seen_from == "assistant" and event.from_self) or (
                event.sender and channel and channel.seen_from == "assistant"
                and event.sender.account == channel.self_account)
            single = not assistant_sender and self.ctx.store.reply_targets_assistant(event)
        opened = self.ctx.store.batches.list(status="open", place_key=key, limit=None)
        mains = [b for b in opened if not self.is_insert(b)]
        batch = mains[0] if mains and event.disposition != "ignored" else None
        if not single and event.disposition != "ignored" and self.late_insert(key, event, batch):
            return self.insert_batch(key, event, [b for b in opened if self.is_insert(b)])
        if batch and (single or self.due(batch)):
            self.close(batch, "mention" if mention else self.due(batch) or "single")
            batch = None
        if batch and self.backfill_break(batch, event):
            self.close(batch, "backfill_gap")
            batch = None
        if batch is None:
            batch = Batch(id=new_id("bat"), place_key=key, event_ids=[],
                          opened_at=event.received_at, status="open")
        batch.event_ids.append(event.id)
        batch.event_ids.sort(key=lambda id: event.received_at if id == event.id
                             else self.ctx.store.events.require(id).received_at)
        rhythm = self.batch_rhythm(batch, place_kind=place_kind)
        if single or len(batch.event_ids) >= rhythm["max_size"]:
            batch.closed_at, batch.config_version = self.ctx.now(), self.ctx.config.version
            batch.close_reason = "mention" if mention else "single" if single else "max_size"
            batch.status = "done" if event.disposition == "ignored" else "closed"
        return batch
