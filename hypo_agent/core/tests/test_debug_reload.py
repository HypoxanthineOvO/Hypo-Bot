import httpx
import pytest
import yaml
from hypo_agent.core import create_app


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [True, False])
async def test_debug_hooks_follow_hot_reloaded_switch(tmp_path, adapter_mock, initial, demo_config):
    directory = demo_config
    path = directory / "runtime.yaml"
    data = yaml.safe_load(path.read_text())
    data["test_hooks"] = initial
    path.write_text(yaml.safe_dump(data))
    app = create_app(directory, tmp_path / "data")
    await app.state.ctx.http.aclose()
    app.state.ctx.http = adapter_mock.client()
    requests = {"clock": {"advance_s": 0}, "tick": {}, "judge": {"available": True}, "session": {"mode": "normal"}}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://core",
                                      headers={"Authorization": "Bearer demo-console"}) as client:
            for enabled in (initial, not initial, initial):
                data["test_hooks"] = enabled
                path.write_text(yaml.safe_dump(data))
                assert app.state.ctx.config.reload()
                for name, body in requests.items():
                    response = await client.post(f"/v1/debug/{name}", json=body)
                    assert response.status_code == (200 if enabled else 404), (name, response.text)
                    if not enabled:
                        assert response.json()["code"] == "not_found"
