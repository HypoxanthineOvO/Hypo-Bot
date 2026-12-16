import asyncio
import base64
import hashlib
import json

import httpx
import pytest

from adapters.qqbot.client import PROACTIVE_DENIED, MessageReceipt

from .conftest import ACCESS, SECRET, send_body, text_part


async def test_markdown_fallback_preserves_reply_fields_and_idempotence(application, group_message):
    bodies = []

    def handler(request):
        assert request.url.path == "/v2/groups/group-a/messages"
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(403, json={"code": 40034012, "message": SECRET})
        return httpx.Response(200, json={"id": "sent-plain"})

    async with application(handler) as (api, adapter, _):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        body = send_body(text_part("# 标题\n**文字** 与 [链接](https://example.com)"), reply_to="msg-a")
        result = await api.post("/qq/v1/send", json=body)
        assert result.status_code == 200 and result.json() == {"channel_message_id": "sent-plain"}
        assert (await api.post("/qq/v1/send", json=body)).json() == result.json()
        assert (await api.post("/qq/v1/send", json=send_body(text_part("different")))).status_code == 409
        assert (await api.get("/qq/v1/send/snd-1")).json() == {"state": "sent", "channel_message_id": "sent-plain"}
        assert (await api.get("/qq/v1/health")).json()["last_sent_at"]
        assert adapter.ledger.reply_context("group-a").count == 1
    fields = {"msg_id": "msg-a", "msg_seq": 1, "message_reference": {"message_id": "123456"}}
    assert bodies == [
        {"msg_type": 2, "markdown": {"content": body["content"][0]["text"]}, **fields},
        {"msg_type": 0, "content": "【标题】\n文字 与 链接（https://example.com）", **fields},
    ]


async def test_markdown_disabled_and_c2c(application):
    bodies = []

    def handler(request):
        assert request.url.path == "/v2/users/user-a/messages"
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "sent-c2c"})

    async with application(handler, binding={"markdown_support": False}) as (api, adapter, _):
        caps = (await api.get("/qq/v1/capabilities")).json()
        assert caps["render_markdown_plain"] is True
        await adapter.dispatch("C2C_MESSAGE_CREATE", {"id": "c2c", "author": {"user_openid": "user-a"},
                                                     "content": "hi"})
        response = await api.post("/qq/v1/send", json=send_body(
            text_part("> **hello**\n- `x_y` and ~~strike~~"), place="user-a",
        ))
        assert response.status_code == 200
    assert bodies == [{"msg_type": 0, "content": "▎hello\n• x_y and strike", "msg_seq": 1, "msg_id": "c2c"}]


@pytest.mark.parametrize(("filename", "mime", "file_type"), [
    ("sample.png", "image/png", 1), ("sample.mov", None, 2), ("sample.silk", None, 3),
    ("sample.pdf", "application/pdf", 4),
])
async def test_inline_upload_for_every_media_type(application, filename, mime, file_type):
    calls = []
    data = b"hello"

    def handler(request):
        payload = json.loads(request.content)
        calls.append((request.url.path, payload))
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json={"file_info": "opaque-file-info"})
        return httpx.Response(200, json={"id": "sent-media"})

    async with application(handler, options={"inline_upload_max_bytes": len(data)}) as (api, adapter, _):
        path = adapter.root / filename
        path.write_bytes(data)
        response = await api.post("/qq/v1/send", json=send_body({"type": "file", "path": filename, "mime": mime}))
        assert response.status_code == 200
    assert calls == [
        ("/v2/groups/group-a/files", {"file_type": file_type, "srv_send_msg": False,
                                     "file_name": filename, "file_data": base64.b64encode(data).decode()}),
        ("/v2/groups/group-a/messages", {"msg_type": 7, "media": {"file_info": "opaque-file-info"}, "msg_seq": 1}),
    ]


async def test_mixed_markdown_chunks_url_and_local_media_share_sequence(application, group_message):
    calls = []

    def handler(request):
        calls.append((request.url.path, json.loads(request.content)))
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json={"file_info": f"info-{len(calls)}"})
        return httpx.Response(200, json={"id": f"id-{len(calls)}"})

    async with application(handler) as (api, adapter, _):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        local = adapter.root / "voice.amr"
        local.write_bytes(b"fake audio")
        url = "https://cdn.example/something?signature=fake"
        text = "**abc**\n" + ("长" * 2008)
        body = send_body(text_part(text), {"type": "video", "path": url}, {"type": "voice", "path": str(local)})
        response = await api.post("/qq/v1/send", json=body)
        assert response.status_code == 200 and response.json()["channel_message_id"] == "id-6"
        assert adapter.ledger.reply_context("group-a").count == 4
        assert calls[2][1] == {"file_type": 2, "srv_send_msg": False, "url": url}
        assert calls[4][1]["file_type"] == 3
        messages = [payload for path, payload in calls if path.endswith("/messages")]
        assert [payload["msg_type"] for payload in messages] == [0, 0, 7, 7]
        assert [payload["msg_seq"] for payload in messages] == [1, 2, 3, 4]
        assert [payload["msg_id"] for payload in messages] == ["msg-a"] * 4
        assert all("message_reference" not in payload for payload in messages)
        assert "".join(payload["content"] for payload in messages[:2]) == text.replace("**abc**", "【abc】")
        second = await api.post("/qq/v1/send", json=send_body(text_part("again"), snd_id="snd-next"))
        assert second.status_code == 200
        assert calls[-1][1]["msg_seq"] == 5
        assert calls[-1][1]["msg_id"] == "msg-a"
        assert "message_reference" not in calls[-1][1]
        third = await api.post("/qq/v1/send", json=send_body(text_part("new mode"), snd_id="snd-3"))
        assert third.status_code == 200
        assert "msg_id" not in calls[-1][1]


