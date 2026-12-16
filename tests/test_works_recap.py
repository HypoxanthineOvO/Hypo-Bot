import json
from pathlib import Path
import sqlite3
import runpy
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from hypo_agent.ops_notify import works_recap as recap
from hypo_agent.ops_notify.deliver import DeliveryResult


DAY = "2026-12-06"
NEXT_DAY = "2026-12-07"
ROOMS = [{"messages": [{"id": "evt1", "role": "peer"}, {"id": "evt2", "role": "owner"}]}]


def make_plan():
    return {
        "schemaVersion": 1, "settings": {"startDate": DAY, "timezone": "Asia/Shanghai", "dayOrder": {}},
        "projects": [{"id": "p", "name": "实验", "parent": None}, {"id": "q", "name": "空项目", "parent": None}],
        "tasks": [{"id": "t", "title": "持续实验", "date": DAY, "project": "p", "done": False,
                   "sub": ["uploaded", "pending", "later"]},
                  {"id": "review", "title": "待验收", "date": DAY, "project": "p", "done": False,
                   "sub": [], "reviewRequired": True}],
        "subtasks": {"uploaded": {"text": "上传数据", "done": True},
                     "pending": {"text": "跑完首轮", "done": False},
                     "later": {"text": "比较基线", "done": False}},
        "events": [{"id": "e", "title": "外部组会", "date": DAY, "project": "p", "done": True}],
        "deadlines": [],
    }


def write_messages(db_path):
    with sqlite3.connect(db_path) as db:
        for table in ("events", "places", "persons"):
            db.execute(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, data TEXT NOT NULL)")

        def insert(table, identifier, value):
            db.execute(f"INSERT INTO {table} VALUES (?,?)", (identifier, json.dumps(value, ensure_ascii=False)))

        insert("persons", "host", {"is_owner": True, "accounts": [{"channel_id": "qq", "account": "host1"}]})
        insert("places", "qq:project", {"title": "实验协作", "profile": {"purpose": "测试项目"}})
        insert("places", "qq:dm", {"title": "供应方", "profile": {"owner_role": "交付负责人"}})

        def event(identifier, key, title, *, actor="peer", stamp="2026-12-05T16:00:00+00:00", **fields):
            data = {
                "id": identifier, "kind": "message", "channel_id": "qq", "occurred_at": stamp,
                "place": {"id": key, "title": title, "kind": "direct" if key in {"dm", "personal"} else "group"},
                "sender": {"account": actor}, "seen_from": "owner", "from_self": False,
                "content": [{"type": "text", "text": "测试数据"}], **fields,
            }
            insert("events", identifier, data)

        event("evt1", "project", "协作", actor="peer")
        event("evt2", "unknown", "未知协作", actor="host1")
        event("evt3", "unknown", "未知协作", actor="peer")
        event("evt4", "ads", "实验广告群", actor="host1")
        event("evt5", "news", "全校转发大群", actor="peer")
        event("evt6", "dm", "供应方", actor="peer")
        event("evt7", "personal", "私人会话", actor="host1")
        event("evt8", "project", "协作", stamp="2026-12-06T16:00:00+00:00")
        event("evt9", "project", "协作", stamp="2026-12-05T15:59:59+00:00")
        event("evt10", "project", "协作", passive_system=True)
        event("evt11", "new", "临时协作", mentions_owner=True)
        event("evt12", "unknown", "未知协作", seen_from="assistant", from_self=True, disposition="ignored")
        event("evt13", "project", "协作", content=[{"type": "text", "text": "token: syntheticSecret123"}])


def test_collect_messages_uses_local_day_owner_group_metadata_and_filtering(tmp_path):
    db = tmp_path / "core.db"
    write_messages(db)
    original = db.read_bytes()
    rooms = recap.collect_messages(db, DAY, make_plan()["projects"])

    assert {room["title"] for room in rooms} == {"实验协作", "未知协作", "供应方", "临时协作"}
    messages = {message["id"]: message for room in rooms for message in room["messages"]}
    assert set(messages) == {"evt1", "evt2", "evt3", "evt6", "evt11", "evt12", "evt13"}
    assert messages["evt2"]["role"] == "owner"
    assert messages["evt12"]["role"] == "assistant"
    assert messages["evt11"]["mentioned_owner"]
    assert "syntheticSecret123" not in messages["evt13"]["text"]
    assert db.read_bytes() == original


