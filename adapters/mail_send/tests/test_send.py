from email import policy
from email.parser import BytesParser
import hashlib
import json
import smtplib
import sqlite3
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from adapters import mail_send
from adapters.readonly_real.config import Settings
from adapters.readonly_real.service import make_app
from hypo_agent.ops_notify.mail_store import MailStore

PRIMARY = dict(id="primary", host="smtp.example.test", alias="mail-primary")
SECONDARY = dict(id="secondary", host="smtp.alt.test", alias="mail-secondary")
SINGLE = {"accounts": [PRIMARY]}
MULTIPLE = {"accounts": [PRIMARY, SECONDARY]}


@pytest.fixture
def smtp(monkeypatch):
    server = Mock(esmtp_features={})
    server.ehlo.return_value = (250, b"ok")
    server.mail.return_value = (250, b"ok")
    server.rcpt.return_value = (250, b"ok")
    server.data.return_value = (250, b"ok")
    server.has_extn.return_value = True
    server.ssl_factory = Mock(return_value=server)
    server.start_factory = Mock(return_value=server)
    monkeypatch.setattr(mail_send.smtplib, "SMTP_SSL", server.ssl_factory)
    monkeypatch.setattr(mail_send.smtplib, "SMTP", server.start_factory)
    monkeypatch.setattr(mail_send.shutil, "which", lambda _: "/fake/passbridge")

    def field(command, **options):
        assert server.ehlo.called and options["timeout"] <= 10
        assert options["stdout"] == mail_send.subprocess.PIPE and options["stderr"] == mail_send.subprocess.DEVNULL
        assert command[-1] == "--single"
        return Mock(stdout=b"owner@example.test" if command[-2] == "username" else b"fixture", returncode=0)

    server.field = Mock(side_effect=field)
    monkeypatch.setattr(mail_send.subprocess, "run", server.field)
    return server


@pytest.fixture
def client(tmp_path, smtp):
    settings = Settings(mail_send=SINGLE, mail_archive_db_path=str(tmp_path / "archive.db"), mail_files_dir=str(tmp_path))
    return TestClient(make_app(settings, tmp_path / "ledger.db"))


def send(client, key="1", **kwargs):
    args = dict(to=["to@example.test"], subject="进度", body="正文")
    args.update(kwargs)
    return client.post("/call", json=dict(cap_id="cap_" + key, capability_id="mail.send", args=args))


def test_account_selection(tmp_path, smtp):
    empty = Settings(mail_send={})
    assert empty.mail_send.accounts == []
    api = TestClient(make_app(empty, tmp_path / "empty.db"))
    assert send(api).json()["error"] == "unknown_read_capability"
    api = TestClient(make_app(Settings(mail_send=MULTIPLE), tmp_path / "multi.db"))
    assert send(api).json()["error"] == "mail_account_required"
    assert send(api, "chosen", dry_run=True, account="secondary").json()["account"] == "secondary"
    smtp.ssl_factory.assert_not_called()
    smtp.field.assert_not_called()


def part(tmp_path):
    data = "测试附件".encode()
    (tmp_path / "part").write_bytes(data)
    return dict(name="课件.txt", path="part", size=len(data), mime="text/plain", sha256=hashlib.sha256(data).hexdigest())


def test_submission_reserves_before_data_and_never_serializes_bcc(client, tmp_path, smtp):
    def inspect(wire):
        msg = BytesParser(policy=policy.default).parsebytes(wire)
        with sqlite3.connect(tmp_path / "ledger.db") as db:
            state, payload = db.execute("SELECT state,result FROM calls").fetchone()
        assert state == "running" and json.loads(payload)["message_id"] == msg["Message-ID"]
        assert msg["From"] == "owner@example.test" and msg["Cc"] == "cc@example.test"
        assert msg["Subject"] == "进度" and msg["Bcc"] is None and b"private@example.test" not in wire
        assert msg.get_body(("html",)).get_content().strip() == "<em>正文</em>"
        attachment, = msg.iter_attachments()
        assert attachment.get_filename() == "课件.txt" and attachment.get_payload(decode=True) == "测试附件".encode()
        return 250, b"ok"

    smtp.data.side_effect = inspect
    args = dict(cc="cc@example.test", bcc=["private@example.test"], html="<em>正文</em>", attachments=[part(tmp_path)])
    result = send(client, **args).json()
    assert result["status"] == "accepted" and result["recipient_count"] == 3
    assert smtp.ssl_factory.call_args.args == ("smtp.example.test", 465)
    assert smtp.field.call_args.args[0][2] == "mail-primary"
    assert [c.args[0] for c in smtp.rcpt.call_args_list] == ["to@example.test", "cc@example.test", "private@example.test"]
    assert send(client, **args).json() == result
    assert send(client, body="changed").status_code == 409
    assert client.get("/calls/cap_1").json()["result"] == result
    assert "private@" not in str(result) and "fixture" not in str(result)
    smtp.data.assert_called_once()


