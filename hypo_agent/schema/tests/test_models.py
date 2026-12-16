import pytest
from pydantic import ValidationError
from hypo_agent.schema import (Rule, Capability, Event, new_id, now,
                               HTTP_STATUS, Ask, SendRequest)


def test_ids_and_rules():
    assert new_id("evt").startswith("evt_")
    with pytest.raises(ValueError):
        new_id("bad")
    with pytest.raises(ValidationError):
        Rule(info_class="unclassified", min_level=0, scope="global")
    assert HTTP_STATUS["duplicate"] == 409


def test_capability_defaults():
    data = dict(id="x", title="x", description="x", input_schema={},
                output_schema={}, transport={"type": "fixture"})
    assert Capability(**data, effect="read").gate == "free"
    with pytest.raises(ValidationError):
        Capability(**data, effect="write")
    with pytest.raises(ValidationError):
        Capability(**data, effect="act", gate="free")


def test_event_requires_timezone():
    with pytest.raises(ValidationError):
        Event(id=new_id("evt"), kind="system", dedup_key="a", bat_id=new_id("bat"),
              occurred_at="2026-01-01T00:00:00", received_at=now())


def test_optional_wechat_fields_leave_ordinary_send_unchanged():
    from hypo_agent.schema import AdapterSend, OutboxSendArgs

    parts = [{"type": "text", "text": "收到"}]
    wire = AdapterSend(snd_id="snd_test", place_id="x", content=parts).model_dump()
    assert "reply_to" not in wire and "mentions" not in wire
    assert "reply_to" not in wire["content"][0] and "mentions" not in wire["content"][0]
    for invalid in ({"mentions": ["  "]}, {"reply_to": {}}, {"reply_to": " "}):
        with pytest.raises(ValidationError):
            OutboxSendArgs(target={"place": "wechat:x"}, content=parts, **invalid)
    with pytest.raises(ValidationError):
        OutboxSendArgs(target={"place": "wechat:x"}, content=[{**parts[0], "reply_to": "evt_fake"}])
