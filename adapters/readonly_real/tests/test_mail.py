from datetime import datetime, timezone

from fastapi.testclient import TestClient

from adapters.readonly_real import MAIL_READ, MAIL_SEARCH, OPS_HOST, ops
from adapters.readonly_real.config import LIVE_DEFAULT_UNITS, Settings
from adapters.readonly_real.service import make_app
from hypo_agent.ops_notify.mail_store import MailStore


def call(client, capability, cap_id, **args):
    return client.post("/call", json={"cap_id": f"cap_{cap_id}", "capability_id": capability, "args": args})


def test_mail_capabilities_search_read_and_status(tmp_path):
    archive = tmp_path / "private" / "mail.db"
    client = TestClient(make_app(Settings(mail_archive_db_path=str(archive)), tmp_path / "calls.db"))
    health = client.get("/health")
    assert health.status_code == 200 and {MAIL_SEARCH, MAIL_READ} <= set(health.json()["capabilities"])
    empty = call(client, MAIL_SEARCH, "empty")
    assert empty.json() == {"source": "mail_archive", "items": []} and not archive.exists()
    missing_archive = call(client, MAIL_READ, "uninitialized", mail_id="mail_missing")
    assert missing_archive.status_code == 404 and missing_archive.json() == {"error": "mail_not_found"}

    now = datetime.now(timezone.utc).isoformat()
    body = "Paper review.\n\n" + "正文" * 180
    mail_id = MailStore(archive).upsert(fingerprint="fixture:paper", account_id="school", account_label="校邮",
                                       uid="22", message_id="<review@example.test>", subject="Decision", sender="PC",
                                       date_iso=now, received_iso=now, snippet="Paper review.", body_text=body,
                                       is_important=True, severity="alert")
    searched = call(client, MAIL_SEARCH, "search", query="decision REVIEW", account="校邮", important_only=True)
    assert searched.status_code == 200
    item, = searched.json()["items"]
    assert item["mail_id"] == mail_id and "body_text" not in item

    read = call(client, MAIL_READ, "read", mail_id=mail_id, max_chars=200)
    assert read.status_code == 200 and read.headers["Cache-Control"] == "no-store"
    result = read.json()
    assert result["body_text"] == body[:200] and result["total_chars"] == len(body) and result["truncated"] is True
    assert result["uid"] == "22" and result["severity"] == "alert"
    assert client.get("/calls/cap_read").json() == {"state": "ok", "result": result}

    missing = call(client, MAIL_READ, "missing", mail_id="mail_missing")
    assert missing.status_code == 404 and missing.json() == {"error": "mail_not_found"}
    assert call(client, MAIL_SEARCH, "invalid", days=366).status_code == 422


def test_archive_can_be_disabled_and_defaults_to_watcher_environment(tmp_path, monkeypatch):
    path = tmp_path / "custom.db"
    monkeypatch.setenv("HYPO_MAIL_ARCHIVE_DB", str(path))
    assert Settings().mail_archive_db_path == str(path)
    client = TestClient(make_app(Settings(mail_archive_db_path=None), tmp_path / "calls.db"))
    assert not {MAIL_SEARCH, MAIL_READ}.intersection(client.get("/health").json()["capabilities"])


def test_host_disk_attribution_is_opt_in_and_watcher_units_are_allowed(tmp_path, monkeypatch):
    report = {"summary_line": "主要占用：/var/lib 12 GiB"}
    inspected = []

    def inspect(mount, *, timeout_s, used_bytes=None):
        assert timeout_s == ops.CONSUMER_SCAN_BUDGET_S
        assert used_bytes is not None and used_bytes > 0
        inspected.append(mount)
        return report

    monkeypatch.setattr(ops, "inspect_mount_consumers", inspect)
    client = TestClient(make_app(Settings(mail_archive_db_path=None), tmp_path / "calls.db"))
    default = call(client, OPS_HOST, "default", paths=["/"])
    assert default.status_code == 200 and "consumers" not in default.json()["disks"][0] and not inspected
    status = call(client, OPS_HOST, "attribution", paths=["/"], include_consumers=True)
    assert status.status_code == 200 and status.json()["disks"][0]["consumers"] == report
    assert inspected == ["/"]
    assert ops.HostStatusArgs(paths=["/", "/home", "/opt", "/scratch", "/cold"]).paths == [
        "/", "/home", "/opt", "/scratch", "/cold"
    ]
    assert {"hypo-agent-mail-watch.service", "hypo-agent-ops-watch.service"} <= set(LIVE_DEFAULT_UNITS)


