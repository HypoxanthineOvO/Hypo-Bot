import json
import subprocess

from fastapi.testclient import TestClient

from adapters.readonly_real import OPS_STORAGE_INSPECT, OPS_STORAGE_MAINTAIN
from adapters.readonly_real.config import Settings
from adapters.readonly_real.service import make_app
from adapters.readonly_real.storage_ops import StorageOps


def call(client, capability, cap_id, **args):
    return client.post("/call", json={"cap_id": f"cap_{cap_id}", "capability_id": capability, "args": args})


def test_storage_ops_adapter_validation_argv_and_error_mapping(tmp_path):
    fake_helper = tmp_path / "hypo-storage-ops"
    fake_helper.write_text("#!/bin/sh\n", encoding="utf-8")
    seen = []

    def runner(argv, **kwargs):
        seen.append(argv)
        sub = argv[3]
        if sub == "status":
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "units": {}}), "")
        if sub == "rebalance":
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "status": "started", "mount": "/home"}), "")
        if sub == "delete-user-path" and "--dry-run" in argv:
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"ok": True, "dry_run": True, "user": "alice", "canonical_path": "/home/alice/tmp", "kind": "dir", "size_bytes": 1024}), ""
            )
        if sub == "inspect-user" and "baduser" in argv:
            return subprocess.CompletedProcess(argv, 2, json.dumps({"ok": False, "error": "forbidden", "message": "denied"}), "")
        return subprocess.CompletedProcess(argv, 1, "", "sudo: a password is required")

    settings = Settings(mail_archive_db_path=None, storage_ops_helper=str(fake_helper), storage_ops_use_sudo=True)
    client = TestClient(make_app(settings, tmp_path / "calls.db", storage_ops=StorageOps(settings, runner=runner)))

    health = client.get("/health").json()
    assert {OPS_STORAGE_INSPECT, OPS_STORAGE_MAINTAIN} <= set(health["capabilities"])

    # Invalid arguments rejected cleanly with 422.
    assert call(client, OPS_STORAGE_INSPECT, "bad1", action="inspect_user").status_code == 422
    assert call(client, OPS_STORAGE_MAINTAIN, "bad2", action="delete_own_path", stage="confirm", user="alice", path="/home/alice/a").status_code == 422
    assert call(client, OPS_STORAGE_MAINTAIN, "bad3", action="delete_own_path", stage="preview", user="alice", path="/home/alice/../bob").status_code == 422

    # Valid status, rebalance, and preview calls invoke sudo -n <helper> ...
    r_status = call(client, OPS_STORAGE_INSPECT, "st1", action="status")
    assert r_status.status_code == 200 and r_status.json()["ok"] is True
    assert seen[-1] == ["/usr/bin/sudo", "-n", str(fake_helper), "status"]

    r_reb = call(client, OPS_STORAGE_MAINTAIN, "reb1", action="rebalance", mount="/home")
    assert r_reb.status_code == 200 and r_reb.json()["status"] == "started"
    assert seen[-1] == ["/usr/bin/sudo", "-n", str(fake_helper), "rebalance", "--mount", "/home"]

    r_prev = call(client, OPS_STORAGE_MAINTAIN, "delp1", action="delete_own_path", stage="preview", user="alice", path="/home/alice/tmp")
    assert r_prev.status_code == 200 and r_prev.json()["dry_run"] is True
    assert seen[-1] == ["/usr/bin/sudo", "-n", str(fake_helper), "delete-user-path", "--user", "alice", "--path", "/home/alice/tmp", "--dry-run"]

    preview = seen[-1]
    confirmed = call(client, OPS_STORAGE_MAINTAIN, "confirm_preview", action="delete_own_path",
                     stage="confirm", user="alice", path="/home/alice/tmp", ticket_id="sdt_preview", dry_run=True)
    assert seen[-1] == preview
    assert confirmed.json()["dry_run"] is True

    # Helper exit code 2 maps to 403; sudo password prompt maps to 503.
    r_forbid = call(client, OPS_STORAGE_INSPECT, "badu", action="inspect_user", user="baduser")
    assert r_forbid.status_code == 403
    r_sudo = call(client, OPS_STORAGE_MAINTAIN, "cc1", action="clean_cache")
    assert r_sudo.status_code == 503 and r_sudo.json()["error"] == "storage_ops_sudo_required"


