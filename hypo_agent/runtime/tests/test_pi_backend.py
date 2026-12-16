import asyncio
import json

import httpx
import pytest

from hypo_agent import reports
from hypo_agent.config.runtime import Machine
from hypo_agent.console.runtime_health import runtime_health
from hypo_agent.core.app import install_errors
from hypo_agent.nodes.tool_notes import TOOLS_BY_KIND
from hypo_agent.runtime import Runtime
from hypo_agent.runtime.activity import backend_identity
from hypo_agent.runtime.pi import PiHostClient, PiSessions
from hypo_agent.runtime.worker import REDLINE_ACTIONS, CodexDriver, ProposedAction, WorkerManager, WorkerRunResult
from hypo_agent.runtime.worker.drivers import PiWorkerDriver, parse_worker_output
from hypo_agent.runtime.worker.manager import _sanitize_worker_result
from hypo_agent.runtime.worker.policy import requires_owner_approval
from hypo_agent.schema import (
    AgentError, Delivery, Event, Executor, Matter, PersonTag, Place, PlaceCard, Route, Sender, Tags, TaskBlock,
    WorkerSpawnArgs, new_id,
)


class HostStub:
    def __init__(self):
        self.sessions = {}
        self.created = []
        self.generations = {}
        self.fail_create = False

    def request(self, request):
        def ok(**data):
            return httpx.Response(200, json=data)

        path = request.url.path.split("/")
        body = json.loads(request.content) if request.content else {}
        if request.url.path == "/health":
            return ok(ok=True, backend="pi")
        if len(path) == 3:
            self.created.append(body)
            if self.fail_create:
                return httpx.Response(503)
            self.sessions.setdefault(body["ref"], {})
            return ok(session_ref=body["ref"])
        ref, action = path[3:5]
        if ref not in self.sessions:
            return httpx.Response(404)
        queue = self.sessions[ref]
        if action == "status":
            return ok(status="idle")
        if action == "warm":
            return ok(generation=self.generations.get(ref, 1))
        if action == "retire":
            del self.sessions[ref]
            return ok(retired=True)
        if action == "deliveries":
            if request.method == "GET":
                return ok(status=queue.get(path[5], "absent"))
            delivery_id = body["delivery"]["id"]
            if queue.get(delivery_id) in (None, "interrupted"):
                queue[delivery_id] = "running"
            return ok(accepted=True)
        if action == "cancel":
            delivery = body["dlv_id"]
            if queue.get(delivery) == "running":
                queue[delivery] = "finished"
                return ok(status="cancelled")
            return ok(status="not_running")
        if action == "events":
            after = int(request.url.params["after_seq"])
            return ok(events=[event for event in self.events if event["seq"] > after])
        raise AssertionError(action)


@pytest.fixture
async def pi_env(ctx, monkeypatch):
    import secrets

    cfg = ctx.config.current.runtime
    cfg.backend = "pi"
    cfg.models = dict.fromkeys(TOOLS_BY_KIND, "openai-compatible/gpt-6.1-terra")
    cfg.pi_endpoint = "http://127.0.0.1:19888"
    monkeypatch.setenv("HYPO_PI_HOST_TOKEN", secrets.token_urlsafe(32))
    host = HostStub()
    async with httpx.AsyncClient(base_url=cfg.pi_endpoint, transport=httpx.MockTransport(host.request)) as wire:
        runtime = Runtime(ctx)
        await runtime.backend.client.stop()
        runtime.backend = PiSessions(ctx, http=wire)
        monkeypatch.setattr(runtime.backend.client, "new_http", lambda **_: httpx.AsyncClient(
            base_url=cfg.pi_endpoint, transport=httpx.MockTransport(host.request)))
        ctx.runtime = runtime
        yield runtime, host