async def test_chunks_prepare_put_finish_and_publish(application):
    data = b"hello world!"
    calls = []
    attempted_parts = set()

    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        calls.append(path)
        assert request.method == ("PUT" if request.url.host == "cos.example" else "POST")
        if request.method == "PUT":
            index = int(path)
            assert request.content == data[(index - 1) * 5:index * 5]
            assert "Authorization" not in request.headers
            assert request.url.params["signature"] == "mock"
            return httpx.Response(200)
        payload = json.loads(request.content)
        if path == "upload_prepare":
            assert payload == {
                "file_type": 4, "file_name": "sample.zip", "file_size": str(len(data)),
                "md5": hashlib.md5(data).hexdigest(), "sha1": hashlib.sha1(data).hexdigest(),
                "md5_10m": hashlib.md5(data).hexdigest(),
            }
            return httpx.Response(200, json={"code": 0, "data": {
                "upload_id": "upload-a", "block_size": 5, "retry_timeout": 3,
                "parts": [{"part_index": i, "presigned_url": f"https://cos.example/{i}?signature=mock"}
                          for i in (3, 1, 2)],
            }})
        if path == "upload_part_finish":
            index = payload["part_index"]
            chunk = data[(index - 1) * 5:index * 5]
            assert payload == {"upload_id": "upload-a", "part_index": index,
                               "block_size": str(len(chunk)), "md5": hashlib.md5(chunk).hexdigest()}
            if index == 2 and index not in attempted_parts:
                attempted_parts.add(index)
                return httpx.Response(400, json={"biz_code": 40093001})
            return httpx.Response(200, json={"code": 0})
        if path == "files":
            assert payload == {"upload_id": "upload-a", "srv_send_msg": False}
            return httpx.Response(200, json={"file_info": "from-chunks"})
        assert path == "messages"
        assert payload == {"msg_type": 7, "media": {"file_info": "from-chunks"}, "msg_seq": 1}
        return httpx.Response(200, json={"id": "sent-chunks"})

    async with application(handler, options={"inline_upload_max_bytes": 5}) as (api, adapter, _):
        (adapter.root / "sample.zip").write_bytes(data)
        body = send_body({"type": "file", "path": "sample.zip"}, place="user-a")
        result = await api.post("/qq/v1/send", json=body)
        assert result.status_code == 200 and result.json() == {"channel_message_id": "sent-chunks"}
    assert calls == ["upload_prepare", "1", "upload_part_finish", "2", "upload_part_finish",
                     "upload_part_finish", "3", "upload_part_finish", "files", "messages"]


async def test_daily_limit_is_terminal_and_large_files_rejected_locally(application):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(400, json={"code": 999, "err_code": 40093002, "message": ACCESS})

    async with application(handler, options={"inline_upload_max_bytes": 2, "max_upload_bytes": 5}) as (api, adapter, _):
        (adapter.root / "in-limit.pdf").write_bytes(b"123")
        (adapter.root / "big.pdf").write_bytes(b"123456")
        quota = send_body({"type": "file", "path": "in-limit.pdf"})
        for _ in range(2):
            response = await api.post("/qq/v1/send", json=quota)
            assert response.status_code == 429
            assert response.json()["code"] == "rate_limited"
            assert response.json()["retryable"] is False
            assert response.headers["X-Hypo-Send-Outcome"] == "not_sent"
            assert ACCESS not in response.text
        big = await api.post("/qq/v1/send", json=send_body({"type": "file", "path": "big.pdf"}, snd_id="snd-large"))
        assert big.status_code == 400 and big.json()["retryable"] is False
        assert adapter.ledger.send_record("snd-1").error_code == "upload_daily_limit"
        assert adapter.ledger.send_record("snd-large").error_code == "file_too_large"
    assert calls == ["/v2/groups/group-a/upload_prepare"]


