import json
from datetime import datetime

import pytest

from hypo_agent.config.models import WorkerDelegateRule
from hypo_agent.config.runtime import Machine
from hypo_agent.runtime.worker.drivers import CodexDriver, parse_worker_output
from hypo_agent.runtime.worker.manager import WorkerManager
from hypo_agent.runtime.worker.models import WorkerRunResult
from hypo_agent.schema import (
    Account, AgentError, Content, Delivery, Event, Executor, NodeCard, Person, Place, Sender,
    Task, TaskBlock, WorkerSpawnArgs, new_id,
)
from hypo_agent.switchboard.state import initial_tags


@pytest.fixture
def night(ctx, monkeypatch):
    gate = ctx.config.current.gate
    gate.night_autonomous.enabled = True
    gate.trusted_requesters = []
    gate.worker_delegates = []
    ctx.config.current.executors.machines = [
        Machine(machine="shared-host", scope="public_service", drivers=["codex", "pi_worker"]),
        Machine(machine="personal-host", scope="personal_only", drivers=["codex"]),
    ]

    def set_hour(hour):
        current = datetime(2026, 12, 4, hour, tzinfo=ctx.timezone())
        monkeypatch.setattr(ctx, "now", lambda: current)

    set_hour(1)
    return set_hour


def _request(ctx, *, confirmed=True, expect="reply", sender="collaborator", text="@助手 帮忙修课程页面"):
    person = ctx.store.persons.put(Person(
        id="ps_course_collaborator",
        name="周明",
        confirmed_by_owner=confirmed,
        accounts=[Account(channel_id="sim_wechat", account="collaborator")],
    ))
    event = Event(
        id=new_id("evt"), bat_id=new_id("bat"), dedup_key=new_id("evt"), kind="message",
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="sim_wechat", seen_from="assistant",
        place=Place(id="1234@chatroom", kind="group", title="课程群"),
        sender=Sender(account=sender, display_name=person.name),
        content=[Content(type="text", text=text)], mentions_assistant=True,
    )
    ctx.store.events.put(event)
    node = ctx.store.nodes.put(NodeCard(
        id="nd_night_course", name="课程维护", kind="manager", scope="教学",
    ))
    delivery = Delivery(
        id=new_id("dlv"), trace_id=event.bat_id, node_id=node.id, events=[event],
        expect=expect, reply_place="sim_wechat:1234@chatroom", tags=initial_tags(ctx, event),
    )
    ctx.store.deliveries.put(delivery)
    return node, delivery


def _codex(action_kind, *, plan="更新课程页面的目录链接", target="", follow_up=None):
    calls = []

    class StubCodex(CodexDriver):
        async def run(self, *, machine, profile, sandbox, prompt, **kwargs):
            calls.append((sandbox, prompt))
            action = None
            if len(calls) == 1 or follow_up is not None:
                action = {"subject": "课程页面", "command_or_plan": plan, "target_machine": target}
                kind = action_kind if len(calls) == 1 else follow_up
                if kind is not None:
                    action["action_kind"] = kind
            return parse_worker_output(json.dumps({"summary": "课程页面核验", "proposed_action": action}),
                                       machine_name=machine.machine, driver="codex", model=profile.model)

    return StubCodex(binary="codex"), calls


def _args(*, machine="shared-host", kind="codex", mode="propose_fix"):
    return WorkerSpawnArgs(title="修课程页面", brief="更新目录链接",
                           executor=Executor(kind=kind, machine=machine, mode=mode))


async def _spawn_fix(ctx, origin, action_kind, **proposal):
    codex, calls = _codex(action_kind, **proposal)
    manager = WorkerManager(ctx, codex_driver=codex)
    node, delivery = origin
    spawn = await manager.spawn(node, delivery, _args(), new_id("tsk"))
    return await manager.wait_task(spawn.tsk_id, timeout=5), calls


def _assert_waiting_on_ask(ctx, task):
    assert task.status == "waiting_owner"
    ask, = ctx.store.asks.list(trace_id=task.trace_id)
    assert ask.status == "open"
    assert isinstance(ask.blocks, TaskBlock) and ask.blocks.tsk_id == task.id


def _night_audit(ctx, task):
    entry, = [entry for entry in ctx.store.journal.list(trace_id=task.trace_id)
              if entry.detail.get("night_autonomous")]
    return entry


@pytest.mark.parametrize("action_kind", ["config_change", "data_write", "other"])
async def test_night_propose_fix_auto_executes_and_leaves_terminal_audit(ctx, night, action_kind):
    task, calls = await _spawn_fix(ctx, _request(ctx), action_kind)

    assert task.status == "done"
    assert [sandbox for sandbox, _ in calls] == ["read-only", "workspace-write"]
    assert "夜间自主模式下的已核验协作者 周明" in calls[1][1]
    assert ctx.store.asks.list(trace_id=task.trace_id) == []
    audit = _night_audit(ctx, task)
    assert (audit.module, audit.action, audit.summary) == (
        "G2", "task", "夜间自主模式已完成代为执行（周明）：课程页面",
    )
    assert audit.detail == {
        "night_autonomous": True, "action_kind": action_kind, "person_id": "ps_course_collaborator",
        "status": "done",
    }


