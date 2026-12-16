import httpx
import pytest
import yaml
from adapters.kit.profile import adapter_settings
from adapters.qq.config import QQConfig
from adapters.sim import create_app


@pytest.mark.asyncio
async def test_four_channel_protocol_and_identity(tmp_path):
    app = create_app(data_dir=tmp_path)
    sim = app.state.simulator
    captured = []
    async def core(request):
        import json
        body = json.loads(request.content)
        captured.extend(body["events"])
        return httpx.Response(200, json={"accepted": [e["dedup_key"] for e in body["events"]]})
    await sim.http.aclose()
    sim.http = httpx.AsyncClient(transport=httpx.MockTransport(core))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim") as client:
            for channel in sim.channels:
                client.headers["Authorization"] = f"Bearer {channel.token}"
                prefix = f"/{channel.id}/v1"
                for path in ["/health", "/capabilities", "/simulate/presets", "/outbox"]:
                    assert (await client.get(prefix + path)).status_code == 200
                response = await client.post(prefix + "/simulate", json={
                    "place": {"id": "owner-direct", "kind": "direct", "title": "私聊"},
                    "sender": {"account": channel.self_account, "display_name": "本号"}, "text": "测试"})
                assert response.status_code == 200
                event = captured[-1]
                assert event["seen_from"] == channel.seen_from and event["from_self"]
                response = await client.post(prefix + "/send", json={
                    "snd_id": "snd_test", "place_id": "owner-direct", "content": [{"type": "text", "text": "测试"}]})
                assert response.status_code == (403 if channel.seen_from == "owner" else 200)
    await sim.http.aclose()


async def test_simulate_extended_event_replays_and_advertises_stickers(tmp_path):
    app = create_app(data_dir=tmp_path)
    sim = app.state.simulator
    captured = []

    async def core(request):
        import json
        events = json.loads(request.content)["events"]
        captured.extend(events)
        return httpx.Response(200, json={"accepted": [event["dedup_key"] for event in events]})

    await sim.http.aclose()
    sim.http = httpx.AsyncClient(transport=httpx.MockTransport(core))
    assistant = next(channel for channel in sim.channels if channel.seen_from == "assistant")
    owner = next(channel for channel in sim.channels if channel.seen_from == "owner")
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim") as client:
            headers = {"Authorization": f"Bearer {assistant.token}"}
            path = f"/{assistant.id}/v1/simulate"
            body = {"place": {"id": "room", "kind": "group", "title": "群"},
                    "sender": {"account": assistant.self_account, "display_name": "样本"},
                    "dedup_key": "test-replay", "reply_to": "previous",
                    "text": "应被 content 覆盖", "content": [{"type": "text", "text": "服务事件"}],
                    "passive_system": True, "from_self": False,
                    "mentions_owner": True, "mentions_owner_explicit": True}
            for _ in range(2):
                assert (await client.post(path, headers=headers, json=body)).status_code == 200
            event, = captured
            assert event["dedup_key"] == f"{assistant.id}:test-replay"
            assert event["content"] == body["content"]
            assert event["reply_to"] == "previous" and event["mentions_owner_explicit"]
            assert not event["from_self"] and event["passive_system"]
            caps = await client.get(f"/{assistant.id}/v1/capabilities", headers=headers)
            assert caps.json()["can_send_sticker"] is True
            caps = await client.get(f"/{owner.id}/v1/capabilities",
                                    headers={"Authorization": f"Bearer {owner.token}"})
            assert caps.json()["can_send_sticker"] is False


@pytest.mark.parametrize("filename", ["hypo-bot.yaml", "hypo-agent.yaml"])
async def test_external_profile_filenames_share_adapter_rules(tmp_path, monkeypatch, filename):
    monkeypatch.setenv("FIXTURE_CHANNEL_TOKEN", "sample-token")
    monkeypatch.setenv("FIXTURE_TOKEN_FILE", "credentials/qq.token")
    monkeypatch.setenv("FIXTURE_PLACE_TITLE", "Example room")
    channel = {"endpoint": "http://127.0.0.1:10000", "token": "${FIXTURE_CHANNEL_TOKEN}",
               "self_account": "assistant", "seen_from": "assistant"}
    (tmp_path / filename).write_text(yaml.safe_dump({"channels": {"channels": [
        {**channel, "id": "sample-sim", "kind": "simulated"},
        {**channel, "id": "sample-qq", "kind": "real"},
    ]}}))
    qq_path = tmp_path / "qq.yaml"
    qq_path.write_text(yaml.safe_dump({"token_file": "${FIXTURE_TOKEN_FILE}", "client_config": "qq/client.toml",
                                     "channels": [{"channel_id": "sample-qq", "account": "fixture"}]}))
    presets_path = tmp_path / "presets.yaml"
    presets_path.write_text(yaml.safe_dump({"channels": {"sample-sim": {
        "places": [{"id": "room", "kind": "group", "title": "${FIXTURE_PLACE_TITLE}"}], "senders": [],
    }}}))

    settings = adapter_settings(qq_path, QQConfig, tmp_path)
    assert settings.token_file == str(tmp_path / "credentials" / "qq.token")
    assert settings.client_config == str(tmp_path / "qq" / "client.toml")
    app = create_app(config_dir=tmp_path, data_dir=tmp_path / "sim", presets_file=presets_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim",
                                     headers={"Authorization": "Bearer sample-token"}) as client:
            response = await client.get("/sample-sim/v1/simulate/presets")
            assert response.status_code == 200
            assert response.json()["places"][0]["title"] == "Example room"
            assert (await client.get("/sample-qq/v1/health")).status_code == 404
