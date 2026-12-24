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
    data = result["data"]
    if status == "ok":
        assert data.pop("offset") == 0
        assert data.pop("returned_chars") == len(text)
        total = data.pop("total_chars")
        assert total == (len(content) if isinstance(content, str) else len(text)) or (
            name == "资料.md" and total == len(text)
        )
        if truncated:
            assert data.pop("next_offset") == len(text)
            assert ref.id in data.pop("next_action")
        else:
            assert "next_offset" not in data and "next_action" not in data
    assert data == {"file_id": ref.id, "name": name, "mime": ref.mime, "size": ref.size, "text": text,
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


def text_pdf(page_texts=None):
    if page_texts is None:
        page_texts = ["Lab outline"]
    page_ids = [3 + i * 2 for i in range(len(page_texts))]
    font_id = 3 + len(page_texts) * 2
    kids = " ".join(f"{pid} 0 R" for pid in page_ids).encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids.decode()}] /Count {len(page_texts)} >>".encode(),
    ]
    for idx, text in enumerate(page_texts):
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 20 100 Td ({safe}) Tj ET".encode()
        content_id = page_ids[idx] + 1
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents {content_id} 0 R "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode()
        )
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    document, offsets = bytearray(b"%PDF-1.4\n"), []
    for index, item in enumerate(objects, 1):
        offsets.append(len(document))
        document.extend(f"{index} 0 obj\n".encode() + item + b"\nendobj\n")
    xref = len(document)
    document.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        document.extend(f"{offset:010d} 00000 n \n".encode())
    document.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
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
        assert data["total_pages"] == 1 and data["page_range"] == [1, 1]
        assert data["truncated"] is False and "next_action" not in data
    else:
        assert data["preview_status"] == "extractor_unavailable"


async def test_pdf_pagination_exact_five_pages_and_offset_slicing(ctx, active_delivery):
    if not (shutil.which("pdftotext") or find_spec("pypdf") or find_spec("fitz")):
        pytest.skip("No PDF extractor available")
    node, delivery = active_delivery

    # Exactly 5 pages fitting within limit -> NOT truncated, no next_action (fixes off-by-one bug)
    five_payload = text_pdf([f"FivePage-{i}" for i in range(1, 6)])
    (ctx.store.path / "files" / "five.pdf").write_bytes(five_payload)
    five_ref = FileRef(id=new_id("fil"), path="five.pdf", name="five.pdf", mime="application/pdf",
                       size=len(five_payload), origin=delivery.id)
    ctx.store.files.put(five_ref)
    five_data = (await invoke(ctx, node, delivery, "archive.read", "pdf-5", {"id": five_ref.id}))["item"]["data"]
    assert five_data["preview_status"] == "ok"
    assert five_data["total_pages"] == 5 and five_data["page_range"] == [1, 5]
    assert five_data["truncated"] is False
    assert "next_page" not in five_data and "next_action" not in five_data
    assert "FivePage-1" in five_data["text"] and "FivePage-5" in five_data["text"]

    # 10 pages PDF: default reads 1..5 with next_page=6 and actionable next_action
    ten_payload = text_pdf([f"TenPage-{i} " + ("x" * 20) for i in range(1, 11)])
    (ctx.store.path / "files" / "ten.pdf").write_bytes(ten_payload)
    ten_ref = FileRef(id=new_id("fil"), path="ten.pdf", name="ten.pdf", mime="application/pdf",
                      size=len(ten_payload), origin=delivery.id)
    ctx.store.files.put(ten_ref)
    p1 = (await invoke(ctx, node, delivery, "archive.read", "pdf-10-p1", {"id": ten_ref.id}))["item"]["data"]
    assert p1["total_pages"] == 10 and p1["page_range"] == [1, 5]
    assert p1["truncated"] is True and p1["next_page"] == 6
    assert f'archive.read(id="{ten_ref.id}", page_start=6, page_end=10)' in p1["next_action"]
    assert "worker.spawn" in p1["next_action"] and f'inputs=["{ten_ref.id}"]' in p1["next_action"]
    assert "route.handoff" in p1["next_action"]
    assert "看不到后面" in p1["next_action"]

    # Only page_end specified defaults page_start=1
    only_end = (await invoke(ctx, node, delivery, "archive.read", "pdf-10-end",
                             {"id": ten_ref.id, "page_end": 3}))["item"]["data"]
    assert only_end["page_range"] == [1, 3] and only_end["next_page"] == 4
    assert "TenPage-1" in only_end["text"] and "TenPage-3" in only_end["text"]
    assert "TenPage-4" not in only_end["text"]

    # Reading pages 6..10 completes without next_action
    p2 = (await invoke(ctx, node, delivery, "archive.read", "pdf-10-p2",
                       {"id": ten_ref.id, "page_start": 6, "page_end": 10}))["item"]["data"]
    assert p2["total_pages"] == 10 and p2["page_range"] == [6, 10]
    assert p2["truncated"] is False and "next_page" not in p2 and "next_action" not in p2
    assert "TenPage-6" in p2["text"] and "TenPage-10" in p2["text"]

    # page_start past total_pages returns empty slice with clear message
    oob = (await invoke(ctx, node, delivery, "archive.read", "pdf-10-oob",
                        {"id": ten_ref.id, "page_start": 15}))["item"]["data"]
    assert oob["total_pages"] == 10 and oob["page_range"] == [] and oob["truncated"] is False
    assert "10" in oob["message"] and "next_action" not in oob

    # offset/limit slicing within selected PDF page range
    s1 = (await invoke(ctx, node, delivery, "archive.read", "pdf-10-s1",
                       {"id": ten_ref.id, "page_start": 1, "page_end": 5, "offset": 0, "limit": 25}))["item"]["data"]
    assert s1["offset"] == 0 and s1["returned_chars"] == 25 and s1["next_offset"] == 25
    assert s1["next_page"] == 6 and s1["truncated"] is True
    assert f"offset=25, limit=25" in s1["next_action"]
    assert f"page_start=6, page_end=10" in s1["next_action"]
    s2 = (await invoke(ctx, node, delivery, "archive.read", "pdf-10-s2",
                       {"id": ten_ref.id, "page_start": 1, "page_end": 5, "offset": 25, "limit": 25}))["item"]["data"]
    assert s2["offset"] == 25 and s2["returned_chars"] == 25
    assert s1["text"] + s2["text"] == p1["text"][:50]

    # Explicit invalid page_end < page_start rejected by ArchiveReadArgs
    with pytest.raises(AgentError) as invalid:
        await invoke(ctx, node, delivery, "archive.read", "pdf-bad-range",
                     {"id": ten_ref.id, "page_start": 6, "page_end": 2})
    assert invalid.value.error.code == "invalid_request"
    assert "page_end 不能小于 page_start" in invalid.value.error.message


