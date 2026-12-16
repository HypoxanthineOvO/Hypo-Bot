from datetime import datetime, timedelta, timezone
from itertools import count
import sqlite3

from fastapi.testclient import TestClient
import httpx
import pytest

from adapters.readonly_real import (
    HTTP_ENDPOINT, PROACTIVE_IDLE_TASKS_LIST, PROACTIVE_IDLE_TASKS_REMOVE, PROACTIVE_IDLE_TASKS_UPSERT, ReadError,
)
from adapters.readonly_real.config import Settings
from adapters.readonly_real.idle_tasks import IdleTasksService
from adapters.readonly_real.service import INPUT_MODELS, make_app
from hypo_agent.capability.transports import HttpTransport
from hypo_agent.config.models import IdleSchedulerConfig
from hypo_agent.proactive.idle_scheduler import run_idle_scheduler
from hypo_agent.proactive.idle_tasks_doc import generate_task_id, load_idle_tasks_file
from hypo_agent.proactive.state import State
from hypo_agent.schema import CapCall, Capability, Delivery, Event, new_id

POOL = "antigravity:gemini"
NOW = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
CAPABILITIES = {PROACTIVE_IDLE_TASKS_LIST, PROACTIVE_IDLE_TASKS_UPSERT, PROACTIVE_IDLE_TASKS_REMOVE}


@pytest.fixture
def idle_api(tmp_path):
    path = tmp_path / "tasks.md"
    state = State(tmp_path / "proactive.db")
    settings = Settings(idle_tasks_file=str(path), idle_task_default_pools=[POOL],
                        proactive_state_db_path=str(state.path))
    client = TestClient(make_app(settings, tmp_path / "calls.db"))
    sequence = count()

    def call(capability, *, cap_id=None, status=200, **args):
        response = client.post("/v1/call", json={
            "cap_id": cap_id or f"cap_idle_{next(sequence)}", "capability_id": capability, "args": args,
        })
        assert response.status_code == status, response.text
        return response.json()

    return client, call, path, state


def test_health_registers_tasks_only_when_configured(tmp_path, idle_api):
    client, _, _, _ = idle_api
    assert CAPABILITIES <= set(client.get("/health").json()["capabilities"])
    unconfigured = Settings()
    client = TestClient(make_app(unconfigured, tmp_path / "empty-calls.db"))
    assert not CAPABILITIES.intersection(client.get("/health").json()["capabilities"])
    response = client.post("/call", json={"cap_id": "cap_unconfigured", "capability_id": PROACTIVE_IDLE_TASKS_LIST,
                                         "args": {}})
    assert response.status_code == 404
    with pytest.raises(ReadError, match="idle_tasks_unconfigured") as exc:
        IdleTasksService(unconfigured)
    assert exc.value.status == 500