def test_maintenance_uses_helper_budget_and_interrupted_mutation_is_not_repeated(tmp_path):
    helper = tmp_path / "hypo-storage-ops"
    helper.touch()
    seen = []

    def runner(argv, *, timeout, **kwargs):
        seen.append((argv[1], timeout))
        if argv[1] == "status":
            return subprocess.CompletedProcess(argv, 0, '{"ok":true,"units":{}}', "")
        if argv[1] == "rebalance":
            assert timeout > 10
            return subprocess.CompletedProcess(argv, 0, '{"ok":true,"status":"started","mount":"/home"}', "")
        assert timeout > 240
        raise subprocess.TimeoutExpired(argv, timeout)

    settings = Settings(mail_archive_db_path=None, storage_ops_helper=str(helper), storage_ops_use_sudo=False)
    client = TestClient(make_app(settings, tmp_path / "calls.db", storage_ops=StorageOps(settings, runner=runner)))
    assert call(client, OPS_STORAGE_INSPECT, "status", action="status").status_code == 200
    assert call(client, OPS_STORAGE_MAINTAIN, "rebalance", action="rebalance").status_code == 200
    assert call(client, OPS_STORAGE_MAINTAIN, "clean", action="clean_cache").status_code == 504
    assert client.get("/calls/cap_clean").json() == {"state": "unknown"}
    assert call(client, OPS_STORAGE_MAINTAIN, "clean", action="clean_cache").status_code == 409
    assert seen == [("status", 6.5), ("rebalance", 30.0), ("clean-cache", 255.0)]


def test_completed_cache_helper_receipt_with_failed_steps_is_a_failure(tmp_path):
    helper = tmp_path / "hypo-storage-ops"
    helper.touch()
    receipt = {"ok": True, "action": "clean_cache", "status": "completed", "dry_run": False,
               "actions": [{"step": "apt_clean", "ok": True}, {"step": "journal_vacuum", "ok": False}]}

    def runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, json.dumps(receipt), "")

    settings = Settings(mail_archive_db_path=None, storage_ops_helper=str(helper), storage_ops_use_sudo=False)
    client = TestClient(make_app(settings, tmp_path / "calls.db", storage_ops=StorageOps(settings, runner=runner)))
    response = call(client, OPS_STORAGE_MAINTAIN, "clean", action="clean_cache")
    assert response.status_code == 502
    assert response.json() == {"error": "storage_ops_partial_failure", "failed_steps": 1}
    assert client.get("/calls/cap_clean").json() == {"state": "failed"}


def test_host_marks_unreadable_mount_without_scanning_it(monkeypatch):
    from adapters.readonly_real import ops

    original_stat = ops.os.stat

    def stat(path, *args, **kwargs):
        if path == "/cold":
            raise PermissionError
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(ops.os, "stat", stat)
    result = ops.Ops(Settings()).host_status(ops.HostStatusArgs(paths=["/cold"], include_consumers=True))
    assert result["disks"] == [] and result["unreadable_mounts"] == ["/cold"]


def test_bill_pagination_and_request_errors():
    import httpx
    import pytest
    from adapters.readonly_real import ReadError
    from adapters.readonly_real.bill import Bill, BillQueryArgs

    settings = Settings(bill_origin="https://bill.invalid", bill_token_env=None)
    response = httpx.Response(200, json={"result": {"records": [{"id": 1}], "total": 2}})
    bill = Bill(settings, transport=httpx.MockTransport(lambda _: response))
    assert bill.query(BillQueryArgs(limit=1))["truncated"]
    response = httpx.Response(200, json={"result": {"records": [{"id": 2}], "total": 2}})
    assert not bill.query(BillQueryArgs(limit=1, offset=1))["truncated"]
    for status in (400, 401, 403, 422):
        response = httpx.Response(status)
        with pytest.raises(ReadError) as error:
            bill.query(BillQueryArgs())
        assert error.value.status == status


def test_dsh_incomplete_title_set_cannot_route_writes(monkeypatch):
    from contextlib import nullcontext
    import pytest
    from adapters.readonly_real import ReadError
    from adapters.readonly_real.dsh_sessions import DshSessions, CodingSessionReplyArgs

    sessions = DshSessions(Settings())
    monkeypatch.setattr(sessions, "connection", nullcontext)
    monkeypatch.setattr(sessions, "index", lambda: [
        dict(session_id=key, title=title, updated_at=0, last_question="")
        for key, title in (("a", "目标"), ("b", None))])
    calls = []

    def rpc(client, method, request, **kwargs):
        calls.append(method)
        if request["sessionId"] == "b":
            raise ReadError("dsh_rpc_unavailable")
        return {"accepted": True, "title": "目标"}

    monkeypatch.setattr(sessions, "rpc", rpc)
    for _ in range(2):
        with pytest.raises(ReadError) as error:
            sessions.reply(CodingSessionReplyArgs(session_query="目标", text="内容"), "call")
        assert error.value.status == 409 and error.value.details["require_session_id"]
    assert calls == ["projections"]
    assert sessions.reply(CodingSessionReplyArgs(session_id="a", text="内容"), "call")["accepted"]
    assert calls[-1] == "prompt"