async def test_expired_passive_window_records_terminal_proactive_denial(application, group_message):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(400, json={"code": 40034105, "message": SECRET})

    async with application(handler) as (api, adapter, _):
        clock = [2000.0]
        adapter.clock = lambda: clock[0]
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        clock[0] += 3601
        body = send_body(text_part("expired"))
        for _ in range(2):
            result = await api.post("/qq/v1/send", json=body)
            assert result.status_code == 403
            assert result.json() == {"code": "forbidden", "message": PROACTIVE_DENIED, "retryable": False}
        status = await api.get("/qq/v1/send/snd-1")
        assert status.json()["state"] == "not_seen"
        assert adapter.ledger.send_record("snd-1").state == "failed"
        assert adapter.ledger.reply_context("group-a").count == 0
    assert calls == [{"msg_type": 0, "content": "expired", "msg_seq": 1}]


async def test_upstream_expired_msgid_switches_to_proactive_once(application, group_message):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(400, json={"err_code": 40034005})
        return httpx.Response(200, json={"id": "proactive-ok"})

    async with application(handler) as (api, adapter, _):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        response = await api.post("/qq/v1/send", json=send_body(text_part("fallback")))
        assert response.status_code == 200
        assert adapter.ledger.reply_context("group-a").count == 5
    assert calls[0]["msg_id"] == "msg-a"
    assert calls[1] == {"msg_type": 0, "content": "fallback", "msg_seq": 1}


@pytest.mark.parametrize("denied", [False, True])
async def test_passive_budget_is_used_before_proactive_remainder(application, group_message, denied):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 2 and denied:
            return httpx.Response(400, json={"code": 40034105})
        return httpx.Response(200, json={"id": f"id-{len(calls)}"})

    async with application(handler, options={"max_passive_replies": 1}) as (api, adapter, _):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        response = await api.post("/qq/v1/send", json=send_body(text_part("甲" * 2000 + "乙")))
        assert response.status_code == (409 if denied else 200)
        assert adapter.ledger.reply_context("group-a").count == 1
        if denied:
            assert response.json()["code"] == "duplicate"
            assert (await api.get("/qq/v1/send/snd-1")).json()["code"] == "duplicate"
    assert [call["msg_seq"] for call in calls] == [1, 2]
    assert calls[0]["msg_id"] == "msg-a" and "msg_id" not in calls[1]
    assert [call["content"] for call in calls] == ["甲" * 2000, "乙"]


async def test_group_and_direct_use_distinct_passive_windows(application, group_message):
    messages = []

    def handler(request):
        messages.append(json.loads(request.content))
        return httpx.Response(200, json={"id": str(len(messages))})

    async with application(handler, options={"group_passive_reply_ttl_s": 60,
                                             "direct_passive_reply_ttl_s": 240}) as (api, adapter, _):
        clock = [1000.0]
        adapter.clock = lambda: clock[0]
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        await adapter.dispatch("C2C_MESSAGE_CREATE", {"id": "direct-id", "author": {"user_openid": "user-a"},
                                                       "content": "问题"})
        clock[0] += 61
        group = send_body(text_part("群聊"))
        direct = {**send_body(text_part("私聊")), "snd_id": "snd-direct", "place_id": "user-a"}
        assert (await api.post("/qq/v1/send", json=group)).status_code == 200
        assert (await api.post("/qq/v1/send", json=direct)).status_code == 200
    assert "msg_id" not in messages[0] and messages[1]["msg_id"] == "direct-id"


async def test_definite_retry_continues_only_unsent_parts_across_restart(application, group_message):
    calls = []

    def handler(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) == 2:
            return httpx.Response(429)
        return httpx.Response(200, json={"id": f"id-{len(calls)}"})

    body = send_body(text_part("one"), text_part("two"))
    async with application(handler) as (api, adapter, _):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        response = await api.post("/qq/v1/send", json=body)
        assert response.status_code == 429
        assert response.json()["retryable"] is True
        assert adapter.ledger.reply_context("group-a").count == 1
        assert adapter.ledger.send_record("snd-1").next_part == 1
    async with application(handler) as (api, adapter, _):
        response = await api.post("/qq/v1/send", json=body)
        assert response.status_code == 200
        assert adapter.ledger.reply_context("group-a").count == 2
    assert [payload["msg_seq"] for payload in calls] == [1, 2, 2]
    assert [payload["content"] for payload in calls] == ["one", "two", "two"]


async def test_lost_receipt_never_replays_across_restart(application, group_message):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        raise httpx.ReadTimeout(SECRET, request=request)

    body = send_body(text_part("unknown"))
    async with application(handler) as (api, adapter, _):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        assert (await api.post("/qq/v1/send", json=body)).status_code == 503
        assert adapter.ledger.reply_context("group-a").count == 1
    async with application(handler) as (api, adapter, _):
        for response in (await api.post("/qq/v1/send", json=body), await api.get("/qq/v1/send/snd-1")):
            assert response.status_code == 503 and SECRET not in response.text
            assert "X-Hypo-Send-Outcome" not in response.headers
        assert adapter.ledger.send_record("snd-1").state == "unknown"
    assert len(calls) == 1


