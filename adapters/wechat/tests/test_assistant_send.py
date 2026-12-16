import httpx
import pytest
import yaml
from pydantic import ValidationError
from adapters.wechat import create_app
from adapters.wechat.config import ChannelBinding, resolve_send_token
from adapters.wechat.source import HypoWechatSender
from hypo_agent.schema import AgentError
from .conftest import ASSISTANT, OWNER, FakeCore, client, write_config
from .fake_hypo_wechat import SEND_TOKEN, TOKEN, agent_message


def make_send_app(tmp_path, fake_url, *, allowlist=("10000000003@chatroom", "filehelper"),
                  send_token=SEND_TOKEN, write_token=True, poll_interval=0.01, poll_timeout=0.5,
                  owner_send=False, seen_from_override=None):
    config_dir, wechat_path = write_config(tmp_path, fake_url)
    if seen_from_override:
        ch_data = yaml.safe_load((config_dir / "channels.yaml").read_text())
        for ch in ch_data["channels"]:
            if ch["id"] in seen_from_override:
                ch["seen_from"] = seen_from_override[ch["id"]]
        (config_dir / "channels.yaml").write_text(yaml.safe_dump(ch_data))

    send_token_file = tmp_path / "send-token"
    if write_token and send_token is not None:
        send_token_file.write_text(send_token + "\n")
        send_token_file.chmod(0o600)

    wc_data = yaml.safe_load(wechat_path.read_text())
    for b in wc_data["channels"]:
        if b["channel_id"] == "wechat" or (owner_send and b["channel_id"] == "wechat_owner"):
            b["allow_send"] = True
            b["send_token_file"] = str(send_token_file)
            b["send_allowlist"] = list(allowlist)
            b["send_poll_interval_s"] = poll_interval
            b["send_poll_timeout_s"] = poll_timeout
    wechat_path.write_text(yaml.safe_dump(wc_data, allow_unicode=True))

    core = FakeCore()
    app = create_app(
        config_dir=config_dir,
        data_dir=tmp_path / "data",
        wechat_config=wechat_path,
        core_url="http://core",
        core_http=httpx.AsyncClient(transport=httpx.MockTransport(core.handle)),
        run_loop=False,
        env={},
    )
    return app, core


def test_config_rejects_invalid_send_bindings(tmp_path):
    token_file = tmp_path / "send-token"
    token_file.write_text(SEND_TOKEN)
    # 配置模型可解析旧配置，实际发送仍由渠道视角限制。
    owner_binding = ChannelBinding(channel_id="wechat_owner", account="wechat-local", allow_send=True,
                                   send_token_file=str(token_file), send_allowlist=["filehelper"])
    assert owner_binding.allow_send is True
    # 缺独立令牌文件或白名单为空均被拒绝
    with pytest.raises(ValidationError):
        ChannelBinding(channel_id="wechat", account="wechat", allow_send=True,
                       send_token_file="", send_allowlist=["filehelper"])
    with pytest.raises(ValidationError):
        ChannelBinding(channel_id="wechat", account="wechat", allow_send=True,
                       send_token_file=str(token_file), send_allowlist=[])
    with pytest.raises(ValidationError):
        ChannelBinding(channel_id="wechat", account="wechat", allow_send=True,
                       send_token_file=str(token_file), send_allowlist=[" "])

    # resolve_send_token 绝不回退读令牌或环境变量
    read_only = ChannelBinding(channel_id="wechat", account="wechat", owner_accounts=[OWNER])
    assert resolve_send_token(read_only) is None


@pytest.mark.asyncio
async def test_seen_from_owner_channel_is_readonly_despite_send_config(tmp_path, fake):
    app, _core = make_send_app(tmp_path, fake.url, seen_from_override={"wechat": "owner"})
    assert app.state.adapter.can_send("wechat") is False
    async with client(app, "core-assistant") as channel:
        caps = (await channel.get("/wechat/v1/capabilities")).json()
        assert caps["read_only"] is True and caps["can_send_sticker"] is False
        result = await channel.post("/wechat/v1/send", json={
            "snd_id": "snd_owner_no", "place_id": "filehelper",
            "content": [{"type": "text", "text": "草稿"}],
        })
    assert result.status_code == 403


