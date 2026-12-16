"""成员变动直接降低场所权限，不交给总机或模型判断。"""
import json
from time import perf_counter
from hypo_agent.schema import AgentError, Batch, PlaceCard, new_id
from .details import accept_detail


LEVEL_NAMES = ("公开", "熟人", "项目内", "信任", "仅本人")


def sentence_prefix(title):
    last = title[-1:]
    return title + (" " if last.isascii() and last.isalnum() else "")


class Membership:
    def member_meta(self, key):
        row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put_member_meta(self, key, value):
        self.ctx.store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                                  (key, json.dumps(value, ensure_ascii=False)))

    def observe_place(self, event):
        key = event.channel_id + ":" + event.place.id
        place = self.ctx.store.places.get(key)
        if place is None:
            place = PlaceCard(place_key=key, title=event.place.title, kind=event.place.kind)
        elif place.kind == event.place.kind and event.place.title in (place.title, event.place.id):
            return place
        else:
            place.title, place.kind = event.place.title, event.place.kind
        return self.ctx.store.places.put(place)

    async def member_joined(self, event, _notices):
        started = perf_counter()
        if event.place.kind != "group" or event.content:
            raise AgentError("invalid_request", "新成员事件只能报告群聊，内容应为空")
        place = self.observe_place(event)
        previous = place.audience_level
        place.audience_level = 0
        self.ctx.store.places.put(place)
        event.bat_id = new_id("bat")
        prefix = sentence_prefix(place.title)
        summary = f"{prefix}有新成员加入，这个群的可见等级降为公开"
        event.payload = {"to": "core", "type": "member_joined", "place_key": place.place_key,
                         "previous_level": previous, "summary": summary}
        self.put_member_meta("inbox:member_latest:" + place.place_key, event.id)
        batch = Batch(id=event.bat_id, place_key=place.place_key, event_ids=[event.id],
            opened_at=event.received_at, closed_at=event.received_at, close_reason="single",
            status="done", stage="A3", config_version=self.ctx.config.version)
        self.ctx.store.batches.put(batch)
        entry = self.ctx.entry(event.bat_id, "A3", "accept", f"{prefix}新成员加入", evt_id=event.id,
            detail=accept_detail(self.ctx, event), duration_ms=(perf_counter() - started) * 1000)
        entry.at = event.received_at
        self.ctx.store.events.put(event, entry)
        return event

    async def on_member_answer(self, ask):
        key = "inbox:members:" + ask.id
        saved = self.member_meta(key)
        if saved is None or saved["applied"]:
            return
        with self.ctx.store.transaction():
            place = self.ctx.store.places.get(saved["place_key"])
            restore = ask.status == "answered" and ask.answer and ask.answer.choice == "恢复"
            latest = self.member_meta("inbox:member_latest:" + saved["place_key"])
            current = latest == saved["event_id"]
            if restore and current and place and place.kind == "group":
                place.audience_level = saved["audience_level"]
                self.ctx.store.places.put(place)
                summary = f"本人同意，{sentence_prefix(place.title)}的可见等级恢复为{LEVEL_NAMES[place.audience_level]}"
                outcome = "ok"
            else:
                prefix = sentence_prefix(place.title if place else "这个群")
                summary = (f"{prefix}又有成员变动，旧请示不恢复群的可见等级" if restore and not current
                           else f"未获本人同意，{prefix}保持公开")
                outcome = "blocked" if restore else "ok"
            self.ctx.log(ask.trace_id, "A3", "ask", summary, outcome=outcome, refs={"ask_id": ask.id})
            saved["applied"] = True
            self.put_member_meta(key, saved)