def test_upsert_and_list_share_tasks_and_runs_with_scheduler(idle_api):
    client, call, path, state = idle_api
    with sqlite3.connect(state.path) as db:
        db.execute("CREATE TABLE old_state (id INTEGER)")
    assert call(PROACTIVE_IDLE_TASKS_LIST) == {
        "tasks": [], "total": 0, "enabled_count": 0, "warnings": [], "tasks_file": str(path),
    }

    title = "巡检研究资料"
    prompt = "核对   来源。\r\n\r\n### 范围\r\n" + "只读" * 90
    created = call(PROACTIVE_IDLE_TASKS_UPSERT, cap_id="cap_create", title=title, prompt=prompt, cooldown_hours=96)
    task_id = generate_task_id(title)
    assert created["action"] == "created" and created["tasks_file"] == str(path)
    task = created["task"]
    assert task["prompt"] == prompt.replace("\r\n", "\n")
    assert task["prompt_preview"] == " ".join(prompt.split()) and task["prompt_preview"].startswith("核对 来源。 ### 范围")
    assert (task["id"], task["kind"], task["approval"], task["required_pools"], task["enabled"]) == (
        task_id, "research", "auto", [POOL], True,
    )
    assert task["last_run"] is None
    assert call(PROACTIVE_IDLE_TASKS_UPSERT, cap_id="cap_create", title=title, prompt=prompt, cooldown_hours=96) == created
    assert client.get("/calls/cap_create").json() == {"state": "ok", "result": created}
    assert len(load_idle_tasks_file(path).tasks) == 1

    state.record_idle_task_run(task_id, NOW, "done", "fixture", "两条结果")
    state.record_idle_task_run("other-history", NOW, "proposed", "fixture", "提议")
    assert list(state.list_idle_task_runs()) == sorted((task_id, "other-history"))
    run = {"task_id": task_id, "last_run_at": NOW.isoformat(), "status": "done", "provider": "fixture", "summary": "两条结果"}
    updated = call(PROACTIVE_IDLE_TASKS_UPSERT, id=task_id, enabled=False, pool_strategy="all")
    assert updated["action"] == "updated"
    assert updated["task"] == {**task, "last_run": run, "enabled": False, "pool_strategy": "all"}
    assert not load_idle_tasks_file(path).tasks[0].enabled
    assert call(PROACTIVE_IDLE_TASKS_LIST, include_disabled=False)["tasks"] == []
    listing = call(PROACTIVE_IDLE_TASKS_LIST)
    assert (listing["total"], listing["enabled_count"], listing["warnings"]) == (1, 0, [])
    assert listing["tasks"] == [{key: value for key, value in updated["task"].items() if key != "prompt"}]
    assert call(PROACTIVE_IDLE_TASKS_LIST, include_prompt=True)["tasks"] == [updated["task"]]
    assert call(PROACTIVE_IDLE_TASKS_LIST, task_id=task_id, include_disabled=False)["task"] == updated["task"]
    assert call(PROACTIVE_IDLE_TASKS_LIST, task_id="missing")["task"] is None
    assert call(PROACTIVE_IDLE_TASKS_UPSERT, id=task_id, enabled=True)["task"]["enabled"]


async def test_chat_write_is_used_by_the_next_scheduler_run(idle_api):
    _, call, path, state = idle_api
    created = call(PROACTIVE_IDLE_TASKS_UPSERT, id="chat-task", title="聊天新增的任务", prompt="核对公开资料。",
                   kind="prototype")["task"]
    config = IdleSchedulerConfig(enabled=True, tasks_file=path.name, state_db_path=str(state.path),
                                 provider_model_map={"fixture": "test/model"})
    requests = []

    def works(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"providers": [
            {"id": "fixture", "status": "ok", "windows": [{"remainingPercent": 90}]},
        ]})

    async def run():
        return await run_idle_scheduler(config, {}, base_dir=path.parent, at=NOW,
                                        http_transport=httpx.MockTransport(works))

    result = await run()
    assert [proposal["task_id"] for proposal in result["proposed"]] == [created["id"]]
    assert state.idle_task_last_run(created["id"]) is None
    fetched = call(PROACTIVE_IDLE_TASKS_LIST, task_id=created["id"])["task"]
    assert fetched["last_run"]["status"] == "proposed" and fetched["last_run"]["provider"] == "fixture"
    call(PROACTIVE_IDLE_TASKS_UPSERT, id=created["id"], enabled=False)
    assert (await run())["status"] == "disabled"
    assert requests == ["/api/subscriptions"]


def test_proposal_receipts_migrate_and_do_not_replace_scheduler_execution(tmp_path):
    state = State(tmp_path / "proactive.db")
    with sqlite3.connect(state.path) as db:
        db.execute("CREATE TABLE idle_task_proposals(task_id TEXT PRIMARY KEY, proposed_at TEXT NOT NULL)")
        db.execute("INSERT INTO idle_task_proposals VALUES(?,?)", ("legacy", NOW.isoformat()))
    assert state.idle_task_proposed_at("legacy") == NOW.isoformat()
    assert state.list_idle_task_runs() == {}

    state.record_idle_task_run("task", NOW, "done", "fixture", "上次执行")
    state.record_idle_task_run("task", NOW + timedelta(hours=1), "proposed", "fixture", "新的提议")
    assert state.idle_task_last_run("task")["status"] == "done"
    assert state.list_idle_task_runs()["task"]["summary"] == "新的提议"
    assert state.idle_task_proposed_at("legacy") == NOW.isoformat()
    state.record_idle_task_run("task", NOW + timedelta(hours=2), "done", "fixture", "最新执行")
    assert state.list_idle_task_runs()["task"]["summary"] == "最新执行"


