import pytest
from unittest.mock import AsyncMock
from hypo_agent.schema import *
from hypo_agent.gate.tests.test_policy import make_send


@pytest.mark.asyncio
async def test_notification_routes_primary_then_fallbacks(sent):
    request = await sent.gate.notify_owner("info", "一条信息", topic="项目")
    cfg = sent.config.current.notify
    expected = [f"{r.channel_id}:{r.place_id}" for r in [cfg.info, *cfg.fallbacks]]
    assert sent.gate.resolve_target(request) == list(dict.fromkeys(expected))
    assert request.kind == "notify_owner" and request.from_node == "core" and not request.dlv_id
    owner = request.model_copy(update={"target": PersonTarget(person_id=sent.owner().id)})
    assert sent.gate.resolve_target(owner) == sent.gate.resolve_target(request)
    place = request.model_copy(update={"target": PlaceTarget(place="console:owner")})
    assert sent.gate.resolve_target(place) == ["console:owner"]


@pytest.mark.asyncio
async def test_digest_groups_items_and_nightly_asks_into_one_message(sent):
    sent.outbound.send = AsyncMock(wraps=sent.outbound.send)
    first = await sent.gate.notify_owner("nightly", "记录一", topic="想法")
    second = await sent.gate.notify_owner("nightly", "记录二", topic="想法")
    await sent.gate.notify_owner("nightly", "项目资料", topic="项目")
    args = AskOwnerArgs(question="归到项目吗？", urgency="nightly", context=AskContext(
        who="助手", where="想法群", quote="一条想法", guess="等待归类"), options=["是", "否"])
    ask = await sent.gate.ask("system", "core", args)
    assert sent.outbound.send.await_count == 0
    result = await sent.gate.flush_digest("system")
    assert result.status == "sent" and sent.outbound.send.await_count == 1
    text = result.content[0].text
    assert text.splitlines().count("想法") == 1 and "记录一" in text and "记录二" in text
    assert "项目资料" in text and f"[#{ask.code}] 归到项目吗？" in text
    assert all(item.sent_at for item in sent.store.digest.list())
    assert sent.store.sends.require(first.id).status == "sent"
    assert sent.store.sends.require(second.id).status == "sent"
    assert await sent.gate.flush_digest("system") is None
    assert sent.store.asks.require(ask.id).status == "open"


@pytest.mark.asyncio
async def test_failed_digest_keeps_deferred_items_for_retry(sent):
    pending = await sent.gate.notify_owner("nightly", "记录", topic="项目")
    async def fail(request):
        request.status = "failed"
        return sent.store.sends.put(request)
    good_send = sent.outbound.send
    sent.outbound.send = fail
    failed = await sent.gate.flush_digest("system")
    assert failed.status == "failed"
    assert sent.store.sends.require(pending.id).status == "deferred"
    assert sent.store.digest.require(pending.id).sent_at is None
    sent.outbound.send = good_send
    done = await sent.gate.flush_digest("system")
    assert done.id == failed.id and done.status == "sent"
    assert sent.store.sends.require(pending.id).status == "sent"


@pytest.mark.asyncio
@pytest.mark.parametrize("setting,value", [("dry_run", True),
    ("dry_run_channels", ["sim_qq"]), ("dry_run_places", ["sim_qq:project-group"])])
async def test_send_dry_run_global_channel_and_place(sent, make_send, setting, value):
    setattr(sent.config.current.gate, setting, value)
    sent.outbound.send = AsyncMock(side_effect=AssertionError("演习不得调用发送器"))
    result = await sent.gate.submit(make_send(["project_file"]))
    assert result.status == "dry_run" and result.verdict.decision == "allow"
    assert any(e.module == "E5" for e in sent.store.journal.list())
    sent.outbound.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_digest_dry_run_does_not_mark_real_sent(sent):
    sent.config.current.gate.dry_run = True
    pending = await sent.gate.notify_owner("nightly", "记录", topic="项目")
    sent.outbound.send = AsyncMock(side_effect=AssertionError("演习不得发送"))
    assert (await sent.gate.flush_digest("system")).status == "dry_run"
    assert sent.store.sends.require(pending.id).status == "dry_run"
    sent.outbound.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_completed_nightly_asks_are_not_sent_as_stale_prompts(sent):
    args = AskOwnerArgs(question="归类？", urgency="nightly", context=AskContext(
        who="助手", where="想法群", quote="想法", guess="需确认"), options=["是", "否"])
    ask = await sent.gate.ask("system", "core", args)
    await sent.gate.answer(ask.id, "是", None, "console")
    assert await sent.gate.flush_digest("system") is None


@pytest.mark.asyncio
async def test_core_event_handlers_are_registered(sent):
    assert set(sent.core_handlers) >= {"ask_expire", "digest"}
    pending = await sent.gate.notify_owner("nightly", "一条记录")
    event = Event(id=new_id("evt"), kind="timer", dedup_key="digest:test", occurred_at=sent.now(),
        received_at=sent.now(), content=[], mentions_assistant=False, bat_id="system", payload={"type": "digest"})
    result = await sent.core_handlers["digest"](event)
    assert result.status == "sent" and sent.store.sends.require(pending.id).status == "sent"


