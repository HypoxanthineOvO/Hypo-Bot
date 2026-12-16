import hashlib
from unittest.mock import AsyncMock

import pytest

from hypo_agent.schema import (AgentError, Capability, Event, FileRef, Place, Sender,
                               ToolInvocation, Transport, new_id)


@pytest.fixture
def mail(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    delivery.events = [Event(id=new_id("evt"), kind="message", dedup_key="console:mail",
        channel_id="console", place=Place(id="owner", kind="direct", title="本人"),
        sender=Sender(account="console-owner", display_name="本人"), bat_id=delivery.trace_id,
        occurred_at=ctx.now(), received_at=ctx.now())]
    ctx.store.deliveries.put(delivery)
    cap = Capability(id="mail.send", title="发邮件", description="发邮件", input_schema={}, output_schema={},
                     effect="write", gate="free", transport=Transport(type="fixture"))
    ctx.config.current.capabilities.capabilities.append(cap)
    ctx.config.current.gate.dry_run = False
    submit = AsyncMock(return_value={"status": "preview", "dry_run": True})
    monkeypatch.setattr(ctx.capability.transport, "call", submit)
    return node, delivery, submit


async def invoke(ctx, mail, **args):
    node, delivery, _ = mail
    params = {"subject": "新进展", "body": "正文", "to": ["a@example.test"], **args}
    return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="mail", name="capability.call",
                                  arguments={"capability_id": "mail.send", "args": params}))


@pytest.mark.parametrize("mode", ["global", "place", "parameter"])
async def test_dry_run_generates_preview_and_pins_attachments(ctx, mail, mode, tmp_path):
    node, delivery, submit = mail
    ctx.config.current.gate.dry_run = mode == "global"
    if mode == "place":
        ctx.config.current.gate.dry_run_places = ["console:owner"]
    local = tmp_path / "文件.txt"
    local.write_text("会议")
    root = ctx.store.path / "files"
    (root / "file").write_bytes(b"abc")
    ctx.store.files.put(FileRef(id="fil_example", path="file", name="a.txt", size=3, mime="text/plain",
                                origin=delivery.id))
    params = dict(dry_run=mode == "parameter", attachments=[{"local_path": str(local)}, {"file_id": "fil_example"}])
    result = await invoke(ctx, mail, **params)
    assert await invoke(ctx, mail, **params) == result
    assert result["data"]["status"] == "preview"
    submit.assert_awaited_once()
    args = submit.await_args.args[-1]
    assert args["dry_run"] is True and str(local) not in str(args)
    first, second = args["attachments"]
    assert (root / first["path"]).read_text() == "会议" and first["size"] == 6
    assert second["sha256"] == hashlib.sha256(b"abc").hexdigest()


@pytest.mark.parametrize("source", ["group", "stranger", "note", "lane"])
async def test_non_owner_cannot_send(ctx, mail, source):
    node, delivery, submit = mail
    if source == "group":
        delivery.events[0].place.kind = "group"
    elif source == "stranger":
        delivery.events[0].channel_id = "wechat"
    elif source == "note":
        delivery.expect = "note"
    else:
        node = node.model_copy(update={"id": "nd_director_lane_other"})
        ctx.store.nodes.put(node)
        delivery.node_id = node.id
    ctx.store.deliveries.put(delivery)
    with pytest.raises(AgentError) as exc:
        await invoke(ctx, (node, delivery, submit))
    assert exc.value.error.code == "forbidden"
    submit.assert_not_awaited()


@pytest.mark.parametrize("source", ["subject", "body", "html", "name", "text", "path"])
async def test_hard_credentials_and_raw_paths_blocked(ctx, mail, tmp_path, source):
    marker = "-----BEGIN PRIVATE KEY-----"
    if source == "path":
        params = {"attachments": [{"path": "../not-allowed"}]}
    elif source in ("text", "name"):
        local = tmp_path / (marker if source == "name" else "report.txt")
        local.write_text(marker if source == "text" else "普通正文")
        params = {"attachments": [{"local_path": str(local)}]}
    else:
        params = {source: marker}
    with pytest.raises(AgentError) as exc:
        await invoke(ctx, mail, **params)
    assert exc.value.error.code == ("invalid_request" if source == "path" else "forbidden")
    mail[-1].assert_not_awaited()


