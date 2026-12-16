from scenarios.client import assert_chain

NAME = "学弟问进展"
PENDING = False


def run(h):
    before = len(h.sim_get("sim_qq", "/v1/outbox")["messages"])
    batch = h.message(mentions=True)
    detail = h.done(batch["batch"]["id"])
    assert detail["batch"]["tags"]["route"]["action"] == "direct"
    assert detail["batch"]["tags"]["route"]["node_id"] == "nd_00000000000000000000000002"
    assert_chain(detail["journal"], [("A3", "accept", "ok"), ("B5", "batch", "ok"),
        ("B1", "lookup", "ok"), ("B2", "judge", "ok"), ("B3", "route", "ok"),
        ("B4", "route", "ok"), ("D4", "deliver", "ok"), ("D1", "tool_call", "ok"),
        ("E1", "gate", "ok"), ("A4", "send", "ok")])
    messages = h.sim_get("sim_qq", "/v1/outbox")["messages"][before:]
    assert len(messages) == 1
    assert messages[0]["place_id"] == "project-group"
    assert "3090Ti" in messages[0]["content"][0]["text"]
    assert all("junior-qq" not in str(j) for j in detail["journal"])
