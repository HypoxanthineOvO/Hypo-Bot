import pytest
from hypo_agent.schema import Matter, OwnerNode, PersonTag, Route, Tags
from hypo_agent.switchboard.routing import choose_route


def tags(**changes):
    base = Tags(person=PersonTag(known=True, level=0), from_owner=False, to_assistant=False,
        matter=Matter(category="question", about_owner=.9, needs_action=.95, urgent=.1),
        owner_node=[], route=Route(action="hold", reason="待处理"))
    return base.model_copy(update=changes)


@pytest.mark.parametrize("case,action", [("internal", "direct"), ("owner", "director"),
    ("bound", "direct"), ("confident", "direct"), ("unclear", "director"),
    ("stranger", "director"), ("idle", "record_only"), ("unavailable", "hold")])
def test_six_rules_in_priority_order(ctx, case, action):
    item = tags()
    extras = {}
    if case == "internal":
        extras = {"internal": True, "internal_to": "nd_target", "available": False}
    elif case == "owner":
        item.from_owner, item.to_assistant = True, True
        extras["available"] = False
    elif case in ("bound", "confident"):
        item.owner_node = [OwnerNode(node_id="nd_target", confidence=.2 if case == "bound" else .95,
                                    by="binding" if case == "bound" else "judge")]
    elif case == "stranger":
        item.person.known = False
    elif case == "idle":
        item.matter.needs_action = .1
    elif case == "unavailable":
        extras["available"] = False
    result = choose_route(item, ctx.config.current.routing, "nd_director", **extras)
    assert result.action == action


def test_stranger_idle_is_record_only_and_binding_precedes_identity(ctx):
    item = tags(person=PersonTag(known=False, level=0))
    item.matter.needs_action = .1
    assert choose_route(item, ctx.config.current.routing, "nd_director").action == "record_only"
    item.matter.needs_action = .99
    item.owner_node = [OwnerNode(node_id="nd_bound", confidence=1, by="binding")]
    assert choose_route(item, ctx.config.current.routing, "nd_director").action == "direct"
