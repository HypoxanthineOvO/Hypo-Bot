"""锁住场景和其他工作包正在引用的样例标识与权限。"""


def test_existing_people_and_accounts_remain_compatible(ctx):
    expected = [
        ("01", "你本人", 4, True, {("sim_wechat_owner", "owner-wx"),
         ("sim_wechat", "owner-wx"), ("sim_qq", "owner-qq"), ("sim_tg", "owner-tg")}),
        ("02", "学弟小王", 1, True, {("sim_qq", "junior-qq")}),
        ("03", "陈老师", 3, True, {("sim_wechat_owner", "teacher-wx")}),
        ("04", "陌生群友", 0, False, {("sim_qq", "stranger-qq")}),
        ("05", "小李", 1, True, {("sim_qq", "visitor-qq")}),
    ]
    for suffix, name, level, confirmed, accounts in expected:
        person = ctx.store.persons.require("ps_" + "0" * 24 + suffix)
        assert (person.name, person.global_level, person.confirmed_by_owner) == (name, level, confirmed)
        assert accounts <= {(account.channel_id, account.account) for account in person.accounts}
    junior = ctx.store.persons.require("ps_00000000000000000000000002")
    assert any(r.node_id == "nd_00000000000000000000000002" and r.level == 2 for r in junior.relations)


def test_existing_places_and_rules_remain_compatible(ctx):
    places = {
        "sim_qq:project-group": ("GPU 项目群", 2), "sim_qq:ideas-group": ("想法群", 4),
        "sim_wechat_owner:teacher-direct": ("你和陈老师的私聊", 3),
        "sim_wechat:owner-direct": ("你和助手的私聊", 4),
        "sim_tg:owner-direct": ("你的信息通知", 4), "console:owner": ("控制台", 4),
    }
    for identifier, expected in places.items():
        place = ctx.store.places.require(identifier)
        assert (place.title, place.audience_level) == expected
    for info_class in ("money", "daily_plan"):
        rule = ctx.store.rules.require(info_class)
        assert rule.min_level == 4 and rule.never and rule.scope == "global"
    for info_class in ("project_progress", "project_file"):
        rule = ctx.store.rules.require(info_class)
        assert rule.min_level == 2 and not rule.never and rule.scope == "node"


def test_existing_nodes_and_project_guide_remain_compatible(ctx):
    names = ["主任", "GPU 模拟器项目", "约课", "想法"]
    aliases = [{"主任", "助手"}, {"GPU", "模拟器"}, {"课程", "付款"}, {"记录", "想法"}]
    for i, (name, old_aliases) in enumerate(zip(names, aliases), start=1):
        node = ctx.store.nodes.require(f"nd_{i:026d}")
        assert node.name == name
        assert old_aliases <= set(node.aliases)
    guide = ctx.store.guides.require("project-guidance")
    assert guide.applies_to == "nd_00000000000000000000000002"
    assert guide.body == "回答项目进展时，现查执行会话，说明阶段、状态和时间，不承诺未确认的完成日期。"
    assert ctx.store.state_refs.require("project-current").args == {"project": "gpu"}


def test_demo_quotes_point_to_labelled_project_card(ctx):
    owner = next(person for person in ctx.store.persons.list() if person.is_owner)
    card = ctx.store.objects.require("obj_00000000000000000000000001")
    assert [(label.info_class, label.node_id) for label in card.labels] == [
        ("project_progress", "nd_00000000000000000000000002")]
    for i in (1, 2):
        quote = ctx.store.quotes.require(f"qt_{i:026d}")
        assert quote.speaker == owner.id
        assert quote.attached_to == [card.id]
        assert quote.id in card.source_refs
        assert quote.event_id == f"evt_{i:026d}"
        assert "历史发言" not in quote.text
    assert "3090Ti" in ctx.store.quotes.require("qt_00000000000000000000000001").text
    assert "不承诺完成日期" in ctx.store.quotes.require("qt_00000000000000000000000002").text
