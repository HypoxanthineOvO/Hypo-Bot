from pathlib import Path
import shutil
import yaml
import pytest
from hypo_agent import schema as s
from hypo_agent.seed.files import load_seed, portable
from hypo_agent.seed.service import SeedService


@pytest.fixture
def source(tmp_path, demo_seed_dir):
    directory = tmp_path / "source"
    shutil.copytree(demo_seed_dir, directory)
    return directory


def update(source, table, identifier, changes):
    for path in source.glob("*.yaml"):
        data = yaml.safe_load(path.read_text())
        for row in data.get(table, []):
            key = {"rules":"info_class", "places":"place_key"}.get(table, "id")
            if row[key] == identifier:
                row.update(changes)
                path.write_text(yaml.safe_dump(data, allow_unicode=True))
                return
    raise AssertionError(identifier)


def test_import_does_not_overwrite_conversation_changes_and_keeps_runtime(ctx, source):
    person = ctx.owner()
    person.note = "本人在对话里改过的备注"
    ctx.store.persons.put(person)
    node = ctx.nodes.director()
    node.session_ref = "existing-session"
    node.seen_labels = [s.Label(info_class="money")]
    ctx.store.nodes.put(node)
    update(source, "nodes", node.id, {"session_ref":"from-file", "seen_labels":[]})
    service = SeedService(ctx.store)
    delta = service.diff(source)
    assert len(delta.conflicts) == 1 and delta.conflicts[0].name == "你本人"
    receipt = service.apply(source)
    assert receipt.overwritten == [] and receipt.skipped[0].id == person.id
    assert ctx.store.persons.require(person.id).note == person.note
    assert ctx.store.nodes.require(node.id).session_ref == "existing-session"
    assert ctx.store.nodes.require(node.id).seen_labels == node.seen_labels


@pytest.mark.parametrize("table,field", [("persons","note"),("nodes","scope"),("rules","never"),
    ("places","title"),("objects","body"),("guides","body"),("quotes","text"),("state_refs","title")])
def test_take_file_retains_recoverable_old_versions_for_all_types(ctx, source, table, field):
    repository = getattr(ctx.store, table)
    old = repository.list()[0]
    identifier = str(getattr(old, repository.key))
    old_value = getattr(old, field)
    replacement = not old_value if isinstance(old_value, bool) else "文件指定的新值"
    update(source, table, identifier, {field: replacement})
    receipt = SeedService(ctx.store).apply(source, [f"{table}:{identifier}"])
    assert getattr(repository.require(identifier), field) == replacement
    assert getattr(repository.history(identifier)[-1], field) == old_value
    snapshot = yaml.safe_load((Path(receipt.history_dir) / "previous.yaml").read_text())
    assert snapshot[table][0][field] == old_value
    assert SeedService(ctx.store).diff(source).conflicts == []


def test_adds_without_deleting_and_logs_even_noop_apply(ctx, source):
    path = source / "persons.yaml"
    data = yaml.safe_load(path.read_text())
    removed = data["persons"].pop()
    data["persons"].append({"id":"ps_added", "name":"新同事"})
    path.write_text(yaml.safe_dump(data, allow_unicode=True))
    service = SeedService(ctx.store)
    assert any(item.id == removed["id"] for item in service.diff(source).database_only)
    receipt = service.apply(source)
    assert receipt.added[0].name == "新同事" and ctx.store.persons.get(removed["id"])
    entry = ctx.store.journal.require(receipt.journal_id)
    assert entry.trace_id == "system" and entry.detail["added_count"] == 1
    assert "新增 1 条" in entry.summary
    assert service.apply(source).journal_id != receipt.journal_id


def test_export_then_diff_has_no_difference_and_omits_runtime(ctx, tmp_path):
    from hypo_agent.seed.files import write_export
    node = ctx.nodes.director()
    node.session_ref = "keep-session"
    node.seen_labels = [s.Label(info_class="schedule")]
    ctx.store.nodes.put(node)
    state = ctx.store.state_refs.list()[0]
    state.last_read_at = s.now()
    ctx.store.state_refs.put(state)
    service = SeedService(ctx.store)
    exported = service.export()
    assert all("session_ref" not in row and "seen_labels" not in row for row in exported.tables["nodes"])
    assert all("last_read_at" not in row for row in exported.tables["state_refs"])
    directory = tmp_path / "exported"
    write_export(directory, exported.tables)
    assert service.diff(directory) == s.SeedDiffResponse()


def test_guide_import_queues_full_text_only_for_matching_live_nodes(ctx, source):
    project = next(node for node in ctx.store.nodes.list() if node.name == "GPU 模拟器项目")
    project.session_ref = "project-live"
    ctx.store.nodes.put(project)
    update(source, "guides", "project-guidance", {"body":"本次导入后的完整新指令"})
    service = SeedService(ctx.store)
    receipt = service.apply(source, ["project-guidance"])
    notes = ctx.store.deliveries.list(expect="note", limit=None)
    assert len(notes) == 1 and notes[0].node_id == project.id
    assert notes[0].facts["type"] == "guide_updated"
    assert notes[0].facts["guide"]["body"] == "本次导入后的完整新指令"
    assert notes[0].facts["guide"]["version"] == 2
    service.apply(source, ["project-guidance"])
    assert len(ctx.store.deliveries.list(expect="note", limit=None)) == 1


def test_nonempty_startup_does_not_reimport_changed_files(ctx):
    from hypo_agent.core.seed import import_seed
    person = ctx.owner()
    person.note = "已在对话确认的改动"
    ctx.store.persons.put(person)
    before = len(ctx.store.journal.list(trace_id="system", limit=None))
    import_seed(ctx)
    assert ctx.owner().note == "已在对话确认的改动"
    assert len(ctx.store.journal.list(trace_id="system", limit=None)) == before


def test_invalid_selection_and_owner_handover_are_atomic(ctx, source):
    service = SeedService(ctx.store)
    with pytest.raises(s.AgentError):
        service.apply(source, ["typo"])
    owner = ctx.owner()
    update(source, "persons", owner.id, {"is_owner":False})
    with pytest.raises(s.AgentError):
        service.apply(source, [owner.id])
    assert ctx.owner().id == owner.id
    person = next(person for person in ctx.store.persons.list() if not person.is_owner)
    update(source, "persons", person.id, {"is_owner":True})
    service.apply(source, [owner.id, person.id])
    assert ctx.owner().id == person.id
    assert len(ctx.store.persons.list(is_owner=True)) == 1