@pytest.mark.asyncio
async def test_pi_d4_contract_and_token_rotation(ctx, pi_env):
    from fastapi import FastAPI

    runtime, host = pi_env
    pi = runtime.backend
    assert pi.tools_via == "mcp" and backend_identity(pi) == ("pi", "real")
    assert (await runtime_health(ctx)).ok
    node = ctx.nodes.director()
    bootstrap = ctx.nodes.bootstrap(node)
    ref = await runtime.ensure(node, bootstrap)
    node.session_ref = ref
    ctx.store.nodes.put(node)
    assert await runtime.ensure(node, bootstrap) == ref
    assert await runtime.status(ref) == "idle"
    assert len(host.created) == 1
    created = host.created[0]
    assert created["node_kind"] == "director" and len(created["tools"]) == len(TOOLS_BY_KIND["director"])
    assert "owner.delegation" in TOOLS_BY_KIND["director"]
    assert {tool["name"] for tool in created["tools"]} == set(TOOLS_BY_KIND["director"])
    assert created["bootstrap"]["node"]["session_ref"] is None
    old_token = created["node_token"]

    delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[], expect="reply")
    assert await runtime.has_delivery(ref, delivery.id) == "absent"
    await runtime.submit(ref, delivery)
    await runtime.submit(ref, delivery)
    assert await runtime.has_delivery(ref, delivery.id) == "running"
    assert await pi.cancel(ref, delivery.id) == "cancelled"
    assert await pi.cancel(ref, delivery.id) == "not_running"
    assert await runtime.has_delivery(ref, delivery.id) == "finished"
    host.events = [
        {"session_ref": ref, "seq": seq, "dlv_id": delivery.id, "type": typ, "data": data}
        for seq, (typ, data) in enumerate([
            ("assistant_text", {"text": "答复"}), ("tool_call", {"name": "task.list"}), ("turn_end", {}),
        ], 1)
    ]
    assert [event.type async for event in runtime.events(ref, 0)] == ["text", "tool_call", "turn_end"]
    assert [event.seq async for event in runtime.events(ref, 2)] == [3]
    host.events[2]["seq"] = 4
    with pytest.raises(AgentError, match="不完整"):
        [event async for event in runtime.events(ref, 2)]

    host.fail_create = True
    with pytest.raises(AgentError):
        await runtime.rebuild(node, bootstrap)
    failed_ref = host.created[-1]["ref"]
    host.fail_create = False
    new = await runtime.rebuild(node, bootstrap)
    assert new == failed_ref and new != ref and await runtime.status(ref) == "missing"
    assert ctx.store.nodes.require(node.id).session_ref == new
    assert await runtime.has_delivery(ref, delivery.id) == "absent"
    newer = await runtime.rebuild(node, ctx.nodes.bootstrap(node))
    assert newer != new and await runtime.status(new) == "missing"

    app = FastAPI()
    install_errors(app)
    ctx.tools.register(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://core") as web:
        call = {"dlv_id": delivery.id, "tool_call_id": "old", "name": "task.list", "arguments": {}}
        response = await web.post("/v1/tools/call", json=call,
                                  headers={"Authorization": "Bearer " + old_token})
        assert response.status_code == 401
    with pytest.raises(AgentError):
        runtime.set_mode("x")


def source(ctx, *, owner, addressed=True, place="console:owner"):
    d = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=ctx.nodes.director().id,
        events=[], expect="reply", reply_place=place,
        tags=Tags(person=PersonTag(known=owner, level=4 if owner else 0), from_owner=owner, to_assistant=addressed,
                  route=Route(action="director", reason="test"), owner_node=[],
                  matter=Matter(category="task", about_owner=1, needs_action=1, urgent=0)))
    ctx.store.deliveries.put(d)
    return d


@pytest.mark.asyncio
async def test_pi_restart_retries_interrupted_wechat_reply(ctx, pi_env, monkeypatch):
    runtime, host = pi_env
    node = ctx.nodes.director()
    ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    reply = source(ctx, owner=True, place="sim_wechat:owner-direct")
    reply.status = "submitted"
    reply.attempts = 1
    reply.submitted_at = ctx.now()
    ctx.store.deliveries.put(reply)
    host.sessions[ref][reply.id] = "interrupted"
    host.events = [{
        "session_ref": ref,
        "seq": 1,
        "dlv_id": reply.id,
        "type": "error",
        "data": {"reason": "interrupted"},
    }]

    submissions = []
    submit = runtime.submit

    async def complete_retry(session_ref, delivery):
        submissions.append((session_ref, delivery.id, delivery.attempts))
        await submit(session_ref, delivery)
        assert host.sessions[session_ref][delivery.id] == "running"
        host.events.append({
            "session_ref": session_ref,
            "seq": 2,
            "dlv_id": delivery.id,
            "type": "turn_end",
            "data": {},
        })
        host.sessions[session_ref][delivery.id] = "finished"

    monkeypatch.setattr(runtime, "submit", complete_retry)
    await runtime._execute(reply)

    assert submissions == [(ref, reply.id, 2)]
    saved = ctx.store.deliveries.require(reply.id)
    assert saved.status == "failed" and saved.last_error.message == "no_reply_anomaly"
    assert ctx.store.session_cursors.require(ref).seq == 2