async def test_same_delivery_cannot_resubmit_unknown_under_another_id(ctx, mail):
    node, delivery, submit = mail
    submit.return_value = {"status": "unknown"}
    assert (await invoke(ctx, mail))["data"]["status"] == "unknown"
    arguments = dict(capability_id="mail.send", args={"subject": "新进展", "body": "正文", "to": ["a@example.test"]})
    with pytest.raises(AgentError, match="禁止重复发送"):
        await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="retry",
                                                      name="capability.call", arguments=arguments))
    submit.assert_awaited_once()


async def test_download_file_id_to_dry_run_with_real_core_and_adapter(ctx, mail, tmp_path, monkeypatch):
    import httpx
    from adapters import mail_send
    from adapters.readonly_real.config import Settings
    from adapters.readonly_real.service import make_app

    node, delivery, _ = mail
    settings = Settings(
        mail_origin="http://127.0.0.1:6195",
        mail_send={"accounts": [{"id": "work_mail", "host": "smtp.example.test", "port": 465, "tls": "ssl",
                                 "alias": "mail-work", "from_address": "owner@example.test"}]},
        mail_archive_db_path=None,
        mail_cache_dir=str(tmp_path / "cache"), mail_files_dir=str(ctx.store.path / "files"),
    )
    cache = tmp_path / "cache" / "mail_parent" / "part"
    cache.parent.mkdir(mode=0o700, parents=True)
    cache.write_text("文件内容")
    cache.chmod(0o600)

    def fake(origin, route, **options):
        if route.endswith("/attachments"):
            return {"attachments": [dict(filename="讲义.txt", content_type="text/plain", part_index=1,
                                         size=cache.stat().st_size)]}
        assert route.endswith("/1/download")
        return {"path": str(cache)}

    monkeypatch.setattr("adapters.readonly_real.mail.mail_request", fake)
    monkeypatch.setattr(mail_send, "_session", lambda *a, **kw: pytest.fail("preview attempted SMTP"))
    app = make_app(settings, tmp_path / "adapter.db")
    transport = Transport(type="http", endpoint="http://readonly-real")
    ctx.capability.capability("mail.send").transport = transport
    ctx.config.current.capabilities.capabilities.append(Capability(
        id="mail.download_attachment", title="下载附件", description="下载附件", input_schema={}, output_schema={},
        effect="read", transport=transport))
    ctx.config.current.gate.dry_run = True
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
        monkeypatch.setattr(ctx.capability.transports["http"], "http", http)
        result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="download",
            name="capability.call", arguments={"capability_id": "mail.download_attachment",
                                             "args": {"mail_id": "mail_parent", "part_index": 1}}))
        ref, = result["data"]["files"]
        assert ref["id"].startswith("fil_") and str(cache) not in str(ref)
        preview = await invoke(ctx, mail, attachments=[{"file_id": ref["id"]}], dry_run=False)
        assert preview["data"]["status"] == "preview"
        assert preview["data"]["attachments"][0]["name"] == "讲义.txt"


async def test_mail_send_audit_intent_and_detail_never_persist_bcc_or_secrets(ctx, mail):
    node, delivery, _ = mail
    secret = "-----BEGIN PRIVATE KEY-----"
    with pytest.raises(AgentError):
        await ctx.tools.invoke(node.id, ToolInvocation(
            dlv_id=delivery.id, tool_call_id="blocked_mail", name="capability.call",
            arguments={"capability_id": "mail.send", "args": {
                "to": ["a@example.test"], "bcc": ["secret-bcc@example.test"],
                "subject": f"主题 {secret}", "body": f"正文 {secret}", "html": f"<p>{secret}</p>",
            }}))
    await ctx.tools.invoke(node.id, ToolInvocation(
        dlv_id=delivery.id, tool_call_id="ok_mail", name="capability.call",
        arguments={"capability_id": "mail.send", "args": {
            "to": ["a@example.test"], "bcc": ["hidden-bcc@example.test"],
            "subject": "正常汇报", "body": "内部正文内容", "html": "<p>内部HTML</p>", "dry_run": True,
        }}))
    journal_dump = "\n".join(str(row[0]) for row in ctx.store.db.execute("SELECT data FROM journal").fetchall())
    intent_dump = "\n".join(str(row[0]) for row in ctx.store.db.execute(
        "SELECT value FROM meta WHERE key LIKE 'tool_intent:%'").fetchall())
    for forbidden in ("secret-bcc@example.test", "hidden-bcc@example.test", secret, "内部正文内容", "内部HTML"):
        assert forbidden not in journal_dump
        assert forbidden not in intent_dump