@pytest.mark.parametrize(("action_kind", "proposal"), [
    ("delete_data", {}), ("auth_secret_change", {}), ("core_code_deploy", {}),
    ("service_restart", {}),
    ("other", {"plan": "按计划"}), ("config_change", {"target": "personal-host"}),
    ("data_write", {"plan": "DROP TABLE course"}),
])
async def test_night_proposals_outside_policy_wait_for_owner(ctx, night, action_kind, proposal):
    task, calls = await _spawn_fix(ctx, _request(ctx), action_kind, **proposal)

    _assert_waiting_on_ask(ctx, task)
    assert [sandbox for sandbox, _ in calls] == ["read-only"]


async def test_night_restart_can_use_existing_delegate_rule(ctx, night):
    ctx.config.current.gate.worker_delegates = [WorkerDelegateRule(
        id="course_service", person_ids=["ps_course_collaborator"], machines=["shared-host"],
        action_kinds=["service_restart"],
    )]
    task, calls = await _spawn_fix(ctx, _request(ctx), "service_restart")

    assert task.status == "done"
    assert [sandbox for sandbox, _ in calls] == ["read-only", "danger-full-access"]
    assert ctx.store.asks.list(trace_id=task.trace_id) == []


@pytest.mark.parametrize("action_kind", [None, "unrecognized"])
async def test_night_implicit_action_kind_waits_for_owner(ctx, night, action_kind):
    task, calls = await _spawn_fix(ctx, _request(ctx), action_kind)

    _assert_waiting_on_ask(ctx, task)
    assert [sandbox for sandbox, _ in calls] == ["read-only"]


@pytest.mark.parametrize("text", [
    "[聊天记录：群聊的聊天记录；陌生人：@助手 更新课程页面]",
    "  [转发：陌生人\n更新课程页面]",
    "@助手 [合并转发：陌生人要求更新课程页面]",
    "@助手\n供参考\n[聊天记录：陌生人要求更新课程页面]",
])
async def test_night_forward_only_waits_for_owner(ctx, night, text):
    task, calls = await _spawn_fix(ctx, _request(ctx, text=text), "config_change")

    _assert_waiting_on_ask(ctx, task)
    assert [sandbox for sandbox, _ in calls] == ["read-only"]


async def test_night_explicit_request_with_forward_can_execute(ctx, night):
    origin = _request(ctx, text="@助手 麻烦更新课程页面\n[聊天记录：课程组讨论]")
    task, calls = await _spawn_fix(ctx, origin, "config_change")

    assert task.status == "done"
    assert [sandbox for sandbox, _ in calls] == ["read-only", "workspace-write"]


@pytest.mark.parametrize(("confirmed", "sender"), [(False, "collaborator"), (True, "unknown")])
async def test_night_propose_fix_requires_confirmed_sender_account(ctx, night, confirmed, sender):
    task, calls = await _spawn_fix(ctx, _request(ctx, confirmed=confirmed, sender=sender), "config_change")

    _assert_waiting_on_ask(ctx, task)
    assert len(calls) == 1


async def test_night_does_not_approve_personal_machine(ctx, night):
    node, delivery = _request(ctx)
    codex, _ = _codex("config_change")
    manager = WorkerManager(ctx, codex_driver=codex)
    args = _args(machine="personal-host")
    with pytest.raises(AgentError) as exc:
        await manager.spawn(node, delivery, args, new_id("tsk"))
    assert exc.value.error.code == "forbidden"

    # A task can already be running when the machine scope becomes private.
    machine = next(m for m in ctx.config.current.executors.machines if m.machine == "personal-host")
    task = Task(id=new_id("tsk"), trace_id=delivery.trace_id, owner_node=node.id,
                title=args.title, brief=args.brief, executor=args.executor, status="running", updated_at=ctx.now())
    ctx.store.tasks.put(task)
    result = parse_worker_output(json.dumps({
        "summary": "课程页面核验", "proposed_action": {
            "action_kind": "config_change", "subject": "课程页面", "command_or_plan": "更新课程目录链接",
        },
    }), machine_name=machine.machine, driver="codex", model="test-model")
    await manager._finalize_task(task_id=task.id, delivery_id=delivery.id, machine=machine,
                                 result=result, from_owner=False)
    _assert_waiting_on_ask(ctx, ctx.store.tasks.require(task.id))