def test_creation_defaults_collisions_and_redaction(idle_api):
    _, call, path, state = idle_api
    marker = "synthetic" + "-credential"
    first = call(PROACTIVE_IDLE_TASKS_UPSERT, title=f"  记录 api_key: {marker}  ",
                 prompt=f"  只读检查，password: {marker}  ")["task"]
    assert first["title"] == "记录 api_key: [已隐藏密钥]"
    assert first["prompt"] == "只读检查，password: [已隐藏密钥]"
    assert marker not in path.read_text(encoding="utf-8")
    second = call(PROACTIVE_IDLE_TASKS_UPSERT, title=first["title"], prompt="验证设计。", kind="prototype")["task"]
    assert second["id"] != first["id"] and second["approval"] == "propose" and second["required_pools"] == []
    third = call(PROACTIVE_IDLE_TASKS_UPSERT, id="provider-choice", title="显式偏好", prompt="核对。",
                 preferred_providers=["chosen"])["task"]
    assert third["preferred_providers"] == ["chosen"] and third["required_pools"] == []
    assert call(PROACTIVE_IDLE_TASKS_UPSERT, id="no-pools", title="显式空列表", prompt="核对。",
                required_pools=[])["task"]["required_pools"] == []

    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"\n## 手写口令：{marker}\n- id: handwritten\n\n检查 token: {marker}\n")
    state.record_idle_task_run("handwritten", NOW, "done", "fixture", f"password: {marker}")
    handwritten = call(PROACTIVE_IDLE_TASKS_LIST, task_id="handwritten")["task"]
    assert all(marker not in handwritten[field] for field in ("title", "prompt", "prompt_preview"))
    assert handwritten["last_run"]["summary"] == "password: [已隐藏密钥]"


@pytest.mark.parametrize("args", [
    {"title": "缺提示词"}, {"id": "missing", "enabled": False}, {"title": " ", "prompt": "核对。"},
    {"title": "缺提示词", "prompt": " \n "}, {"id": "bad/id", "title": "错误 ID", "prompt": "核对。"},
    {"title": "超出冷却限制", "prompt": "核对。", "cooldown_hours": 721},
])
def test_upsert_rejects_invalid_arguments(idle_api, args):
    _, call, path, _ = idle_api
    assert call(PROACTIVE_IDLE_TASKS_UPSERT, status=422, **args) == {"error": "invalid_arguments"}
    assert not path.exists()


def test_remove_and_noop_preserve_document_when_no_changes_are_needed(idle_api):
    _, call, path, _ = idle_api
    absent = {"id": "absent", "removed": False, "title": None, "tasks_file": str(path)}
    assert call(PROACTIVE_IDLE_TASKS_REMOVE, id="absent") == absent
    assert not path.exists()
    raw = "# 手写说明\n## 测试任务\n- id: gone\n\n正文。\n".encode()
    path.write_bytes(raw)
    assert call(PROACTIVE_IDLE_TASKS_REMOVE, id="absent") == absent
    assert path.read_bytes() == raw
    removed = call(PROACTIVE_IDLE_TASKS_REMOVE, id="gone")
    assert removed == {"id": "gone", "removed": True, "title": "测试任务", "tasks_file": str(path)}
    assert path.read_bytes() == "# 手写说明\n".encode()
    assert call(PROACTIVE_IDLE_TASKS_REMOVE, id="gone")["removed"] is False