async def test_send_validation_prevents_traversal_and_non_allowlisted_targets(application, tmp_path):
    async with application() as (api, adapter, _):
        outside = tmp_path / "outside.txt"
        outside.write_text("secret")
        (adapter.root / "link.txt").symlink_to(outside)
        denied = await api.post("/qq/v1/send", json=send_body(text_part("no"), place="group-unlisted"))
        assert denied.status_code == 403
        for index, path in enumerate(["../outside.txt", str(outside), "link.txt", "https://u:p@host/file"]):
            rejected = await api.post("/qq/v1/send", json=send_body({"type": "file", "path": path}, snd_id=str(index)))
            assert rejected.status_code == 400
            assert str(outside) not in rejected.text


async def test_upload_failure_allows_retry_after_already_delivered_text(application, group_message):
    calls = []
    upload_attempts = 0

    def handler(request):
        nonlocal upload_attempts
        body = json.loads(request.content)
        calls.append((request.url.path.rsplit("/", 1)[-1], body))
        if request.url.path.endswith("/files"):
            upload_attempts += 1
            if upload_attempts == 1:
                return httpx.Response(502, json={"message": ACCESS})
            return httpx.Response(200, json={"file_info": "mock-image"})
        return httpx.Response(200, json={"id": f"id-{len(calls)}"})

    async with application(handler) as (api, adapter, _):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        (adapter.root / "image.png").write_bytes(b"mock")
        payload = send_body(text_part("first"), {"type": "file", "path": "image.png"})
        first = await api.post("/qq/v1/send", json=payload)
        assert first.status_code == 503 and first.json()["retryable"] is True
        assert adapter.ledger.send_record("snd-1").next_part == 1
        assert ACCESS not in first.text
        result = await api.post("/qq/v1/send", json=payload)
        assert result.status_code == 200
    assert [part for part, _ in calls] == ["messages", "files", "files", "messages"]
    assert [body["msg_seq"] for part, body in calls if part == "messages"] == [1, 2]


async def test_concurrent_sends_serialize_and_reuse_identical_receipts(application, group_message):
    requests = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def send(kind, place, payload):
        requests.append(payload)
        if len(requests) == 1:
            entered.set()
            await release.wait()
        return MessageReceipt(f"id-{len(requests)}")

    async with application() as (api, adapter, _):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        adapter.client.send_message = send
        first = send_body(text_part("first"))
        second = send_body(text_part("second"), snd_id="snd-2")
        first_send = asyncio.create_task(api.post("/qq/v1/send", json=first))
        await entered.wait()
        same_send = asyncio.create_task(api.post("/qq/v1/send", json=first))
        second_send = asyncio.create_task(api.post("/qq/v1/send", json=second))
        await asyncio.sleep(0)
        assert len(requests) == 1
        assert (await api.get("/qq/v1/send/snd-1")).status_code == 503
        release.set()
        original, repeated, following = await asyncio.gather(first_send, same_send, second_send)
        assert original.json() == repeated.json() == {"channel_message_id": "id-1"}
        assert following.json() == {"channel_message_id": "id-2"}
        assert adapter.ledger.reply_context("group-a").count == 2
    assert [request["msg_seq"] for request in requests] == [1, 2]


async def test_connection_failure_is_known_before_effect_and_can_retry(application, group_message):
    attempts = []

    def handler(request):
        attempts.append(json.loads(request.content))
        if len(attempts) == 1:
            raise httpx.ConnectTimeout(SECRET, request=request)
        return httpx.Response(200, json={"id": "sent"})

    async with application(handler) as (api, adapter, _):
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        body = send_body(text_part("try"))
        initial = await api.post("/qq/v1/send", json=body)
        assert initial.status_code == 504 and initial.json()["retryable"] is True
        assert initial.headers["X-Hypo-Send-Outcome"] == "not_sent"
        assert SECRET not in initial.text
        assert (await api.post("/qq/v1/send", json=body)).status_code == 200
    assert len(attempts) == 2 and attempts[0] == attempts[1]


@pytest.mark.parametrize(("text", "kind"), [("普通消息", 0), ("**重点**", 2), ("- 列表", 2), ("[链接](https://example.com)", 2), ("`code`", 2)])
async def test_markdown_only_when_formatted(application, text, kind):
    calls = []
    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "sent"})
    async with application(handler) as (api, _, _):
        assert (await api.post("/qq/v1/send", json=send_body(text_part(text)))).status_code == 200
    assert calls[0]["msg_type"] == kind
