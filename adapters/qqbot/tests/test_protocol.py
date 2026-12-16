import json

import httpx
import pytest

from .conftest import send_body, text_part


async def test_partial_is_never_reported_unsent_and_retries_original_trigger(application, group_message):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        if len(sent) == 2:
            return httpx.Response(429)
        return httpx.Response(200, json={"id": str(len(sent))})

    body = send_body(text_part("first"), text_part("second"), reply_to="msg-a")
    async with application(handler) as (api, adapter, _):
        adapter.clock = lambda: 1000
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        failure = await api.post("/qq/v1/send", json=body)
        assert failure.status_code == 429 and "X-Hypo-Send-Outcome" not in failure.headers
        status = await api.get("/qq/v1/send/snd-1")
        assert status.status_code == 409 and status.json()["retryable"]
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", {**group_message, "id": "b", "msg_idx": "2"})
    async with application(handler) as (api, adapter, _):
        adapter.clock = lambda: 1010
        assert (await api.post("/qq/v1/send", json=body)).status_code == 200
        assert adapter.ledger.reply_context("group-a").count == 0
        assert adapter.ledger.reply_context("group-a", "msg-a").count == 2
    assert [p["content"] for p in sent] == ["first", "second", "second"]
    assert sent[1] == sent[2] and sent[2]["msg_id"] == "msg-a"


@pytest.mark.parametrize("status,code", [
    (408, 40034005), (502, 40034005), (500, 40034012), (400, 40054005),
    (400, 40034024), (400, 40034025), (400, 40034100), (403, 40034006), (400, 100),
])
async def test_no_blind_markdown_or_proactive_retry(application, group_message, status, code):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(status, json={"code": code})

    async with application(handler) as (api, adapter, _):
        adapter.clock = lambda: 1000
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        response = await api.post("/qq/v1/send", json=send_body(text_part("**hello**")))
        assert len(calls) == 1
        if status >= 500 or status == 408 or code == 40054005:
            assert "X-Hypo-Send-Outcome" not in response.headers
            assert adapter.ledger.send_record("snd-1").state == "unknown"
        else:
            assert response.headers["X-Hypo-Send-Outcome"] == "not_sent"


@pytest.mark.parametrize("direct,budget", [(True, 4), (False, 5)])
async def test_passive_limits_age_and_proactive_has_no_quote(application, group_message, direct, budget):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": f"receipt-{len(sent)}"})

    place = "user-a" if direct else "group-a"
    event = "C2C_MESSAGE_CREATE" if direct else "GROUP_MESSAGE_CREATE"
    payload = {**group_message, "author": {"user_openid": place}} if direct else group_message
    async with application(handler) as (api, adapter, _):
        now = adapter.clock()
        await adapter.dispatch(event, payload)
        adapter.clock = lambda: now + 3598
        parts = [text_part(str(i)) for i in range(budget + 1)]
        assert (await api.post("/qq/v1/send", json=send_body(*parts, place=place))).is_success
        assert [p.get("msg_id") for p in sent] == ["msg-a"] * budget + [None]
        assert all("message_reference" not in p for p in sent)
        await adapter.dispatch(event, {**payload, "id": "late"})
        adapter.clock = lambda: now + 3599  # original timestamp was one second earlier
        body = send_body(text_part("proactive"), place=place, snd_id="b", reply_to="late")
        assert (await api.post("/qq/v1/send", json=body)).is_success
        assert "msg_id" not in sent[-1]
        assert sent[-1]["message_reference"] == {"message_id": "123456"}


async def test_explicit_reference_and_mentions_bound_to_place_and_first_part(application, group_message):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": f"out-{len(sent)}", "ext_info": {"ref_idx": len(sent)}})

    async with application(handler, binding={"allowed_groups": ["group-a", "group-b"]}) as (api, adapter, _):
        await adapter.dispatch("GROUP_MESSAGE_CREATE", group_message)
        await adapter.dispatch("GROUP_MESSAGE_CREATE", {**group_message, "id": "msg-b", "msg_idx": "new"})
        body = send_body(text_part("hello"), text_part("again"), reply_to="qq:msg-a", mentions=["member-a"])
        assert (await api.post("/qq/v1/send", json=body)).is_success
        assert sent[0] == {"msg_type": 2, "markdown": {"content": '<qqbot-at-user id="member-a" /> hello'},
                           "message_reference": {"message_id": "123456"}, "msg_id": "msg-a", "msg_seq": 1}
        assert sent[1] == {"msg_type": 0, "content": "again", "msg_id": "msg-a", "msg_seq": 2}
        parts = (await api.get("/qq/v1/send/snd-1/detail")).json()["parts"]
        assert [p["mentions_applied"] for p in parts] == [True, False]
        assert [p["ref_idx"] for p in parts] == ["1", "2"]
        for args in [{"reply_to": "msg-a"}, {"mentions": ["member-a"]}, {"mentions": ['a" />']}]:
            invalid = send_body(text_part("no"), **args, snd_id="bad", place="group-b")
            assert (await api.post("/qq/v1/send", json=invalid)).status_code == 400
        body = send_body(text_part("follow up"), snd_id="other", reply_to={"messageId": "out-1"})
        assert (await api.post("/qq/v1/send", json=body)).is_success
        assert sent[2]["message_reference"] == {"message_id": "1"} and "msg_id" not in sent[2]
        await adapter.dispatch("GROUP_MESSAGE_CREATE", {
            **group_message, "id": "msg-c", "message_scene": {"ext": ["msg_idx=next", "ref_msg_idx=2"]},
        })
        assert adapter.store.pending("qq")[-1].reply_to == "out-2"


