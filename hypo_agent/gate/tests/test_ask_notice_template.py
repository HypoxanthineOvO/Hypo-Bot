import pytest
from hypo_agent.schema import AskOwnerArgs, AskContext, AskChange, Task, TaskBlock


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["who", "where", "quote", "guess"])
@pytest.mark.parametrize("empty", ["", " \t\n "])
async def test_notice_omits_empty_context_rows_without_hiding_other_values(sent, field, empty):
    values = {"who": "本人", "where": "项目群", "quote": "请重新确认", "guess": "需要本人决定"}
    values[field] = empty
    ask = await sent.gate.ask("system", "core", AskOwnerArgs(question="是否继续？", options=["同意", "拒绝"],
        context=AskContext(**values)))
    text = sent.store.sends.require("snd_notice_" + ask.id).content[0].text
    header = {"who": "项目群", "where": "本人"}.get(field, "本人（项目群）")
    expected = [f"[#{ask.code}] 是否继续？", header]
    if field != "quote":
        expected.append("原话：请重新确认")
    if field != "guess":
        expected.append("需要本人决定")
    assert text.splitlines() == [*expected, f"回「{ask.code} 同意/拒绝」就行"]


@pytest.mark.asyncio
async def test_notice_with_no_background_has_no_empty_rows(sent):
    ask = await sent.gate.ask("system", "core", AskOwnerArgs(question="确认新成员吗？", options=["是", "否"],
        context=AskContext(who="", where="", quote="", guess="")))
    text = sent.store.sends.require("snd_notice_" + ask.id).content[0].text
    assert text.splitlines() == [
        f"[#{ask.code}] 确认新成员吗？",
        f"回「{ask.code} 是/否」就行",
    ]


@pytest.mark.parametrize(("options", "hint"), [
    (["继续"], "继续"), (["继续、等到下周回访之后再处理", "暂停"], "选1/2"),
    (["继续", "暂停", "取消"], "选1/2…"),
])
async def test_notice_lists_custom_options_only_once(sent, options, hint):
    ask = await sent.gate.ask("system", "core", AskOwnerArgs(question="如何处理？", options=options,
        context=AskContext(who="核心", where="核心", quote="没有可引用的原话", guess="这些字段只能在你确认后修改：档案")))
    text = sent.store.sends.require("snd_notice_" + ask.id).content[0].text
    choices = [f"{idx}. {option}" for idx, option in enumerate(options, 1)] if len(options) > 1 else []
    assert text.splitlines() == [f"[#{ask.code}] 如何处理？", "核心", *choices, f"回「{ask.code} {hint}」就行"]


@pytest.mark.asyncio
@pytest.mark.parametrize("before,after", [("旧内容第一行\n旧内容第二行", "新内容第一行\n新内容第二行"),
    ("", "新增的完整文字"), ("保留旧文字", "")])
async def test_notice_preserves_nonempty_change_text_when_background_is_empty(sent, before, after):
    ask = await sent.gate.ask("system", "core", AskOwnerArgs(question="同意改动吗？", options=["同意", "拒绝"],
        context=AskContext(who="", where="", quote="", guess=""),
        change=AskChange(subject="判断方式", before=before, after=after)))
    text = sent.store.sends.require("snd_notice_" + ask.id).content[0].text
    assert "改动：判断方式" in text
    assert (f"改动前：\n{before}" in text) if before else "改动前：" not in text
    assert (f"改动后：\n{after}" in text) if after else "改动后：" not in text
    assert "谁：" not in text and "原话：" not in text


