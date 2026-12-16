"""Boundary regressions referenced by PITFALLS.md."""

import codecs
from io import BytesIO
import json
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest
import yaml

from hypo_agent.config.models import JudgeRouteConfig, JudgesConfig, Question
from hypo_agent.judge.decisions import build_request
from hypo_agent.judge.inputs import BatchJudgeContext, TEXT_CHARS, MessageContext, build_batch_questions
from hypo_agent.schema import FileRef, Label, PlaceCard, ToolInvocation, new_id
from hypo_agent.switchboard.tests.helpers import accept, pump


async def invoke(ctx, delivery, name, arguments):
    return await ctx.tools.invoke(delivery.node_id, ToolInvocation(
        dlv_id=delivery.id, tool_call_id=name, name=name, arguments=arguments,
    ))


def register_file(ctx, delivery, name, mime, content, label, *, location="registered"):
    root = ctx.store.path / "files"
    relative = name
    if location == "registered":
        (root / name).write_bytes(content)
    else:
        outside = root.parent / name
        outside.write_bytes(content)
        if location == "symlink":
            (root / name).symlink_to(outside)
        else:
            relative = str(outside) if location == "absolute" else f"../{name}"
    ref = FileRef(id=new_id("fil"), path=relative, name=name, mime=mime,
                  size=len(content), origin=delivery.id, labels=[label])
    ctx.store.files.put(ref)
    return ref


def truncated_xlsx():
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", "<worksheet/>")
    # Strip the end-of-central-directory record while leaving a real ZIP signature.
    return buffer.getvalue()[:-22]


CSV_TEXT = "甲,,丙,\n,乙,,尾\n"


@pytest.mark.parametrize("name,mime,content,location,status,text", [
    pytest.param("cells.csv", "text/csv", CSV_TEXT.replace("\n", "\r\n").encode(),
                 "registered", "ok", CSV_TEXT, id="utf8-crlf-empty-columns"),
    pytest.param("cells.csv", "text/csv", codecs.BOM_UTF8 + CSV_TEXT.encode(),
                 "registered", "ok", CSV_TEXT, id="bom-empty-columns"),
    pytest.param("cells.csv", "text/csv", b"valid,,prefix\n\xff", "registered", "unreadable", "",
                 id="invalid-utf8-with-valid-prefix"),
    pytest.param("cells.csv", "text/csv", CSV_TEXT.encode(), "parent", "unreadable", "", id="parent-path"),
    pytest.param("cells.csv", "text/csv", CSV_TEXT.encode(), "absolute", "unreadable", "", id="absolute-path"),
    pytest.param("cells.csv", "text/csv", CSV_TEXT.encode(), "symlink", "unreadable", "", id="symlink-path"),
    pytest.param("cells.xlsx", "application/octet-stream", truncated_xlsx(), "registered", "unreadable", "",
                 id="truncated-office-container"),
    pytest.param("photo.gif", "image/gif", b"GIF89a\x01\x00\x01", "registered", "unreadable", "",
                 id="truncated-image-header"),
    pytest.param("sound.ogg", "audio/ogg", b"OggS\x00", "registered", "metadata_only", "",
                 id="audio-remains-metadata-only"),
])
async def test_registered_attachment_preview_boundaries(ctx, active_delivery, name, mime, content,
                                                        location, status, text):
    node, delivery = active_delivery
    label = Label(info_class="money", node_id=node.id)
    ref = register_file(ctx, delivery, name, mime, content, label, location=location)
    item = (await invoke(ctx, delivery, "archive.read", {"id": ref.id}))["item"]
    assert item["labels"] == [label.model_dump()]
    assert item["data"] == {"file_id": ref.id, "name": name, "mime": mime, "size": len(content),
                            "preview_status": status, "text": text, "truncated": False}


