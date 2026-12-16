from hypo_agent.nodes.instructions import render_instructions
from hypo_agent.nodes.prompts import load_prompts
from hypo_agent.nodes.tool_notes import TOOL_NOTES
from hypo_agent.schema import NodeCard


def test_director_and_project_bootstrap(ctx):
    assert ctx.nodes.director().kind == "director"
    project = next(n for n in ctx.store.nodes.list() if n.name == "GPU 模拟器项目")
    bootstrap = ctx.nodes.bootstrap(project)
    assert bootstrap.node.id == project.id
    assert bootstrap.guides and "outbox.send" in bootstrap.tools
    assert "当前节点" in bootstrap.instructions


def test_default_and_configured_prompts_include_same_policies(demo_config, ctx):
    fallback = load_prompts(None)
    configured = load_prompts(demo_config / "prompts")
    for name in ("boundaries", "worker_rules", "director", "manager", "verification"):
        assert configured[name] == fallback[name]

    for directory in (None, demo_config / "prompts"):
        director = render_instructions(ctx.nodes.director(), [], directory)
        for phrase in ("永久删除数据或删库", "花钱、付款或转账", "修改核心密码或核心鉴权",
                       "私人文件或账本", "PassBridge", "facts.requester_profile", "够严重就直接喊",
                       'archive.write(kind="guide")', "回告版本号"):
            assert phrase in director


def test_all_roles_are_told_to_check_primary_sources_before_answering(ctx, demo_config):
    for kind in ("director", "manager", "chat"):
        node = NodeCard(id=f"nd_{kind}", name=kind, kind=kind, scope="测试")
        for directory in (None, demo_config / "prompts"):
            text = render_instructions(node, [], directory)
            for phrase in ("查询工具自行核实", "优先查一手来源", "context.messages", "最后一条记录的日期", "不要猜测",
                           "事项负责人", "用户实际访问路径", "仅做局部验证", "私下向主人整理汇报", "全组具名敏感明细"):
                assert phrase in text
    assert "include_stale=true" in TOOL_NOTES["archive.search"]
    assert "一手来源" in TOOL_NOTES["archive.read"]
    assert "先用本工具查原话" in TOOL_NOTES["context.messages"]
    assert "先用已登记的只读能力核实" in TOOL_NOTES["capability.call"]


def test_prompt_cache_tracks_edits_and_does_not_share_the_result(tmp_path):
    path = tmp_path / "style.md"
    path.write_text("第一版")
    overlay = load_prompts(tmp_path)
    assert overlay["style"] == "第一版"
    overlay.clear()
    assert load_prompts(tmp_path)["style"] == "第一版"
    path.write_text("第二版，已修订")
    assert load_prompts(tmp_path)["style"] == "第二版，已修订"


def test_timer_commitment_requires_registered_task(demo_config):
    for directory in (None, demo_config / "prompts"):
        prompts = load_prompts(directory)
        for name in ("work_rules", "director", "manager"):
            for phrase in ("当轮先调用 `task.open`", "due", "repeat_every_s", "repeat_until", "tsk_id",
                           "不要依赖临时计时器或宿主内置 `schedule`", "一律直接用 `worker.spawn` 派后台执行器处理"):
                assert phrase in prompts[name]
