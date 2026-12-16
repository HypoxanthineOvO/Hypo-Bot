import json
import httpx
import pytest
from adapters.sim import create_app


@pytest.mark.asyncio
async def test_all_sim_channels_can_report_member_joined(tmp_path):
    app = create_app(data_dir=tmp_path / "data" / "sim")
    sim = app.state.simulator
    captured = []
    def core(req):
        event = json.loads(req.content)["events"][0]
        captured.append(event)
        return httpx.Response(200, json={"accepted": [event["dedup_key"]]})
    await sim.http.aclose()
    sim.http = httpx.AsyncClient(transport=httpx.MockTransport(core))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim") as client:
            for channel in sim.channels:
                headers = {"Authorization": f"Bearer {channel.token}"}
                response = await client.post(f"/{channel.id}/v1/simulate/member_joined", headers=headers,
                    json={"place": {"id": "new-group", "title": "新群", "kind": "group"}})
                assert response.status_code == 200
                event = captured[-1]
                assert event["kind"] == "member_joined" and event["content"] == []
                assert event["seen_from"] == channel.seen_from
                assert event["dedup_key"] in response.json()["accepted"]
                response = await client.post(f"/{channel.id}/v1/simulate/member_joined", headers=headers,
                    json={"place": {"id": "private", "title": "私聊", "kind": "direct"}})
                assert response.status_code == 400
    finally:
        await sim.http.aclose()
        sim.store.close()
