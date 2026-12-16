from base64 import b64decode
from io import BytesIO
from importlib.util import find_spec
import shutil
from zipfile import ZipFile

from fastapi import FastAPI
import httpx
import pytest

from adapters.qq import create_app as qq_app
from adapters.qq.tests.conftest import write_config as write_qq_config
from adapters.qq.tests.fake_hypo_qq import FakeState as QQState, make_app as qq_upstream, qq_message
from adapters.wechat import create_app as wechat_app
from adapters.wechat.tests.conftest import write_config
from adapters.wechat.tests.fake_hypo_wechat import FakeState, local_message, make_app
from hypo_agent.config.models import Channel
from hypo_agent.core.app import install_errors
from hypo_agent.schema import (AgentError, Delivery, FileRef, Label, NodeCard, Place,
                               RawContent, RawEvent, Sender, ToolInvocation, new_id)
from hypo_agent.tools.file_preview import MAX_CHARS, MAX_DOCX_XML


async def invoke(ctx, node, delivery, name, tool_call_id, arguments):
    return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, name=name,
        arguments=arguments, tool_call_id=tool_call_id))


async def test_wechat_event_to_registered_file_and_late_refetch(ctx, active_delivery, tmp_path):
    node, delivery = active_delivery
    ctx.config.current.gate.enforce_label_levels = True
    config_dir, wechat_config = write_config(tmp_path, "http://upstream", start_from="beginning")
    channel = Channel(id="wechat_owner", endpoint="http://adapter/wechat_owner", token="core-owner",
                      seen_from="owner", self_account="wxid_owner000000000001")
    ctx.config.current.channels.channels.append(channel)
    core = FastAPI()
    install_errors(core)
    ctx.inbox.register(core)
    upstream = FakeState()
    app = wechat_app(config_dir=config_dir, data_dir=ctx.store.path / "wechat", wechat_config=wechat_config,
        core_url="http://core", core_http=httpx.AsyncClient(transport=httpx.ASGITransport(app=core)),
        source_transport=httpx.ASGITransport(app=make_app(upstream)), run_loop=False, env={})
    adapter = app.state.adapter
    previous_http = ctx.http
    account = "wechat-local"

    def upstream_file(mid, status, text):
        name = f"资料-{mid}.txt"
        message = local_message(mid, "room@chatroom", "contact", None, kind="file")
        message["metadata"]["app"] = {"title": name}
        cursor = upstream.add_event(account, message)
        asset = {"id": f"asset:{mid}", "kind": "file", "name": name,
                 "accountId": account, "messageId": message["id"], "status": status}
        upstream.attachments[account, message["id"]] = [asset]
        upstream.attachment_content[account, asset["id"]] = text.encode() if status == "available" else 409
        return message, asset, upstream.events[int(cursor) - 1]

    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as adapter_http):
        ctx.http = adapter_http
        try:
            ready, _, _ = upstream_file(1, "available", "已收到的文件")
            delayed, asset, incoming = upstream_file(2, "pending", "稍后下载的文件")
            pending_raw = await adapter.convert(incoming, *adapter.target(incoming, None, ctx.now()))
            await adapter.step()
            ready_event, = ctx.store.events.list(dedup_key="wechat_owner:" + ready["id"])
            pending_event, = ctx.store.events.list(dedup_key="wechat_owner:" + delayed["id"])
            contents = ready_event.model_dump(mode="json")["content"]
            assert contents[1]["text"] == "资料-1.txt" and contents[1]["type"] == "file"
            ready_id = contents[1]["file_id"]
            assert ready_id and len(pending_event.content) == 1
            assert "附件暂未就绪" in pending_event.content[0].text

            catalog = await invoke(ctx, node, delivery, "capability.list", "catalog", {"query": "补拉"})
            assert [cap["id"] for cap in catalog["capabilities"]] == ["wechat.attachment.fetch"]
            query = {"capability_id": "wechat.attachment.fetch", "args": {"evt_id": pending_event.id}}
            pending = await invoke(ctx, node, delivery, "capability.call", "pending", query)
            assert pending["data"]["attachments"] == [{"name": "资料-2.txt", "status": "pending"}]

            asset["status"] = "available"
            upstream.attachment_content[account, asset["id"]] = "稍后下载的文件".encode()
            by_upstream_id = {**query, "args": {"account": account, "message_id": delayed["id"]}}
            result = await invoke(ctx, node, delivery, "capability.call", "refetch", by_upstream_id)
            fetched, = result["data"]["attachments"]
            assert fetched["status"] == "available" and fetched["name"] == "资料-2.txt"
            late_id = fetched["file_id"]
            assert (await invoke(ctx, node, delivery, "capability.call", "again", query))["data"] == result["data"]
            assert len(ctx.store.files.list(limit=None)) == 2
            assert (await ctx.inbox.accept(channel.id, [pending_raw]))[0].id == pending_event.id
            assert ctx.store.events.require(pending_event.id).content == pending_event.content

            supplement, = await ctx.inbox.accept(channel.id, [pending_raw.model_copy(update={
                "dedup_key": f"{channel.id}:attachment-update:late", "reply_to": delayed["id"],
                "content": [RawContent(type="text", text="[补收附件]")]})])
            from_update = {**query, "args": {"evt_id": supplement.id}}
            repeated = await invoke(ctx, node, delivery, "capability.call", "supplement", from_update)
            assert repeated["data"] == result["data"]

            old, _, _ = upstream_file(3, "available", "早期收件")
            old_raw = pending_raw.model_copy(update={"dedup_key": f"{channel.id}:{old['id']}",
                "content": [RawContent(type="text", text="[文件]")]})
            old_event, = await ctx.inbox.accept(channel.id, [old_raw])
            legacy = await invoke(ctx, node, delivery, "capability.call", "legacy",
                                  {**query, "args": {"evt_id": old_event.id}})
            old_file, = legacy["data"]["attachments"]
            assert old_file["status"] == "available" and old_file["name"] == "资料-3.txt"

            history = await invoke(ctx, node, delivery, "context.messages", "history",
                                   {"evt_ids": [ready_event.id, pending_event.id], "query": "资料"})
            found = {item["evt_id"]: item["text"] for item in history["items"]}
            assert f"资料-1.txt（file_id：{ready_id}）" in found[ready_event.id]
            assert f"资料-2.txt（file_id：{late_id}）" in found[pending_event.id]
            for file_id, expected in ((ready_id, "已收到的文件"), (late_id, "稍后下载的文件"),
                                      (old_file["file_id"], "早期收件")):
                read = await invoke(ctx, node, delivery, "archive.read", file_id, {"id": file_id})
                assert read["item"]["data"]["text"] == expected
                assert read["item"]["labels"] == [{"info_class": "unclassified", "node_id": None}]
            journal = [entry.model_dump_json() for entry in ctx.store.journal.list(trace_id=delivery.trace_id)]
            assert not any("稍后下载的文件" in entry for entry in journal)

            chat = NodeCard(id=new_id("nd"), kind="chat", name="其他群", scope="群聊",
                            places=["wechat_owner:other@chatroom"])
            ctx.store.nodes.put(chat)
            chat_delivery = Delivery(id=new_id("dlv"), trace_id=delivery.trace_id, node_id=chat.id,
                events=[], expect="reply", reply_place=chat.places[0], status="submitted")
            ctx.store.deliveries.put(chat_delivery)
            with pytest.raises(AgentError) as denied:
                await invoke(ctx, chat, chat_delivery, "archive.read", "out-of-place", {"id": late_id})
            assert denied.value.error.code == "forbidden"
            with pytest.raises(AgentError) as denied:
                await invoke(ctx, chat, chat_delivery, "capability.call", "hidden", from_update)
            assert denied.value.error.code == "forbidden"
            await ctx.inbox.accept(channel.id, [pending_raw.model_copy(update={
                "dedup_key": pending_event.dedup_key + ":recall", "passive_system": True,
                "content": [RawContent(type="text", text="[撤回了一条消息]")]})])
            with pytest.raises(AgentError, match="已撤回"):
                await invoke(ctx, node, delivery, "capability.call", "recalled", from_update)
        finally:
            ctx.http = previous_http


