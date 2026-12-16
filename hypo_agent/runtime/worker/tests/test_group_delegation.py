import json

import pytest

from hypo_agent.config.models import WorkerDelegateRule
from hypo_agent.config.runtime import Machine
from hypo_agent.runtime.worker.drivers import CodexDriver, parse_worker_output
from hypo_agent.runtime.worker.manager import WorkerManager
from hypo_agent.schema import (
    Account,
    Content,
    Delivery,
    Event,
    Executor,
    NodeCard,
    Person,
    Place,
    Sender,
    Task,
    WorkerSpawnArgs,
    new_id,
)
from hypo_agent.switchboard.state import initial_tags

GROUP = "fixture-group@chatroom"
VAULT_CMD = "hypo-vault env 'fixture-admin' --var PASSWORD=password -- /bin/echo ok"


def _setup_people_and_rules(ctx, *, alice_confirmed=True, bob_confirmed=True):
    ctx.store.persons.put(Person(
        id="ps_fixture_alice",
        name="周明",
        global_level=3,
        confirmed_by_owner=alice_confirmed,
        accounts=[Account(channel_id="sim_wechat", account="wxid_collaborator_a")],
    ))
    ctx.store.persons.put(Person(
        id="ps_fixture_bob",
        name="沈远",
        global_level=1,
        confirmed_by_owner=bob_confirmed,
        accounts=[Account(channel_id="sim_wechat", account="wxid_collaborator_b")],
    ))
    ctx.store.persons.put(Person(
        id="ps_bystander",
        name="路人甲",
        global_level=1,
        confirmed_by_owner=True,
        accounts=[Account(channel_id="sim_wechat", account="wxid_bystander")],
    ))
    ctx.store.nodes.put(NodeCard(id="nd_facts_infra", name="服务器与在线服务", kind="manager", scope="运维"))
    ctx.store.nodes.put(NodeCard(id="nd_facts_teaching", name="教学与助教", kind="manager", scope="教学"))
    ctx.config.current.executors.machines = [
        Machine(machine="shared-host", scope="public_service", transport="local", drivers=["codex"]),
        Machine(machine="personal-host", scope="personal_only", transport="local", drivers=["codex"]),
    ]
    ctx.config.current.gate.worker_delegates = [
        WorkerDelegateRule(
            id="infra_server_fix",
            person_ids=["ps_fixture_alice", "ps_fixture_bob"],
            owner_nodes=["nd_facts_infra"],
            machines=["shared-host"],
            action_kinds=["config_change", "service_restart", "data_write", "core_code_deploy"],
            keywords=[],
        ),
        WorkerDelegateRule(
            id="course101_ops",
            person_ids=["ps_fixture_alice"],
            owner_nodes=["nd_facts_teaching", ctx.nodes.director().id],
            machines=["shared-host"],
            action_kinds=["config_change", "service_restart", "data_write", "core_code_deploy"],
            keywords=["course101", "course 101", "course-101"],
        ),
    ]


def _group_event(
    ctx,
    *,
    account: str,
    name: str,
    text: str,
    mentions_assistant: bool = True,
    reply_to: str | None = None,
    channel: str = "sim_wechat",
    seen_from: str = "assistant",
    from_self: bool = False,
):
    return Event(
        id=new_id("evt"),
        dedup_key=f"{channel}:{new_id('evt')}",
        bat_id=new_id("bat"),
        channel_id=channel,
        seen_from=seen_from,
        from_self=from_self,
        kind="message",
        occurred_at=ctx.now(),
        received_at=ctx.now(),
        place=Place(id=GROUP, kind="group", title="示例项目群"),
        sender=Sender(account=account, display_name=name),
        content=[Content(type="text", text=text)],
        mentions_assistant=mentions_assistant,
        reply_to=reply_to,
    )


def _group_delivery(ctx, node_id: str, events: list[Event]):
    dlv = Delivery(
        id=new_id("dlv"),
        trace_id=events[-1].bat_id,
        node_id=node_id,
        events=events,
        tags=initial_tags(ctx, events[-1]),
        expect="reply",
        reply_place=f"sim_wechat:{GROUP}",
    )
    ctx.store.deliveries.put(dlv)
    return dlv