def test_chat_wire_and_output_validation(monkeypatch):
    monkeypatch.setenv(recap.CHAT_BASE_ENV, "http://127.0.0.1:9999/v1")
    monkeypatch.setenv(recap.CHAT_MODEL_ENV, "fixture")
    replies = iter([
        {"proposals": [{"action": "done", "ref": "task:review", "acceptance": "evt2", "evidence": "evt1"}]},
        {"proposals": [{"action": "delete", "ref": "task:t", "evidence": "evt1"}]},
    ])
    data = make_plan()
    data["tasks"][0]["notes"] = "-----BEGIN PRIVATE KEY----- synthetic"

    def handle(request):
        assert request.url.path == "/v1/chat/completions"
        wire = json.loads(request.content)
        assert wire["model"] == "fixture"
        assert "助教课程学生作业截止绝不进入 deadlines" in wire["messages"][0]["content"]
        given = json.loads(wire["messages"][1]["content"])
        assert given["list"]["task:t"]["subtasks_detail"][0]["id"] == "uploaded"
        assert "synthetic" not in given["list"]["task:t"]["notes"]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(next(replies))}}]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        result = recap.propose(http, data, DAY, ROOMS)
        assert isinstance(result[0], recap.Done)
        failures = []
        assert recap.propose(http, data, DAY, ROOMS, failures=failures) == []
        assert failures == ["第 1 条建议格式不符"]


def parse(*entries):
    return recap.PROPOSALS.validate_python([{"evidence": "evt1", **entry} for entry in entries])


def test_build_batch_deduplicates_and_carries_only_remaining_work():
    proposals = parse(
        dict(action="add_done", title="上传数据！", project="p", important=False),
        dict(action="add_done", title="外部组会", project="p", important=True),
        dict(action="add_done", title="交付结果", project="p", important=True),
        dict(action="add_done", title="交付　结果。", project="p", important=False),
        dict(action="add_collection", title="收齐人文课材料", project="q", important=True),
        dict(action="done", ref="task:review", acceptance="evt1"),
        dict(action="done", ref="task:review", acceptance="evt2"),
        dict(action="subtask", ref="task:t", text="首轮跑完", sub_id="pending"),
        dict(action="subtask", ref="task:t", text="首轮跑完", sub_id="pending"),
        dict(action="subtask", ref="task:t", text="确认新指标"),
        dict(action="subtask", ref="task:t", text="确认新指标。"),
        dict(action="carry_over", ref="task:t"),
        dict(action="carry_over", ref="task:t"),
        dict(action="deadline", title="学生提交作业", project="q", date=NEXT_DAY, subject="student_assignment"),
        dict(action="deadline", title="全班提交作业", project="q", date=NEXT_DAY, subject="owner"),
        dict(action="deadline", title="外部结题材料", project="p", date=NEXT_DAY, subject="owner", ref="task:t"),
        dict(action="deadline", title="外部结题材料。", project="p", date=NEXT_DAY, subject="owner"),
        dict(action="done", ref="task:t", evidence="made-up"),
    )
    batch = recap.build_batch(make_plan(), DAY, proposals, ROOMS)
    assert (batch["action"], batch["source"]) == ("batch", "Hypo-Agent")
    ops = batch["operations"]
    assert [op["action"] for op in ops] == [
        "add", "done", "add", "done", "subtask_update", "subtask_add", "update", "deadline_add", "carry_over",
    ]
    assert ops[0]["important"] is True and ops[2]["important"] is False
    assert ops[3] == dict(action="done", ref="task:review", done=True, human_confirmed=True)
    assert ops[7]["taskId"] == "t" and ops[7]["showFrom"] == DAY
    assert ops[8] == dict(action="carry_over", ref="task:t", mode="remaining", to_date=NEXT_DAY, copy_notes=True)