async def test_offline_account_reports_confirmed_not_sent(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    fake.state.states["wechat"]["state"] = "offline"
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        async with client(app, "core-assistant") as web:
            response = await web.post("/wechat/v1/send", json={"snd_id": "snd_offline", "place_id": "filehelper",
                "content": [{"type": "text", "text": "本地测试"}]})
        assert response.status_code == 503 and response.headers["x-hypo-send-outcome"] == "not_sent"
        assert not response.json()["retryable"] and not fake.state.send_calls


@pytest.mark.asyncio
async def test_send_only_transport_blocks_read_and_wechat_local(fake):
    sender = HypoWechatSender(fake.url, SEND_TOKEN)
    for method, path in [
        ("POST", "/v1/accounts/wechat-local/send-tasks"),
        ("GET", "/v1/events"),
        ("GET", "/v1/health"),
        ("POST", "/v1/consumers/a/ack"),
        ("POST", "/v1/webhooks"),
    ]:
        with pytest.raises(AgentError) as exc:
            await sender.http.request(method, path)
        assert exc.value.error.code == "forbidden"
    assert sender.transport.blocked == 5
    assert fake.state.requests == []
    await sender.aclose()


@pytest.mark.asyncio
async def test_assistant_allowlisted_send_idempotency_and_owner_stays_readonly(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()

        # 大号仍永久只读
        async with client(app, "core-owner") as owner_c:
            ocaps = (await owner_c.get("/wechat_owner/v1/capabilities")).json()
            assert ocaps["read_only"] is True and ocaps["can_send"] is False
            assert (await owner_c.post("/wechat_owner/v1/send", json={
                "snd_id": "snd_owner_no", "place_id": "filehelper",
                "content": [{"type": "text", "text": "不该发"}],
            })).status_code == 403

        # 小号开放纯文本白名单发送
        async with client(app, "core-assistant") as c:
            caps = (await c.get("/wechat/v1/capabilities")).json()
            assert caps["read_only"] is False and caps["can_send"] is True
            assert caps["can_send_file"] is False and caps["can_send_voice"] is False

            # 白名单外被本地拦截，不打上游
            denied = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_denied", "place_id": "wxid_stranger",
                "content": [{"type": "text", "text": "hello"}],
            })
            assert denied.status_code == 403 and denied.json()["code"] == "forbidden"
            assert fake.state.send_calls == []

            # 非文本 / 空正文拦截
            non_text = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_file", "place_id": "filehelper",
                "content": [{"type": "file", "file_id": "fil_1", "path": "a.txt", "name": "a.txt", "mime": "text/plain", "size": 3}],
            })
            assert non_text.status_code == 403
            blank = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_blank", "place_id": "filehelper",
                "content": [{"type": "text", "text": "   "}],
            })
            assert blank.status_code == 400 and blank.json()["code"] == "invalid_request"
            assert fake.state.send_calls == []

            # 白名单内发送成功 + 本地幂等 + 换目标冲突 409
            payload = {
                "snd_id": "snd_ok_1", "place_id": "10000000003@chatroom",
                "content": [{"type": "text", "text": "第一句"}, {"type": "text", "text": "第二句"}],
            }
            res1 = await c.post("/wechat/v1/send", json=payload)
            assert res1.status_code == 200
            assert res1.json() == {"channel_message_id": "wxmsg_sndtask_2"}
            assert len(fake.state.send_calls) == 2
            assert fake.state.send_calls[0]["idempotency_key"] == "wechat:snd_ok_1:part:0"
            assert fake.state.send_calls[0]["text"] == "第一句"
            assert fake.state.send_calls[1]["idempotency_key"] == "wechat:snd_ok_1:part:1"
            assert fake.state.send_calls[1]["text"] == "第二句"

            res2 = await c.post("/wechat/v1/send", json=payload)
            assert res2.status_code == 200 and res2.json() == res1.json()
            assert len(fake.state.send_calls) == 2

            conflict = await c.post("/wechat/v1/send", json={**payload, "place_id": "filehelper"})
            assert conflict.status_code == 409 and conflict.json()["code"] == "duplicate"

            # health 记录 last_sent_at
            h = (await c.get("/wechat/v1/health")).json()
            assert h["ok"] is True and h["last_sent_at"] is not None


