import asyncio

import pytest

from .conftest import client
from .fake_hypo_qq import SEND_TOKEN
from .test_dual import OWNER, SMALL, GROUP


def writable(tmp_path):
    path = tmp_path / "small-send"
    path.write_text(SEND_TOKEN)
    return dict(SMALL, allow_send=True, send_allowlist=[GROUP, "c2c:789"], send_token_file=str(path),
                allow_send_files=True)


def request(*texts):
    return {"snd_id": "snd_qq", "place_id": GROUP, "content": [{"type": "text", "text": t} for t in texts]}


async def test_send_all_parts_restart_and_recall(tmp_path, fake, make_adapter):
    binding = writable(tmp_path)
    app, _ = make_adapter(fake.url, channels=[OWNER, binding])
    root = app.state.adapter.files_root
    root.mkdir()
    body = dict(request(" ", "第一条", "第二条"), reply_to="qq:milky:group:123:9",
                mentions={"userIds": ["qq:456", "qq_owner:789"], "all": False})
    for name, mime in (("a.png", "image/png"), ("b.zip", "application/zip"), ("c.mp4", "video/mp4"),
                       ("d.wav", "audio/wav")):
        (root / name).write_bytes(b"fixture")
        body["content"].append(dict(type="file", path=name, name=name, mime=mime, as_voice=name == "d.wav"))
    body["content"].extend([dict(type="sticker", local_path=str(root / "a.png")),
                            dict(type="sticker", source={"kind": "saved", "stickerId": "cf_star"}),
                            dict(type="link", link=dict(title="链接", url="https://example.org", description="介绍"))])
    async with app.router.lifespan_context(app), client(app, "core-owner") as owner, client(app, "core-assistant") as api:
        assert set(app.state.adapter.senders) == {"qq"}
        assert (await owner.post("/qq_owner/v1/send", json=body)).status_code == 403
        assert (await owner.post("/qq_owner/v1/recall/snd_qq")).status_code == 403
        assert not (await owner.get("/qq_owner/v1/capabilities")).json()["can_send_sticker"]
        caps = (await api.get("/qq/v1/capabilities")).json()
        assert not caps["read_only"] and all(caps[k] for k in ("can_send", "can_send_file", "can_send_voice",
                                                               "can_send_sticker"))
        assert (await api.get("/qq/v1/send/snd_qq")).json()["state"] == "not_seen"
        for changes, status in [({"place_id": "group:999"}, 403), ({"reply_to": "milky:group:999:9"}, 400),
                                ({"place_id": "c2c:789", "reply_to": None}, 400)]:
            assert (await api.post("/qq/v1/send", json=body | changes)).status_code == status
        assert not fake.writes()
        fake.state.outcomes = ["submitting", "accepted"]
        replies = await asyncio.gather(*(api.post("/qq/v1/send", json=body) for _ in range(2)))
        assert all(r.json() == {"channel_message_id": "milky:group:123:9"} for r in replies)
    parts = [t["payload"] for t in fake.state.tasks.values()]
    assert [p["kind"] for p in parts] == ["text", "text", "image", "file", "video", "voice", "sticker",
                                           "sticker", "link"]
    assert parts[0]["mentions"] == {"users": ["456", "789"], "all": False}
    assert parts[0]["quote"] == {"messageId": "milky:group:123:9"}
    assert parts[1] == {"targetId": GROUP, "text": "第二条", "kind": "text"}
    assert parts[2]["filename"] == "a.png" and parts[2]["mediaType"] == "image/png"
    assert parts[6]["path"] == str(root / "a.png") and parts[7]["savedStickerId"] == "cf_star"
    assert parts[8]["description"] == "介绍"
    assert len(fake.state.keys) == 9 and all(not q for m, _, q in fake.writes() if m == "GET")
    app, _ = make_adapter(fake.url, channels=[OWNER, binding])
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        assert (await api.get("/qq/v1/send/snd_qq")).json()["state"] == "sent"
        assert (await api.post("/qq/v1/send", json=body)).status_code == 200
        assert (await api.post("/qq/v1/send", json=request("另一条"))).status_code == 409
        assert len([r for r in fake.writes() if r[0] == "POST"]) == 9
        for _ in range(2):
            result = (await api.post("/qq/v1/recall/snd_qq")).json()
            assert result["parts"][3]["result"] == "no_message_id"
            assert result["parts"][0]["result"] == "recalled"
        assert fake.state.recalls == [f"milky:group:123:{i}" for i in range(1, 10) if i != 4]