def manager_with(ctx, **kwargs):
    ctx.config.current.gate.dry_run = True
    manager = WorkerManager(ctx, **kwargs)
    ctx.worker_manager = manager
    ctx.ask_hooks.append(manager.on_ask_answered)
    return manager


@pytest.mark.parametrize(("owner", "addressed", "place", "expected"), [
    (True, True, "sim_wechat:owner-direct", "office_write"),
    (True, False, "console:owner", "office_write"),
    (False, True, "console:owner", "readonly"),
    (True, True, "sim_qq:external-group", "readonly"),
    (True, False, "sim_wechat:owner-direct", "readonly"),
])
async def test_pi_worker_authorization_and_note(ctx, owner, addressed, place, expected):
    observed = []

    class Stub:
        async def run(self, *, mode, owner_context, **kwargs):
            observed.append((mode, owner_context))
            return WorkerRunResult(status="done", summary="资料核验完成", driver="pi_worker")

    ctx.store.places.put(PlaceCard(place_key="sim_qq:external-group", kind="group", title="隔离群"))
    manager = manager_with(ctx, pi_driver=Stub())
    delivery = source(ctx, owner=owner, addressed=addressed, place=place)
    args = WorkerSpawnArgs(title="改表", brief="修改草稿表格", executor=Executor(kind="pi_worker", mode="office_write"))
    result = await manager.spawn(ctx.nodes.director(), delivery, args, new_id("tsk"))
    task = await manager.wait_task(result.tsk_id)
    assert task.executor.mode == expected and task.status == "done"
    assert observed == [(expected, expected == "office_write")]
    note = ctx.store.deliveries.require("dlv_worker_" + task.id)
    assert note.origin_dlv_id == delivery.id and note.facts["type"] == "worker_report"


@pytest.mark.parametrize("action", ["office_write", "config_change", "service_restart", "data_write"])
@pytest.mark.parametrize("implicit_machine", [False, True])
async def test_taskblock_source_and_approved_dispatch(ctx, action, implicit_machine):
    pi_calls, codex_calls = [], []

    class StubPi:
        async def run(self, *, mode, owner_context, **kwargs):
            pi_calls.append((mode, owner_context))
            return WorkerRunResult(status="needs_approval" if len(pi_calls) == 1 else "done", summary="已核对",
                proposed_action=ProposedAction(action, "变更一项", after="新值") if len(pi_calls) == 1 else None,
                driver="pi_worker")

    class StubCodex:
        async def run(self, **kwargs):
            codex_calls.append(kwargs)
            return WorkerRunResult(status="done", summary="已落实", driver="codex")

    ctx.config.current.executors.redline_actions = [
        "delete_data", "auth_secret_change", "core_code_deploy",
        "office_write", "config_change", "service_restart", "data_write",
    ]
    ctx.config.current.executors.machines = [] if implicit_machine else [
        Machine(machine="test-workstation", drivers=["pi_worker", "codex"])]
    manager = manager_with(ctx, pi_driver=StubPi(), codex_driver=StubCodex())
    delivery = source(ctx, owner=False)
    result = await manager.spawn(ctx.nodes.director(), delivery, WorkerSpawnArgs(title="执行", brief="排查",
        executor=Executor(kind="pi_worker", mode="office_write")), new_id("tsk"))
    assert (await manager.wait_task(result.tsk_id)).status == "waiting_owner"
    ask = ctx.store.asks.list(trace_id=delivery.trace_id)[0]
    assert isinstance(ask.blocks, TaskBlock) and ask.blocks.action_kind == action
    assert ctx.gate.ask_source(ask).id == delivery.id
    assert pi_calls == [("readonly", False)] and not codex_calls

    await ctx.gate.answer(ask.id, "同意", None, "console")
    assert (await manager.wait_task(result.tsk_id)).status == "done"
    if action == "office_write":
        assert pi_calls == [("readonly", False), ("office_write", True)] and not codex_calls
    else:
        assert pi_calls == [("readonly", False)]
        assert len(codex_calls) == 1
        assert codex_calls[0]["machine"].machine == ("pi-local" if implicit_machine else "test-workstation")
    note = ctx.store.deliveries.require(f"dlv_note_{ask.id}")
    assert note.origin_dlv_id == delivery.id and note.reply_place == delivery.reply_place