@pytest.mark.asyncio
async def test_send_timeout_polling_status_and_failure_paths(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url, poll_interval=0.01, poll_timeout=0.025)
    fake.state.send_sequences["wechat:snd_slow"] = ["queued", "queued", "queued", "accepted"]
    fake.state.send_sequences["wechat:snd_review"] = ["queued", "needs_review", "failed:upstream_rejected"]
    fake.state.send_sequences["wechat:snd_blocked"] = ["submitting", "failed:target_not_allowed"]

    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        async with client(app, "core-assistant") as c:
            # 1. 超时后再查 /v1/send/{snd_id}：未终态返回 503，终态 accepted 后返回 sent，重发命中缓存
            slow = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_slow", "place_id": "filehelper",
                "content": [{"type": "text", "text": "慢任务"}],
            })
            assert slow.status_code == 504 and slow.json()["retryable"] is True

            # 一两次查询仍 queued/accepted 后拿到 sent
            got = None
            for _ in range(5):
                r = await c.get("/wechat/v1/send/snd_slow")
                if r.status_code == 200:
                    got = r.json()
                    break
                assert r.status_code == 503 and r.json()["retryable"] is True
            assert got == {"state": "sent", "channel_message_id": "wxmsg_sndtask_1"}

            replay = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_slow", "place_id": "filehelper",
                "content": [{"type": "text", "text": "慢任务"}],
            })
            assert replay.status_code == 200 and replay.json()["channel_message_id"] == "wxmsg_sndtask_1"
            assert sum(1 for x in fake.state.send_calls if x["idempotency_key"] == "wechat:snd_slow") == 1

            # 2. needs_review 是终态，查询不再向上游轮询
            rev = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_review", "place_id": "filehelper",
                "content": [{"type": "text", "text": "复核任务"}],
            })
            assert rev.status_code == 409 and not rev.json()["retryable"]
            requests = len(fake.state.requests)
            st = await c.get("/wechat/v1/send/snd_review")
            assert st.json() == rev.json() and "需人工核对" in st.json()["message"]
            assert len(fake.state.requests) == requests and "x-hypo-send-outcome" not in st.headers

            # 3. target_not_allowed -> 403 且不重试
            blk = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_blocked", "place_id": "filehelper",
                "content": [{"type": "text", "text": "服务端拒收"}],
            })
            assert blk.status_code == 403 and blk.json()["retryable"] is False
            assert (await c.get("/wechat/v1/send/snd_blocked")).json() == {"state": "not_seen", "channel_message_id": None}


@pytest.mark.asyncio
async def test_missing_send_token_marks_assistant_unhealthy_and_blocks_send(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url, write_token=False)
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        async with client(app, "core-owner") as owner_c:
            assert (await owner_c.get("/wechat_owner/v1/health")).json()["ok"] is True
        async with client(app, "core-assistant") as c:
            assert (await c.get("/wechat/v1/health")).json()["ok"] is False
            assert (await c.get("/wechat/v1/capabilities")).json()["read_only"] is True
            assert (await c.post("/wechat/v1/send", json={
                "snd_id": "snd_no_tok", "place_id": "filehelper",
                "content": [{"type": "text", "text": "无令牌"}],
            })).status_code == 403
    assert fake.state.send_calls == []