@pytest.mark.parametrize("status", ["unknown", "partial", "failed", "rejected"])
def test_replay_after_restart_never_retries_data(client, smtp, tmp_path, status, caplog):
    if status == "unknown":
        smtp.data.side_effect = smtplib.SMTPServerDisconnected("synthetic-sensitive")
    elif status == "partial":
        smtp.rcpt.side_effect = [(250, b""), (550, b"synthetic-sensitive")]
    elif status == "failed":
        smtp.data.return_value = (550, b"synthetic-sensitive")
    else:
        smtp.rcpt.return_value = (550, b"no")
    args = dict(cc=["cc@example.test"])
    result = send(client, **args).json()
    assert result["status"] == ("failed" if status == "rejected" else status)
    if status == "partial":
        assert result["refused_count"] == 1
    reopened = TestClient(make_app(Settings(mail_send=SINGLE), tmp_path / "ledger.db"))
    assert send(reopened, **args).json() == result
    assert "synthetic-sensitive" not in str(result) + caplog.text
    assert smtp.data.call_count == int(status != "rejected")
    smtp.login.assert_called_once()


def test_preview_reply_and_digest_check_are_offline(client, smtp, tmp_path):
    stamp = "2026-12-01T00:00:00+00:00"
    mid = MailStore(tmp_path / "archive.db").upsert(fingerprint="r", account_id="primary", account_label="mail",
        sender="老师 <teacher@example.test>", subject="会议", date_iso=stamp, received_iso=stamp, snippet="",
        body_text="", message_id="<parent@example.test>")
    attachment = part(tmp_path)
    args = dict(to=[], subject="", dry_run=True, reply_to_mail_id=mid, attachments=[attachment])
    result = send(client, **args).json()
    assert result["status"] == "preview" and result["subject"] == "Re: 会议" and result["account"] == "primary"
    assert result["to"] == "teacher@example.test" and result["in_reply_to"] == "<parent@example.test>"
    assert result["attachments"][0]["sha256"] == attachment["sha256"]
    (tmp_path / "part").write_bytes(b"x" * attachment["size"])
    assert send(client, "changed", **args).status_code == 422
    assert send(client, "escape", attachments=[dict(attachment, path="../part")]).status_code == 422
    smtp.ssl_factory.assert_not_called()
    smtp.field.assert_not_called()


def test_thread_headers_and_missing_parent(client, smtp, monkeypatch, tmp_path):
    from adapters.readonly_real.mail import MailCapability
    parent = dict(account_id="primary", sender="a@example.test", subject="Re: 周会",
                  message_id="<p@example.test>", references="<a@example.test> <b@example.test>")
    monkeypatch.setattr(MailCapability, "_request", lambda *a, **kw: parent)
    api = TestClient(make_app(Settings(mail_send=MULTIPLE, mail_origin="http://127.0.0.1:6195"), tmp_path / "http.db"))
    args = dict(reply_to_mail_id="mail_parent", subject="", to=[])
    assert send(api, **args).json()["status"] == "accepted"
    msg = BytesParser(policy=policy.default).parsebytes(smtp.data.call_args.args[0])
    assert msg["Subject"] == "Re: 周会" and msg["In-Reply-To"] == parent["message_id"]
    assert msg["References"] == parent["references"] + " " + parent["message_id"]
    assert smtp.ssl_factory.call_args.args == ("smtp.example.test", 465)
    parent["message_id"] = None
    assert send(api, "missing", **args).json()["error"] == "mail_invalid_parent_id"
    smtp.data.assert_called_once()