@pytest.mark.parametrize(("action", "sandbox", "resume"), [
    ("config_change", "danger-full-access", "existing-session"),
    ("data_write", "danger-full-access", "existing-session"),
    ("service_restart", "danger-full-access", None),
])
async def test_codex_phase_two_uses_expected_session_and_sandbox(ctx, action, sandbox, resume):
    calls = []

    class StubCodex:
        async def run(self, **kw):
            calls.append(kw)
            return WorkerRunResult(
                status="needs_approval" if len(calls) == 1 else "done",
                summary="结果", driver="codex", model=kw["profile"].model, session_ref="existing-session",
                proposed_action=ProposedAction(action, "拟议操作", after="完成后复核") if len(calls) == 1 else None,
            )

    ctx.config.current.executors.redline_actions = [
        "delete_data", "auth_secret_change", "core_code_deploy", action,
    ]
    ctx.config.current.executors.machines = [Machine(machine="test-codex")]
    manager = manager_with(ctx, codex_driver=StubCodex())
    delivery = source(ctx, owner=True)
    result = await manager.spawn(ctx.nodes.director(), delivery, WorkerSpawnArgs(title="修配置", brief="排查",
        executor=Executor(kind="codex", profile="codex_terra")), new_id("tsk"))
    assert (await manager.wait_task(result.tsk_id)).status == "waiting_owner"
    ask = ctx.store.asks.list(trace_id=delivery.trace_id)[0]
    await ctx.gate.answer(ask.id, "同意", None, "console")
    assert (await manager.wait_task(result.tsk_id)).status == "done"
    assert calls[1].get("resume_session_id") == resume and calls[1]["profile"] == calls[0]["profile"]
    assert calls[0]["sandbox"] == "read-only" and calls[1]["sandbox"] == sandbox
    argv = CodexDriver(binary="codex").build_argv(
        **{k: calls[1][k] for k in ("machine", "profile", "cwd", "sandbox")},
        resume_session_id=resume,
    )
    if resume is None:
        assert "resume" not in argv and argv[-1] == "-"
    else:
        assert argv[-3:] == ["resume", "existing-session", "-"]
    assert "--dangerously-bypass-approvals-and-sandbox" in argv
    assert "-s" not in argv