def test_real_agenda_ops_builds_one_atomic_wire_payload_for_many_results(monkeypatch, tmp_path):
    script = Path(recap.WORKS_CLI)
    if not script.is_file():
        pytest.skip("需要本机 Hypo Works agenda_ops.py")
    plan = make_plan()
    monkeypatch.syspath_prepend(str(script.parent.parent))
    store_type = runpy.run_path(str(script.parent.parent / "server.py"))["Store"]
    store = store_type(tmp_path / "upstream.sqlite3", plan)
    snapshot = {**store.read(), "csrf": "test-csrf"}
    proposals = parse(*(dict(action="add_done", title=f"完成交付 {i:02}", project="p", important=False)
                        for i in range(51)), dict(action="carry_over", ref="task:t"))
    batch = recap.build_batch(plan, DAY, proposals, ROOMS)

    def handle(request):
        assert request.method == "PUT" and request.url.path == "/api/changes"
        assert request.headers["X-Works-CSRF"] == "test-csrf"
        wire = json.loads(request.content)
        assert wire["baseRevision"] == snapshot["revision"]
        assert len([change for change in wire["changes"] if len(change["path"]) == 2
                    and change["path"][0] == "tasks"]) == 52
        assert ["subtasks", "uploaded", "done"] in [change["path"] for change in wire["changes"]]
        return httpx.Response(200, json=store.changes(wire))

    # agenda_ops is an external deployment dependency and adds its directory to sys.path.
    monkeypatch.syspath_prepend(str(script.parent))
    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        works = recap.Works(recap.WORKS_URL, http)
        preview, wire = works.prepare(snapshot, batch)
        assert sum(task["done"] for task in preview["tasks"]) == 51
        assert all(task["source"] == "Hypo-Agent" for task in preview["tasks"] if task["done"])
        assert recap.day_rows(preview, DAY)["task:t"]["sub"] == ["uploaded"]
        assert list(recap.day_rows(preview, NEXT_DAY).values())[0]["sub"] == ["pending", "later"]
        assert works.apply(snapshot, wire) == preview


@pytest.mark.parametrize("conflicts, transport_failure, expected_puts, written", [
    (0, False, 1, True), (2, False, 3, True), (3, False, 3, False), (0, True, 1, False),
])
def test_recap_drops_invalid_ops_retries_conflicts_and_delivers_read_only_after_write_failure(
        tmp_path, monkeypatch, conflicts, transport_failure, expected_puts, written):
    script = Path(recap.WORKS_CLI)
    if not script.is_file():
        pytest.skip("需要本机 Hypo Works agenda_ops.py")
    monkeypatch.syspath_prepend(str(script.parent.parent))
    store_type = runpy.run_path(str(script.parent.parent / "server.py"))["Store"]
    store = store_type(tmp_path / "upstream.sqlite3", make_plan())
    posts = []
    reads = []

    def handle(request):
        if request.method == "GET":
            snapshot = store.read()
            reads.append(snapshot["revision"])
            return httpx.Response(200, json={**snapshot, "csrf": "fixture"})
        assert request.url.path == "/api/changes"
        payload = json.loads(request.content)
        posts.append(payload)
        if transport_failure:
            raise httpx.ReadTimeout("synthetic lost connection")
        if len(posts) <= conflicts:
            current = store.read()
            task_change = next(change for change in payload["changes"] if change["path"] == ["tasks", "t", "$state"])
            concurrent = {**task_change["before"]["value"],
                          "completedBy": "user" if len(posts) % 2 else None}
            change = {**task_change, "after": {"exists": True, "value": concurrent}}
            store.changes({"opId": f"concurrent-{len(posts)}", "baseRevision": current["revision"], "changes": [change]})
        return httpx.Response(200, json=store.changes(payload))

    db = tmp_path / "core.db"
    write_messages(db)
    proposals = parse(dict(action="subtask", ref="task:t", text="执行结果" * 200),
                      dict(action="done", ref="task:t"))
    notifier = Mock(deliver=AsyncMock(return_value=DeliveryResult(True, True)))
    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        works = recap.Works(recap.WORKS_URL, http)
        assert recap.run_tick(day=DAY, works=works, db_path=db, state_path=tmp_path / "state.json",
                              notifier=notifier, organize=lambda *args: proposals)
    assert len(posts) == expected_puts and len(reads) == expected_puts
    assert len({post["opId"] for post in posts}) == expected_puts
    assert all(post["baseRevision"] == revision for post, revision in zip(posts, reads))
    assert store.read()["data"]["tasks"][0]["done"] is written
    text = notifier.deliver.await_args.kwargs["plain_text"]
    assert "外部组会" in text and "补记未通过校验" in text
    if transport_failure:
        assert "补记写入未确认" in text
    if conflicts == 3:
        assert "重读重试 2 次后仍未确认" in text


def test_summary_has_grouped_events_and_subtasks_and_omits_empty_projects():
    plan = make_plan()
    plan["events"].append(dict(id="ignored", title="已跳过", date=DAY, project="q", done=True, skip=True))
    assert recap.render_summary(plan, DAY) == (
        f"今日完成汇总 · {DAY}\n\n实验\n• 持续实验（已完成子项）\n  ◦ 上传数据\n• 外部组会"
    )
    for event in plan["events"]:
        event["done"] = False
    plan["subtasks"]["uploaded"]["done"] = False
    assert recap.render_summary(plan, DAY) == ""


