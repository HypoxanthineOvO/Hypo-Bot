import json
from subprocess import CompletedProcess

from fastapi.testclient import TestClient

from adapters.readonly_real.config import Settings
from adapters.readonly_real.service import make_app


def test_vault_returns_only_sanitized_metadata_and_status(tmp_path, monkeypatch):
    fixture_secret = "only-a-test-value"
    outputs = {
        "list": [{
            "title": "Example API", "alias": "example", "category": "api",
            "username": "operator", "password": fixture_secret,
            "url": f"https://user:{fixture_secret}@example.test/v1?key={fixture_secret}#{fixture_secret}",
            "fields": {"public": ["title", "username", "url", "notes"],
                       "protected": ["api_key", {"name": "password", "value": fixture_secret}]},
            "notes": f"Usage notes. token={fixture_secret}",
        }, {"title": "Another API", "category": "api"}],
        "status": {"configured": True, "locked": True, "database": fixture_secret},
    }
    commands = []

    def run(argv, **kwargs):
        assert "env" not in kwargs  # Inherit the daemon's XDG_RUNTIME_DIR.
        commands.append(argv)
        return CompletedProcess(argv, 0, stdout=json.dumps(outputs[argv[1]]).encode(), stderr=b"")

    monkeypatch.setattr("adapters.readonly_real.vault.subprocess.run", run)
    client = TestClient(make_app(Settings(), tmp_path / "calls.sqlite3"))

    listed = client.post("/v1/call", json={"cap_id": "cap_list", "capability_id": "vault.list",
                                          "args": {"query": "Example API", "category": "api"}})
    assert listed.status_code == 200
    assert listed.json() == {"entries": [{
        "name": "Example API", "alias": "example", "category": "api", "site": "example.test",
        "baseUrl": "https://example.test/v1", "username": "operator", "fields": ["username", "api_key"],
        "description": "Usage notes. token=[已隐藏密钥]",
    }]}
    assert client.get("/calls/cap_list").json() == {"state": "ok", "result": listed.json()}
    status = client.post("/v1/call", json={"cap_id": "cap_status", "capability_id": "vault.status", "args": {}})
    assert status.status_code == 200
    assert status.json() == {"configured": True, "available": False, "ready": False, "locked": True,
                             "externalEdit": False, "writingPaused": False}
    assert commands == [["passbridge", "list", "--json", "--category", "api"],
                        ["passbridge", "status", "--json"]]
    assert fixture_secret.encode() not in (tmp_path / "calls.sqlite3").read_bytes()


def test_vault_rejects_options_in_query_and_hides_cli_errors(tmp_path, monkeypatch):
    commands = []

    def run(argv, **_):
        commands.append(argv)
        return CompletedProcess(argv, 1, stdout=b"unsafe stdout", stderr=b"unsafe stderr")

    monkeypatch.setattr("adapters.readonly_real.vault.subprocess.run", run)
    client = TestClient(make_app(Settings(), tmp_path / "calls.sqlite3"))
    payload = {"cap_id": "cap_test", "capability_id": "vault.list", "args": {"query": "--json"}}
    assert client.post("/v1/call", json=payload).status_code == 422
    assert commands == []
    failed = client.post("/v1/call", json={**payload, "args": {}})
    assert failed.status_code == 503
    assert failed.json() == {"error": "vault_unavailable"}
    assert commands == [["passbridge", "list", "--json"]]
