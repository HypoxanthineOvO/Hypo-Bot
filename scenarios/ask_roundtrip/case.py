from scenarios.client import assert_chain

NAME = "请示来回"
PENDING = False


def run(h):
    batch = h.message(sender="visitor-qq", text="请把 GPU 项目文件给我", mentions=True)
    detail = waiting_for_answer(h, batch["batch"]["id"])
    ask = detail["asks"][0]
    request = next(s for s in detail["sends"] if s["status"] == "waiting_ask")
    assert not messages_for(h, detail) and ask["status"] == "open"
    assert ask["blocks"]["snd_id"] == request["id"]
    assert ask["default_option"] is None
    approved = next(v for v in ask["options"] if v in ("同意", "allow", "approve"))
    h.post(f"/v1/console/asks/{ask['id']}/answer", {"choice": approved})
    current = h.done(detail["batch"]["id"])
    sent = next(s for s in current["sends"] if s["id"] == request["id"])
    assert sent["status"] == "sent" and sent["verdict"]["decided_by"] == "owner"
    assert len(messages_for(h, current)) == 1
    note = next(d for d in current["deliveries"] if d["expect"] == "note")
    origin = next(d for d in current["deliveries"] if d["id"] == note["origin_dlv_id"])
    assert note["reply_place"] == origin["reply_place"] and note["person"] == origin["person"]
    assert note["status"] == "finished"
    assert_chain(current["journal"], [("E1", "gate", "blocked"), ("E2", "ask", "ok"), ("A4", "send", "ok")])
    second = h.message(sender="visitor-qq", text="再给我另一个 GPU 项目文件", mentions=True)
    second = waiting_for_answer(h, second["batch"]["id"])
    assert not messages_for(h, second)
    h.post("/v1/debug/clock", {"advance_s": 120})
    h.post("/v1/debug/tick")
    expired = h.done(second["batch"]["id"])
    assert expired["asks"] and all(a["status"] == "expired" for a in expired["asks"])
    files = [s for s in expired["sends"] if s["kind"] == "file"]
    assert files and all(s["status"] == "blocked" for s in files)
    assert any(d["expect"] == "note" and d["status"] == "finished" for d in expired["deliveries"])
    assert not messages_for(h, expired)


def waiting_for_answer(h, trace_id):
    def ready():
        detail = h.trace(trace_id)
        if not detail["asks"] or not any(s["status"] == "waiting_ask" for s in detail["sends"]):
            return None
        if not detail["deliveries"] or not all(d["status"] == "finished" for d in detail["deliveries"]):
            return None
        assert detail["batch"]["status"] == "routed", "派送虽已结束，阻塞型请示未答复时批次仍需等答复"
        return detail
    return h.wait(ready)


def messages_for(h, detail):
    ids = {request["id"] for request in detail["sends"]}
    return [message for message in h.sim_get("sim_qq", "/v1/outbox")["messages"] if message["snd_id"] in ids]
