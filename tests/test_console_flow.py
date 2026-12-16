import asyncio
import httpx
import pytest
from hypo_agent.core import create_app


@pytest.mark.asyncio
async def test_console_flow_and_models(tmp_path, adapter_mock, demo_config):
    app = create_app(demo_config, tmp_path / "data")
    await app.state.ctx.http.aclose()
    app.state.ctx.http = adapter_mock.client()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://core") as client:
            assert (await client.get("/v1/console/traces")).status_code == 401
            client.headers["Authorization"] = "Bearer demo-console"
            response = await client.post("/v1/console/say", json={"text": "帮我记录一件事"})
            assert response.status_code == 200, response.text
            bat_id = response.json()["bat_id"]
            for _ in range(40):
                detail = (await client.get(f"/v1/console/traces/{bat_id}")).json()
                if detail["batch"]["status"] == "done":
                    break
                await asyncio.sleep(.05)
            assert detail["batch"]["status"] == "done", detail
            assert detail["sends"][0]["status"] == "sent"
            modules = [j["module"] for j in detail["journal"]]
            assert all(m in modules for m in ["A3", "B5", "B1", "B2", "B4", "D4", "C1", "E1", "A4"])
            assert "B3" not in modules
            assert detail["batch"]["tags"]["route"]["action"] == "director"
            assert detail["deliveries"] and all(d["node_id"] == app.state.ctx.nodes.director().id
                                                for d in detail["deliveries"])
            for path in ["/traces", "/facets", "/overview", "/asks", "/digest"]:
                response = await client.get("/v1/console" + path)
                assert response.status_code == 200, response.text
            assert (await client.post("/v1/debug/tick")).status_code == 404