@pytest.mark.parametrize("contact,marker", [
    pytest.param("wxid_fixture_account", "[账号]", id="wechat"),
    pytest.param("+86 139-0000-0123", "[手机号]", id="mobile-with-country-code-and-separators"),
    pytest.param("boundary@example.invalid", "[邮箱]", id="email"),
])
def test_judge_wire_redacts_contacts_before_budget_fitting(contact, marker):
    start, end = "保留开头", "请在 12月20日 17:00 前回复确认"
    filler = "\n".join("甲" * 60 for _ in range(TEXT_CHARS // 30))
    raw = start + " " + contact + "\n" + filler + "\n" + end + " " + contact
    assert len(raw) > TEXT_CHARS

    cfg = JudgesConfig(categories={}, questions={"matter": Question(text="主题", options=["chat", "task"])},
                       apply_question_rules=True, context_fields=[])
    message = MessageContext(raw, sender_is_owner=True)
    plan = build_batch_questions(BatchJudgeContext(raw, (message,), bound=True), cfg)
    _, body = build_request(plan.matter.ids, plan.matter.inputs, cfg)
    wire_text = json.loads(json.loads(body)["input"])["text"]
    assert len(wire_text) <= TEXT_CHARS
    assert wire_text.startswith(start) and end in wire_text
    assert f"[已截断，原文 {len(raw.replace(contact, marker))} 字" in wire_text
    assert wire_text.count(marker) == 2 and contact not in wire_text
    assert message.text == raw


@pytest.mark.parametrize("case,decision,status", [
    pytest.param("private-text", "ask_owner", "waiting_ask", id="inline-private-value"),
    pytest.param("private-file", "ask_owner", "waiting_ask", id="private-value-in-file"),
    pytest.param("restricted-read", "block", "blocked", id="restricted-archive-read-then-reply"),
    pytest.param("reply", "allow", "sent", id="group-reply-discusses-password-without-value"),
    pytest.param("sticker", "allow", "sent", id="authorized-group-sticker"),
    pytest.param("chime-in", "allow", "sent", id="routed-group-chime-in"),
])
async def test_gate_blocks_leaks_and_preserves_legitimate_group_egress(ctx, active_delivery, adapter_mock,
                                                                      monkeypatch, tmp_path, case, decision, status):
    gate = ctx.config.current.gate
    gate.enforce_label_levels = gate.block_external_secrets = True
    gate.dry_run = False

    group = "sim_wechat:sample@chatroom" if case == "sticker" else "sim_qq:project-group"
    place = ctx.store.places.get(group) or PlaceCard(place_key=group, title="测试群", kind="group")
    place.speak_policy = "authorized"
    place.chime_in = case == "chime-in"
    ctx.store.places.put(place)

    if case == "chime-in":
        def submit_to_test_worker(item):
            item.status = "submitted"
            ctx.store.deliveries.put(item)
            return item

        deliver = AsyncMock(side_effect=submit_to_test_worker)
        monkeypatch.setattr(ctx.runtime, "deliver", deliver)
        fixture = tmp_path / "judge.yaml"
        fixture.write_text(yaml.safe_dump({"rules": [{"question": "chime_in", "keywords": ["设计取舍"],
                                                   "choice": "help_or_fix", "confidence": .9}]}), encoding="utf-8")
        ctx.config.current.judges.fixture = str(fixture)
        ctx.config.current.judges.apply_question_rules = True
        batch = await pump(ctx, await accept(ctx, text="聊聊设计取舍", account="owner-qq"))
        assert batch.tags.route.reason_code == "group_chime_in"
        delivery, = ctx.store.deliveries.list(trace_id=batch.id)
        assert delivery.reply_place == group and delivery.tags.chime_in == "help_or_fix"
        deliver.assert_awaited_once()
    else:
        node, delivery = active_delivery
        node.base_labels = [Label(info_class="chitchat")]
        ctx.store.nodes.put(node)
        delivery.reply_place = group
        ctx.store.deliveries.put(delivery)

    # Generated fixture value. It has the shape of an assignment and has no external account.
    private_text = "解压密码：" + "unit" + "-fixture!"
    content = [{"type": "text", "text": "登录失败时先检查密码设置。"}]
    if case == "private-text":
        content = [{"type": "text", "text": private_text}]
    elif case == "private-file":
        ref = register_file(ctx, delivery, "minutes.txt", "text/plain", private_text.encode(),
                            Label(info_class="chitchat"))
        content = [{"type": "file", "file_id": ref.id}]
    elif case == "restricted-read":
        secret_label = Label(info_class="money")
        ref = register_file(ctx, delivery, "summary.txt", "text/plain", "内部付款安排".encode(), secret_label)
        result = await invoke(ctx, delivery, "archive.read", {"id": ref.id})
        assert result["item"]["labels"] == [secret_label.model_dump()]
        content = [{"type": "text", "text": "付款安排已经确认。"}]
    elif case == "sticker":
        content = [{"type": "sticker", "source": {"kind": "saved", "stickerId": "fixture-sticker"}}]
    elif case == "chime-in":
        content = [{"type": "text", "text": "可以先比对这两种设计的维护成本。"}]

    result = await invoke(ctx, delivery, "outbox.send", {"target": {"place": group}, "content": content})
    sent = ctx.store.sends.require(result["snd_id"])
    assert (sent.verdict.decision, sent.status, result["status"]) == (decision, status, status)
    channel, room = group.split(":", 1)
    posts = [request for request in adapter_mock.requests
             if request.method == "POST" and request.url.path == f"/{channel}/v1/send"
             and json.loads(request.content)["place_id"] == room]
    if decision == "allow":
        post, = posts
        payload = json.loads(post.content)
        assert payload["snd_id"] == sent.id
        part, = payload["content"]
        assert {key: part[key] for key in content[0]} == content[0]
    else:
        assert posts == []
        if case == "restricted-read":
            assert sent.verdict.failed_labels == [secret_label]
        else:
            assert "assigned_password_zh" in sent.verdict.reason and sent.verdict.failed_labels == []


@pytest.mark.parametrize("change", [False, True], ids=["restore-original-version", "new-value-bumps-once"])
def test_bad_reload_recovers_without_advancing_version_twice(ctx, change):
    config = ctx.config
    initial_version = config.version
    initial = config.current
    routing = config.directory / "routing.yaml"
    original = routing.read_text(encoding="utf-8")

    routing.write_text("direct_threshold: [", encoding="utf-8")
    assert config.reload() is False
    assert config.current is config.at(initial_version) is initial and config.version == initial_version
    error = ctx.store.journal.list(trace_id="system")[-1]
    assert (error.action, error.outcome, error.config_version) == ("error", "failed", initial_version)
    assert "routing.yaml" in error.detail["error"]

    threshold = initial.routing.direct_threshold
    if change:
        threshold /= 2
        original = yaml.safe_dump({**yaml.safe_load(original), "direct_threshold": threshold})
    routing.write_text(original, encoding="utf-8")
    assert config.reload() is True
    version = initial_version + int(change)
    assert config.version == version and config.current.routing.direct_threshold == threshold
    assert config.at(initial_version) is initial
    recovered = ctx.store.journal.list(trace_id="system")[-1]
    assert (recovered.action, recovered.outcome, recovered.config_version) == ("config_change", "ok", version)
    assert recovered.detail == ({"version": version} if change else {"version": version, "recovered": True})

    assert config.reload() is True
    assert ctx.store.journal.list(trace_id="system")[-1].id == recovered.id
    assert config.version == version
    versions = ctx.store.db.execute("SELECT version FROM config_versions ORDER BY version").fetchall()
    assert [row[0] for row in versions] == list(range(1, version + 1))


def judge_output(choice):
    return json.dumps({"answers": [{"name": "approval", "choice": choice, "confidence": .8}]})


def chat_reply(content):
    return {"choices": [{"message": {"content": content}}]}


@pytest.mark.parametrize("reply,uses_recovery", [
    pytest.param(chat_reply(f"<think>{judge_output('no')}</think>\n{judge_output('yes')}"), False, id="think-decoy"),
    pytest.param(chat_reply(f"```json\n{judge_output('yes')}\n```"), False, id="markdown-fence"),
    pytest.param(chat_reply(f'根据{{"note":"context"}}，判断如下\n{judge_output("yes")}'), False, id="explanation-prefix"),
    pytest.param(chat_reply(judge_output("yes")[:-2]), True, id="truncated-outer-json"),
    pytest.param({"usage": {"prompt_tokens": 12}}, True, id="response-has-no-choices"),
])
async def test_judge_chat_fallback_handles_wrappers_or_moves_to_next_route(ctx, monkeypatch, reply, uses_recovery):
    key_env = "HYPO_FIXTURE_PITFALLS_JUDGE"
    monkeypatch.setenv(key_env, "mock-transport-only")
    ctx.config.current.judges = JudgesConfig(
        implementation="decisions", endpoint="https://judge.invalid/primary", model="fixture-model",
        api_key_env=key_env, categories={}, questions={"approval": Question(text="明确批准？", options=[])},
        fallbacks=[JudgeRouteConfig(name=name, implementation="openai_chat", model="fixture-model",
                                    endpoint=f"https://judge.invalid/{name}", api_key_env=key_env)
                   for name in ("backup", "recovery")],
    )
    routes = []

    def handler(request):
        route = request.url.path.lstrip("/")
        routes.append(route)
        if route == "primary":
            return httpx.Response(503)
        assert route in {"backup", "recovery"}
        wire = json.loads(json.loads(request.content)["messages"][-1]["content"])
        assert wire["questions"] == [{"type": "noul", "name": "approval", "instructions": "明确批准？"}]
        return httpx.Response(200, json=reply if route == "backup" else chat_reply(judge_output("no")))

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = await ctx.judge.judge("approval", {"text": "这是测试", "_noul_questions": ["approval"]})
    expected_route, expected_choice = ("recovery", "no") if uses_recovery else ("backup", "yes")
    assert routes == (["primary", "backup", "recovery"] if uses_recovery else ["primary", "backup"])
    assert (result.model, result.choice, result.confidence) == (f"{expected_route}:fixture-model", expected_choice, .8)
    other_choice = "yes" if uses_recovery else "no"
    assert {score.option: score.p for score in result.scores} == pytest.approx({expected_choice: .8, other_choice: .2})