@pytest.mark.parametrize(("driver", "owner", "choice"), [
    ("codex", True, "同意"), ("codex", False, "同意"), ("pi_worker", False, "同意"), ("codex", True, "拒绝"),
])
async def test_vault_access_gates_execution_and_redacts_output(ctx, monkeypatch, driver, owner, choice):
    secret = "synthetic-fixture-credential"
    command = ("hypo-vault env 'Fixture entry' --var API_KEY=api_key --var 'VAULT_LOGIN=service user' -- "
               "sh -c 'curl -fsS -H \"Authorization: Bearer $API_KEY\" https://admin.example.test/health'")
    calls, vault_calls, delivered = [], [], []
    task_id = new_id("tsk")

    async def vault_runner(normalized_command, *, cwd):
        assert len(calls) == 1 and normalized_command == command
        vault_calls.append(normalized_command)
        return 0, f"output password={secret}", ""

    async def record_delivery(delivery):
        if delivery.facts.get("type") == "worker_report":
            delivered.append(delivery.facts["task_report"])

    class StubDriver:
        async def run(self, **kwargs):
            calls.append(kwargs)
            await kwargs["on_progress"](1, f"progress password={secret}")
            assert secret not in ctx.store.tasks.require(task_id).last_note
            result = parse_worker_output(json.dumps({
                "summary": f"summary token={secret}",
                "report_markdown": f"# Evidence\nAuthorization: Bearer {secret}",
                "proposed_action": {"action_kind": "vault_access", "subject": f"Query service token={secret}",
                                    "before": json.dumps({"password": secret}), "after": f"Read status token={secret}",
                                    "command_or_plan": command} if len(calls) == 1 else None,
            }), driver=driver, model="fixture", machine_name=kwargs["machine"].machine)
            result.error = f"error api_key={secret}"
            return result

    ctx.config.current.executors.redline_actions = []  # The built-in redline applies regardless of config.
    assert "vault_access" in REDLINE_ACTIONS and requires_owner_approval("vault_access", ctx.config.current.executors)
    ctx.config.current.executors.machines = [Machine(machine="test-codex", drivers=["codex"])] if driver == "codex" else []
    manager = manager_with(ctx, codex_driver=StubDriver(), pi_driver=StubDriver(), vault_runner=vault_runner)
    monkeypatch.setattr(ctx.runtime, "deliver", record_delivery)
    delivery = source(ctx, owner=owner)
    if owner:
        event_id = new_id("evt")
        event = Event(id=event_id, kind="message", dedup_key=f"console:{event_id}", channel_id="console",
                      bat_id=delivery.trace_id, occurred_at=ctx.now(), received_at=ctx.now(),
                      seen_from="owner", from_self=True, place=Place(id="owner", kind="direct", title="控制台"),
                      sender=Sender(account="console-owner", display_name="本人"))
        ctx.store.events.put(event)
        delivery.events = [event]
        ctx.store.deliveries.put(delivery)
    await manager.spawn(ctx.nodes.director(), delivery, WorkerSpawnArgs(
        title="Read admin status", brief="Check the admin service", executor=Executor(kind=driver),
    ), task_id)
    task = await manager.wait_task(task_id)
    assert task.status == "waiting_owner" and len(calls) == 1 and not vault_calls
    if driver == "codex":
        sandbox = "danger-full-access" if owner else "read-only"
        assert calls[0]["sandbox"] == sandbox
    else:
        assert (calls[0]["mode"], calls[0]["owner_context"]) == ("readonly", False)
    assert 'action_kind="vault_access"' in calls[0]["prompt"]
    ask = ctx.store.asks.list(trace_id=delivery.trace_id)[0]
    assert ask.status == "open" and ask.blocks.action_kind == "vault_access"
    assert ask.change and command in ask.change.after  # Show the precise plan even when after is supplied.
    assert secret not in ask.model_dump_json()
    assert len(task.outputs) == 1
    report = reports.read_report(ctx.store.path, task.outputs[0])
    assert "[已隐藏密钥]" in report.markdown and secret not in report.summary

    await ctx.gate.answer(ask.id, choice, None, "console")
    task = await manager.wait_task(task_id)
    if choice == "拒绝":
        assert len(calls) == 1 and vault_calls == [] and delivered == []
    else:
        assert task.status == "done" and len(calls) == 2 and len(task.outputs) == 2
        assert vault_calls == [command]
        if driver == "codex":
            assert calls[1]["sandbox"] == "read-only"
        else:
            assert (calls[1]["mode"], calls[1]["owner_context"]) == ("readonly", False)
        prompt = calls[1]["prompt"]
        assert command not in prompt and secret not in prompt
        assert '"exit_code": 0, "stdout": "output password=[已隐藏密钥]", "stderr": ""' in prompt
        note, = delivered
        assert note["summary"] == "summary token=[已隐藏密钥]"
        approved_record = next(entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id)
                               if entry.module == "G2" and entry.detail and entry.detail.get("phase") == "approved_done")
        assert approved_record.detail["error"] == "error api_key=[已隐藏密钥]"

    for path in task.outputs:
        assert secret not in (reports.reports_root(ctx.store.path) / path).read_text()
    assert secret not in "\n".join(ctx.store.db.iterdump())