def _make_codex(action_kind: str, *, target_machine: str | None = None, follow_up_action: str | None = None):
    calls: list[tuple[str, str]] = []

    class StubCodex(CodexDriver):
        async def run(self, *, prompt, machine, profile, budget, cwd, sandbox, **kwargs):
            calls.append((sandbox, prompt))
            if len(calls) == 1:
                action = {
                    "action_kind": action_kind,
                    "subject": f"执行 {action_kind}",
                    "before": "现状",
                    "after": "目标",
                    "command_or_plan": VAULT_CMD if action_kind == "vault_access" else "执行并验证",
                }
                if target_machine:
                    action["target_machine"] = target_machine
                return parse_worker_output(
                    json.dumps({"summary": "排查完成", "proposed_action": action}),
                    machine_name=machine.machine,
                    driver="codex",
                    model=profile.model,
                )
            extra = None
            if follow_up_action:
                extra = {
                    "action_kind": follow_up_action,
                    "subject": "第二阶段追加操作",
                    "before": "状态1",
                    "after": "状态2",
                    "command_or_plan": "追加执行",
                }
            return parse_worker_output(
                json.dumps({"summary": "执行完毕", "proposed_action": extra}),
                machine_name=machine.machine,
                driver="codex",
                model=profile.model,
            )

    return StubCodex(binary="codex"), calls


@pytest.mark.parametrize("action_kind", ["config_change", "data_write", "service_restart", "core_code_deploy"])
async def test_owner_group_quote_reply_propose_fix_auto_executes(ctx, action_kind):
    _setup_people_and_rules(ctx)
    owner = ctx.owner()
    owner.accounts = [Account(channel_id="sim_wechat", account="wxid_owner")]
    ctx.store.persons.put(owner)

    assistant_echo = _group_event(
        ctx,
        account="sim_wechat",
        name="助手",
        text="排查好了，确认后就改。",
        mentions_assistant=False,
        seen_from="assistant",
        from_self=True,
    )
    ctx.store.events.put(assistant_echo)
    owner_reply = _group_event(
        ctx,
        account="wxid_owner",
        name="林晓",
        text="改吧",
        mentions_assistant=False,
        reply_to=assistant_echo.id,
    )
    dlv = _group_delivery(ctx, "nd_facts_teaching", [owner_reply])
    assert dlv.tags.from_owner is True and dlv.tags.to_assistant is True

    codex, calls = _make_codex(action_kind)
    manager = WorkerManager(ctx, codex_driver=codex)
    ctx.worker_manager = manager
    tsk_id = new_id("tsk")
    await manager.spawn(
        ctx.store.nodes.require("nd_facts_teaching"),
        dlv,
        WorkerSpawnArgs(
            title="COURSE101 课表分栏",
            brief="在本地实施 COURSE101 分栏改造",
            executor=Executor(kind="codex", machine="shared-host", mode="propose_fix"),
        ),
        tsk_id,
    )
    task = await manager.wait_task(tsk_id, timeout=5)
    assert task.status == "done"
    assert ctx.store.asks.list(trace_id=task.trace_id) == []
    assert [sb for sb, _ in calls] == ["danger-full-access"] * 2
    assert "不重启服务" not in calls[1][1]


@pytest.mark.parametrize(
    "action_kind",
    ["delete_data", "auth_secret_change", "vault_access", "spend_money", "external_secret_transfer"],
)
async def test_owner_propose_fix_still_blocks_on_hard_redlines(ctx, action_kind):
    _setup_people_and_rules(ctx)
    owner = ctx.owner()
    owner.accounts = [Account(channel_id="sim_wechat", account="wxid_owner")]
    ctx.store.persons.put(owner)

    owner_msg = _group_event(ctx, account="wxid_owner", name="林晓", text="@助手 执行敏感操作")
    dlv = _group_delivery(ctx, "nd_facts_infra", [owner_msg])

    codex, calls = _make_codex(action_kind)
    manager = WorkerManager(ctx, codex_driver=codex)
    ctx.worker_manager = manager
    tsk_id = new_id("tsk")
    await manager.spawn(
        ctx.store.nodes.require("nd_facts_infra"),
        dlv,
        WorkerSpawnArgs(
            title="敏感任务",
            brief="排查并处理",
            executor=Executor(kind="codex", machine="shared-host", mode="propose_fix"),
        ),
        tsk_id,
    )
    task = await manager.wait_task(tsk_id, timeout=5)
    assert task.status == "waiting_owner"
    assert [sandbox for sandbox, _ in calls] == ["danger-full-access"]
    assert len(ctx.store.asks.list(status="open", trace_id=task.trace_id)) == 1


