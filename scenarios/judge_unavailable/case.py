import time
from scenarios.client import assert_chain

NAME = "判断器不可用"
PENDING = False


def run(h):
    h.post("/v1/debug/judge", {"available": False})
    batch = h.message(text="GPU 模拟器咋样了，判断器暂时离线")
    bat_id = batch["batch"]["id"]
    held = h.wait(lambda: (d if (d := h.trace(bat_id))["batch"]["status"] == "waiting_judge" else None))
    assert held["batch"]["tags"]["route"]["action"] == "hold"
    assert held["batch"]["stage"] == "B1"
    assert not held["deliveries"] and not held["sends"]
    assert any(j["module"] == "B4" and j["action"] == "route" and j["detail"]["rule_number"] == 7
               and j["detail"]["action"] == "hold" for j in held["journal"])
    later = h.message(text="GPU 模拟器还有文件吗，第二批也要等补判")
    later_id = later["batch"]["id"]
    assert later_id != bat_id
    closed = h.wait(lambda: (d if (d := h.trace(later_id))["batch"]["status"] == "closed" else None))
    assert not closed["deliveries"]
    priority = h.message(text="GPU 模拟器进展请助手先处理，不等判断器", mentions=True)
    priority_id = priority["batch"]["id"]
    unjudged = h.done(priority_id)
    priority_tags = unjudged["batch"]["tags"]
    assert priority_tags["matter"]["category"] == "unknown"
    assert priority_tags["route"]["action"] == "director"
    assert "暂未核实" in priority_tags["route"]["reason"]
    assert unjudged["deliveries"] and unjudged["deliveries"][0]["status"] == "finished"
    assert unjudged["deliveries"][0]["expect"] == "task"
    assert not any(s["id"].startswith("snd_ack_") for s in unjudged["sends"])
    priority_judgements = [j["id"] for j in unjudged["journal"] if j["module"] in ("B2", "B3")]
    reply = h.post("/v1/console/say", {"text": "帮我记录：本人交代不要等判断器"})
    owner = h.done(reply["bat_id"])
    tags = owner["batch"]["tags"]
    assert tags["from_owner"] and tags["to_assistant"] and tags["route"]["action"] == "director"
    assert owner["deliveries"] and owner["deliveries"][0]["status"] == "finished"
    assert owner["deliveries"][0]["node_id"] == tags["route"]["node_id"]
    assert not any(s["id"].startswith("snd_ack_") for s in owner["sends"])
    assert h.trace(bat_id)["batch"]["status"] == "waiting_judge"
    assert not h.trace(later_id)["deliveries"]
    # 让多次静默探测累计到长退避，恢复时不能继续等这个倒计时。
    for _ in range(5):
        h.post("/v1/debug/clock", {"advance_s": 31})
        time.sleep(.2)
    assert h.trace(bat_id)["batch"]["status"] == "waiting_judge"
    started = time.monotonic()
    h.post("/v1/debug/judge", {"available": True})
    def completed():
        first, following = h.trace(bat_id), h.trace(later_id)
        return (first, following) if all(d["batch"]["status"] == "done" for d in (first, following)) else None
    recovered, second = h.wait(completed, seconds=3)
    assert time.monotonic() - started < 3, "判断器恢复后补判超过三秒"
    assert_chain(recovered["journal"], [("B2", "judge", "failed"), ("B2", "judge", "ok"),
                                       ("B4", "route", "ok"), ("A4", "send", "ok")])
    for detail in (recovered, second):
        assert detail["batch"]["tags"]["route"]["action"] == "direct"
        assert detail["deliveries"] and detail["deliveries"][0]["status"] == "finished"
        assert any(s["status"] == "sent" for s in detail["sends"])
        results = [j for j in detail["journal"] if j["module"] == "B2" and j["outcome"] == "ok"]
        assert len(results) == 4 and len({j["at"] for j in results}) == 1
        assert all(j["detail"]["kind"] == "judge" and j["detail"]["scores"] for j in results)
    first_route = next(j["at"] for j in recovered["journal"] if j["module"] == "B4" and j["action"] == "route")
    second_route = next(j["at"] for j in second["journal"] if j["module"] == "B4" and j["action"] == "route")
    assert first_route <= second_route
    after = h.trace(priority_id)
    assert after["batch"]["tags"]["matter"]["category"] == "unknown"
    assert [j["id"] for j in after["journal"] if j["module"] in ("B2", "B3")] == priority_judgements
    assert len(after["deliveries"]) == len(unjudged["deliveries"])