@pytest.mark.parametrize("params", [{"subject": "ok\nBcc: x@example.test"}, {"to": "a@b"},
    {"to": ["a..b@example.test"]}, {"cc": ["a@example.test\r\nBad: x"]}, {"bcc": ["name <x@example.test>"]},
    {"dry_run": "false"}, {"account": "unconfigured"}, {"host": "untrusted.test"}])
def test_bad_headers_and_overrides_never_connect(client, smtp, params):
    assert send(client, **params).status_code == 422
    smtp.ssl_factory.assert_not_called()
    smtp.field.assert_not_called()


def test_starttls_and_read_only_verification(smtp):
    config = Settings(mail_send={"accounts": [dict(id="test", host="smtp.example.test", alias="mail-test",
                                                   tls="starttls", port=587)]}).mail_send
    assert mail_send.verify_account("test", config=config)["ok"]
    smtp.field.assert_not_called()
    assert mail_send.verify_account("test", auth=True, config=config)["ok"]
    assert smtp.start_factory.call_args.args == ("smtp.example.test", 587)
    assert smtp.starttls.call_count == 2 and smtp.ehlo.call_count == 4 and smtp.quit.call_count == 2
    smtp.login.assert_called_once()
    smtp.mail.assert_not_called()
    smtp.rcpt.assert_not_called()
    smtp.data.assert_not_called()
    smtp.starttls.side_effect = OSError()
    assert not mail_send.verify_account("test", auth=True, config=config)["ok"]
    assert smtp.field.call_count == 2


def test_proxy_connect_before_tls(monkeypatch):
    tunnel = Mock()
    factory = Mock(return_value=tunnel)
    monkeypatch.setattr(mail_send.http.client, "HTTPConnection", factory)
    account = Settings(mail_send={"accounts": [dict(PRIMARY, proxy="http://proxy.test:3128")]}).mail_send.accounts[0]
    smtp = object.__new__(mail_send._TunnelSMTP)
    smtp.account, smtp.context = account, Mock()
    smtp._get_socket(account.host, account.port, 30)
    factory.assert_called_once_with("proxy.test", 3128, timeout=30)
    tunnel.set_tunnel.assert_called_once_with("smtp.example.test", 465)
    tunnel.connect.assert_called_once()
    smtp.context.wrap_socket.assert_called_once_with(tunnel.sock, server_hostname="smtp.example.test")


def test_mime_limit_and_auth_error_never_reveal_output(client, smtp, monkeypatch, caplog):
    monkeypatch.setattr(mail_send, "MAX_BYTES", 400)
    assert send(client, body="正文" * 100).json()["error"] == "mail_too_large"
    smtp.field.assert_not_called()
    smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b"synthetic-sensitive")
    result = send(client, "auth").json()
    assert result["status"] == "failed" and "synthetic-sensitive" not in str(result) + caplog.text
    smtp.data.assert_not_called()


def test_reply_requires_explicit_account_when_parent_has_multiple_copies(tmp_path):
    from adapters.readonly_real.mail import MailSendArgs
    from hypo_agent.proactive.works_client.config import MailSendConfig

    parent = {
        "account_id": "primary", "sender": "a@example.test", "subject": "通知",
        "message_id": "<m@example.test>",
        "copies": [{"account_id": "primary", "uid": "1"}, {"account_id": "secondary", "uid": "2"}],
    }
    with pytest.raises(mail_send.InvalidMail, match="mail_ambiguous_reply_account"):
        mail_send.submit(MailSendArgs(body="收到", reply_to_mail_id="mail_shared", dry_run=True),
                         MailSendConfig(**MULTIPLE), tmp_path, "<out@hypo-agent.local>", parent=parent)
    ok = mail_send.submit(MailSendArgs(account="secondary", body="收到", reply_to_mail_id="mail_shared", dry_run=True),
                          MailSendConfig(**MULTIPLE), tmp_path, "<out@hypo-agent.local>", parent=parent)
    assert ok["account"] == "secondary" and ok["status"] == "preview"