def test_mail_capability_read_timeouts_configured():
    from hypo_agent.capability.transports import _CAPABILITY_READ_TIMEOUTS
    for cap_id in ("mail.sync", "mail.search", "mail.download_attachment", "mail.send"):
        assert _CAPABILITY_READ_TIMEOUTS[cap_id] >= 120.0


async def test_mail_send_staged_attachments_pass_strict_user_facing_schema(ctx, mail, tmp_path):
    node, delivery, submit = mail
    cap = ctx.capability.capability("mail.send")
    cap.input_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["body"],
        "properties": {
            "account": {"anyOf": [{"type": "string", "minLength": 1, "maxLength": 80}, {"type": "null"}]},
            "to": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}]},
            "cc": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}]},
            "bcc": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}]},
            "subject": {"type": "string", "maxLength": 998},
            "body": {"type": "string", "minLength": 1},
            "html": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "reply_to_mail_id": {"anyOf": [{"type": "string", "minLength": 4, "maxLength": 128}, {"type": "null"}]},
            "dry_run": {"type": "boolean"},
            "attachments": {
                "type": "array",
                "maxItems": 100,
                "items": {
                    "oneOf": [
                        {"type": "object", "additionalProperties": False, "required": ["file_id"],
                         "properties": {"file_id": {"type": "string", "minLength": 1}}},
                        {"type": "object", "additionalProperties": False, "required": ["local_path"],
                         "properties": {"local_path": {"type": "string", "minLength": 1}}},
                    ],
                },
            },
        },
    }
    local = tmp_path / "memo.txt"
    local.write_text("附件正文")
    result = await invoke(ctx, mail, attachments=[{"local_path": str(local)}], dry_run=True)
    assert result["data"]["status"] == "preview"
    submit.assert_awaited_once()
    with pytest.raises(AgentError) as exc:
        await ctx.tools.invoke(node.id, ToolInvocation(
            dlv_id=delivery.id, tool_call_id="mail_bad", name="capability.call",
            arguments={"capability_id": "mail.send", "args": {
                "subject": "新进展", "body": "正文", "to": ["a@example.test"], "unexpected_field": "bad", "dry_run": True,
            }}))
    assert exc.value.error.code == "invalid_request"


async def test_owner_approval_ask_shows_bcc_and_failed_smtp_can_retry(ctx, mail):
    node, delivery, submit = mail
    cap = ctx.capability.capability("mail.send")
    cap.gate = "ask"
    res = await ctx.tools.invoke(node.id, ToolInvocation(
        dlv_id=delivery.id, tool_call_id="ask_bcc", name="capability.call",
        arguments={"capability_id": "mail.send", "args": {
            "to": ["a@example.test"], "bcc": ["audit-check@example.test"], "subject": "请示测试", "body": "正文",
        }}))
    assert res["status"] == "waiting_ask"
    ask = ctx.store.asks.require(res["ask_id"])
    assert "audit-check@example.test" in ask.context.quote

    # SMTP pre-DATA failure (result.status == "failed") must allow retry in the same delivery.
    cap.gate = "free"
    submit.return_value = {"status": "failed", "account": "work_mail", "recipient_count": 1}
    first = await ctx.tools.invoke(node.id, ToolInvocation(
        dlv_id=delivery.id, tool_call_id="smtp_fail_1", name="capability.call",
        arguments={"capability_id": "mail.send", "args": {"to": ["a@example.test"], "subject": "重试", "body": "正文"}}))
    assert first["data"]["status"] == "failed"
    submit.return_value = {"status": "accepted", "account": "work_mail", "recipient_count": 1}
    second = await ctx.tools.invoke(node.id, ToolInvocation(
        dlv_id=delivery.id, tool_call_id="smtp_fail_2", name="capability.call",
        arguments={"capability_id": "mail.send", "args": {"to": ["a@example.test"], "subject": "重试", "body": "正文"}}))
    assert second["data"]["status"] == "accepted"
