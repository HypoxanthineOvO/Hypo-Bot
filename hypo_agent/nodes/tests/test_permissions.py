import pytest

from hypo_agent.schema import NodeCard, TOOL_MODELS


MANAGER_TOOLS = {
    "archive.search", "archive.read", "archive.write", "capability.list",
    "capability.call", "outbox.send", "commentary.say", "ask.owner", "task.open", "task.update",
    "task.close", "route.handoff", "worker.spawn", "worker.inject", "context.messages", "context.notices", "task.list",
    "issue.create", "issue.update", "issue.close", "issue.list",
}
PERMISSIONS = {
    "director": MANAGER_TOOLS | {"node.propose", "people.propose", "ask.answer", "grant.standing", "owner.delegation"},
    "manager": MANAGER_TOOLS,
    "chat": {"archive.search", "archive.read", "outbox.send", "route.handoff", "context.messages"},
}


@pytest.fixture(params=PERMISSIONS)
def bootstrap_case(ctx, request):
    kind = request.param
    node = NodeCard(id="nd_test", name="测试节点", kind=kind, scope="测试范围",
                    aliases=["测试别名"], places=["sim_qq:test"])
    return node, ctx.nodes.bootstrap(node)


def test_bootstrap_tools_follow_contract(bootstrap_case):
    node, bootstrap = bootstrap_case
    assert set(bootstrap.tools) == PERMISSIONS[node.kind]
    assert len(bootstrap.tools) == len(PERMISSIONS[node.kind])
    assert set(bootstrap.tools) <= set(TOOL_MODELS)
    for name in PERMISSIONS[node.kind]:
        assert f"- {name}：" in bootstrap.instructions


def test_bootstrap_includes_shared_instructions(bootstrap_case):
    node, bootstrap = bootstrap_case
    for value in [node.name, node.scope, node.aliases[0], node.places[0],
                  "助理身份", "未经授权不作承诺", "reply", "relay",
                  "task", "note", "origin_snd_id", "extra_labels", "never", "unclassified",
                  "对外发送可能被拦下", "不含受限信息的收件反馈",
                  "本节点适用偏好与经验", "当前群显式规则（place）",
                  "避免机械套用话术", "source_refs"]:
        assert value in bootstrap.instructions


def test_group_bootstrap_defaults_to_silence_only_for_chimes(bootstrap_case):
    _, bootstrap = bootstrap_case
    addressed, chime = (line for line in bootstrap.instructions.splitlines()
                        if line.startswith(("在获准发言的群里", "没有被点名或引用回复")))
    assert '引用回复你、点名你（含 playful）时，默认用 outbox.send(kind="say") 在原群短回一两句' in addressed
    assert "just_read.suggested、expect 为 note 或前面已经回过" in addressed
    assert "tags.route.reason_code 为 group_chime_in 时，默认保持静默" in chime
    assert "只有明确需要补充事实、给出技术判断或确有互动必要时" in chime
    assert "普通随口吐槽、感叹或没必要接话时，直接结束，不调用 outbox.send" in chime


def test_chat_only_has_own_place_and_read_tools(ctx):
    node = NodeCard(id="nd_chat", name="群发言人", kind="chat", scope="群内闲聊")
    bootstrap = ctx.nodes.bootstrap(node)
    for forbidden in MANAGER_TOOLS - PERMISSIONS["chat"]:
        assert forbidden not in bootstrap.tools
        assert f"- {forbidden}：" not in bootstrap.instructions
    assert "audience_level" in bootstrap.instructions
    assert "发送只能到自己的场所" in bootstrap.instructions
    assert "需要跨场所查询、私下请示或派工时" in bootstrap.instructions


@pytest.mark.parametrize("kind", ["director", "manager"])
def test_work_rules_and_closing(ctx, kind):
    node = NodeCard(id="nd_test", name="测试", kind=kind, scope="测试")
    text = ctx.nodes.bootstrap(node).instructions
    for value in ("ask.owner", "waiting_ask", "确认终态 sent 或 ok", "archive.write", "转交"):
        assert value in text
    rule = "协调跨部门事项" if kind == "director" else "超出范围时转交对应节点"
    assert rule in text
