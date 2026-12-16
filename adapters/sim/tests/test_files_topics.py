import httpx
import pytest
from adapters.sim import create_app


@pytest.mark.asyncio
async def test_sim_outbox_retains_expanded_file_and_topic_and_dedup(tmp_path):
    root = tmp_path / "data" / "files"
    root.mkdir(parents=True)
    (root / "note.txt").write_text("demo")
    app = create_app(data_dir=tmp_path / "data" / "sim")
    sim = app.state.simulator
    channel = next(c for c in sim.channels if c.id == "sim_tg")
    body = {"snd_id": "snd_file", "place_id": "owner-direct", "topic": "projects",
        "content": [{"type": "file", "file_id": "fil_file", "path": "note.txt", "name": "进展.txt",
                     "mime": "text/plain", "size": 4}]}
    headers = {"Authorization": f"Bearer {channel.token}"}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim", headers=headers) as client:
            sent = await client.post("/sim_tg/v1/send", json=body)
            assert sent.status_code == 200
            messages = (await client.get("/sim_tg/v1/outbox")).json()["messages"]
            assert messages[0]["content"][0]["name"] == "进展.txt"
            assert messages[0]["content"][0]["path"] == "note.txt"
            assert messages[0]["topic"] == "projects"
            assert (await client.post("/sim_tg/v1/send", json=body)).json() == sent.json()
            body["snd_id"], body["content"][0]["path"] = "snd_missing", "missing.txt"
            rejected = await client.post("/sim_tg/v1/send", json=body)
            assert rejected.status_code == 400 and rejected.json()["code"] == "invalid_request"
            assert len((await client.get("/sim_tg/v1/outbox")).json()["messages"]) == 1
            for channel in sim.channels:
                caps = await client.get(f"/{channel.id}/v1/capabilities",
                    headers={"Authorization": f"Bearer {channel.token}"})
                assert caps.json()["reports_members"] is True
    finally:
        await sim.http.aclose()
        sim.store.close()


@pytest.mark.asyncio
async def test_sim_can_use_explicit_files_root_and_reject_escaping_symlink(tmp_path):
    root = tmp_path / "shared"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("private")
    (root / "link.txt").symlink_to(outside)
    app = create_app(data_dir=tmp_path / "sim", files_dir=root)
    sim = app.state.simulator
    channel = next(c for c in sim.channels if c.id == "sim_qq")
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sim") as client:
            response = await client.post("/sim_qq/v1/send", headers={"Authorization": f"Bearer {channel.token}"},
                json={"snd_id": "snd_bad", "place_id": "room", "content": [{"type": "file",
                    "file_id": "fil_bad", "path": "link.txt", "name": "链接", "mime": "text/plain", "size": 7}]})
            assert response.status_code == 400
    finally:
        await sim.http.aclose()
        sim.store.close()