def test_worker_result_sanitizes_text_fields_without_mutating_driver_output():
    secret = "synthetic-fixture-credential"
    text = f"password={secret}"
    original = WorkerRunResult(status="failed", summary=text, report_markdown=text, error=text, progress_notes=[text],
                               proposed_action=ProposedAction("vault_access", text, text, text, text, text))
    clean = _sanitize_worker_result(original)
    assert secret not in repr(clean)
    assert original.summary == text and original.proposed_action.command_or_plan == text


async def test_pi_worker_driver_streams_progress_on_separate_connection(ctx, pi_env, monkeypatch):
    from hypo_agent.config.runtime import ModelProfile, WorkerBudget

    runtime, _ = pi_env
    client = runtime.backend.client
    lines = [
        {"type": "progress", "step": 1, "note": "正在核对"},
        {"type": "result", "status": "done", "text": '{"summary":"完成","report_markdown":"核对记录"}', "steps": 1},
    ]

    def response(request):
        assert request.url.path == "/v1/workers/run"
        assert json.loads(request.content)["mode"] == "readonly"
        assert json.loads(request.content)["timeout_s"] is None
        assert request.extensions["timeout"]["read"] is None
        assert request.extensions["timeout"]["connect"] == 10
        return httpx.Response(200, content="\n".join(map(json.dumps, lines)))

    progress = []
    main = client.http
    wire = httpx.AsyncClient(base_url="http://127.0.0.1:19888", transport=httpx.MockTransport(response))
    monkeypatch.setattr(client, "new_http", lambda *, short_lived: wire if short_lived else pytest.fail())
    result = await PiWorkerDriver(client).run(
        prompt="查资料", machine=Machine(machine="test"), profile=ModelProfile(driver="pi_worker", model="example"),
        mode="readonly", budget=WorkerBudget(), on_progress=lambda *step: progress.append(step),
    )
    assert progress == [(1, "正在核对")]
    assert result.status == "done" and result.report_markdown == "核对记录"
    assert wire.is_closed and client.http is main and not main.is_closed


async def test_pi_pool_timeout_rebuilds_delivery_client(ctx, pi_env, monkeypatch, caplog):
    client = PiHostClient(ctx)
    await client.http.aclose()

    def exhausted(request):
        raise httpx.PoolTimeout("simulated")

    old = httpx.AsyncClient(base_url=client.endpoint, transport=httpx.MockTransport(exhausted))
    client.http = old
    def healthy(request):
        assert request.extensions["timeout"]["read"] == .5
        return httpx.Response(200, json={"ok": True})

    new = httpx.AsyncClient(base_url=client.endpoint, transport=httpx.MockTransport(healthy))
    monkeypatch.setattr(client, "new_http", lambda: new)
    try:
        with pytest.raises(AgentError) as error:
            await client.request("GET", "/health", timeout=.5)
        assert error.value.error.retryable and old.is_closed and client.http is new
        assert await client.request("GET", "/health", timeout=.5) == {"ok": True}
        assert any(getattr(row, "error_type", None) == "PoolTimeout" for row in caplog.records)
    finally:
        await client.stop()


async def test_pi_pool_replacement_waits_for_in_flight_request(ctx, monkeypatch):
    client = PiHostClient(ctx)
    await client.http.aclose()
    started, release = asyncio.Event(), asyncio.Event()
    ready_to_timeout = asyncio.Event()
    waiting = 0

    async def exhausted(request):
        nonlocal waiting
        if request.url.path == "/health" and request.url.params.get("running"):
            started.set()
            await release.wait()
            return httpx.Response(200, json={"ok": True})
        waiting += 1
        if waiting == 3:
            ready_to_timeout.set()
        await asyncio.wait_for(ready_to_timeout.wait(), timeout=1)
        raise httpx.PoolTimeout("test pool full")

    old = httpx.AsyncClient(base_url=client.endpoint, transport=httpx.MockTransport(exhausted))
    client.http = old
    replacements = []
    create = client.new_http

    def replacement():
        replacements.append(create())
        return replacements[-1]

    monkeypatch.setattr(client, "new_http", replacement)
    # Use an otherwise unauthenticated health request to hold a lease during replacement.
    monkeypatch.setattr(client, "headers", lambda: {})
    active = asyncio.create_task(client.request("GET", "/health?running=1"))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        errors = await asyncio.gather(*(client.request("GET", "/health") for _ in range(3)),
                                      return_exceptions=True)
        assert all(isinstance(error, AgentError) for error in errors)
        assert len(replacements) == 1 and client.http is replacements[0] and not old.is_closed
        release.set()
        assert await active == {"ok": True}
        assert old.is_closed
    finally:
        release.set()
        await asyncio.gather(active, return_exceptions=True)
        await client.stop()


