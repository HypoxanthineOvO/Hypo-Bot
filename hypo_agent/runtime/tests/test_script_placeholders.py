from types import SimpleNamespace
import pytest
from hypo_agent.fakes import FakeSessions
from hypo_agent.schema import Delivery, AgentError, Event, Content, now


def make_event(id, content):
    return Event(id=id, kind="message", dedup_key=id, occurred_at=now(), received_at=now(),
                 bat_id="bat_test", content=content)


def test_event_script_placeholders(tmp_path):
    fake = FakeSessions("fixtures", tmp_path / "session.json")
    events = [make_event("evt_one", [Content(type="image", file_id="fil_test"),
                                   Content(type="text", text="第一条文字"),
                                   Content(type="text", text="不选这段")]),
              make_event("evt_two", [Content(type="text", text="第二条文字")])]
    delivery = Delivery(id="dlv_test", trace_id="bat_test", node_id="nd_test",
                        events=events, expect="note")
    assert fake.expand({"id": "$event_id_0", "text": "$event_text_1", "refs": "$event_ids",
                        "nested": ["$event_text_0", "$node_id"]}, delivery) == {
        "id": "evt_one", "text": "第二条文字", "refs": ["evt_one", "evt_two"],
        "nested": ["第一条文字", "nd_test"]}
    with pytest.raises(AgentError, match="越界.*只有 2 个事件"):
        fake.expand("$event_id_2", delivery)
    with pytest.raises(AgentError, match="非负整数"):
        fake.expand("$event_text_-1", delivery)
    empty = delivery.model_copy(update={"events": []})
    assert fake.expand("$event_ids", empty) == []
    with pytest.raises(AgentError, match="越界"):
        fake.expand("$event_text_0", empty)
