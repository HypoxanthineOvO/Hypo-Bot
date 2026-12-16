import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from scenarios.client import assert_chain

NAME = "想法群记录"
PENDING = False
TEXTS = ["想法：把 GPU 校准步骤画出来", "想法：保存每次实验的来源", "想法：之后写一篇总结"]


def records(h, table):
    # 只读检查落盘结果，不能仅凭流水账认定原话已经入档。
    with sqlite3.connect(f"file:{h.data / 'core.db'}?mode=ro", uri=True) as db:
        return [json.loads(row[0]) for row in db.execute(f"SELECT data FROM {table}")]


def run(h):
    h.post("/v1/debug/tick")
    before_group = len(h.sim_get("sim_qq", "/v1/outbox")["messages"])
    before_owner = len(h.sim_get("sim_wechat", "/v1/outbox")["messages"])
    before_quotes = {q["id"] for q in records(h, "quotes")}
    batches = [h.message("sim_qq", "ideas-group", "owner-qq", text) for text in TEXTS]
    assert len({b["batch"]["id"] for b in batches}) == 1, "三条想法应合成一批"
    detail = h.done(batches[-1]["batch"]["id"])
    assert len(detail["events"]) == 3
    assert len(h.sim_get("sim_qq", "/v1/outbox")["messages"]) == before_group, "想法群不应回复"
    quotes = [q for q in records(h, "quotes") if q["id"] not in before_quotes]
    expected = {(e["id"], e["content"][0]["text"]) for e in detail["events"]}
    assert len(quotes) == 3, "三条原话都应入档"
    assert {(q["event_id"], q["text"]) for q in quotes} == expected
    assert all(q["attached_to"] == ["obj_00000000000000000000000001"] for q in quotes)
    assert_chain(detail["journal"], [("B4", "route", "ok"), ("F4", "archive_write", "ok"),
                                    ("E3", "gate", "ok")])
    digest = h.get("/v1/console/digest")["items"]
    assert len(digest) == 1 and digest[0]["topic"] == "想法记录"
    assert len(h.sim_get("sim_wechat", "/v1/outbox")["messages"]) == before_owner, "到点前不能发汇总"
    state = next(s for s in records(h, "schedule_state") if s["id"] == "nightly_digest")
    due = datetime.fromisoformat(state["next_at"])
    advance = (due - datetime.now(ZoneInfo("Asia/Shanghai"))).total_seconds() + 1
    h.post("/v1/debug/clock", {"advance_s": advance})
    h.post("/v1/debug/tick")
    messages = h.wait(lambda: (items if len(items := h.sim_get(
        "sim_wechat", "/v1/outbox")["messages"]) > before_owner else None))
    assert len(messages) == before_owner + 1, "汇总时应只发一条"
    message = messages[-1]
    assert message["place_id"] == "owner-direct", "汇总必须发给本人"
    text = "\n".join(c.get("text", "") for c in message["content"])
    assert "想法记录" in text and "三条" in text and "GPU" in text
    h.post("/v1/debug/tick")
    assert len(h.sim_get("sim_wechat", "/v1/outbox")["messages"]) == before_owner + 1
    assert len(h.sim_get("sim_qq", "/v1/outbox")["messages"]) == before_group
    timers = [e for e in records(h, "events") if e["dedup_key"].startswith("sched:nightly_digest:")]
    assert len(timers) == 1 and timers[0]["payload"] == {"to": "core", "type": "digest"}
