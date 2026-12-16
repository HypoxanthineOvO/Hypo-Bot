from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import pytest

from adapters.readonly_real import HTTP_ENDPOINT, PROACTIVE_QUOTA_LEASE_GET, PROACTIVE_QUOTA_LEASE_SET
from adapters.readonly_real.config import Settings
from adapters.readonly_real.service import INPUT_MODELS, make_app
from hypo_agent.proactive.state import State
from hypo_agent.schema import CapCall, Capability, Delivery, Event, new_id

NOW = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)
POOL = "test-pool:weekly"


def test_quota_lease_http_round_trip_and_expiration(tmp_path, monkeypatch):
    clock = NOW
    monkeypatch.setattr("adapters.readonly_real.quota_lease.utc_now", lambda: clock)
    monkeypatch.setattr("hypo_agent.proactive.state.utc_now", lambda: clock)
    settings = Settings(proactive_state_db_path=str(tmp_path / "proactive.db"))
    state = State(settings.proactive_state_db_path)
    client = TestClient(make_app(settings, tmp_path / "calls.db"))

    def call(label, capability, **args):
        response = client.post("/v1/call", json={"cap_id": f"cap_{label}", "capability_id": capability, "args": args})
        assert response.status_code == 200, response.text
        return response.json()

    assert call("empty", PROACTIVE_QUOTA_LEASE_GET) == {"leases": []}
    assert not state.path.exists()
    opened = call("open", PROACTIVE_QUOTA_LEASE_SET, pool_id=POOL, mode="open", hours=24, budget_percent=20)["lease"]
    assert opened == {"pool_id": POOL, "mode": "open", "budget_percent": 20, "note": "", "source": "owner",
                      "updated_at": NOW.isoformat(), "until_at": (NOW + timedelta(hours=24)).isoformat()}
    assert state.get_quota_lease(POOL) == opened
    assert call("get_open", PROACTIVE_QUOTA_LEASE_GET, pool_id=POOL) == {"lease": opened}

    note = "明天集中实验"
    reserved = call("reserve", PROACTIVE_QUOTA_LEASE_SET, pool_id=POOL, mode="reserved", note=note)["lease"]
    assert (reserved["mode"], reserved["note"], reserved["until_at"]) == (
        "reserved", note, (NOW + timedelta(hours=72)).isoformat(),
    )
    assert call("list", PROACTIVE_QUOTA_LEASE_GET) == {"leases": [reserved]}
    assert call("open", PROACTIVE_QUOTA_LEASE_SET, pool_id=POOL, mode="open", hours=24, budget_percent=20) == {
        "lease": opened,
    }
    assert state.get_quota_lease(POOL)["mode"] == "reserved"

    clock += timedelta(hours=72)
    assert call("expired", PROACTIVE_QUOTA_LEASE_GET, pool_id=POOL) == {"lease": None}
    assert call("expired_list", PROACTIVE_QUOTA_LEASE_GET) == {"leases": []}
    assert call("history", PROACTIVE_QUOTA_LEASE_GET, pool_id=POOL, include_expired=True) == {"lease": reserved}
    assert call("clear", PROACTIVE_QUOTA_LEASE_SET, pool_id=POOL, mode="clear") == {"pool_id": POOL, "cleared": True}
    assert call("cleared", PROACTIVE_QUOTA_LEASE_SET, pool_id=POOL, mode="clear") == {"pool_id": POOL, "cleared": False}
    assert call("final", PROACTIVE_QUOTA_LEASE_GET, include_expired=True) == {"leases": []}


@pytest.mark.parametrize("invalid", [{"hours": 337}, {"budget_percent": 0}, {"other": True}])
def test_quota_lease_validation_uses_existing_http_contract(tmp_path, invalid):
    settings = Settings(proactive_state_db_path=str(tmp_path / "proactive.db"))
    client = TestClient(make_app(settings, tmp_path / "calls.db"))
    response = client.post("/call", json={"cap_id": "cap_invalid", "capability_id": PROACTIVE_QUOTA_LEASE_SET,
                                         "args": {"pool_id": POOL, "mode": "open", **invalid}})
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_arguments"}


@pytest.mark.parametrize(("owner", "preauthorized", "expected"), [
    (True, True, "running"), (True, False, "waiting_ask"), (False, False, "waiting_ask"),
])
async def test_quota_write_requires_matching_authorization(ctx, tmp_path, owner, preauthorized, expected):
    ctx.config.current.gate.dry_run = False
    ctx.config.current.gate.trusted_requesters = ["sim_wechat:lease-requester"]
    event = Event(id=new_id("evt"), bat_id=new_id("bat"), kind="message", dedup_key=new_id("evt"),
                  channel_id="sim_wechat", occurred_at=ctx.now(), received_at=ctx.now(),
                  seen_from="owner" if owner else "assistant", from_self=owner,
                  sender={"account": "lease-requester", "display_name": "测试请求人"})
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=ctx.nodes.director().id,
                        events=[event], expect="reply", status="submitted")
    ctx.store.deliveries.put(delivery)
    capability = Capability(id=PROACTIVE_QUOTA_LEASE_SET, title="更新额度池租约", description="", effect="write", gate="ask",
                            input_schema=INPUT_MODELS[PROACTIVE_QUOTA_LEASE_SET].model_json_schema(), output_schema={},
                            transport={"type": "http", "endpoint": HTTP_ENDPOINT,
                                       "unix_socket": str(tmp_path / "adapter.sock")})
    call = CapCall(id=new_id("cap"), dlv_id=delivery.id, trace_id=delivery.trace_id, from_node=delivery.node_id,
                   capability_id=capability.id, args={"pool_id": POOL, "mode": "reserved"}, status="received")
    if preauthorized:
        capability.allow = call.args
    assert (await ctx.gate.check_capability(call, capability)).status == expected


def test_registered_quota_lease_schemas(tmp_path):
    client = TestClient(make_app(Settings(proactive_state_db_path=str(tmp_path / "state.db")), tmp_path / "calls.db"))
    registered = client.get("/health").json()["capabilities"]
    assert {PROACTIVE_QUOTA_LEASE_GET, PROACTIVE_QUOTA_LEASE_SET} <= set(registered)
    read = INPUT_MODELS[PROACTIVE_QUOTA_LEASE_GET].model_json_schema()
    write = INPUT_MODELS[PROACTIVE_QUOTA_LEASE_SET].model_json_schema()
    assert set(read["properties"]) == {"pool_id", "include_expired"}
    assert set(write["required"]) == {"pool_id", "mode"}
    assert set(write["properties"]["mode"]["enum"]) == {"open", "reserved", "clear"}