@pytest.mark.asyncio
async def test_unknown_digest_is_not_reincluded_when_new_items_arrive(sent):
    first = await sent.gate.notify_owner("nightly", "第一次记录", topic="项目")
    good_send = sent.outbound.send
    async def unknown(request):
        request.status = "unknown"
        return sent.store.sends.put(request)
    sent.outbound.send = unknown
    unresolved = await sent.gate.flush_digest("system")
    assert unresolved.status == "unknown"
    second = await sent.gate.notify_owner("nightly", "第二次记录", topic="项目")
    sent.outbound.send = good_send
    result = await sent.gate.flush_digest("system")
    assert "第二次记录" in result.content[0].text and "第一次记录" not in result.content[0].text
    assert sent.store.sends.require(first.id).status == "deferred"
    assert sent.store.sends.require(second.id).status == "sent"
    # 发送器查询后确认首条汇总已发，出口只补记结果，不再调用发送器。
    unresolved.status = "sent"
    sent.store.sends.put(unresolved)
    sent.outbound.send = AsyncMock(side_effect=AssertionError("不得重发已确认的汇总"))
    assert await sent.gate.flush_digest("system") is None
    assert sent.store.sends.require(first.id).status == "sent"


@pytest.mark.asyncio
async def test_digest_includes_real_attachments_not_only_text(sent):
    file = FileRef(id=new_id("fil"), path="files/sample.txt", name="项目说明", mime="text/plain", size=1,
        labels=[Label(info_class="project_file")], origin="test")
    sent.store.files.put(file)
    request = SendRequest(id=new_id("snd"), trace_id="system", from_node="core", kind="file",
        target=OwnerTarget(owner_tier="nightly", topic="项目"),
        content=[SendContent(type="file", file_id=file.id)], content_hash="file")
    await sent.gate.submit(request)
    aggregate = await sent.gate.flush_digest("system")
    assert file.name in aggregate.content[0].text
    assert any(label.info_class == "project_file" for label in aggregate.labels)
    assert any(part.file_id == file.id for part in aggregate.content if part.type == "file")
    assert sent.store.sends.require(request.id).status == "sent"


@pytest.mark.asyncio
async def test_due_but_not_yet_expired_nightly_prompt_is_not_in_digest(sent):
    args = AskOwnerArgs(question="过时的请示", urgency="nightly", context=AskContext(
        who="助手", where="群", quote="原话", guess="需确认"), options=["是", "否"])
    await sent.gate.ask("system", "core", args)
    sent.clock_offset_s += sent.config.current.gate.ask_ttl_s + 1
    assert await sent.gate.flush_digest("system") is None


@pytest.mark.asyncio
async def test_notify_routes_info_and_nightly_to_console_and_important_to_channel(ctx, tmp_path):
    import shutil
    import httpx
    import yaml
    from hypo_agent.config.loader import load

    cfg_dir = tmp_path / "cfg"
    shutil.copytree(ctx.config.directory, cfg_dir)
    notify_yaml = yaml.safe_load((cfg_dir / "notify.yaml").read_text())
    notify_yaml["nightly"] = {"channel_id": "console", "place_id": "owner"}
    notify_yaml["info"] = {"channel_id": "console", "place_id": "owner"}
    notify_yaml["fallbacks"] = [{"channel_id": "console", "place_id": "owner"}]
    (cfg_dir / "notify.yaml").write_text(yaml.safe_dump(notify_yaml, allow_unicode=True, sort_keys=False))
    loaded = load(cfg_dir)
    assert loaded.notify.info.channel_id == "console"

    await ctx.http.aclose()
    adapter_calls = []

    def handler(req):
        adapter_calls.append((req.method, str(req.url)))
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.url.path.endswith("/v1/send"):
            return httpx.Response(200, json={"channel_message_id": "ext-1"})
        raise AssertionError(f"unexpected adapter call: {req.method} {req.url}")

    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ctx.config.current = loaded

    info = await ctx.gate.notify_owner("info", "普通进度通知", topic="进展")
    assert info.status == "sent"
    assert ctx.store.get_send_route(info.id) == "console:owner"
    assert adapter_calls == []

    await ctx.gate.notify_owner("nightly", "晚间汇总记录", topic="汇总")
    aggregate = await ctx.gate.flush_digest("system")
    assert aggregate.status == "sent"
    assert ctx.store.get_send_route(aggregate.id) == "console:owner"
    assert adapter_calls == []

    important = await ctx.gate.notify_owner("important", "重要秘书汇报", topic="故障")
    assert important.status == "sent"
    assert not ctx.store.get_send_route(important.id).startswith("console:")
    assert any("/v1/send" in url for method, url in adapter_calls if method == "POST")
@pytest.mark.parametrize(("kind", "channel", "assistant"), [
    ("group", "sim_wechat_owner", True),
    ("direct", "sim_wechat", False),
])
async def test_assistant_addressed_messages_require_explicit_owner_quote(ctx, kind, channel, assistant):
    from hypo_agent.followup.tests.test_followup import say

    seen_from = "assistant" if channel == "sim_wechat" else "owner"
    fields = {"place": "reply-test", "kind": kind, "channel": channel, "seen_from": seen_from}
    question = await say(ctx, account="fixture-peer", assistant=assistant, **fields)
    ctx.clock_offset_s += 1
    await say(ctx, account="owner-wx", text="哈哈，好", **fields)
    assert ctx.inbox.first_owner_reply(question.id, False) is None
    ctx.clock_offset_s += 1
    quoted = await say(ctx, account="owner-wx", reply_to=question.id, text="我来处理", **fields)
    assert ctx.inbox.first_owner_reply(question.id, False).id == quoted.id