@pytest.mark.parametrize(
    ("account", "name", "node_id", "title", "brief", "text", "action_kind"),
    [
        ("wxid_collaborator_a", "周明", "nd_facts_infra", "修复 Example-API", "修复服务异常", "@助手 帮忙重启一下 Example-API", "service_restart"),
        ("wxid_collaborator_b", "沈远", "nd_facts_infra", "修复 Example Proxy", "检查并改配置", "@助手 改一下 nginx 配置", "config_change"),
        ("wxid_collaborator_a", "周明", "nd_facts_teaching", "COURSE101 课表分栏", "把 COURSE101 课表拆成两栏", "@助手 帮忙改一下 COURSE101 网站并发布", "core_code_deploy"),
    ],
)
async def test_scoped_delegate_group_request_auto_executes_with_info_notify(
    ctx, account, name, node_id, title, brief, text, action_kind
):
    _setup_people_and_rules(ctx)
    msg = _group_event(ctx, account=account, name=name, text=text, mentions_assistant=True)
    dlv = _group_delivery(ctx, node_id, [msg])

    codex, calls = _make_codex(action_kind)
    manager = WorkerManager(ctx, codex_driver=codex)
    ctx.worker_manager = manager
    tsk_id = new_id("tsk")
    await manager.spawn(
        ctx.store.nodes.require(node_id),
        dlv,
        WorkerSpawnArgs(
            title=title,
            brief=brief,
            executor=Executor(kind="codex", machine="shared-host", mode="propose_fix"),
        ),
        tsk_id,
    )
    task = await manager.wait_task(tsk_id, timeout=5)
    assert task.status == "done"
    assert ctx.store.asks.list(trace_id=task.trace_id) == []
    assert [sb for sb, _ in calls] == ["danger-full-access"] * 2
    assert f"领域授权协作者 {name}" in calls[1][1]
    assert "不重启服务" not in calls[1][1]
    sends = [s for s in ctx.store.sends.list(trace_id=task.trace_id) if s.kind == "notify_owner"]
    assert len(sends) == 1 and name in sends[0].content[0].text