def test_warnings_keep_valid_items_and_block_both_writes(idle_api):
    _, call, path, _ = idle_api
    raw = "## 正常\r\n- id: guard\r\n正文。\r\n\r\n## 格式错误\r\n- kind: invalid\r\n正文。\r\n".encode()
    path.write_bytes(raw)
    listing = call(PROACTIVE_IDLE_TASKS_LIST)
    assert [task["id"] for task in listing["tasks"]] == ["guard"]
    warnings = listing["warnings"]
    assert [(warning["line"], warning["heading"]) for warning in warnings] == [(5, "格式错误")]
    error = {"error": "invalid_tasks_file", "warnings": warnings}
    assert call(PROACTIVE_IDLE_TASKS_UPSERT, status=409, id="guard", enabled=False) == error
    assert call(PROACTIVE_IDLE_TASKS_REMOVE, status=409, id="guard") == error
    assert path.read_bytes() == raw


@pytest.mark.parametrize("cap_id", [PROACTIVE_IDLE_TASKS_UPSERT, PROACTIVE_IDLE_TASKS_REMOVE])
@pytest.mark.parametrize(("owner", "standing_allow", "expected"), [
    (True, False, "waiting_ask"), (False, False, "waiting_ask"), (True, True, "running"),
])
async def test_gate_requires_approval_unless_parameters_are_preauthorized(
        ctx, tmp_path, cap_id, owner, standing_allow, expected):
    ctx.config.current.gate.dry_run = False
    ctx.config.current.gate.trusted_requesters = ["sim_wechat:idle-requester"]
    event = Event(id=new_id("evt"), bat_id=new_id("bat"), kind="message", dedup_key=new_id("evt"),
                  channel_id="sim_wechat", occurred_at=ctx.now(), received_at=ctx.now(),
                  seen_from="owner" if owner else "assistant", from_self=owner,
                  sender={"account": "idle-requester", "display_name": "测试请求人"})
    delivery = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=ctx.nodes.director().id,
                        events=[event], expect="reply", status="submitted")
    ctx.store.deliveries.put(delivery)
    capability = Capability(id=cap_id, title="维护闲时任务", description="", effect="write", gate="ask",
                            input_schema=INPUT_MODELS[cap_id].model_json_schema(), output_schema={},
                            transport={"type": "http", "endpoint": HTTP_ENDPOINT,
                                       "unix_socket": str(tmp_path / "adapter.sock")})
    args = {"id": "task-1", "enabled": False} if cap_id == PROACTIVE_IDLE_TASKS_UPSERT else {"id": "task-1"}
    if standing_allow:
        capability.allow = args
    call = CapCall(id=new_id("cap"), dlv_id=delivery.id, trace_id=delivery.trace_id, from_node=delivery.node_id,
                   capability_id=cap_id, args=args, status="received")
    assert (await ctx.gate.check_capability(call, capability)).status == expected


async def test_registered_idle_capabilities_round_trip_through_http_transport(idle_api):
    client, _, _, _ = idle_api
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app)) as http:
        transport = HttpTransport(http)
        for index, (cap_id, args) in enumerate((
            (PROACTIVE_IDLE_TASKS_UPSERT, {"id": "fixture", "title": "检查事项", "prompt": "核对。"}),
            (PROACTIVE_IDLE_TASKS_LIST, {"task_id": "fixture"}),
            (PROACTIVE_IDLE_TASKS_REMOVE, {"id": "fixture"}),
        )):
            read = cap_id == PROACTIVE_IDLE_TASKS_LIST
            cap = Capability(id=cap_id, title="闲时任务", description="", effect="read" if read else "write",
                             gate="free" if read else "ask", input_schema=INPUT_MODELS[cap_id].model_json_schema(),
                             output_schema={}, supports_status_query=True, labels=[{"info_class": "readonly_private"}],
                             transport={"type": "http", "endpoint": HTTP_ENDPOINT})
            call_id = f"cap_http_{index}"
            assert await transport.query(cap, call_id) == {"state": "not_seen"}
            receipt = await transport.call(cap, call_id, args)
            assert await transport.query(cap, call_id) == {"state": "ok", "result": receipt}
            if read:
                assert receipt["task"]["id"] == "fixture"
        assert receipt["removed"] is True