@pytest.mark.asyncio
async def test_send_allow_all_permits_arbitrary_target_and_blocks_owner(tmp_path, fake):
    token_file = tmp_path / "send-token"
    token_file.write_text(SEND_TOKEN)
    # 开启 send_allow_all 时支持 wechat-local，但仍不可含空白项
    owner_all = ChannelBinding(channel_id="wechat_owner", account="wechat-local", allow_send=True,
                               send_allow_all=True, send_token_file=str(token_file), send_allowlist=[])
    assert owner_all.send_allow_all is True
    with pytest.raises(ValidationError):
        ChannelBinding(channel_id="wechat", account="wechat", allow_send=True,
                       send_allow_all=True, send_token_file=str(token_file), send_allowlist=[" "])

    config_dir, wechat_path = write_config(tmp_path, fake.url)
    send_token_file = tmp_path / "send-token"
    send_token_file.write_text(SEND_TOKEN + "\n")
    send_token_file.chmod(0o600)

    wc_data = yaml.safe_load(wechat_path.read_text())
    for b in wc_data["channels"]:
        if b["channel_id"] == "wechat":
            b["allow_send"] = True
            b["send_allow_all"] = True
            b["send_token_file"] = str(send_token_file)
            b["send_allowlist"] = []
    wechat_path.write_text(yaml.safe_dump(wc_data, allow_unicode=True))

    core = FakeCore()
    app = create_app(
        config_dir=config_dir,
        data_dir=tmp_path / "data",
        wechat_config=wechat_path,
        core_url="http://core",
        core_http=httpx.AsyncClient(transport=httpx.MockTransport(core.handle)),
        run_loop=False,
        env={},
    )
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        async with client(app, "core-owner") as owner_c:
            ocaps = (await owner_c.get("/wechat_owner/v1/capabilities")).json()
            assert ocaps["read_only"] is True and ocaps["can_send"] is False
            assert (await owner_c.post("/wechat_owner/v1/send", json={
                "snd_id": "snd_owner_blocked", "place_id": "filehelper",
                "content": [{"type": "text", "text": "大号不可发"}],
            })).status_code == 403
        async with client(app, "core-assistant") as c:
            caps = (await c.get("/wechat/v1/capabilities")).json()
            assert caps["read_only"] is False and caps["can_send"] is True
            assert caps["can_send_file"] is False and caps["can_send_voice"] is False
            res = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_any_target", "place_id": "wxid_arbitrary_target",
                "content": [{"type": "text", "text": "放开白名单后的回复"}],
            })
            assert res.status_code == 200
            assert res.json()["channel_message_id"].startswith("wxmsg_")
    assert fake.state.send_calls[-1]["targetId"] == "wxid_arbitrary_target"


@pytest.mark.asyncio
async def test_assistant_send_with_image_attachment_when_allowed(tmp_path, fake):
    app, _core = make_send_app(tmp_path, fake.url)
    binding, _ch = app.state.adapter.bindings["wechat"]
    binding.allow_send_files = True
    files_dir = tmp_path / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    img = files_dir / "demo_x_post.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")

    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        async with client(app, "core-assistant") as c:
            caps = (await c.get("/wechat/v1/capabilities")).json()
            assert caps["can_send_file"] is True and caps["render_markdown_plain"] is True
            res = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_with_img",
                "place_id": "10000000003@chatroom",
                "content": [
                    {"type": "text", "text": "X 精选分享"},
                    {"type": "file", "file_id": "fil_demo", "path": "demo_x_post.png", "name": img.name, "mime": "image/png", "size": img.stat().st_size},
                ],
            })
            assert res.status_code == 200
            assert len(fake.state.send_calls) == 2
            assert fake.state.send_calls[0]["kind"] == "text"
            assert fake.state.send_calls[1]["kind"] == "image"
            image = fake.state.send_calls[1]
            assert "media" not in image
            assert (image["path"], image["filename"], image["mediaType"]) == (
                str(img.resolve()), img.name, "image/png")


