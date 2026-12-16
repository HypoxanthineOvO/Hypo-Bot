import asyncio
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from adapters.wechat import service
from .conftest import client
from .test_assistant_send import make_send_app


PLACE_ID = "10000000003@chatroom"


def message(*bubbles, files=()):
    return {"snd_id": "snd_bubbles", "place_id": PLACE_ID,
            "content": [{"type": "text", "text": text} for text in bubbles] + list(files)}


async def test_single_bubble_retains_legacy_key_and_body(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        body = message("  保留原样  ")
        first = await c.post("/wechat/v1/send", json=body)
        second = await c.post("/wechat/v1/send", json=body)
        assert first.status_code == second.status_code == 200 and first.json() == second.json()
        send, = fake.state.send_calls
        assert (send["idempotency_key"], send["text"]) == ("wechat:snd_bubbles", "  保留原样  ")


@pytest.mark.parametrize("bubbles,expected", [
    ((" 第一段 ", "  ", "第二段"), ["第一段", "第二段"]),
    (("第一段", "第二段", "第三段"), ["第一段", "第二段", "第三段"]),
    (("第一段", "第二段", "第三段", "第四段", "第五段"), ["第一段", "第二段", "第三段\n第四段\n第五段"]),
    (("段" * 3000 + "。\n\n" + "乙" * 8500,),
     ["段" * 3000 + "。\n\n", "乙" * 4000, "乙" * 4000, "乙" * 500]),
])
async def test_ordered_bubbles_are_spaced_capped_and_idempotent(tmp_path, fake, monkeypatch, bubbles, expected):
    app, _ = make_send_app(tmp_path, fake.url)
    pauses = []

    async def sleep(delay):
        if delay == .35:
            seen = list(fake.state.send_tasks.values())
            assert all(entry["wire"]["state"] == "accepted" for entry in seen)
            pauses.append(len(seen))
        else:
            await asyncio.sleep(delay)

    monkeypatch.setattr(service, "asyncio", SimpleNamespace(sleep=sleep))
    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        result = await c.post("/wechat/v1/send", json=message(*bubbles))
        again = await c.post("/wechat/v1/send", json=message(*bubbles))
        status = await c.get("/wechat/v1/send/snd_bubbles")
        assert result.status_code == again.status_code == status.status_code == 200
        assert result.json() == again.json()
    assert pauses == list(range(1, len(expected)))
    assert [call["text"] for call in fake.state.send_calls] == expected
    assert [call["idempotency_key"] for call in fake.state.send_calls] == [
        f"wechat:snd_bubbles:part:{idx}" for idx in range(len(expected))]
    assert status.json() == {"state": "sent", "channel_message_id": result.json()["channel_message_id"]}


async def test_text_before_attachment_with_distinct_keys(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    binding, _ = app.state.adapter.bindings["wechat"]
    binding.allow_send_files = True
    binding.multi_bubble_delay_s = 0
    files = tmp_path / "files"
    files.mkdir()
    path = files / "report.txt"
    path.write_text("模拟报告")
    part = {"type": "file", "file_id": "fil_report", "path": path.name, "name": path.name,
            "mime": "text/plain", "size": path.stat().st_size}
    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        result = await c.post("/wechat/v1/send", json=message("结论", "附件说明", files=[part]))
        assert result.status_code == 200
    calls = fake.state.send_calls
    assert [call["kind"] for call in calls] == ["text", "text", "file"]
    assert [call["idempotency_key"] for call in calls] == [
        "wechat:snd_bubbles:part:0", "wechat:snd_bubbles:part:1", "wechat:snd_bubbles:file:0"]
    assert calls[-1]["path"] == str(path)
    assert result.json()["channel_message_id"] == "wxmsg_sndtask_3"


async def test_status_tracks_multipart_jobs_before_post_returns(tmp_path, fake, monkeypatch):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    binding, _ = adapter.bindings["wechat"]
    binding.allow_send_files = True
    files = tmp_path / "files"
    files.mkdir()
    path = files / "clip.mp4"
    path.write_bytes(b"mock clip")
    part = {"type": "file", "file_id": "fil_clip", "path": path.name, "mime": "video/mp4"}
    sender = adapter.senders["wechat"]
    create_file, get_task = sender.create_file_send_task, sender.get_send_task
    submitting_file = asyncio.Event()
    release_file = asyncio.Event()
    polling_file = asyncio.Event()

    async def pause_file_creation(*args, **kwargs):
        submitting_file.set()
        await release_file.wait()
        return await create_file(*args, **kwargs)

    async def pause_post_poll(task_id, *, wait_ms=None):
        if task_id == "sndtask_2" and not polling_file.is_set():
            polling_file.set()
            await asyncio.Future()
        return await get_task(task_id, wait_ms=wait_ms)

    monkeypatch.setattr(sender, "create_file_send_task", pause_file_creation)
    monkeypatch.setattr(sender, "get_send_task", pause_post_poll)
    fake.state.send_sequences["wechat:snd_bubbles:file:0"] = ["queued", "queued", "accepted"]

    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        post = asyncio.create_task(c.post("/wechat/v1/send", json=message("先发说明", files=[part])))
        try:
            await asyncio.wait_for(submitting_file.wait(), 2)
            with closing(sqlite3.connect(tmp_path / "data" / "adapter.db")) as db:
                progress = db.execute("SELECT task_id, channel_message_id FROM wechat_sends").fetchone()
            assert progress == ("sndtask_1", "wxmsg_sndtask_1")
            partial = await c.get("/wechat/v1/send/snd_bubbles")
            assert partial.status_code == 503 and "已发送部分内容" in partial.json()["message"]

            release_file.set()
            await asyncio.wait_for(polling_file.wait(), 2)
            assert adapter._get_send_row("wechat", "snd_bubbles")[1:4] == (
                "sndtask_2", "submitting_parts_last", "wxmsg_sndtask_1")
            pending = await c.get("/wechat/v1/send/snd_bubbles")
            assert pending.status_code == 503 and pending.json()["retryable"]
        finally:
            post.cancel()
            await asyncio.gather(post, return_exceptions=True)

        final = await c.get("/wechat/v1/send/snd_bubbles")
        assert final.status_code == 200
        assert final.json() == {"state": "sent", "channel_message_id": "wxmsg_sndtask_2"}
        again = await c.post("/wechat/v1/send", json=message("先发说明", files=[part]))
        assert again.status_code == 200 and again.json() == {"channel_message_id": "wxmsg_sndtask_2"}
        assert len(fake.state.send_calls) == 2


async def test_inflight_legacy_text_task_keeps_original_key(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        sender = adapter.senders["wechat"]
        task = await sender.create_send_task("wechat", PLACE_ID, "结论\n详情", "wechat:snd_bubbles")
        adapter._save_send_row("wechat", "snd_bubbles", PLACE_ID, task["id"], task["state"])
        result = await c.post("/wechat/v1/send", json=message("结论", "详情"))
        assert result.status_code == 200 and result.json()["channel_message_id"] == "wxmsg_sndtask_1"
    send, = fake.state.send_calls
    assert send["idempotency_key"] == "wechat:snd_bubbles" and send["text"] == "结论\n详情"


async def test_partial_send_remains_unconfirmed_and_reuses_part_ids(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    binding, _ = app.state.adapter.bindings["wechat"]
    binding.multi_bubble_delay_s = 0
    fake.state.send_sequences["wechat:snd_bubbles:part:1"] = ["failed:rejected"]
    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        first = await c.post("/wechat/v1/send", json=message("已收到", "详情", "下一步"))
        status = await c.get("/wechat/v1/send/snd_bubbles")
        again = await c.post("/wechat/v1/send", json=message("已收到", "详情", "下一步"))
        assert first.status_code == status.status_code == again.status_code == 409
        assert "其余内容发送失败" in status.json()["message"] and not status.json()["retryable"]
        assert app.state.adapter._get_send_row("wechat", "snd_bubbles")[2:4] == (
            "partial_failed", "wxmsg_sndtask_1")
    assert len(fake.state.send_tasks) == 2
    assert [call["idempotency_key"] for call in fake.state.send_calls] == [
        "wechat:snd_bubbles:part:0", "wechat:snd_bubbles:part:1"]


async def test_status_resumes_video_after_first_part_times_out(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url, poll_timeout=0.025)
    adapter = app.state.adapter
    adapter.bindings["wechat"][0].allow_send_files = True
    files = tmp_path / "files"
    files.mkdir()
    clip = files / "clip.mp4"
    clip.write_bytes(b"mock video")
    part = {"type": "file", "file_id": "fil_clip", "path": clip.name, "mime": "video/mp4"}
    fake.state.send_sequences["wechat:snd_bubbles:text"] = ["queued"]
    key = ("wechat", "snd_bubbles")

    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        post = await c.post("/wechat/v1/send", json=message("先看说明", files=[part]))
        assert post.status_code == 504
        _, plan = adapter._load_send_plan(*key)
        assert [(item["idempotency_key"], item["job_id"], item["state"]) for item in plan] == [
            ("wechat:snd_bubbles:text", "sndtask_1", "queued"),
            ("wechat:snd_bubbles:file:0", None, "unsubmitted"),
        ]
        assert plan[0]["text"] == "先看说明" and plan[1]["path"] == str(clip)
        background = adapter.send_continuations[key]
        await asyncio.wait_for(background, 2)
        assert [item["kind"] for item in fake.state.send_calls] == ["text"]

    # Reopen the adapter to exercise recovery from the persisted plan alone.
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.bindings["wechat"][0].allow_send_files = True
    fake.state.send_tasks["sndtask_1"]["seq"].append("accepted")
    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        pending = await c.get("/wechat/v1/send/snd_bubbles")
        assert pending.status_code == 503 and "已发送部分内容" in pending.json()["message"]
        await asyncio.wait_for(adapter.send_continuations[key], 2)
        statuses = await asyncio.gather(*(c.get("/wechat/v1/send/snd_bubbles") for _ in range(3)))
        assert all(status.json() == {"state": "sent", "channel_message_id": "wxmsg_sndtask_2"}
                   for status in statuses)
        assert [item["idempotency_key"] for item in fake.state.send_calls] == [
            "wechat:snd_bubbles:text", "wechat:snd_bubbles:file:0"]


@pytest.mark.parametrize("terminal", ["failed:rejected", "rejected", "cancelled", "expired"])
async def test_single_video_terminal_failure_is_confirmed_not_seen(tmp_path, fake, terminal):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.bindings["wechat"][0].allow_send_files = True
    files = tmp_path / "files"
    files.mkdir()
    clip = files / "clip.mp4"
    clip.write_bytes(b"mock video")
    part = {"type": "file", "file_id": "fil_clip", "path": clip.name, "mime": "video/mp4"}
    fake.state.send_sequences["wechat:snd_bubbles:file:0"] = ["queued", terminal]

    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        post = await c.post("/wechat/v1/send", json=message(files=[part]))
        assert post.status_code == 503 and not post.json()["retryable"]
        status = await c.get("/wechat/v1/send/snd_bubbles")
        assert status.status_code == 200 and status.json()["state"] == "not_seen"
        assert status.headers["x-hypo-send-outcome"] == "not_sent"
        assert adapter._get_send_row("wechat", "snd_bubbles")[2] == "failed"
        assert len(fake.state.send_calls) == 1


async def test_long_text_is_cut_once_inside_adapter(tmp_path, fake, monkeypatch):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.bindings["wechat"][0].multi_bubble_delay_s = 0
    text = "甲" * 3500 + "。\n\n" + "乙" * 13000
    calls = []
    chunks = service.text_chunks

    def count_chunks(value, limit):
        calls.append(value)
        return chunks(value, limit)

    monkeypatch.setattr(service, "text_chunks", count_chunks)
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        caps = (await api.get("/wechat/v1/capabilities")).json()
        assert caps["max_text_len"] == 10000  # outbound.prepare delegates splitting at the default budget.
        assert (await api.post("/wechat/v1/send", json=message(text))).status_code == 200
    assert calls == [text]
    assert [part["text"] for part in fake.state.send_calls] == list(chunks(text, 4000))


@pytest.mark.parametrize("stage", ["submit", "poll"])
async def test_explicit_quote_rejection_never_resends_plain_text(tmp_path, fake, stage):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.remember_message_ref("wechat", PLACE_ID, {"id": "up-7", "sourceIds": {"serverId": "7"}})
    if stage == "submit":
        fake.state.reject_quote_code = "unsupported_quote_type"
    else:
        fake.state.send_sequences[PLACE_ID] = ["queued", "failed:unsupported_quote_type"]
    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        body = {**message("引用回复"), "reply_to": {"serverId": "7"}}
        for _ in range(2):
            rejected = await c.post("/wechat/v1/send", json=body)
            assert rejected.status_code in (400, 503)
            assert "unsupported_quote_type" in rejected.json()["message"]
    call, = fake.state.send_calls
    assert call["quote"] == {"messageId": "up-7", "serverId": "7"}


async def test_explicit_quote_checks_message_account_place_and_recall(tmp_path, fake):
    from .fake_hypo_wechat import agent_message

    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    raw = agent_message(7, PLACE_ID, "wxid_friend", "原话")
    adapter.remember_message_ref("wechat-local", PLACE_ID, raw)
    adapter.remember_message_ref("wechat", "other@chatroom", raw)
    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        body = {**message("回复"), "reply_to": "up-7"}
        for change in ({"conversationId": "other@chatroom"}, {"accountId": "wechat-local"},
                       {"recallState": "recalled"}, {"sourceIds": {}}):
            fake.state.details["wechat", "up-7"] = {**raw, **change}
            assert (await c.post("/wechat/v1/send", json=body)).status_code == 400
        assert not fake.state.send_calls
        fake.state.details["wechat", "up-7"] = raw
        assert (await c.post("/wechat/v1/send", json=body)).status_code == 200
        assert fake.state.send_calls[0]["quote"] == {"messageId": "up-7", "serverId": "7"}
        mismatch = {**body, "snd_id": "mismatch", "reply_to": {"messageId": "up-7", "serverId": "99"}}
        assert (await c.post("/wechat/v1/send", json=mismatch)).status_code == 400
        adapter._record_recall("wechat", PLACE_ID, "server", "7", "now")
        recalled = await c.post("/wechat/v1/send", json={**body, "snd_id": "recalled"})
        assert recalled.status_code == 400 and "撤回" in recalled.json()["message"]
        assert len(fake.state.send_calls) == 1


async def test_direct_mention_fails_before_submission(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        body = {**message("提醒"), "place_id": "filehelper", "mentions": ["wxid_friend"]}
        result = await c.post("/wechat/v1/send", json=body)
        assert result.status_code == 400 and not fake.state.send_calls


async def test_explicit_quote_after_image_wins_over_caption_even_on_partial_failure(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    adapter = app.state.adapter
    adapter.bindings["wechat"][0].allow_send_files = True
    adapter.remember_message_ref("wechat", PLACE_ID, {"id": "up-7", "sourceIds": {"serverId": "7"}})
    fake.state.reject_quote_code = "unsupported_quote_type"
    files = tmp_path / "files"
    files.mkdir()
    (files / "pic.png").write_bytes(b"photo")
    body = message("看看这个")
    body["content"].insert(0, {"type": "file", "path": "pic.png", "mime": "image/png"})
    body.update(reply_to="up-7", mentions=["wxid_a"])
    async with app.router.lifespan_context(app), client(app, "core-assistant") as c:
        sent = await c.post("/wechat/v1/send", json=body)
        status = await c.get("/wechat/v1/send/snd_bubbles")
    for response in (sent, status):
        assert response.status_code == 409 and "unsupported_quote_type" in response.json()["message"]
    image, text = fake.state.send_calls
    assert "quote" not in image and "mentions" not in image
    assert text["quote"]["serverId"] == "7" and text["mentions"] == {"userIds": ["wxid_a"]}