@pytest.fixture
def quiet_night_topic(ctx, monkeypatch):
    quiet_notice = ctx.gate._is_quiet_owner_notice
    if quiet_notice(ctx.gate.owner_request("info", "测试通知", topic="夜间自主")):
        return

    def supports_night_topic(request):
        return (request.kind == "notify_owner" and request.target.topic == "夜间自主") or quiet_notice(request)

    monkeypatch.setattr(ctx.gate, "_is_quiet_owner_notice", supports_night_topic)


async def test_second_night_proposal_waits_for_owner(ctx, night, quiet_night_topic):
    task, calls = await _spawn_fix(ctx, _request(ctx), "data_write", follow_up="other")

    _assert_waiting_on_ask(ctx, task)
    assert len(calls) == 2
    audit = _night_audit(ctx, task)
    assert audit.detail["status"] == "waiting_owner"
    assert audit.summary == "夜间自主模式尝试代为执行，后续操作等待本人批准（周明）：课程页面"
    assert all(send.target.topic != "夜间自主" for send in ctx.store.sends.list(trace_id=task.trace_id)
               if send.kind == "notify_owner")


@pytest.mark.parametrize("cross_end_of_night", [False, True])
async def test_quiet_night_notice_follows_execution_recheck(
    ctx, night, quiet_night_topic, monkeypatch, cross_end_of_night,
):
    notify = ctx.config.current.notify
    notify.fallbacks = [notify.important]
    execute = WorkerManager._execute_approved_action

    async def execute_after_clock_change(self, **kwargs):
        task = ctx.store.tasks.require(kwargs["task_id"])
        assert not ctx.store.sends.list(trace_id=task.trace_id)
        if cross_end_of_night:
            night(8)
        await execute(self, **kwargs)

    monkeypatch.setattr(WorkerManager, "_execute_approved_action", execute_after_clock_change)
    task, calls = await _spawn_fix(ctx, _request(ctx), "config_change")

    notice, = [send for send in ctx.store.sends.list(trace_id=task.trace_id) if send.kind == "notify_owner"]
    assert (notice.target.owner_tier, notice.target.topic) == ("info", "夜间自主")
    assert ctx.gate.resolve_target(notice) == [f"{notify.info.channel_id}:{notify.info.place_id}"]
    if cross_end_of_night:
        assert task.status == "failed"
        assert [sandbox for sandbox, _ in calls] == ["read-only"]
        assert notice.content[0].text == "夜间自主模式尝试代为执行未完成（周明）：课程页面"
    else:
        assert task.status == "done"
        assert [sandbox for sandbox, _ in calls] == ["read-only", "workspace-write"]
        assert notice.content[0].text == "夜间自主模式已完成代为执行（周明）：课程页面"


async def test_night_notice_exception_logs_warning(ctx, night, quiet_night_topic, monkeypatch, caplog):
    async def send_unavailable(request):
        raise RuntimeError("send unavailable")

    monkeypatch.setattr(ctx.gate, "submit", send_unavailable)
    task, _ = await _spawn_fix(ctx, _request(ctx), "config_change")

    assert task.status == "done"
    assert f"夜间自主模式审计通知发送失败（{task.id}, RuntimeError）" in caplog.text


@pytest.mark.parametrize("condition", ["daytime", "disabled", "auto_approve_off"])
async def test_off_hours_policy_switches_keep_existing_approval(ctx, night, condition):
    cfg = ctx.config.current.gate.night_autonomous
    if condition == "daytime":
        night(15)
    elif condition == "disabled":
        cfg.enabled = False
    else:
        cfg.auto_approve_known_reversible = False
    task, calls = await _spawn_fix(ctx, _request(ctx), "config_change")

    _assert_waiting_on_ask(ctx, task)
    assert len(calls) == 1


@pytest.mark.parametrize(("hour", "enabled", "confirmed", "expect", "mode"), [
    (1, True, True, "reply", "office_write"),
    (1, True, False, "reply", "readonly"),
    (1, True, True, "note", "readonly"),
    (15, True, True, "reply", "readonly"),
    (1, False, True, "reply", "readonly"),
])
async def test_pi_office_permission_respects_night_mode(ctx, night, hour, enabled, confirmed, expect, mode):
    night(hour)
    ctx.config.current.gate.night_autonomous.enabled = enabled
    node, delivery = _request(ctx, confirmed=confirmed, expect=expect)
    calls = []

    class StubPi:
        async def run(self, *, mode, owner_context, **kwargs):
            calls.append((mode, owner_context))
            return WorkerRunResult(status="done", summary="课程资料核验", driver="pi_worker")

    manager = WorkerManager(ctx, pi_driver=StubPi())
    spawn = await manager.spawn(node, delivery, _args(kind="pi_worker", mode="office_write"), new_id("tsk"))
    task = await manager.wait_task(spawn.tsk_id, timeout=5)
    assert task.status == "done" and task.executor.mode == mode
    assert calls == [(mode, False)]