def test_dry_run_silent_and_delivery_retry_is_idempotent(tmp_path, monkeypatch, capsys):
    data = make_plan()
    db = tmp_path / "core.db"
    write_messages(db)
    state = tmp_path / "recap.json"
    works = Mock()
    works.read.return_value = dict(data=data, revision=12)
    works.prepare.return_value = (data, None)
    organize = Mock(return_value=[])
    notifier = Mock(deliver=AsyncMock(side_effect=[DeliveryResult(True, False), DeliveryResult(True, True)]))
    notifier.saved_message = AsyncMock(side_effect=lambda key: notifier.deliver.await_args.kwargs)
    args = dict(day=DAY, works=works, db_path=db, state_path=state, notifier=notifier, organize=organize)
    data["events"][0]["done"] = False
    data["subtasks"]["uploaded"]["done"] = False

    assert recap.run_tick(**args, dry_run=True)
    assert not state.exists() and not state.with_suffix(".json.lock").exists()
    assert json.loads(capsys.readouterr().out)["has_summary"] is False
    assert recap.run_tick(**args)
    notifier.deliver.assert_not_awaited()
    works.apply.assert_not_called()

    data["events"][0]["done"] = True
    works.prepare.return_value = (data, {"test": "wire"})
    works.apply.return_value = data
    monkeypatch.setenv("HYPO_WORKS_RECAP_TOPIC", "projects")
    assert not recap.run_tick(**args)
    works.apply.assert_called_once_with(works.read.return_value, {"test": "wire"})
    pending = json.loads(state.read_text())[DAY]
    assert pending["sent"] is False and "text" not in pending
    monkeypatch.setenv("HYPO_WORKS_RECAP_TOPIC", "schedule")
    assert recap.run_tick(**args)
    assert recap.run_tick(**args)
    assert json.loads(state.read_text())[DAY]["sent"]
    notifier.saved_message.assert_awaited_once_with(pending["dedup_key"])
    first, second = (call.kwargs for call in notifier.deliver.await_args_list)
    assert first == second
    assert (first["topic"], first["severity"]) == ("projects", "info")
    assert first["dedup_key"].startswith(f"works-recap:{DAY}:")
    assert works.read.call_count == 4
    monkeypatch.setenv("HYPO_WORKS_RECAP_TOPIC", "projects")
    data["events"][0]["title"] = "更新后的标题"
    notifier.deliver.side_effect = None
    notifier.deliver.return_value = DeliveryResult(True, True)
    assert recap.run_tick(**args)
    assert notifier.deliver.await_args.kwargs["dedup_key"] != first["dedup_key"]
    assert "更新后的标题" in notifier.deliver.await_args.kwargs["plain_text"]
    works.apply.assert_called_once()


def test_recap_keeps_date_on_read_timeout(tmp_path, caplog):
    state = tmp_path / "recap.json"
    works = Mock()
    works.read.side_effect = httpx.ReadTimeout("private response")
    with pytest.raises(httpx.ReadTimeout):
        recap.run_tick(day=DAY, works=works, db_path=tmp_path / "core.db", state_path=state)
    assert json.loads(state.read_text())[DAY] == {"sent": False}
    assert "stage=read_state" in caplog.text and "ReadTimeout" in caplog.text
    assert "private response" not in caplog.text


def test_ops_model_file_precedence_and_safe_error(tmp_path, monkeypatch):
    from hypo_agent.ops_notify import _llm
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "key").write_text("fixture-file\n")
    monkeypatch.setenv(_llm.CHAT_KEY_FILE_ENV, "~/key")
    monkeypatch.setenv(_llm.CHAT_KEY_ENV, "fixture-direct")
    monkeypatch.setenv(_llm.CHAT_KEY_NAME_ENV, "FIXTURE_KEY")
    monkeypatch.setenv("FIXTURE_KEY", "fixture-env")
    assert _llm._resolve_api_key() == "fixture-direct"
    monkeypatch.delenv(_llm.CHAT_KEY_ENV)
    assert _llm._resolve_api_key() == "fixture-file"
    monkeypatch.setenv(_llm.CHAT_BASE_ENV, "https://user:fixture-secret@fixture.invalid/v1")
    monkeypatch.setenv(_llm.CHAT_MODEL_ENV, "unit/model")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(401))) as http:
        with pytest.raises(_llm.ModelCallError) as info:
            _llm.chat_json(http, "", {})
    error = str(info.value)
    assert all(field in error for field in ("route=fixture.invalid", "model=unit/model", "http_status=401", "elapsed_ms="))
    assert "fixture-secret" not in error and "fixture-file" not in error
