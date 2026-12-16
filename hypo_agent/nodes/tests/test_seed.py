import yaml

from hypo_agent.core.seed import import_seed
from hypo_agent.schema import Guide, NodeCard, ObjectCard, Person, PlaceCard, Quote, Rule, StateRef


MODELS = {
    "nodes": (NodeCard, "id"), "guides": (Guide, "id"),
    "objects": (ObjectCard, "id"), "state_refs": (StateRef, "id"),
    "persons": (Person, "id"), "places": (PlaceCard, "place_key"),
    "rules": (Rule, "info_class"), "quotes": (Quote, "id"),
}


def test_seed_validates_and_imports_every_record(ctx, demo_seed_dir):
    seen = set()
    for path in sorted(demo_seed_dir.glob("*.yaml")):
        for table, records in yaml.safe_load(path.read_text()).items():
            model, key = MODELS[table]
            for record in records:
                validated = model.model_validate(record)
                identifier = getattr(validated, key)
                assert (table, identifier) not in seen
                seen.add((table, identifier))
                assert getattr(ctx.store, table).require(identifier) == validated
    counts = {table: len(getattr(ctx.store, table).list()) for table in MODELS}
    import_seed(ctx)
    assert counts == {table: len(getattr(ctx.store, table).list()) for table in MODELS}
    assert sum(person.is_owner for person in ctx.store.persons.list()) == 1


def test_seed_links_and_sample_guides_are_complete(ctx):
    nodes = {node.id: node for node in ctx.store.nodes.list()}
    places = {place.place_key for place in ctx.store.places.list()}
    persons = {person.id for person in ctx.store.persons.list()}
    rules = {rule.info_class for rule in ctx.store.rules.list()}
    capabilities = {cap.id for cap in ctx.capability.list()}
    for node in nodes.values():
        assert node.aliases and node.scope and node.places and node.base_labels
        assert set(node.places) <= places
        assert node.parent_id is None or node.parent_id in nodes
        assert all(label.info_class in rules for label in node.base_labels)
        assert all(label.node_id is None or label.node_id in nodes for label in node.base_labels)
        applicable = [guide for guide in ctx.store.guides.list() if guide.applies_to == node.id]
        assert 1 <= len(applicable) <= 2
        bootstrap = ctx.nodes.bootstrap(node)
        for guide in applicable:
            if guide.parameters and guide.parameters.reply_rules:
                assert f"guide:{guide.id}" in bootstrap.instructions
                assert all(rule in bootstrap.instructions for rule in guide.parameters.reply_rules)
                assert guide.body not in bootstrap.instructions
            else:
                assert guide.body in bootstrap.guides
    for guide in ctx.store.guides.list():
        assert guide.applies_to == "all" or guide.applies_to in nodes
    for person in ctx.store.persons.list():
        assert all(relation.node_id in nodes for relation in person.relations)
    for place in ctx.store.places.list():
        assert place.peer_person_id is None or place.peer_person_id in persons
    for reference in ctx.store.state_refs.list():
        assert reference.capability_id in capabilities


def test_sample_guides_describe_three_walkthroughs(ctx):
    nodes = {node.name: node for node in ctx.store.nodes.list()}
    requirements = {
        "GPU 模拟器项目": ["project.sessions.recent", "project.files.get", "阶段", "状态", "时间", "never"],
        "约课": ["booking.lessons.create", "booking.lessons.list", "payments.records.query", "ask.owner", "只向本人汇报"],
        "想法": ["archive.write", "source_refs", "nightly", "23:30", "不逐条回复"],
    }
    for name, phrases in requirements.items():
        text = "\n".join(guide.body for guide in ctx.store.guides.list() if guide.applies_to == nodes[name].id)
        assert all(phrase in text for phrase in phrases)
