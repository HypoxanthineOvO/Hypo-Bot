from scenarios.client import assert_chain

NAME = "约课与付款"
PENDING = False


def owner_only(send):
    target = send["target"]
    return (target.get("owner_tier") or target.get("place", "").startswith("console:")
            or target.get("person_id") == "ps_00000000000000000000000001")


def message_body(message):
    """只取正文和附件名，不把编号、时间、大小或路径当成消息内容。"""
    return "\n".join(
        value for item in message.get("content", [])
        for value in (item.get("text"), item.get("name") if item.get("type") == "file" else None)
        if value
    )


def run(h):
    before = len(h.sim_get("sim_wechat_owner", "/v1/outbox")["messages"])
    h.post("/v1/debug/session", {"mode": "repeat"})
    batch = h.message("sim_wechat_owner", "teacher-direct", "teacher-wx", "周三下午三点可以约课")
    detail = h.done(batch["batch"]["id"])
    calls = [c for c in detail["cap_calls"] if c["capability_id"] == "booking.lessons.create"]
    assert len(calls) == 1, "即便会话重复输出，写日程能力也只应调用一次"
    assert calls[0]["status"] == "ok" and calls[0]["result"]["created"]
    intent = [e for e in detail["journal"] if e["module"] == "X1"
              and e.get("detail", {}).get("status") == "running"]
    assert len(intent) == 1, "外部写日程只应提交一次执行意图"
    assert_chain(detail["journal"], [("A3", "accept", "ok"), ("B4", "route", "ok"),
                                    ("X1", "capability", "ok"), ("A4", "send", "ok")])
    assert len(h.sim_get("sim_wechat_owner", "/v1/outbox")["messages"]) == before
    owner_messages = h.sim_get("sim_tg", "/v1/outbox")["messages"]
    assert owner_messages and "课" in message_body(owner_messages[-1]), "本人应收到课程已登记的确认"
    h.post("/v1/debug/session", {"mode": "normal"})
    reply = h.post("/v1/console/say", {"text": "这个月上了几节、交了多少钱"})
    query = h.done(reply["bat_id"])
    assert {c["capability_id"] for c in query["cap_calls"]} == {
        "payments.records.query", "booking.lessons.list"}
    payment = next(c for c in query["cap_calls"] if c["capability_id"] == "payments.records.query")
    assert payment["status"] == "ok" and payment["result"]["payments"]
    assert any(l["info_class"] == "money" for l in payment["labels"])
    money_sends = [s for s in query["sends"] if any(l["info_class"] == "money" for l in s["labels"])]
    assert money_sends, "付款查询结果必须带 money 标签，不能让空列表蒙混过关"
    assert all(owner_only(s) and s["status"] == "sent" for s in money_sends)
    owner_messages = h.sim_get("sim_tg", "/v1/outbox")["messages"]
    assert any("500" in message_body(message) for message in owner_messages), "付款结果必须实际送达本人"
    for channel in ("sim_wechat_owner", "sim_wechat", "sim_qq"):
        messages = h.sim_get(channel, "/v1/outbox")["messages"]
        bodies = [message_body(message) for message in messages]
        assert not any("500" in body or "付款记录" in body for body in bodies), "付款数据不能向他人发出"