def docx(xml):
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("word/document.xml", xml)
    return data.getvalue()


@pytest.mark.parametrize("name,content,text,truncated,status", [
    ("数据.csv", "列\n" + "好" * MAX_CHARS, "列\n" + "好" * (MAX_CHARS - 2), True, "ok"),
    ("资料.md", "\ufeff# 大纲", "# 大纲", False, "ok"),
    ("设置.toml", 'name = "fixture"', 'name = "fixture"', False, "ok"),
    ("数据.JSON", '{"a": 1}', '{"a": 1}', False, "ok"),
    ("文档.docx", docx('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body><w:p><w:r><w:t>培训</w:t><w:tab/><w:t>大纲</w:t></w:r></w:p><w:p><w:r><w:t>日期</w:t>'
        '</w:r></w:p></w:body></w:document>'), "培训\t大纲\n日期", False, "ok"),
    ("禁止实体.docx", docx('<!DOCTYPE document [<!ENTITY a "entity">]><document>&a;</document>'),
                       "", False, "unreadable"),
    ("坏文件.docx", b"not an archive", "", False, "unreadable"),
    ("坏编码.txt", b"\xff", "", False, "unreadable"),
    ("图像.png", b"not text", "", False, "unsupported"),
])
async def test_registered_file_preview_has_bounded_text_and_labels(ctx, active_delivery, name, content,
                                                                  text, truncated, status):
    node, delivery = active_delivery
    payload = content.encode() if isinstance(content, str) else content
    (ctx.store.path / "files" / "registered").write_bytes(payload)
    label = Label(info_class="money", node_id=node.id)
    ref = FileRef(id=new_id("fil"), path="registered", name=name, mime="application/octet-stream",
                  size=len(payload), origin=delivery.id, labels=[label])
    ctx.store.files.put(ref)
    result = (await invoke(ctx, node, delivery, "archive.read", "preview", {"id": ref.id}))["item"]
    assert result["labels"] == [label.model_dump()]
    assert result["data"] == {"file_id": ref.id, "name": name, "mime": ref.mime, "size": ref.size, "text": text,
                              "truncated": truncated, "preview_status": status}