async def test_pi_host_log_appends_and_rotates_at_size_cap(tmp_path):
    from hypo_agent.runtime.pi import HOST_LOG_MAX_BYTES

    path = tmp_path / "logs" / "pi_host.log"
    with PiHostClient._open_host_log(path) as log_file:
        log_file.write(b"x" * HOST_LOG_MAX_BYTES)
    reader = asyncio.StreamReader()
    reader.feed_data(b"Pi Host diagnostic\n")
    reader.feed_eof()
    await PiHostClient._drain_host_log(reader, path, PiHostClient._open_host_log(path))
    assert path.read_bytes() == b"Pi Host diagnostic\n"
    assert path.with_suffix(".log.1").stat().st_size == HOST_LOG_MAX_BYTES


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("error", "upstream_unavailable", "upstream_unavailable"),
    ("summary", "HTTP 429, with private provider details", "rate_limited"),
])
async def test_pi_worker_reports_safe_upstream_failure(ctx, pi_env, monkeypatch, field, value, reason):
    from hypo_agent.config.runtime import ModelProfile, WorkerBudget

    runtime, _ = pi_env
    client = runtime.backend.client
    body = json.dumps({"type": "result", "status": "failed", "steps": 2, field: value})
    monkeypatch.setattr(client, "new_http", lambda **_: httpx.AsyncClient(base_url=client.endpoint,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body))))
    result = await PiWorkerDriver(client).run(prompt="查资料", machine=Machine(machine="test"),
        profile=ModelProfile(driver="pi_worker", model="example"), mode="readonly",
        budget=WorkerBudget(), on_progress=lambda *_: None)
    assert result.status == "failed" and result.error == reason and result.steps_used == 2
    assert "private provider details" not in result.summary


async def test_pi_refreshes_guide_and_model_on_first_queued_delivery(ctx, pi_env, monkeypatch):
    from hypo_agent.schema import Guide, Label

    runtime, host = pi_env
    node = ctx.nodes.director()
    old = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = old
    ctx.store.nodes.put(node)
    ctx.store.guides.put(Guide(id="guide-refresh", applies_to=node.id, body="新版工作指引", confirmed_at=ctx.now(), version=1))
    seen = []

    original = runtime.submit
    async def submit(ref, delivery):
        await original(ref, delivery)
        seen.append(ref)
        host.sessions[ref][delivery.id] = "finished"
        host.events = [{"session_ref": ref, "seq": seen.count(ref), "dlv_id": delivery.id,
                        "type": "turn_end", "data": {}}]

    monkeypatch.setattr(runtime, "submit", submit)
    for model in (None, "openai-compatible/new-model"):
        if model:
            ctx.config.current.runtime.models[node.kind] = model
        delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[], expect="note")
        if model:
            # A persisted submit intent with no admitted turn should use the latest spec.
            ctx.store.deliveries.put(delivery.model_copy(update={"status": "submitted", "submitted_at": ctx.now()}))
        await runtime.deliver(delivery)
        await runtime.workers[node.id]
        assert ctx.store.deliveries.require(delivery.id).status == "finished"
        assert await runtime.status(old) == "missing"
        old = seen[-1]
    assert len(set(seen)) == 2
    assert "新版工作指引" in host.created[-1]["bootstrap"]["instructions"]
    assert host.created[-1]["model"] == "openai-compatible/new-model"
    assert len({record["bootstrap_fingerprint"] for record in host.created}) == 3
    node = ctx.store.nodes.require(node.id)
    node.session_ref = None
    node.seen_labels = [Label(info_class="readonly_private")]
    ctx.store.nodes.put(node)
    await runtime.deliver(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[], expect="note"))
    await runtime.workers[node.id]
    restored = ctx.store.nodes.require(node.id)
    assert restored.session_ref == old and restored.seen_labels == node.seen_labels
    assert len(host.created) == 3