@pytest.mark.parametrize("outcome", ["needs_review", "failed", "cancelled", "timeout"])
async def test_stop_and_never_resubmit(tmp_path, fake, make_adapter, outcome):
    binding = writable(tmp_path)
    body = request("一", "二", "三")
    fake.state.outcomes = ["accepted", outcome]
    if outcome == "timeout":
        fake.state.create_delay = .5
    for _ in range(2):
        app, _ = make_adapter(fake.url, channels=[OWNER, binding], request_timeout_s=.15)
        async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
            response = await api.post("/qq/v1/send", json=body)
            status = await api.get("/qq/v1/send/snd_qq")
            for r in (response, status):
                if outcome in ("timeout", "needs_review"):
                    assert r.status_code == 503 and "needs_review" in r.json()["message"]
                else:
                    assert r.status_code == 409 and outcome in r.json()["message"]
                    assert '"accepted_parts":1' in r.headers["X-Hypo-Partial-Send"]
            assert len([r for r in fake.writes() if r[0] == "POST"]) == (1 if outcome == "timeout" else 2)


async def test_resume_queued_task_after_restart(tmp_path, fake, make_adapter):
    binding = writable(tmp_path)
    body = dict(request("一", "二"), place_id="c2c:789", reply_to="qq_owner:milky:friend:789:45")
    app, _ = make_adapter(fake.url, channels=[OWNER, binding])
    fake.state.outcomes = ["submitting"]
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        task = asyncio.create_task(api.post("/qq/v1/send", json=body))
        async with asyncio.timeout(3):
            while not app.state.adapter.state.load_plan("qq", "snd_qq") or (
                    app.state.adapter.state.load_plan("qq", "snd_qq")["parts"][0]["state"] != "submitting"):
                await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    app, _ = make_adapter(fake.url, channels=[OWNER, binding])
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        result = await api.get("/qq/v1/send/snd_qq")
        assert result.json() == {"state": "sent", "channel_message_id": "milky:friend:789:2"}
        assert [m for m, _, _ in fake.writes()] == ["POST", "GET", "GET", "POST", "GET"]


async def test_text_only_and_send_credential_isolation(fake, make_adapter, tmp_path):
    from .fake_hypo_qq import TOKEN

    binding = writable(tmp_path)
    (tmp_path / "small-send").write_text(TOKEN)
    with pytest.raises(ValueError, match="采集令牌相同"):
        make_adapter(fake.url, channels=[OWNER, binding])
    binding = writable(tmp_path)
    binding.update(allow_send_files=False, send_allow_all=True, send_allowlist=[])
    app, _ = make_adapter(fake.url, channels=[OWNER, binding])
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        caps = (await api.get("/qq/v1/capabilities")).json()
        assert caps["can_send"] and not caps["read_only"]
        assert not any(caps[k] for k in ("can_send_file", "can_send_voice", "can_send_sticker"))
        body = dict(request("群公告"), place_id="group:567", mentions={"all": True})
        sticker = {"type": "sticker", "source": {"kind": "saved", "stickerId": "cf_star"}}
        response = await api.post("/qq/v1/send", json=body | {"content": [*body["content"], sticker]})
        assert response.status_code == 403 and not fake.writes()
        assert (await api.post("/qq/v1/send", json=body)).status_code == 200
        assert fake.state.tasks["1"]["payload"]["mentions"] == {"users": [], "all": True}


