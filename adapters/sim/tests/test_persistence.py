import httpx
import pytest
from adapters.sim import create_app


@pytest.mark.asyncio
async def test_presets_are_channel_specific_and_names_are_unique(tmp_path):
    app = create_app(data_dir=tmp_path)
    sim = app.state.simulator
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim") as client:
        for channel in sim.channels:
            client.headers["Authorization"] = f"Bearer {channel.token}"
            data = (await client.get(f"/{channel.id}/v1/simulate/presets")).json()
            names = [sender["display_name"] for sender in data["senders"]]
            assert len(names) == len(set(names))
            assert names.count("你本人") == 1
            if channel.id == "sim_wechat_owner":
                assert names == ["你本人", "陈老师"]
                assert [place["id"] for place in data["places"]] == ["teacher-direct"]
            if channel.id != "sim_qq":
                assert all(place["id"] != "project-group" for place in data["places"])
        channel = next(c for c in sim.channels if c.id == "sim_qq")
        client.headers["Authorization"] = "Bearer wrong-token"
        assert (await client.get(f"/{channel.id}/v1/outbox")).status_code == 401
    await sim.http.aclose()
    sim.store.close()


@pytest.mark.asyncio
async def test_outbox_and_received_health_survive_simulator_restart(tmp_path):
    app = create_app(data_dir=tmp_path)
    sim = app.state.simulator
    channel = next(c for c in sim.channels if c.id == "sim_qq")
    await sim.http.aclose()
    sim.http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(503, json={"code": "unavailable"})))
    headers = {"Authorization": f"Bearer {channel.token}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim") as client:
        response = await client.post("/sim_qq/v1/simulate", headers=headers, json={
            "place": {"id": "project-group", "kind": "group", "title": "项目群"},
            "sender": {"account": "junior-qq", "display_name": "学弟"}, "text": "暂存"})
        assert response.status_code == 503
        body = {"snd_id": "snd_restart", "place_id": "project-group",
                "content": [{"type": "text", "text": "答复"}]}
        sent = (await client.post("/sim_qq/v1/send", headers=headers, json=body)).json()
    await sim.http.aclose()
    sim.store.close()
    restarted = create_app(data_dir=tmp_path)
    sim = restarted.state.simulator
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url="http://sim") as client:
        health = (await client.get("/sim_qq/v1/health", headers=headers)).json()
        assert health["last_received_at"] and health["last_sent_at"]
        assert len(sim.store.pending("sim_qq")) == 1
        assert (await client.post("/sim_qq/v1/send", headers=headers, json=body)).json() == sent
        assert len((await client.get("/sim_qq/v1/outbox", headers=headers)).json()["messages"]) == 1
    await sim.http.aclose()
    sim.store.close()
