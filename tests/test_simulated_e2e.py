import json
from pathlib import Path
from scenarios.framework import Harness
from scenarios.project_progress.case import run


def test_simulated_http_pipeline_and_sse(tmp_path, monkeypatch):
    inherited_db = tmp_path / "outside-scenario.db"
    monkeypatch.setenv("HYPO_AGENT_DB_PATH", str(inherited_db))
    with Harness(Path("scenarios/project_progress")) as harness:
        assert all(channel["endpoint"].startswith(harness.sim_url + "/")
                   for channel in harness.channels.values())
        run(harness)
        latest = harness.get("/v1/console/traces")["items"][0]
        detail = harness.trace(latest["batch"]["id"])
        cursor = detail["journal"][-2]["id"]
        with harness.client.stream("GET", harness.core_url + "/v1/console/stream",
                headers={"Authorization": "Bearer demo-console", "Last-Event-ID": cursor}) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            for line in response.iter_lines():
                if line.startswith("data: "):
                    entry = json.loads(line[6:])
                    assert entry["trace_id"] == detail["batch"]["id"]
                    assert entry["id"] == detail["journal"][-1]["id"]
                    break
    assert not inherited_db.exists()