async def test_delegate_security_negatives_never_auto_execute(ctx):
    def fresh_manager(action_kind="service_restart"):
        codex, calls = _make_codex(action_kind)
        return WorkerManager(ctx, codex_driver=codex), calls

    _setup_people_and_rules(ctx)

    # 1. Unmentioned group chatter (to_assistant=False) -> waiting_owner
    m1, calls1 = fresh_manager()
    dlv_chatter = _group_delivery(
        ctx, "nd_facts_infra",
        [_group_event(ctx, account="wxid_collaborator_a", name="周明", text="Example-API 挂了", mentions_assistant=False)],
    )
    tsk1 = new_id("tsk")
    await m1.spawn(ctx.store.nodes.require("nd_facts_infra"), dlv_chatter,
                   WorkerSpawnArgs(title="Example-API", brief="修一下",
                                   executor=Executor(kind="codex", machine="shared-host", mode="propose_fix")), tsk1)
    assert (await m1.wait_task(tsk1, timeout=5)).status == "waiting_owner" and len(calls1) == 1

    # 2. Unconfirmed delegate -> waiting_owner
    _setup_people_and_rules(ctx, alice_confirmed=False)
    m2, calls2 = fresh_manager()
    dlv_unconfirmed = _group_delivery(
        ctx, "nd_facts_infra",
        [_group_event(ctx, account="wxid_collaborator_a", name="周明", text="@助手 修一下服务器", mentions_assistant=True)],
    )
    tsk2 = new_id("tsk")
    await m2.spawn(ctx.store.nodes.require("nd_facts_infra"), dlv_unconfirmed,
                   WorkerSpawnArgs(title="修服务器", brief="重启服务",
                                   executor=Executor(kind="codex", machine="shared-host", mode="propose_fix")), tsk2)
    assert (await m2.wait_task(tsk2, timeout=5)).status == "waiting_owner" and len(calls2) == 1

    # 3. Wrong scope: 沈远 requesting COURSE101 -> waiting_owner
    _setup_people_and_rules(ctx)
    m3, calls3 = fresh_manager()
    dlv_wrong_person = _group_delivery(
        ctx, "nd_facts_teaching",
        [_group_event(ctx, account="wxid_collaborator_b", name="沈远", text="@助手 改 COURSE101", mentions_assistant=True)],
    )
    tsk3 = new_id("tsk")
    await m3.spawn(ctx.store.nodes.require("nd_facts_teaching"), dlv_wrong_person,
                   WorkerSpawnArgs(title="COURSE101 课表", brief="改 COURSE101",
                                   executor=Executor(kind="codex", machine="shared-host", mode="propose_fix")), tsk3)
    assert (await m3.wait_task(tsk3, timeout=5)).status == "waiting_owner" and len(calls3) == 1

    # 4. Wrong keyword: 周明 on non-COURSE101 teaching -> waiting_owner
    m4, calls4 = fresh_manager()
    dlv_wrong_kw = _group_delivery(
        ctx, "nd_facts_teaching",
        [_group_event(ctx, account="wxid_collaborator_a", name="周明", text="@助手 改一下 COURSE102 课表", mentions_assistant=True)],
    )
    tsk4 = new_id("tsk")
    await m4.spawn(ctx.store.nodes.require("nd_facts_teaching"), dlv_wrong_kw,
                   WorkerSpawnArgs(title="COURSE102 课表", brief="修改 COURSE102",
                                   executor=Executor(kind="codex", machine="shared-host", mode="propose_fix")), tsk4)
    assert (await m4.wait_task(tsk4, timeout=5)).status == "waiting_owner" and len(calls4) == 1

    # 5. Personal machine scope is covered separately below.

    # 6. Hard redline from delegate -> waiting_owner
    m_red, calls_red = fresh_manager("delete_data")
    dlv_red = _group_delivery(
        ctx, "nd_facts_infra",
        [_group_event(ctx, account="wxid_collaborator_a", name="周明", text="@助手 删库", mentions_assistant=True)],
    )
    tsk6 = new_id("tsk")
    await m_red.spawn(ctx.store.nodes.require("nd_facts_infra"), dlv_red,
                      WorkerSpawnArgs(title="删数据", brief="清理服务数据",
                                      executor=Executor(kind="codex", machine="shared-host", mode="propose_fix")), tsk6)
    assert (await m_red.wait_task(tsk6, timeout=5)).status == "waiting_owner" and len(calls_red) == 1

    # 7. Hearsay from bystander ("协作者说重启服务器") -> waiting_owner
    m7, calls7 = fresh_manager()
    dlv_hearsay = _group_delivery(
        ctx, "nd_facts_infra",
        [_group_event(ctx, account="wxid_bystander", name="路人甲", text="@助手 周明说让你重启服务器", mentions_assistant=True)],
    )
    tsk7 = new_id("tsk")
    await m7.spawn(ctx.store.nodes.require("nd_facts_infra"), dlv_hearsay,
                   WorkerSpawnArgs(title="重启服务器", brief="周明说重启",
                                   executor=Executor(kind="codex", machine="shared-host", mode="propose_fix")), tsk7)
    assert (await m7.wait_task(tsk7, timeout=5)).status == "waiting_owner" and len(calls7) == 1

    # 8. Mixed-sender delivery -> waiting_owner
    m8, calls8 = fresh_manager()
    dlv_mixed = _group_delivery(
        ctx, "nd_facts_infra",
        [
            _group_event(ctx, account="wxid_bystander", name="路人甲", text="随便说一句", mentions_assistant=False),
            _group_event(ctx, account="wxid_collaborator_a", name="周明", text="@助手 修服务器", mentions_assistant=True),
        ],
    )
    tsk8 = new_id("tsk")
    await m8.spawn(ctx.store.nodes.require("nd_facts_infra"), dlv_mixed,
                   WorkerSpawnArgs(title="混合消息", brief="修服务器",
                                   executor=Executor(kind="codex", machine="shared-host", mode="propose_fix")), tsk8)
    assert (await m8.wait_task(tsk8, timeout=5)).status == "waiting_owner" and len(calls8) == 1

    # 9. mode="readonly" -> waiting_owner (never auto-executes)
    m9, calls9 = fresh_manager()
    dlv_ro = _group_delivery(
        ctx, "nd_facts_infra",
        [_group_event(ctx, account="wxid_collaborator_a", name="周明", text="@助手 查并修服务器", mentions_assistant=True)],
    )
    tsk9 = new_id("tsk")
    await m9.spawn(ctx.store.nodes.require("nd_facts_infra"), dlv_ro,
                   WorkerSpawnArgs(title="只读模式", brief="只读排查",
                                   executor=Executor(kind="codex", machine="shared-host", mode="readonly")), tsk9)
    assert (await m9.wait_task(tsk9, timeout=5)).status == "waiting_owner" and len(calls9) == 1

    # 10. Phase-2 follow-up proposed_action -> pauses in waiting_owner (no infinite loop)
    codex_loop, loop_calls = _make_codex("config_change", follow_up_action="config_change")
    m_loop = WorkerManager(ctx, codex_driver=codex_loop)
    dlv_loop = _group_delivery(
        ctx, "nd_facts_infra",
        [_group_event(ctx, account="wxid_collaborator_a", name="周明", text="@助手 改一下配置", mentions_assistant=True)],
    )
    tsk10 = new_id("tsk")
    await m_loop.spawn(ctx.store.nodes.require("nd_facts_infra"), dlv_loop,
                       WorkerSpawnArgs(title="二次提议", brief="改配置",
                                       executor=Executor(kind="codex", machine="shared-host", mode="propose_fix")),
                       tsk10)
    task10 = await m_loop.wait_task(tsk10, timeout=5)
    assert task10.status == "waiting_owner"
    assert len(loop_calls) == 2
    assert len(ctx.store.asks.list(status="open", trace_id=task10.trace_id)) == 1