async def test_text_docx_office_pagination_and_schema_and_file_rules(ctx, active_delivery):
    from hypo_agent.nodes.instructions import FILE_RULES
    from hypo_agent.schema.tool_args import ArchiveReadArgs
    from hypo_agent.tools.mcp_schema import model_input

    node, delivery = active_delivery

    # Schema exposes new pagination/slicing fields
    schema = model_input("archive.read", ArchiveReadArgs, None)
    assert {"page_start", "page_end", "offset", "limit"} <= schema["properties"].keys()

    # FILE_RULES guides models to paginate and fetch original images instead of claiming preview-only limits
    for phrase in ("original=true", "page_start", "offset", "truncated: true", "next_action",
                   "worker.spawn", "inputs=[file_id]", "route.handoff",
                   "我只能看到预览", "我看不了原图"):
        assert phrase in FILE_RULES

    # Text slicing across chunks
    long_text = "".join(f"{i:04d}-abcdefghij\n" for i in range(100))
    (ctx.store.path / "files" / "long.txt").write_text(long_text, encoding="utf-8")
    tref = FileRef(id=new_id("fil"), path="long.txt", name="long.txt", mime="text/plain",
                   size=len(long_text.encode("utf-8")), origin=delivery.id)
    ctx.store.files.put(tref)
    t1 = (await invoke(ctx, node, delivery, "archive.read", "txt-1",
                       {"id": tref.id, "offset": 0, "limit": 500}))["item"]["data"]
    assert t1["total_chars"] == len(long_text) and t1["returned_chars"] == 500
    assert t1["offset"] == 0 and t1["next_offset"] == 500 and t1["truncated"] is True
    assert f'archive.read(id="{tref.id}", offset=500, limit=500)' in t1["next_action"]
    t2 = (await invoke(ctx, node, delivery, "archive.read", "txt-2",
                       {"id": tref.id, "offset": 500, "limit": 2000}))["item"]["data"]
    assert t2["offset"] == 500 and t2["truncated"] is False and "next_action" not in t2
    assert t1["text"] + t2["text"] == long_text

    # DOCX slicing
    dxml = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f'<w:body><w:p><w:r><w:t>{"甲" * 100}{"乙" * 100}</w:t></w:r></w:p></w:body></w:document>')
    dbytes = docx(dxml)
    (ctx.store.path / "files" / "slice.docx").write_bytes(dbytes)
    dref = FileRef(id=new_id("fil"), path="slice.docx", name="slice.docx", mime="application/octet-stream",
                   size=len(dbytes), origin=delivery.id)
    ctx.store.files.put(dref)
    d1 = (await invoke(ctx, node, delivery, "archive.read", "docx-1",
                       {"id": dref.id, "offset": 0, "limit": 100}))["item"]["data"]
    d2 = (await invoke(ctx, node, delivery, "archive.read", "docx-2",
                       {"id": dref.id, "offset": 100, "limit": 100}))["item"]["data"]
    assert d1["text"] == "甲" * 100 and d1["next_offset"] == 100 and d1["truncated"] is True
    assert d2["text"] == "乙" * 100 and d2["truncated"] is False and "next_action" not in d2

    # PPTX pagination and offset/limit
    pptx_bytes = office_zip({f"ppt/slides/slide{i}.xml": SLIDE_XML for i in range(1, 13)})
    (ctx.store.path / "files" / "deck.pptx").write_bytes(pptx_bytes)
    pref = FileRef(id=new_id("fil"), path="deck.pptx", name="deck.pptx", mime="application/octet-stream",
                   size=len(pptx_bytes), origin=delivery.id)
    ctx.store.files.put(pref)
    deck_p2 = (await invoke(ctx, node, delivery, "archive.read", "pptx-p2",
                            {"id": pref.id, "page_start": 11, "page_end": 12}))["item"]["data"]
    assert deck_p2["total_pages"] == 12 and deck_p2["page_range"] == [11, 12]
    assert deck_p2["truncated"] is False and "next_page" not in deck_p2 and "next_action" not in deck_p2
    assert "[幻灯片 11]" in deck_p2["text"] and "[幻灯片 12]" in deck_p2["text"]
    assert "[幻灯片 10]" not in deck_p2["text"]

    # XLSX worksheet pagination
    xlsx_bytes = office_zip({
        f"xl/worksheets/sheet{i}.xml": SHEET_XML for i in range(1, 4)
    } | {"xl/sharedStrings.xml": '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                                 '<si><r><t>样</t></r><r><t>本</t></r></si></sst>'})
    (ctx.store.path / "files" / "book.xlsx").write_bytes(xlsx_bytes)
    xref = FileRef(id=new_id("fil"), path="book.xlsx", name="book.xlsx", mime="application/octet-stream",
                   size=len(xlsx_bytes), origin=delivery.id)
    ctx.store.files.put(xref)
    sheet2 = (await invoke(ctx, node, delivery, "archive.read", "xlsx-2",
                           {"id": xref.id, "page_start": 2, "page_end": 2}))["item"]["data"]
    assert sheet2["total_pages"] == 3 and sheet2["page_range"] == [2, 2]
    assert sheet2["next_page"] == 3 and sheet2["truncated"] is True
    assert "[工作表 2]" in sheet2["text"] and "[工作表 1]" not in sheet2["text"]
    assert f'archive.read(id="{xref.id}", page_start=3, page_end=3)' in sheet2["next_action"]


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
            video_mid = video_key.removeprefix(channel.id + ":")
            supplement, = await ctx.inbox.accept(channel.id, [RawEvent(
                dedup_key=f"{channel.id}:attachment-update:late", occurred_at=ctx.now(),
                seen_from="owner", from_self=False, place=video_event.place, sender=video_event.sender,
                reply_to=video_mid, content=[RawContent(type="text", text="[补收附件]")])])
            from_supplement = await invoke(ctx, node, delivery, "capability.call", "qq-supplement",
                                           {"capability_id": "qq.attachment.fetch", "args": {"evt_id": supplement.id}})
            assert from_supplement["data"] == fetched["data"]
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
        "[工作表 1]\n样本\t\t完成\t12", False, "ok"),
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
    if status == "ok":
        assert result.pop("offset") == 0
        assert result.pop("returned_chars") == len(text)
        assert result.pop("total_chars") == len(text)
        if name == "资料.xlsx":
            assert result.pop("total_pages") == 1
            assert result.pop("page_range") == [1, 1]
            assert "next_page" not in result and "next_action" not in result
        else:
            assert result.pop("total_pages") == 12
            assert result.pop("page_range") == [1, 10]
            assert result.pop("next_page") == 11
            assert f'archive.read(id="{ref.id}", page_start=11, page_end=12)' in result.pop("next_action")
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
    # Also verify archive.read(original=True) returns unscaled image bytes instead of repeating preview.
    from PIL import Image
    import io
    buf = io.BytesIO()
    Image.new("RGB", (2400, 1200), (10, 20, 30)).save(buf, "PNG")
    big_png = buf.getvalue()
    (ctx.store.path / "files" / "big.png").write_bytes(big_png)
    big_ref = FileRef(id=new_id("fil"), path="big.png", name="big.png", mime="image/png",
                      size=len(big_png), origin=delivery.id)
    ctx.store.files.put(big_ref)
    prev_out = (await invoke(ctx, node, delivery, "archive.read", "read-prev", {"id": big_ref.id}))["item"]["data"]
    assert prev_out["scaled"] is True and prev_out["width"] == 1280
    orig_out = (await invoke(ctx, node, delivery, "archive.read", "read-orig", {"id": big_ref.id, "original": True}))["item"]["data"]
    assert orig_out["scaled"] is False and orig_out["width"] == 2400 and orig_out["height"] == 1200
    ctx.config.current.channels.channels.append(channel)
    event = owner_message(ctx, delivery, channel=channel.id, place=Place(id="room", kind="group", title="群"))
    ctx.store.events.put(event)
    with pytest.raises(AgentError, match="不支持补拉"):
        await invoke(ctx, node, delivery, "capability.call", "bot-attachment", {
            "capability_id": "qq.attachment.fetch", "args": {"evt_id": event.id}})
    assert [request.url.path for request in adapter_mock.requests] == ["/qq_owner/v1/capabilities"]


async def test_pdf_output_over_2mib_utf8_no_replacement_and_no_next_offset_loop(tmp_path, monkeypatch):
    import asyncio
    from hypo_agent.tools import file_preview

    # Build > 2 MiB of 3-byte UTF-8 Chinese characters so byte cap cuts mid-character.
    payload_bytes = ("中" * 700_000).encode("utf-8")  # 2,100,000 bytes > 2,097,152
    assert len(payload_bytes) > file_preview.MAX_PDF_OUTPUT_BYTES
    expected_chars = file_preview.MAX_PDF_OUTPUT_BYTES // 3  # 699,050 complete chars

    class FakeStdout:
        def __init__(self, data):
            self._data = data
            self._pos = 0

        async def read(self, n=-1):
            if self._pos >= len(self._data):
                return b""
            end = len(self._data) if n is None or n < 0 else min(len(self._data), self._pos + n)
            chunk = self._data[self._pos:end]
            self._pos = end
            return chunk

    class FakeProc:
        def __init__(self, data):
            self.stdout = FakeStdout(data)
            self.returncode = None

        def kill(self):
            self.returncode = -9

        async def wait(self):
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

        async def communicate(self):
            if self.returncode is None:
                self.returncode = 0
            return b"", b""

    async def fake_exec(*args, **kwargs):
        return FakeProc(payload_bytes)

    async def fake_probe(*args, **kwargs):
        return 10

    monkeypatch.setattr(file_preview.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(file_preview, "_probe_pdf_pages", fake_probe)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    pdf_path = tmp_path / "huge.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n")
    ref = FileRef(id="fil_huge_pdf", path="huge.pdf", name="huge.pdf", mime="application/pdf",
                  size=pdf_path.stat().st_size, origin="evt_1")

    first = await file_preview.preview(tmp_path, ref, offset=0, limit=100)
    assert first["preview_status"] == "ok" and first["truncated"] is True
    assert "\ufffd" not in first["text"] and first["text"] == "中" * 100
    assert first["next_offset"] == 100 and "total_chars" not in first

    near_end = await file_preview.preview(tmp_path, ref, offset=expected_chars - 50, limit=100)
    assert near_end["preview_status"] == "ok" and near_end["truncated"] is True
    assert "\ufffd" not in near_end["text"] and near_end["text"] == "中" * 50
    assert "next_offset" not in near_end
    assert "2 MiB" in near_end["message"] and "page_start/page_end" in near_end["message"]
    assert "offset=699050" not in near_end["next_action"]
    assert "page_start=1, page_end=1" in near_end["next_action"]
    assert "page_start=6, page_end=10" in near_end["next_action"]

    past_end = await file_preview.preview(tmp_path, ref, offset=expected_chars + 100, limit=100)
    assert past_end["returned_chars"] == 0 and past_end["truncated"] is True
    assert "next_offset" not in past_end and "2 MiB" in past_end["message"]


async def test_pdf_probe_fallback_and_sentinel_page_detection(tmp_path, monkeypatch):
    import asyncio
    from hypo_agent.tools import file_preview

    if not (shutil.which("pdftotext") or find_spec("pypdf") or find_spec("fitz")):
        pytest.skip("No PDF extractor available")

    # 1. _probe_pdf_pages falls back to Python library when pdfinfo fails/times out
    five_bytes = text_pdf([f"P{i}" for i in range(1, 6)])
    six_bytes = text_pdf([f"P{i}" for i in range(1, 7)])
    six_empty_last_bytes = text_pdf([f"P{i}" for i in range(1, 6)] + [""])
    ten_bytes = text_pdf([f"P{i}" for i in range(1, 11)])
    for fname, raw in [("five.pdf", five_bytes), ("six.pdf", six_bytes),
                       ("six_empty.pdf", six_empty_last_bytes), ("ten.pdf", ten_bytes)]:
        (tmp_path / fname).write_bytes(raw)

    real_exec = asyncio.create_subprocess_exec
    calls = []

    class FailProc:
        returncode = 1

        async def communicate(self):
            return b"", b""

        def kill(self):
            pass

    class LibCountProc:
        returncode = 0

        async def communicate(self):
            return b"10\n", b""

        def kill(self):
            pass

    async def fail_pdfinfo_exec(*cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "/fake/pdfinfo":
            return FailProc()
        return LibCountProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail_pdfinfo_exec)
    with (tmp_path / "ten.pdf").open("rb") as handle:
        probed = await file_preview._probe_pdf_pages(handle, pdfinfo="/fake/pdfinfo", has_library=True)
    assert probed == 10
    assert calls[0][0] == "/fake/pdfinfo" and len(calls) == 2
    assert "pdf_library_page_count" in " ".join(calls[1])

    # 2. When _probe_pdf_pages returns None, sentinel page distinguishes 5 vs 6 vs 10 pages
    monkeypatch.setattr(asyncio, "create_subprocess_exec", real_exec)

    async def none_probe(*args, **kwargs):
        return None

    monkeypatch.setattr(file_preview, "_probe_pdf_pages", none_probe)

    five_ref = FileRef(id="fil_p5", path="five.pdf", name="five.pdf", mime="application/pdf",
                       size=len(five_bytes), origin="evt_1")
    d5 = await file_preview.preview(tmp_path, five_ref)
    assert d5["preview_status"] == "ok" and d5["truncated"] is False
    assert d5["page_range"] == [1, 5] and "next_page" not in d5 and "next_action" not in d5

    six_ref = FileRef(id="fil_p6", path="six.pdf", name="six.pdf", mime="application/pdf",
                      size=len(six_bytes), origin="evt_1")
    d6 = await file_preview.preview(tmp_path, six_ref)
    assert d6["preview_status"] == "ok" and d6["truncated"] is True
    assert d6["page_range"] == [1, 5] and d6["next_page"] == 6 and "next_action" in d6
    assert "P5" in d6["text"] and "P6" not in d6["text"]

    six_empty_ref = FileRef(id="fil_p6e", path="six_empty.pdf", name="six_empty.pdf", mime="application/pdf",
                            size=len(six_empty_last_bytes), origin="evt_1")
    d6e = await file_preview.preview(tmp_path, six_empty_ref)
    assert d6e["preview_status"] == "ok" and d6e["truncated"] is True
    assert d6e["page_range"] == [1, 5] and d6e["next_page"] == 6 and "next_action" in d6e

    ten_ref = FileRef(id="fil_p10", path="ten.pdf", name="ten.pdf", mime="application/pdf",
                      size=len(ten_bytes), origin="evt_1")
    d10 = await file_preview.preview(tmp_path, ten_ref)
    assert d10["preview_status"] == "ok" and d10["truncated"] is True
    assert d10["page_range"] == [1, 5] and d10["next_page"] == 6 and "next_action" in d10


async def test_office_logical_order_pptx_and_xlsx(tmp_path):
    from hypo_agent.tools import file_preview

    # PPTX reordered as [slide2, slide1], plus external and traversal rels that must be ignored
    pptx_data = office_zip({
        "ppt/presentation.xml": (
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<p:sldIdLst><p:sldId id="2" r:id="rId2"/><p:sldId id="3" r:id="rIdExt"/>'
            '<p:sldId id="4" r:id="rIdTrav"/><p:sldId id="1" r:id="rId1"/></p:sldIdLst></p:presentation>'
        ),
        "ppt/_rels/presentation.xml.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="slides/slide1.xml"/>'
            '<Relationship Id="rId2" Target="/ppt/slides/slide2.xml"/>'
            '<Relationship Id="rIdExt" Target="https://example.com/s.xml" TargetMode="External"/>'
            '<Relationship Id="rIdTrav" Target="../word/document.xml"/>'
            '</Relationships>'
        ),
        "ppt/slides/slide1.xml": (
            '<slide xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<a:p><a:r><a:t>第二页正文</a:t></a:r></a:p></slide>'
        ),
        "ppt/slides/slide2.xml": (
            '<slide xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<a:p><a:r><a:t>第一页正文</a:t></a:r></a:p></slide>'
        ),
        "word/document.xml": '<secret/>',
    })
    (tmp_path / "reordered.pptx").write_bytes(pptx_data)
    pref = FileRef(id="fil_rp", path="reordered.pptx", name="reordered.pptx",
                   mime="application/octet-stream", size=len(pptx_data), origin="evt_1")
    p1 = await file_preview.preview(tmp_path, pref, page_start=1, page_end=1)
    p2 = await file_preview.preview(tmp_path, pref, page_start=2, page_end=2)
    assert p1["total_pages"] == 2 and p1["page_range"] == [1, 1] and p1["text"] == "[幻灯片 1]\n第一页正文"
    assert p2["total_pages"] == 2 and p2["page_range"] == [2, 2] and p2["text"] == "[幻灯片 2]\n第二页正文"

    # XLSX reordered as [sheet2 ("摘要"), sheet1 ("明细")] with empty second sheet
    empty_sheet = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>'
    xlsx_data = office_zip({
        "xl/workbook.xml": (
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="摘要" sheetId="2" r:id="rId2"/>'
            '<sheet name="明细" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Target="/xl/worksheets/sheet2.xml"/>'
            '</Relationships>'
        ),
        "xl/worksheets/sheet1.xml": empty_sheet,
        "xl/worksheets/sheet2.xml": (
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row><c r="A1" t="inlineStr"><is><t>首表</t></is></c></row></sheetData></worksheet>'
        ),
    })
    (tmp_path / "reordered.xlsx").write_bytes(xlsx_data)
    xref = FileRef(id="fil_rx", path="reordered.xlsx", name="reordered.xlsx",
                   mime="application/octet-stream", size=len(xlsx_data), origin="evt_1")
    s1 = await file_preview.preview(tmp_path, xref, page_start=1, page_end=1)
    s2 = await file_preview.preview(tmp_path, xref, page_start=2, page_end=2)
    assert s1["total_pages"] == 2 and s1["page_range"] == [1, 1]
    assert s1["text"] == "[工作表 1: 摘要]\n首表"
    assert s2["total_pages"] == 2 and s2["page_range"] == [2, 2]
    assert s2["text"] == "[工作表 2: 明细]"