async def test_pi_worker_unbound_execute_approved_downgrades_to_readonly(ctx, pi_env, monkeypatch):
    from hypo_agent.config.runtime import ModelProfile, WorkerBudget

    runtime, _ = pi_env
    client = runtime.backend.client
    seen_wire = []

    def response(request):
        seen_wire.append(json.loads(request.content))
        body = {"type": "result", "status": "done", "text": '{"summary":"已完成","report_markdown":"核对完成"}', "steps": 1}
        return httpx.Response(200, content=json.dumps(body))

    wire = httpx.AsyncClient(base_url="http://127.0.0.1:19888", transport=httpx.MockTransport(response))
    monkeypatch.setattr(client, "new_http", lambda *, short_lived: wire if short_lived else pytest.fail())

    observed = []
    real_driver = PiWorkerDriver(client)

    class SpyDriver:
        async def run(self, **kwargs):
            observed.append((kwargs["mode"], kwargs["owner_context"], kwargs["prompt"]))
            return await real_driver.run(**kwargs)

    manager = manager_with(ctx, pi_driver=SpyDriver())
    monkeypatch.setattr(ctx.runtime, "deliver", lambda _: None)

    async def noop_deliver(note):
        ctx.store.deliveries.put(note)

    monkeypatch.setattr(ctx.runtime, "deliver", noop_deliver)
    delivery = source(ctx, owner=True, addressed=True, place="sim_wechat:owner-direct")
    result = await manager.spawn(
        ctx.nodes.director(),
        delivery,
        WorkerSpawnArgs(
            title="Vault 查询",
            brief="用 hypo-vault env 查询状态",
            executor=Executor(kind="pi_worker", mode="execute_approved"),
        ),
        new_id("tsk"),
    )
    task = await manager.wait_task(result.tsk_id)
    assert task.status == "done" and task.executor.mode == "readonly"
    assert len(observed) == 1
    assert observed[0][0] == "readonly" and observed[0][1] is False
    assert '需要凭据时提交 action_kind="vault_access"' in observed[0][2]
    assert seen_wire[0]["mode"] == "readonly" and seen_wire[0]["owner_context"] is False


async def test_pi_queued_stable_session_probes_status_once(ctx, pi_env, monkeypatch):
    from unittest.mock import AsyncMock

    runtime, host = pi_env
    node = ctx.nodes.director()
    node.session_ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    ctx.store.nodes.put(node)
    status = AsyncMock(wraps=runtime.backend.status)
    monkeypatch.setattr(runtime.backend, "status", status)
    delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[], expect="note")

    async def submit(ref, item):
        host.sessions[ref][item.id] = "finished"
        host.events = [{"session_ref": ref, "seq": 1, "dlv_id": item.id, "type": "turn_end", "data": {}}]

    monkeypatch.setattr(runtime, "submit", submit)
    await runtime.deliver(delivery)
    await runtime.workers[node.id]
    status.assert_awaited_once_with(node.session_ref)
    assert ctx.store.deliveries.require(delivery.id).status == "finished"


async def test_pi_worker_timeout_preserves_redacted_progress(pi_env, monkeypatch):
    from hypo_agent.config.runtime import ModelProfile, WorkerBudget

    runtime, _ = pi_env
    client = runtime.backend.client

    def response(request):
        assert json.loads(request.content)["timeout_s"] == 5
        assert request.extensions["timeout"]["read"] == 8
        assert request.extensions["timeout"]["connect"] == 10
        return httpx.Response(200, json={"type": "result", "status": "timed_out", "steps": 2,
                                        "text": "  部分完成 token=fixture-token  "})

    wire = httpx.AsyncClient(base_url="http://127.0.0.1:19888", transport=httpx.MockTransport(response))
    monkeypatch.setattr(client, "new_http", lambda *, short_lived: wire)
    result = await PiWorkerDriver(client).run(
        prompt="查资料", machine=Machine(machine="test"), profile=ModelProfile(driver="pi_worker", model="example"),
        mode="readonly", budget=WorkerBudget().model_copy(update={"timeout_s": 5}), on_progress=None,
    )
    assert (result.status, result.steps_used, result.report_markdown) == ("timed_out", 2, "部分完成 token=[已隐藏密钥]")