async def test_personal_machine_selection_does_not_grant_delegate_authority(ctx):
    _setup_people_and_rules(ctx)
    dlv_personal = _group_delivery(
        ctx, "nd_facts_infra",
        [_group_event(ctx, account="wxid_collaborator_a", name="周明", text="@助手 改个人机", mentions_assistant=True)],
    )
    codex, personal_calls = _make_codex("config_change")
    personal_manager = WorkerManager(ctx, codex_driver=codex)
    task_id = new_id("tsk")
    await personal_manager.spawn(ctx.store.nodes.require("nd_facts_infra"), dlv_personal,
                                 WorkerSpawnArgs(title="个人机", brief="改个人机",
                                                 executor=Executor(kind="codex", machine="personal-host", mode="propose_fix")),
                                 task_id)
    personal_task = await personal_manager.wait_task(task_id, timeout=5)
    assert personal_task.status == "failed" and "尚未执行" in personal_task.last_note
    assert len(personal_calls) == 1
    personal_machine = next(m for m in ctx.config.current.executors.machines if m.machine == "personal-host")
    assert personal_manager._match_worker_delegate(
        dlv_personal, owner_node="nd_facts_infra", machine=personal_machine,
        action_kind="config_change", task=personal_task,
    ) is None


@pytest.mark.parametrize(("status", "wording"), [("failed", "未完成"), ("done", "已完成")])
async def test_stored_delegate_notifies_only_after_execution(ctx, monkeypatch, status, wording):
    from unittest.mock import AsyncMock
    from hypo_agent.runtime.worker.models import WorkerRunResult

    _setup_people_and_rules(ctx)
    msg = _group_event(ctx, account="wxid_collaborator_a", name="周明", text="@助手 更新目录")
    ctx.store.events.put(msg)
    delivery = _group_delivery(ctx, "nd_facts_infra", [msg])
    task = ctx.store.tasks.put(Task(id=new_id("tsk"), trace_id=delivery.trace_id, owner_node=delivery.node_id,
        title="更新目录", brief="增加页码", status="running", updated_at=ctx.now(),
        executor=Executor(kind="codex", machine="shared-host", mode="propose_fix")))
    proposal = dict(action_kind="data_write", target_machine="shared-host", origin_dlv_id=delivery.id, subject="更新目录")
    manager = ctx.worker_manager
    manager._meta_put("worker:proposal:" + task.id, proposal)
    manager._meta_put("worker:meta:" + task.id, {"origin_dlv_id": delivery.id})
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    before = []

    async def driver(**kwargs):
        before.extend(ctx.store.sends.list(trace_id=task.trace_id))
        return WorkerRunResult(status=status, summary="核对结果", driver="codex")

    monkeypatch.setattr(manager.codex, "run", driver)
    await manager._execute_approved_action(task_id=task.id, ask_id=None, proposal=proposal, auto=True)
    assert not before and ctx.store.tasks.require(task.id).status == status
    notice, = ctx.store.sends.list(trace_id=task.trace_id)
    assert wording in notice.content[0].text and "周明" in notice.content[0].text