async def test_markdown_rejected_once_then_expired_keeps_explicit_quote(application, group_message):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        if len(sent) < 3:
            return httpx.Response(400, json={"code": [40034090, 40034005][len(sent) - 1]})
        return httpx.Response(200, json={"id": "done"})

    async with application(handler) as (api, adapter, _):
        await adapter.dispatch("GROUP_MESSAGE_CREATE", group_message)
        body = send_body(text_part("[link](https://example.org)"), reply_to="msg-a", mentions=["member-a"])
        assert (await api.post("/qq/v1/send", json=body)).is_success
        part, = (await api.get("/qq/v1/send/snd-1/detail")).json()["parts"]
        assert not part["mentions_applied"]
    assert [p["msg_type"] for p in sent] == [2, 0, 0]
    assert sent[-1] == {"msg_type": 0, "content": "link（https://example.org）",
                        "msg_seq": 1, "message_reference": {"message_id": "123456"}}


async def test_long_markdown_is_rendered_before_chunking(application):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": f"r-{len(sent)}"})

    url = "https://example.org/abc"
    text = "长" * 1990 + f"[文档]({url})\n```py\n" + "x" * 2010 + "\n```"
    async with application(handler) as (api, _, _):
        assert (await api.post("/qq/v1/send", json=send_body(text_part(text)))).is_success
    assert all(p["msg_type"] == 0 and len(p["content"]) <= 2000 for p in sent)
    assert any(url in p["content"] for p in sent)
    assert "```" not in "".join(p["content"] for p in sent)


async def test_nested_zero_based_upload_uses_reported_delay_and_original_indices(application, monkeypatch):
    import asyncio

    delays, puts, finished = [], [], []

    async def sleep(seconds):
        delays.append(seconds)

    def handler(request):
        if request.method == "PUT":
            puts.append((request.url.path, request.content))
            return httpx.Response(200)
        body = json.loads(request.content)
        if request.url.path.endswith("upload_prepare"):
            assert body["file_size"] == "5"
            return httpx.Response(200, json={"upload_id": "u", "upload_config": {
                "block_size": "3", "retry_timeout": 3, "delay": 0.25, "part_list": [
                    {"part_index": index, "url": f"https://cos.example/{index}"} for index in (1, 0)]}})
        if request.url.path.endswith("upload_part_finish"):
            finished.append((body["part_index"], body["block_size"]))
            if len(finished) in (1, 2):
                data = {"delay": 0.5} if len(finished) == 2 else {}
                return httpx.Response(400, json={"code": 40093001, "data": data})
            return httpx.Response(200)
        return httpx.Response(200, json={"file_info": "ready"})

    async with application(handler) as (_, adapter, _):
        assert adapter.config.inline_upload_max_bytes == 5 * 1024 * 1024
        monkeypatch.setattr(asyncio, "sleep", sleep)
        path = adapter.root / "x"
        path.write_bytes(b"abcde")
        assert await adapter.client.upload_media("group", "group-a", 4, path, "x", inline_max=2) == "ready"
    assert puts == [("/0", b"abc"), ("/1", b"de")]
    assert finished == [(0, "3")] * 3 + [(1, "2")]
    assert delays == [0.25, 0.5]


async def test_legacy_context_and_last_receipt_survive_upgrade(application, tmp_path):
    import sqlite3

    db_path = tmp_path / "data"
    db_path.mkdir()
    db = sqlite3.connect(db_path / "adapter.db")
    db.executescript("""
        CREATE TABLE qqbot_sends(channel_id, snd_id, place_id, state, channel_message_id, sent_at, error_code,
                                 PRIMARY KEY(channel_id,snd_id));
        CREATE TABLE qqbot_send_progress(channel_id, snd_id, fingerprint, next_part INTEGER DEFAULT 0,
                                         PRIMARY KEY(channel_id,snd_id));
        CREATE TABLE qqbot_reply_context(channel_id,place_id,last_msg_id,last_refidx,received_at,reply_count,
                                         PRIMARY KEY(channel_id,place_id));
        INSERT INTO qqbot_reply_context VALUES('qq','group-a','msg-a','ref',1000,3);
        INSERT INTO qqbot_sends VALUES('qq','legacy','group-a','sent','last','2026-10-31T00:00:00+00:00',NULL);
        INSERT INTO qqbot_send_progress VALUES('qq','legacy','unused',2);
    """)
    db.close()
    for _ in range(2):
        async with application(options={"inline_upload_max_bytes": 10485760}) as (api, adapter, _):
            assert adapter.config.inline_upload_max_bytes == 5242880
            assert adapter.ledger.reply_context("group-a").count == 3
            detail = (await api.get("/qq/v1/send/legacy/detail")).json()
            assert detail["confirmed_parts"] == detail["total_parts"] == 2
            assert [(p["part"], p["message_id"]) for p in detail["parts"]] == [(2, "last")]


async def test_unknown_second_part_never_resumes_or_falls_back(application, group_message):
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(200, json={"id": "first"})
        return httpx.Response(503, json={"code": 40034005})

    body = send_body(text_part("first"), text_part("**second**"))
    async with application(handler) as (api, adapter, _):
        await adapter.dispatch("GROUP_MESSAGE_CREATE", group_message)
        for _ in range(2):
            response = await api.post("/qq/v1/send", json=body)
            assert response.status_code == 503 and "X-Hypo-Send-Outcome" not in response.headers
            assert (await api.get("/qq/v1/send/snd-1")).status_code == 503
        detail = (await api.get("/qq/v1/send/snd-1/detail")).json()
        assert detail["state"] == "unknown" and detail["confirmed_parts"] == 1
    assert len(calls) == 2