async def test_xlsx_sparse_columns_and_streaming_slice_bounded(tmp_path):
    from hypo_agent.tools import file_preview

    # Huge sparse column jump A -> XFD across 200 rows + huge repeated shared string
    rows_xml = "".join(
        f'<row r="{i}"><c r="A{i}" t="s"><v>0</v></c><c r="XFD{i}"><v>{i}</v></c></row>'
        for i in range(1, 201)
    )
    xlsx_data = office_zip({
        "xl/sharedStrings.xml": (
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<si><t>{"S" * 2000}</t></si></sst>'
        ),
        "xl/worksheets/sheet1.xml": (
            f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetData>{rows_xml}</sheetData></worksheet>'
        ),
    })
    (tmp_path / "sparse.xlsx").write_bytes(xlsx_data)
    ref = FileRef(id="fil_sparse", path="sparse.xlsx", name="sparse.xlsx",
                  mime="application/octet-stream", size=len(xlsx_data), origin="evt_1")
    out = await file_preview.preview(tmp_path, ref, offset=0, limit=8)
    assert out["preview_status"] == "ok" and out["truncated"] is True
    assert out["returned_chars"] == 8 and len(out["text"]) == 8
    assert "total_chars" not in out and out["next_offset"] == 8

    # Verify normal sparse columns (A..K) preserve exact header-to-cell alignment
    from xml.etree import ElementTree
    headers = "".join(f'<c r="{chr(ord("A") + idx)}1"><v>{chr(ord("A") + idx)}</v></c>' for idx in range(11))
    align_doc = ElementTree.fromstring(
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        f'<row r="1">{headers}</row>'
        '<row r="2"><c r="A2"><v>r2</v></c><c r="K2"><v>valK</v></c></row>'
        '<row r="3"><c r="A3"><v>r3</v></c><c r="I3"><v>valI</v></c></row>'
        '</sheetData></worksheet>'
    )
    align_lines = "".join(file_preview.xlsx_rows(align_doc, [])).rstrip("\n").splitlines()
    hdr_cols = align_lines[0].split("\t")
    row2_cols = align_lines[1].split("\t")
    row3_cols = align_lines[2].split("\t")
    assert hdr_cols[row2_cols.index("valK")] == "K"
    assert hdr_cols[row3_cols.index("valI")] == "I"

    # Verify extreme sparse jump (A1 -> XFD1) stays bounded AND explicitly annotates target column XFD
    extreme_doc = ElementTree.fromstring(
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row><c r="A1"><v>1</v></c><c r="XFD1"><v>2</v></c></row></sheetData></worksheet>'
    )
    rendered = "".join(file_preview.xlsx_rows(extreme_doc, [])).rstrip("\n")
    assert rendered == "1\t[空 16382 列→XFD]\t2"