def test_http_mail_routes_and_private_cache(tmp_path, monkeypatch):
    import httpx

    root = tmp_path / "cache"
    (root / "mail_one").mkdir(parents=True, mode=0o700)
    cache = root / "mail_one" / "one.pdf"
    cache.write_bytes(b"pdf")
    cache.chmod(0o600)
    settings = Settings(
        mail_origin="http://127.0.0.1:6195", mail_archive_db_path=None,
        mail_send={"accounts": [{"id": "163", "host": "smtp.example.test", "port": 465, "tls": "ssl",
                                 "alias": "mail-163", "from_address": "owner@example.test"}]},
        mail_cache_dir=str(root), mail_files_dir=str(tmp_path / "files"),
        dsh_service_unit="unit.service",
    )
    client = TestClient(make_app(settings, tmp_path / "ledger.db"))
    assert {"mail.accounts", "mail.sync", "mail.search", "mail.read", "mail.attachments",
            "mail.download_attachment", "mail.send", "coding.sessions.list", "coding.sessions.reply"} <= set(
                client.get("/health").json()["capabilities"])
    parts = [{"filename": "订单.pdf", "part_index": 1, "content_type": "application/pdf",
              "size_bytes": 3, "cached_path": str(cache)}]

    def handle(request):
        path = request.url.path
        assert request.url.host == "127.0.0.1"
        if path == "/v1/accounts":
            return httpx.Response(200, json={"accounts": [{"account_id": "163", "username": "hidden"},
                                                            {"account_id": "other"}]})
        if path == "/v1/sync":
            assert request.method == "POST" and request.extensions["timeout"]["read"] > 540
            assert request.content == b'{"account":"163","days":7}'
            return httpx.Response(200, json={"failed_accounts": 1, "archived": 0, "accounts": 1})
        if path == "/v1/mails":
            assert request.url.params["live"] == request.url.params["important"] == "true"
            assert request.extensions["timeout"]["read"] > 540
            return httpx.Response(200, json={"source": "mail_archive", "items": [
                {"mail_id": f"mail_{i}", "snippet": "长摘要" * 1400} for i in range(30)]})
        if path == "/v1/mails/mail_one":
            return httpx.Response(200, json={"mail_id": "mail_one", "attachments": parts})
        if path.endswith("/attachments"):
            return httpx.Response(200, json={"mail_id": "mail_one", "attachments": parts})
        assert path == "/v1/mails/mail_one/attachments/1/download"
        assert request.method == "POST" and request.extensions["timeout"]["read"] > 20
        return httpx.Response(200, json={"cached_path": str(cache)})

    factory = httpx.Client

    def mock_client(**options):
        assert options["trust_env"] is False and options["follow_redirects"] is False
        return factory(transport=httpx.MockTransport(handle), **options)

    monkeypatch.setattr(httpx, "Client", mock_client)
    assert call(client, "mail.accounts", "accounts").json()["accounts"] == [
        {"account_id": "163", "smtp_configured": True}, {"account_id": "other", "smtp_configured": False}]
    assert call(client, "mail.sync", "sync", account="163").json()["failed_accounts"] == 1
    result = call(client, "mail.search", "search", limit=30, important_only=True, live=True)
    assert len(result.content) <= 24000 and result.json()["truncated"] and len(result.json()["items"]) == 30
    for method in ("mail.read", "mail.attachments"):
        data = call(client, method, method.split(".")[1], mail_id="mail_one").json()
        assert "cached_path" not in str(data) and data["attachments"][0]["filename"] == "订单.pdf"
    for key, selector in (("name", {"filename": "订单.pdf"}), ("part", {"part_index": 1})):
        file, = call(client, "mail.download_attachment", key, mail_id="mail_one", **selector).json()["files"]
        assert file["name"] == "订单.pdf" and file["mime"] == "application/pdf"
        assert (tmp_path / "files" / file["path"]).read_bytes() == b"pdf" and not file["path"].startswith("/")
    parts.append(dict(parts[0], part_index=2))
    assert call(client, "mail.download_attachment", "dup", mail_id="mail_one",
                filename="订单.pdf").json()["part_indices"] == [1, 2]
    cache.chmod(0o644)
    assert call(client, "mail.download_attachment", "public", mail_id="mail_one", part_index=1).status_code == 403
    cache = tmp_path / "outside"
    cache.write_bytes(b"pdf")
    cache.chmod(0o600)
    assert call(client, "mail.download_attachment", "escape", mail_id="mail_one", part_index=1).status_code == 403


def test_no_offline_fallback_on_http_failure(tmp_path, monkeypatch):
    import httpx

    settings = Settings(mail_origin="http://127.0.0.1:6195", mail_archive_db_path=str(tmp_path / "missing"))
    client = TestClient(make_app(settings, tmp_path / "ledger.db"))

    def fail(*args, **kwargs):
        raise httpx.ConnectError("private provider message")

    monkeypatch.setattr(httpx, "Client", fail)
    response = call(client, "mail.search", "failed")
    assert response.status_code == 502 and response.json() == {"error": "mail_unavailable"}


def test_http_mail_404_preserves_only_known_codes(tmp_path, monkeypatch):
    import httpx

    settings = Settings(mail_origin="http://127.0.0.1:6195", mail_archive_db_path=None)
    client = TestClient(make_app(settings, tmp_path / "ledger.db"))
    factory = httpx.Client
    cases = [
        ({"error": "account_not_found", "message": "private"}, "account_not_found"),
        ({"detail": {"code": "attachment_not_found"}}, "attachment_not_found"),
        ({"error": "mail_not_found"}, "mail_not_found"),
        ({"error": "private_account_not_found"}, "mail_not_found"),
        ({}, "mail_not_found"),
        (None, "mail_not_found"),
    ]

    def handle(request):
        assert request.url.path == "/v1/mails"
        return httpx.Response(404, json=payload) if payload is not None else httpx.Response(404, text="private")

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: factory(transport=httpx.MockTransport(handle), **kwargs))
    for index, (payload, expected) in enumerate(cases):
        response = call(client, MAIL_SEARCH, f"missing{index}", account="school")
        assert response.status_code == 404 and response.json() == {"error": expected}