@pytest.mark.parametrize("size,status", [
    (28_381_871, "ok"), (104_857_600, "ok"), (104_857_601, "oversized"),
])
async def test_document_preview_size_limit(ctx, active_delivery, size, status):
    node, delivery = active_delivery
    name = "课件.pptx"
    data = office_zip({"ppt/slides/slide1.xml": SLIDE_XML})
    # Sparse padding keeps the archive at the exact boundary without a large fixture.
    with (ctx.store.path / "files" / name).open("wb") as handle:
        handle.seek(size - len(data))
        handle.write(data)
    ref = FileRef(id=new_id("fil"), path=name, name=name, mime="application/octet-stream",
                  size=size, origin=delivery.id)
    ctx.store.files.put(ref)
    result = (await invoke(ctx, node, delivery, "archive.read", "preview", {"id": ref.id}))["item"]["data"]
    assert result["preview_status"] == status
    if status == "ok":
        assert "培训计划" in result["text"]
    else:
        assert result["message"] == "文件超过预览大小上限（104857601 字节，上限 100 MiB）"


async def test_preview_rejects_registered_paths_outside_the_files_root(ctx, active_delivery):
    node, delivery = active_delivery
    (ctx.store.path / "private.txt").write_text("private")
    ref = FileRef(id=new_id("fil"), path="../private.txt", name="private.txt", mime="text/plain",
                  size=7, origin=delivery.id)
    ctx.store.files.put(ref)
    result = (await invoke(ctx, node, delivery, "archive.read", "outside", {"id": ref.id}))["item"]["data"]
    assert result["preview_status"] == "unreadable" and not result["text"]