@pytest.mark.parametrize("vault_command", ["hypo-vault", "passbridge"])
async def test_wechat_task_notice_keeps_raw_change_in_database(ctx, adapter_mock, vault_command):
    brief = "原任务全文" * 60
    summary = "已核对执行范围。" * 45
    change = AskChange(subject="核对用量", before="待执行原始计划",
                       after=f"通过{vault_command}注入测试环境")
    task = Task(id="tsk_approval_demo", trace_id="system", owner_node=ctx.nodes.director().id,
                title="用量核查", brief=brief, status="waiting_owner", updated_at=ctx.now())
    ctx.store.tasks.put(task)

    ask = await ctx.gate.new_ask(task.trace_id, task.owner_node,
        AskOwnerArgs(question="同意用凭据查用量吗？", options=["同意", "拒绝"], change=change,
                     context=AskContext(who="主人指令", where="测试主机", quote=brief, guess=summary)),
        TaskBlock(tsk_id=task.id, action_kind="vault_access"))

    wire, = [wire for wire, _ in adapter_mock.sent.values() if wire.snd_id == "snd_notice_" + ask.id]
    assert ctx.store.get_send_route(wire.snd_id).startswith("sim_wechat:")
    assert wire.content[0].text.splitlines() == [
        f"[#{ask.code}] 同意用凭据查用量吗？", "事项：核对用量（测试主机）",
        summary + "（完整命令与报告留控制台）", f"回「{ask.code} 同意/拒绝」就行",
    ]
    stored = ctx.store.asks.require(ask.id)
    assert stored.change == change and stored.context.quote == brief
    assert ctx.gate.ask_detail(stored)["blocks"]["name"] == "使用凭据执行：用量核查"


@pytest.mark.asyncio
async def test_long_guide_diff_and_duplicate_guess_render_compact_notice(sent):
    unchanged = "\n".join(f"规范第 {idx} 条：保持自然简短。" for idx in range(1, 18))
    long_before = unchanged + "\n- 对陈老师及林小明等助教同学自然亲切。"
    long_after = unchanged + "\n- 对陈老师及林小萌等助教同学自然亲切。"
    question = "要把「助教群规范」改成下面这样吗？"
    ask = await sent.gate.ask(
        "system",
        "core",
        AskOwnerArgs(
            question=question,
            options=["同意", "拒绝"],
            context=AskContext(who="全体节点", where="", quote="原话：" + "很长的背景" * 40, guess=question),
            change=AskChange(subject="助教群规范", before=long_before, after=long_after),
        ),
    )
    text = sent.store.sends.require("snd_notice_" + ask.id).content[0].text
    assert text.count(question) == 1
    assert "很长的背景" * 40 in text
    assert "林小明" in text and "林小萌" in text
    assert "规范第 1 条" not in text
    assert "（只列出改动的行，上下文见控制台）" in text
    stored = sent.store.asks.require(ask.id)
    assert stored.change.before == long_before and stored.change.after == long_after


@pytest.mark.asyncio
async def test_notice_strips_report_clutter_synthetic_quote_and_duplicate_guess(sent):
    ask = await sent.gate.ask(
        "system",
        "core",
        AskOwnerArgs(
            question="确认放行科研群吗？",
            options=["同意", "拒绝"],
            context=AskContext(
                who="Codex排查报告",
                where="请示通知链路",
                quote="群内刚收到助手渠道消息（尚未登记原话）",
                guess="请确认：确认放行科研群吗？",
            ),
        ),
    )
    text = sent.store.sends.require("snd_notice_" + ask.id).content[0].text
    assert text.splitlines() == [
        f"[#{ask.code}] 确认放行科研群吗？",
        f"回「{ask.code} 同意/拒绝」就行",
    ]

    ask2 = await sent.gate.ask(
        "system",
        "core",
        AskOwnerArgs(
            question="小陈想约周三见面，同意吗？",
            options=["同意", "拒绝"],
            context=AskContext(
                who="小陈",
                where="实验室群",
                quote="",
                guess="补充说明：" + "长" * 120,
            ),
        ),
    )
    lines = sent.store.sends.require("snd_notice_" + ask2.id).content[0].text.splitlines()
    assert lines[0] == f"[#{ask2.code}] 小陈想约周三见面，同意吗？"
    assert lines[1] == "实验室群"
    assert lines[2] == "补充说明：" + "长" * 120
    assert lines[3] == f"回「{ask2.code} 同意/拒绝」就行"