@pytest.mark.asyncio
async def test_assistant_send_image_first_quotes_image_and_falls_back_cleanly(tmp_path, fake):
    app, _core = make_send_app(tmp_path, fake.url)
    binding, _ch = app.state.adapter.bindings["wechat"]
    binding.allow_send_files = True
    files_dir = tmp_path / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    img = files_dir / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
    place = "10000000003@chatroom"
    fake.state.send_sequences["wechat:snd_img_quote:file:0"] = [
        {"state": "accepted", "adapterReceipt": {"serverMessageId": "srv-img-42"}}
    ]
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        message = agent_message(42, place, ASSISTANT, "截图回流", direction="outgoing")
        message.update(id="msg_img_42", sourceIds={"serverId": "srv-img-42"})
        fake.state.add_event("wechat", message)
        await app.state.adapter.step()
        async with client(app, "core-assistant") as c:
            res = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_img_quote",
                "place_id": place,
                "content": [
                    {"type": "file", "file_id": "fil_q", "path": "shot.png", "name": img.name, "mime": "image/png", "size": img.stat().st_size},
                    {"type": "text", "text": "第一条说明引用截图"},
                ],
            })
            assert res.status_code == 200
            assert [call["kind"] for call in fake.state.send_calls] == ["image", "text"]
            assert fake.state.send_calls[1]["quote"] == {"messageId": "msg_img_42", "serverId": "srv-img-42"}

            # 上游不支持引用图片时，干净回退为普通文字发送，不丢消息
            fake.state.send_calls.clear()
            fake.state.reject_quote_code = "unsupported_quote_type"
            fake.state.send_sequences["wechat:snd_img_fallback:file:0"] = [
                {"state": "accepted", "adapterReceipt": {"messageId": "msg_img_43", "serverMessageId": "srv-img-43"}}
            ]
            res2 = await c.post("/wechat/v1/send", json={
                "snd_id": "snd_img_fallback",
                "place_id": place,
                "content": [
                    {"type": "file", "file_id": "fil_f", "path": "shot.png", "name": img.name, "mime": "image/png", "size": img.stat().st_size},
                    {"type": "text", "text": "回退普通文字"},
                ],
            })
            assert res2.status_code == 200
            assert [call["kind"] for call in fake.state.send_calls] == ["image", "text", "text"]
            assert fake.state.send_calls[1]["quote"] == {"messageId": "msg_img_43", "serverId": "srv-img-43"}
            assert "quote" not in fake.state.send_calls[2]
            assert fake.state.send_calls[2]["text"] == "回退普通文字"
            assert not any(path == f"/v1/accounts/wechat/conversations/{place}/messages"
                           for _, path, _ in fake.state.requests)


@pytest.mark.parametrize("failure,expected", [("rejected", 503), ("logged_out", 401)])
async def test_terminal_failed_task_stores_failed(tmp_path, fake, failure, expected):
    app, _ = make_send_app(tmp_path, fake.url)
    fake.state.send_sequences["wechat:test-failed"] = [f"failed:{failure}"]
    async with app.router.lifespan_context(app), client(app, "core-assistant") as web:
        response = await web.post("/wechat/v1/send", json={"snd_id": "test-failed", "place_id": "filehelper",
            "content": [{"type": "text", "text": "测试"}]})
        assert response.status_code == expected and not response.json()["retryable"]
        assert app.state.adapter._get_send_row("wechat", "test-failed")[2] == "failed"