def text_pdf():
    stream = b"BT /F1 12 Tf 20 100 Td (Lab outline) Tj ET"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    document, offsets = bytearray(b"%PDF-1.4\n"), []
    for index, item in enumerate(objects, 1):
        offsets.append(len(document))
        document.extend(f"{index} 0 obj\n".encode() + item + b"\nendobj\n")
    xref = len(document)
    document.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        document.extend(f"{offset:010d} 00000 n \n".encode())
    document.extend(f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return document


async def test_registered_pdf_preview_uses_an_available_extractor(ctx, active_delivery):
    node, delivery = active_delivery
    payload = text_pdf()
    (ctx.store.path / "files" / "pdf").write_bytes(payload)
    ref = FileRef(id=new_id("fil"), path="pdf", name="大纲.pdf", mime="application/pdf",
                  size=len(payload), origin=delivery.id)
    ctx.store.files.put(ref)
    data = (await invoke(ctx, node, delivery, "archive.read", "pdf", {"id": ref.id}))["item"]["data"]
    if shutil.which("pdftotext") or find_spec("pypdf") or find_spec("fitz"):
        assert data["preview_status"] == "ok" and "Lab outline" in data["text"]
    else:
        assert data["preview_status"] == "extractor_unavailable"


GIF_BASE64 = "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a2V8AAAAASUVORK5CYII="


async def test_qq_media_poll_context_image_preview_and_late_refetch(ctx, active_delivery, tmp_path):
    node, delivery = active_delivery
    ctx.config.current.gate.enforce_label_levels = True
    channel = Channel(id="qq_owner", endpoint="http://adapter/qq_owner", token="core-owner",
                      seen_from="owner", self_account="owner")
    ctx.config.current.channels.channels.append(channel)
    config_dir, config = write_qq_config(tmp_path, "http://127.0.0.1", start_from="beginning",
                                         attachment_max_bytes=1024)
    core = FastAPI()
    install_errors(core)
    ctx.inbox.register(core)
    upstream = QQState()
    account = "qq-local"
    app = qq_app(config_dir=config_dir, data_dir=ctx.store.path / "qq", qq_config=config,
        core_url="http://core", core_http=httpx.AsyncClient(transport=httpx.ASGITransport(app=core)),
        source_transport=httpx.ASGITransport(app=qq_upstream(upstream)), run_loop=False, env={})

    def media(mid, kind, fields, assets):
        msg = qq_message(mid, "c2c:peer", "peer", None, kind=kind)
        msg["metadata"]["segments"][0].update(fields)
        upstream.add_event(account, msg)
        upstream.attachments[account, msg["id"]] = assets
        return f"{channel.id}:{msg['id']}"

    gif = {"id": "c2c:gif:0", "kind": "image", "status": "available", "name": "收到.jpg"}
    image_key = media(1, "image", {"summary": "[收到]", "mediaSubtype": 1}, [gif])
    upstream.attachment_content[account, gif["id"]] = b64decode(GIF_BASE64), "application/octet-stream"
    video = {"id": "c2c:video:normal", "kind": "video", "status": "available",
             "name": "视频.mp4", "variant": "normal", "mimeType": "video/mp4"}
    thumbnail = {**video, "id": "c2c:video:thumbnail", "variant": "thumbnail"}
    video_key = media(2, "video", {"duration": 12}, [video, thumbnail])
    upstream.attachment_content[account, thumbnail["id"]] = b64decode(PNG_BASE64), "image/png"
    emoji_key = media(3, "sticker", {"faceText": "[OK]"}, [{"kind": "sticker", "status": "metadata_only"}])
    voice = {"id": "c2c:voice:0", "kind": "voice", "status": "available", "name": "讲解.ogg"}
    voice_key = media(4, "voice", {"duration": 5}, [voice])
    upstream.attachment_content[account, voice["id"]] = b"OggSfixture", "audio/ogg"

    previous_http = ctx.http
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as adapter_http):
        ctx.http = adapter_http
        try:
            await app.state.adapter.step()
            image_event, video_event, emoji_event, voice_event = [
                ctx.store.events.list(dedup_key=key)[0] for key in (image_key, video_key, emoji_key, voice_key)]
            assert image_event.content[0].text == "[动画表情：收到]"
            assert emoji_event.content[0].text == "[表情：OK]"
            assert video_event.content[0].text == "[视频 12秒]\n[附件暂未就绪，可按消息编号补查]"
            assert len(video_event.content) == 2 and video_event.content[1].type == "image"
            assert voice_event.content[0].text == "[语音 5秒]" and voice_event.content[1].type == "voice"
            image_id = image_event.content[1].file_id
            assert image_event.content[1].type == "image" and image_id.startswith("fil_")
            image = (await invoke(ctx, node, delivery, "archive.read", "qq-image", {"id": image_id}))["item"]["data"]
            assert image["name"] == "收到.gif" and (image["width"], image["height"]) == (1, 1)
            assert image["preview_status"] == "ok"
            assert image["image"] == {"data": GIF_BASE64, "mime_type": "image/gif"}
            journal = ctx.store.journal.list(trace_id=delivery.trace_id)
            assert all(GIF_BASE64 not in entry.model_dump_json() for entry in journal)

            upstream.attachment_content[account, video["id"]] = b"video fixture", "video/mp4"
            # evt_id selects the message's actual adapter regardless of the capability used.
            query = {"capability_id": "wechat.attachment.fetch", "args": {"evt_id": video_event.id}}
            fetched = await invoke(ctx, node, delivery, "capability.call", "qq-late", query)
            body, cover = fetched["data"]["attachments"]
            assert body["name"] == "视频.mp4" and body["status"] == "available"
            assert cover["name"] == "视频封面_视频.png" and cover["file_id"] == video_event.content[1].file_id
            query = {"capability_id": "qq.attachment.fetch", "args": {
                "account": account, "message_id": video_key.removeprefix(channel.id + ":")}}
            repeated = await invoke(ctx, node, delivery, "capability.call", "qq-by-id", query)
            assert repeated["data"] == fetched["data"]
            history = await invoke(ctx, node, delivery, "context.messages", "qq-history",
                                   {"evt_ids": [image_event.id, video_event.id, voice_event.id]})
            shown = "\n".join(item["text"] for item in history["items"])
            assert all(file_id in shown for file_id in (image_id, body["file_id"], cover["file_id"],
                                                        voice_event.content[1].file_id))
            voice_data = (await invoke(ctx, node, delivery, "archive.read", "qq-voice",
                                      {"id": voice_event.content[1].file_id}))["item"]["data"]
            assert voice_data["preview_status"] == "metadata_only" and voice_data["mime"] == "audio/ogg"
            assert {method for method, _, _ in upstream.requests} == {"GET"}
        finally:
            ctx.http = previous_http