async def test_create_unwrapped_and_private_reply_recall(tmp_path, fake, make_adapter):
    app, _ = make_adapter(fake.url, channels=[OWNER, writable(tmp_path)])
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        sender = app.state.adapter.senders["qq"]
        payload = {"targetId": "c2c:789", "kind": "text", "text": "你好"}
        response = await sender.client.create(payload, "qq:snd_plain:0")
        task = response.json()
        assert response.status_code == 202
        assert {"id", "state", "adapterReceipt", "failure"} <= task.keys()
        assert not {"task", "idempotencyKey"}.intersection(task)
        # 同一幂等键再次创建时，任务可能已受理，无需再次轮询。
        await sender.client.task(task["id"])
        plain = dict(request("你好"), snd_id="snd_plain", place_id="c2c:789")
        assert (await api.post("/qq/v1/send", json=plain)).json() == {"channel_message_id": "milky:friend:789:1"}
        assert [method for method, _, _ in fake.writes()] == ["POST", "GET", "POST"]
        body = dict(request("回复"), place_id="c2c:789")
        for mid in ("milky:c2c:789:1", "milky:friend:123:1", "milky:group:789:1"):
            assert (await api.post("/qq/v1/send", json=dict(body, reply_to=mid))).status_code == 400
        body["reply_to"] = "milky:friend:789:45"
        sent = await api.post("/qq/v1/send", json=body)
        assert sent.json() == {"channel_message_id": "milky:friend:789:2"}
        assert fake.state.tasks["2"]["payload"]["quote"] == {"messageId": body["reply_to"]}
        recalled = await api.post("/qq/v1/recall/snd_qq")
        assert recalled.json()["parts"][0]["result"] == "recalled"
        assert fake.state.recalls == ["milky:friend:789:2"]


@pytest.mark.parametrize("status,code,expected", [
    (409, "bot_offline", "unavailable"), (409, "idempotency_conflict", "duplicate"),
    (403, "target_not_allowed", "forbidden"), (404, "not_found", "invalid_request"),
    (404, "unsupported_capability", "invalid_request"), (422, "unsupported_capability", "invalid_request"),
])
async def test_create_rejected(tmp_path, fake, make_adapter, status, code, expected):
    app, _ = make_adapter(fake.url, channels=[OWNER, writable(tmp_path)])
    fake.state.create_errors["qq:snd_qq:0"] = (status, code)
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        response = await api.post("/qq/v1/send", json=request("一"))
        assert response.json()["code"] == expected and "needs_review" not in response.text
        assert not fake.state.tasks
        if expected != "duplicate":
            assert response.headers["X-Hypo-Send-Outcome"] == "not_sent"
        if code == "bot_offline":
            assert response.json()["retryable"] is True
            assert (await api.get("/qq/v1/send/snd_qq")).json()["state"] == "not_seen"
            fake.state.create_errors.clear()
            assert (await api.post("/qq/v1/send", json=request("一"))).status_code == 200


async def test_sticker_rejections(tmp_path, fake, make_adapter):
    app, _ = make_adapter(fake.url, channels=[OWNER, writable(tmp_path)])
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        body = request("一")
        for source in (dict(kind="saved", stickerId="wechat"), dict(kind="pack", packId="p", stickerId="cf_a")):
            body["content"][1:] = [dict(type="sticker", source=source)]
            assert (await api.post("/qq/v1/send", json=body)).json()["code"] == "invalid_request"
        assert not fake.writes()
        fake.state.create_errors["qq:snd_qq:1"] = (404, "not_found")
        body["content"][1:] = [dict(type="sticker", source=dict(kind="saved", stickerId="cf_missing"))]
        response = await api.post("/qq/v1/send", json=body)
        assert response.status_code == 409 and "needs_review" not in response.text
        assert '"confirmed_not_sent":true' in response.headers["X-Hypo-Partial-Send"]


async def test_local_media_create_timeout(tmp_path, fake, make_adapter):
    app, _ = make_adapter(fake.url, channels=[OWNER, writable(tmp_path)], request_timeout_s=.15)
    fake.state.create_delay = .3
    path = tmp_path / "a.gif"
    path.write_bytes(b"fixture")
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        body = dict(request(), content=[dict(type="sticker", local_path=str(path))])
        assert (await api.post("/qq/v1/send", json=body)).status_code == 200