@pytest.mark.asyncio
async def test_multipart_first_chunk_auth_failure(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    key = "wechat:snd_auth_parts:part:0"
    fake.state.send_sequences[key] = ["failed:auth_required"]
    async with app.router.lifespan_context(app), client(app, "core-assistant") as web:
        result = await web.post("/wechat/v1/send", json={
            "snd_id": "snd_auth_parts", "place_id": "filehelper",
            "content": [{"type": "text", "text": body} for body in ["第一段", "第二段"]],
        })
    assert result.status_code == 401 and result.json()["code"] == "unauthorized"
    assert result.json()["message"] == "微信账号登录已失效（auth_required），需要重新扫码登录"
    assert result.json()["retryable"] is False
    assert [item["idempotency_key"] for item in fake.state.send_calls] == [key]


async def test_auth_required_preflight_reports_unauthorized(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    fake.state.states['wechat']['state'] = 'auth_required'
    async with app.router.lifespan_context(app):
        await app.state.adapter.step()
        async with client(app, 'core-assistant') as web:
            response = await web.post('/wechat/v1/send', json={'snd_id': 'snd_auth', 'place_id': 'filehelper',
                'content': [{'type': 'text', 'text': '测试'}]})
        assert response.status_code == 401
        assert response.json()['code'] == 'unauthorized' and not response.json()['retryable']
        assert not fake.state.send_calls


@pytest.mark.asyncio
async def test_send_status_reads_ledger_when_can_send_is_lost(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url, write_token=False)
    adapter = app.state.adapter
    adapter._save_send_row("wechat", "snd_sent_before_loss", "filehelper", "task_1", "sent", "wxmsg_persisted", "2026-11-29T00:00:00+00:00")
    adapter._save_send_row("wechat", "snd_queued_before_loss", "filehelper", "task_2", "queued")
    adapter._save_send_row("wechat", "snd_failed_before_loss", "filehelper", "task_3", "failed")
    assert adapter.can_send("wechat") is False

    async with client(app, "core-assistant") as c:
        sent_res = await c.get("/wechat/v1/send/snd_sent_before_loss")
        assert sent_res.status_code == 200
        assert sent_res.json() == {"state": "sent", "channel_message_id": "wxmsg_persisted"}

        failed_res = await c.get("/wechat/v1/send/snd_failed_before_loss")
        assert failed_res.status_code == 200
        assert failed_res.json() == {"state": "not_seen", "channel_message_id": None}

        queued_res = await c.get("/wechat/v1/send/snd_queued_before_loss")
        assert queued_res.status_code == 503 and queued_res.json()["retryable"] is True

        unseen_res = await c.get("/wechat/v1/send/snd_never_recorded")
        assert unseen_res.status_code == 503 and unseen_res.json()["retryable"] is True


async def test_fake_checks_send_contract_before_creating_task(fake):
    bad_requests = [
        {"kind": "image", "media": {"path": "p", "filename": "f", "mediaType": "image/png"}},
        {"kind": "video", "media": {"path": "p", "mediaType": "video/mp4"}},
        {"kind": "voice", "media": {"path": "p", "filename": "f"}},
        {"kind": "file", "path": "p", "media": {"path": "p"}},
        {"kind": "text", "text": "hi", "unknown": True},
        {"kind": "image", "path": "p", "videoQuality": "normal"},
        {"kind": "video", "path": "p", "durationMs": 10},
        {"kind": "voice", "path": "p", "imageQuality": "standard"},
        {"kind": "link", "link": {"title": "t", "url": "u", "coverUrl": "c"}},
        {"kind": "music", "music": {"title": "t", "url": "u", "unknown": True}},
        {"kind": "contact_card", "contactCard": {"userId": "u"}},
        {"kind": "pat", "groupNote": {"text": "t"}},
        {"kind": "group_note", "groupNote": {"text": "t", "extra": {}}},
        {"kind": "media_batch", "mediaBatch": {"items": [
            {"kind": "image", "path": "p", "filename": "f"}, {"kind": "video", "path": "v"}]}},
        {"kind": "sticker", "source": {"kind": "pack", "stickerId": "s"}},
        {"kind": "sticker", "path": "p", "source": {"kind": "saved", "stickerId": "s"}},
    ]
    async with httpx.AsyncClient(base_url=fake.url, headers={"Authorization": f"Bearer {SEND_TOKEN}"}) as api:
        for body in bad_requests:
            response = await api.post("/v1/accounts/wechat/send-tasks", json={"targetId": "filehelper", **body})
            assert response.status_code == 422 and response.json()["code"] == "invalid_request", body
        assert not fake.state.send_calls and not fake.state.send_tasks
        valid = {"targetId": "filehelper", "kind": "image", "media": {"path": "p"}, "filename": "f"}
        assert (await api.post("/v1/accounts/wechat/send-tasks", json=valid)).status_code == 202


async def test_unknown_music_field_rejected_before_sending_text(tmp_path, fake):
    app, _ = make_send_app(tmp_path, fake.url)
    async with app.router.lifespan_context(app), client(app, "core-assistant") as api:
        response = await api.post("/wechat/v1/send", json={
            "snd_id": "bad_music", "place_id": "filehelper",
            "content": [{"type": "text", "text": "分享"},
                        {"type": "music", "music": {"title": "歌", "url": "u", "unknown": True}}],
        })
        assert response.status_code == 400 and "unknown" in response.text
        assert not fake.state.send_calls