def office_zip(parts):
    payload = BytesIO()
    with ZipFile(payload, "w") as archive:
        for name, xml in parts.items():
            archive.writestr(name, xml)
    return payload.getvalue()


SHEET_XML = ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<sheetData><row><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>完成</t></is></c>'
    '<c r="D1"><v>12</v></c></row></sheetData></worksheet>')
SLIDE_XML = ('<slide xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
    '<a:p><a:r><a:t>培训</a:t></a:r><a:r><a:t>计划</a:t></a:r></a:p></slide>')


@pytest.mark.parametrize("name,parts,text,truncated,status", [
    ("资料.xlsx", {"xl/worksheets/sheet2.xml": SHEET_XML,
        "xl/sharedStrings.xml": '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                                 '<si><r><t>样</t></r><r><t>本</t></r></si></sst>'},
        "[工作表 2]\n样本\t\t完成\t12", False, "ok"),
    ("课件.pptx", {f"ppt/slides/slide{i}.xml": SLIDE_XML for i in range(12, 0, -1)},
        "\n\n".join(f"[幻灯片 {i}]\n培训计划" for i in range(1, 11)), True, "ok"),
    ("超限.pptx", {"ppt/slides/slide1.xml": " " * (MAX_DOCX_XML + 1)}, "", False, "oversized"),
    ("实体.xlsx", {"xl/worksheets/sheet1.xml": '<!DOCTYPE x [<!ENTITY a "entity">]><x>&a;</x>'},
        "", False, "unreadable"),
])
async def test_office_preview_formats_and_limits(ctx, active_delivery, name, parts, text, truncated, status):
    node, delivery = active_delivery
    data = office_zip(parts)
    (ctx.store.path / "files" / name).write_bytes(data)
    ref = FileRef(id=new_id("fil"), path=name, name=name, mime="application/octet-stream",
                  size=len(data), origin=delivery.id)
    ctx.store.files.put(ref)
    result = (await invoke(ctx, node, delivery, "archive.read", "office", {"id": ref.id}))["item"]["data"]
    if status == "oversized":
        assert result.pop("message") == "Office 单个 XML超过预览大小上限（4194305 字节，上限 4 MiB）"
    assert result == {"file_id": ref.id, "name": name, "mime": ref.mime, "size": ref.size,
                      "text": text, "truncated": truncated, "preview_status": status}



async def test_mcp_image_result_formatting_and_legacy_event_evt_id_refetch(ctx, active_delivery, tmp_path):
    from hypo_agent.tools.service import format_mcp_tool_result
    from adapters.qq import create_app as qq_app
    from adapters.qq.tests.conftest import write_config as write_qq_config
    from adapters.qq.tests.fake_hypo_qq import FakeState as FakeQQState, make_app as make_qq_app, qq_message

    node, delivery = active_delivery
    # 1. Direct Python MCP formatter emits ImageContent + sanitized TextContent without raw base64
    raw = await invoke(ctx, node, delivery, "archive.list" if False else "capability.list", "noop", {})
    assert format_mcp_tool_result(raw) == raw

    gif_bytes = __import__("base64").b64decode(GIF_BASE64)
    (ctx.store.path / "files" / "sample.gif").write_bytes(gif_bytes)
    img_ref = FileRef(id=new_id("fil"), path="sample.gif", name="收到.gif", mime="image/gif",
                      size=len(gif_bytes), origin=delivery.id)
    ctx.store.files.put(img_ref)
    read_out = await invoke(ctx, node, delivery, "archive.read", "mcp-img", {"id": img_ref.id})
    mcp_res = format_mcp_tool_result(read_out)
    assert len(mcp_res.content) == 2
    assert mcp_res.content[0].type == "text" and GIF_BASE64 not in mcp_res.content[0].text
    assert mcp_res.content[1].type == "image" and mcp_res.content[1].data == GIF_BASE64
    assert mcp_res.content[1].mimeType == "image/gif"
    assert mcp_res.structuredContent["item"]["data"]["image"] == {
        "mime_type": "image/gif", "attached_as_image_block": True,
    }

    # 2. Legacy QQ event stored as plain "[OK]" (without "[表情" prefix) can still be refetched via evt_id
    config_dir, qq_cfg = write_qq_config(tmp_path, "http://127.0.0.1:6280", start_from="beginning")
    channel = Channel(id="qq_owner", endpoint="http://qq-adapter/qq_owner", token="core-owner",
                      seen_from="owner", self_account="10001")
    ctx.config.current.channels.channels.append(channel)
    upstream = FakeQQState()
    msg = qq_message(99, "c2c:u_peer", "u_peer", "[OK]", kind="sticker")
    mid = msg["id"]
    upstream.attachments["qq-local", mid] = [
        {"id": f"{mid}:0", "accountId": "qq-local", "messageId": mid, "kind": "sticker",
         "variant": "normal", "status": "available", "mimeType": "image/gif", "name": "ok.gif"},
    ]
    upstream.attachment_content["qq-local", f"{mid}:0"] = (gif_bytes, "image/gif")
    app = qq_app(config_dir=config_dir, data_dir=ctx.store.path / "qq", qq_config=qq_cfg,
                 core_url="http://core", source_transport=httpx.ASGITransport(app=make_qq_app(upstream)),
                 run_loop=False, env={"HYPO_QQ_TOKEN": "test-token"})
    legacy_raw = RawEvent(
        dedup_key=f"qq_owner:{mid}", occurred_at=ctx.now(), seen_from="owner", from_self=False,
        place=Place(id="c2c:u_peer", kind="direct", title="好友"),
        sender=Sender(account="u_peer", display_name="好友"),
        content=[RawContent(type="text", text="[OK]")],
    )
    legacy_evt, = await ctx.inbox.accept("qq_owner", [legacy_raw])
    prev_http = ctx.http
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as adapter_http):
        ctx.http = adapter_http
        try:
            refetched = await invoke(ctx, node, delivery, "capability.call", "legacy-ok",
                                     {"capability_id": "qq.attachment.fetch", "args": {"evt_id": legacy_evt.id}})
            item, = refetched["data"]["attachments"]
            assert item["status"] == "available" and item["file_id"].startswith("fil_")
            msgs = await invoke(ctx, node, delivery, "context.messages", "legacy-ok-ctx",
                                {"evt_ids": [legacy_evt.id]})
            assert item["file_id"] in msgs["items"][0]["text"]
        finally:
            ctx.http = prev_http


async def test_bot_attachment_is_rejected_before_refetch_even_with_misleading_channel_id(
        ctx, active_delivery, adapter_mock):
    from .test_contact_requests import owner_message

    node, delivery = active_delivery
    channel = Channel(id="qq_owner", endpoint="http://adapter/qq_owner", token="fixture",
                      seen_from="owner", self_account="owner")
    ctx.config.current.channels.channels.append(channel)
    event = owner_message(ctx, delivery, channel=channel.id, place=Place(id="room", kind="group", title="群"))
    ctx.store.events.put(event)
    with pytest.raises(AgentError, match="不支持补拉"):
        await invoke(ctx, node, delivery, "capability.call", "bot-attachment", {
            "capability_id": "qq.attachment.fetch", "args": {"evt_id": event.id}})
    assert [request.url.path for request in adapter_mock.requests] == ["/qq_owner/v1/capabilities"]