async def test_original_image_fetch_failure_does_not_suggest_retry(ctx, active_delivery):
    from PIL import Image
    from hypo_agent.shared.adapter_transport import AdapterFailure
    from hypo_agent.schema import Error
    from hypo_agent.tools import attachments

    node, delivery = active_delivery
    buf = BytesIO()
    Image.new("RGB", (640, 320), (10, 20, 30)).save(buf, "PNG")
    prev_bytes = buf.getvalue()
    (ctx.store.path / "files" / "prev_only.png").write_bytes(prev_bytes)

    channel = Channel(id="v1_chan", endpoint="http://adapter/v1_chan", token="tok",
                      seen_from="owner", self_account="owner", adapter_kind="channel_v1")
    ctx.config.current.channels.channels.append(channel)
    evt = RawEvent(
        dedup_key="v1_chan:msg_orig_fail", occurred_at=ctx.now(), seen_from="owner",
        from_self=False, place=Place(id="room", kind="group", title="群"),
        sender=Sender(account="u1", display_name="成员"),
        content=[RawContent(type="text", text="[图片]")],
    )
    stored_evt, = await ctx.inbox.accept("v1_chan", [evt])
    ref = FileRef(
        id=new_id("fil"), path="prev_only.png", name="prev_only.png", mime="image/png",
        size=len(prev_bytes), origin=stored_evt.id,
        preview_only=True, asset_id="asset_orig_1",
        original_width=2400, original_height=1200,
    )
    ctx.store.files.put(ref)

    async def fail_call(*args, **kwargs):
        raise AdapterFailure(Error(code="not_found", message="expired", retryable=False))

    monkey = pytest.MonkeyPatch()
    monkey.setattr(attachments, "call", fail_call)
    try:
        out = (await invoke(ctx, node, delivery, "archive.read", "orig-fail",
                            {"id": ref.id, "original": True}))["item"]["data"]
    finally:
        monkey.undo()

    assert out["preview_status"] == "ok"
    assert out["original_fetch_failed"] is True
    assert "本次原图补拉未成功" in out["text"]
    assert "等比缩放预览图" in out["text"]
    assert "archive.read(" not in out["text"]
    assert out["image"]["mime_type"] == "image/png"


def test_archive_read_args_rejects_bool_pagination():
    from pydantic import ValidationError
    from hypo_agent.schema.tool_args import ArchiveReadArgs

    for field in ("page_start", "page_end", "offset", "limit"):
        for bad in (True, False):
            with pytest.raises(ValidationError):
                ArchiveReadArgs(id="fil_1", **{field: bad})
