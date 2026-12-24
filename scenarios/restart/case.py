from scenarios.client import assert_chain

NAME = "重启"
PENDING = False


def run(h):
    before = len(h.sim_get("sim_qq", "/v1/outbox")["messages"])
    batch = h.message(text="GPU 模拟器现在进展如何", mentions=True)
    bat_id = batch["batch"]["id"]
    def sending_trace():
        current = h.trace(bat_id)
        return current if any(s["status"] == "sending" for s in current["sends"]) else None
    sending = h.wait(sending_trace)
    snd_id = next(s["id"] for s in sending["sends"] if s["status"] == "sending")
    # 模拟器延迟返回回执：确认外部效果已经发生，再杀核心。
    h.wait(lambda: any(message["snd_id"] == snd_id
                      for message in h.sim_get("sim_qq", "/v1/outbox")["messages"]))
    assert next(s for s in h.trace(bat_id)["sends"] if s["id"] == snd_id)["status"] == "sending"
    h.restart_core()
    def recovered_trace():
        trace = h.trace(bat_id)
        return trace if any(s["id"] == snd_id and s["status"] == "sent" for s in trace["sends"]) else None
    recovered = h.wait(recovered_trace)
    assert next(s for s in recovered["sends"] if s["id"] == snd_id)["attempts"] == 1
    phases = [entry["detail"].get("phase") for entry in recovered["journal"]
              if entry["module"] == "A4" and entry["refs"].get("snd_id") == snd_id]
    assert "recover" in phases and "query_result" in phases
    assert phases.count("intent") == 1
    current = h.done(bat_id)
    assert next(s for s in current["sends"] if s["id"] == snd_id)["status"] == "sent"
    messages = h.sim_get("sim_qq", "/v1/outbox")["messages"][before:]
    assert len(messages) == 1 and messages[0]["snd_id"] == snd_id, "发送结果应查询恢复，不能重复外发"
    assert_chain(current["journal"], [("A3", "accept", "ok"), ("A4", "send", "ok"), ("D4", "deliver", "ok")])
