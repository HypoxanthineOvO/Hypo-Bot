"""SMTP submission. No credentials are needed to build or preview a message."""

from contextlib import contextmanager, suppress
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate
import hashlib
import http.client
import os
from pathlib import Path
import re
import shutil
import smtplib
import ssl
import stat
import subprocess
from urllib.parse import urlsplit

MAX_BYTES = 20 * 1024 * 1024
_ADDRESS = re.compile(r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
                      r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}")
_MESSAGE_ID = re.compile(r"<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+>")


class InvalidMail(ValueError):
    pass


def _header(value):
    if not isinstance(value, str) or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", value):
        raise InvalidMail("mail_invalid_header")
    return value


def _address(value):
    if not _ADDRESS.fullmatch(_header(value)) or len(value) > 254 or value.index("@") > 64:
        raise InvalidMail("mail_invalid_address")
    return value


def _reply_address(parent):
    raw = _header(parent.get("reply_to") or parent.get("sender"))
    try:
        header = SMTP.header_factory("To", raw)
        if not header.defects and len(header.addresses) == 1:
            return _address(header.addresses[0].addr_spec)
    except (IndexError, ValueError):
        pass
    raise InvalidMail("mail_invalid_reply_address")


def _thread(message, parent):
    mid = parent.get("message_id")
    if not isinstance(mid, str) or not _MESSAGE_ID.fullmatch(mid):
        raise InvalidMail("mail_invalid_parent_id")
    refs = parent.get("references") or parent.get("in_reply_to") or ""
    if isinstance(refs, list):
        refs = " ".join(_header(item) for item in refs)
    ancestors = [item for item in _header(refs).split() if _MESSAGE_ID.fullmatch(item) and item != mid]
    message["In-Reply-To"] = mid
    message["References"] = " ".join([*ancestors, mid])


def _attachment(root, part):
    relative = Path(part.path)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise InvalidMail("mail_invalid_attachment")
    path = root / relative
    if path.resolve() != path:
        raise InvalidMail("mail_invalid_attachment")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != part.size:
            raise InvalidMail("mail_attachment_changed")
        data = handle.read(part.size + 1)
    if len(data) != part.size or hashlib.sha256(data).hexdigest() != part.sha256:
        raise InvalidMail("mail_attachment_changed")
    return data


def _build(args, account, message_id, parent, root):
    msg = EmailMessage(policy=SMTP)
    msg["Date"] = formatdate(localtime=False, usegmt=True)
    msg["Message-ID"] = message_id
    if account.from_address:
        msg["From"] = _address(account.from_address)
    subject = args.subject
    if parent is not None:
        _thread(msg, parent)
        subject = subject or parent.get("subject") or ""
        if not re.match(r"^re\s*:", subject, re.I):
            subject = "Re: " + subject
    if not _header(subject).strip():
        raise InvalidMail("mail_missing_subject")
    msg["Subject"] = subject
    to = args.to or ([_reply_address(parent)] if parent is not None else [])
    recipients = []
    for field, values in (("To", to), ("Cc", args.cc), ("Bcc", args.bcc)):
        if isinstance(values, str):
            values = [values]
        addresses = []
        for raw in values:
            address = _address(raw)
            if address not in recipients:
                recipients.append(address)
                addresses.append(address)
        if addresses and field != "Bcc":
            msg[field] = ", ".join(addresses)
    if not recipients:
        raise InvalidMail("mail_missing_recipient")
    if len(args.body.encode()) + len((args.html or "").encode()) + sum(p.size for p in args.attachments) > MAX_BYTES:
        raise InvalidMail("mail_too_large")
    msg.set_content(args.body, charset="utf-8", cte="quoted-printable")
    if args.html:
        msg.add_alternative(args.html, subtype="html", charset="utf-8", cte="quoted-printable")
    for part in args.attachments:
        main, sub = part.mime.split("/")
        msg.add_attachment(_attachment(root, part), maintype=main, subtype=sub, filename=_header(part.name))
    if len(msg.as_bytes()) > MAX_BYTES:
        raise InvalidMail("mail_too_large")
    return msg, recipients


class _TunnelSMTP(smtplib.SMTP):
    """Open the configured HTTP tunnel before the greeting, including implicit TLS."""

    def __init__(self, account, context):
        self.account, self.context = account, context
        super().__init__(account.host, account.port, timeout=30)

    def _get_socket(self, host, port, timeout):
        proxy = urlsplit(self.account.proxy)
        tunnel = http.client.HTTPConnection(proxy.hostname, proxy.port, timeout=timeout)
        tunnel.set_tunnel(host, port)
        tunnel.connect()
        sock = tunnel.sock
        if self.account.tls == "ssl":
            return self.context.wrap_socket(sock, server_hostname=host)
        return sock


def _field(alias, name):
    binary = shutil.which("passbridge") or str(Path.home() / ".local/bin/passbridge")
    proc = subprocess.run([binary, "get", alias, "--field", name, "--single"], timeout=8,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    value = proc.stdout.decode("utf-8").rstrip("\r\n")
    if proc.returncode or not value or "\n" in value or "\r" in value:
        raise ValueError
    return value


@contextmanager
def _session(account, *, auth):
    context = ssl.create_default_context()
    if account.tls not in ("ssl", "starttls"):
        raise ValueError
    if account.proxy:
        client = _TunnelSMTP(account, context)
    elif account.tls == "ssl":
        client = smtplib.SMTP_SSL(account.host, account.port, timeout=30, context=context)
    else:
        client = smtplib.SMTP(account.host, account.port, timeout=30)
    try:
        if client.ehlo()[0] != 250:
            raise ValueError
        if account.tls == "starttls":
            client.starttls(context=context)
            if client.ehlo()[0] != 250:
                raise ValueError
        username = None
        if auth:
            if not client.has_extn("auth"):
                raise ValueError
            username = _field(account.alias, "username")
            try:
                client.login(username, _field(account.alias, "password"))
            finally:
                # smtplib.login retains both on the instance for AUTH callbacks.
                client.user = client.password = None
        yield client, username
    finally:
        with suppress(Exception):
            client.quit()
        with suppress(Exception):
            client.close()


def verify_account(account_id, *, auth=False, config=None):
    if config is None:
        from hypo_agent.proactive.works_client.config import MailSendConfig
        config = MailSendConfig()
    try:
        account = next(a for a in config.accounts if a.id == account_id)
        with _session(account, auth=auth):
            return {"ok": True, "account": account.id, "authenticated": auth}
    except Exception:
        return {"ok": False, "error": "smtp_verification_failed"}


def submit(args, config, files_dir, message_id, parent=None):
    account_id = args.account
    if not account_id and parent is not None:
        copies = {c.get("account_id") for c in (parent.get("copies") or []) if isinstance(c, dict) and c.get("account_id")}
        if len(copies) > 1:
            raise InvalidMail("mail_ambiguous_reply_account")
        account_id = parent.get("account_id") or next(iter(copies), None)
    if not account_id:
        if len(config.accounts) > 1:
            raise InvalidMail("mail_account_required")
        if config.accounts:
            account_id = config.accounts[0].id
    account = next((a for a in config.accounts if a.id == account_id), None)
    if not account:
        raise InvalidMail("mail_account_unconfigured")
    msg, recipients = _build(args, account, message_id, parent, Path(files_dir).expanduser().resolve())
    receipt = dict(message_id=message_id, account=account.id, recipient_count=len(recipients))
    if args.dry_run:
        bcc_list = [args.bcc] if isinstance(args.bcc, str) else list(args.bcc)
        return dict(receipt, dry_run=True, status="preview", subject=str(msg["Subject"]),
                    to=str(msg.get("To", "")), cc=str(msg.get("Cc", "")),
                    bcc=bcc_list, bcc_count=len(bcc_list),
                    from_address=account.from_address or "authenticated_account",
                    in_reply_to=msg.get("In-Reply-To"), references=msg.get("References"),
                    body=args.body, html=args.html, mime_bytes=len(msg.as_bytes()),
                    attachments=[dict(name=p.name, mime=p.mime, size=p.size, sha256=p.sha256)
                                 for p in args.attachments])
    data_started = False
    try:
        with _session(account, auth=True) as (client, username):
            sender = account.from_address or _address(username)
            if "From" not in msg:
                msg["From"] = sender
            wire = msg.as_bytes()
            size = client.esmtp_features.get("size", "")
            if len(wire) > MAX_BYTES or (size.isdigit() and 0 < int(size) < len(wire)):
                return dict(receipt, status="failed", error="mail_too_large")
            if client.mail(sender)[0] != 250:
                return dict(receipt, status="failed")
            refused = sum(client.rcpt(address)[0] not in (250, 251, 252) for address in recipients)
            receipt["refused_count"] = refused
            if refused == len(recipients):
                return dict(receipt, status="failed")
            data_started = True
            code, _ = client.data(wire)
            if code != 250:
                return dict(receipt, status="failed" if 400 <= code < 600 else "unknown")
            return dict(receipt, status="partial" if refused else "accepted")
    except smtplib.SMTPDataError as exc:
        return dict(receipt, status="failed" if 400 <= exc.smtp_code < 600 else "unknown")
    except Exception:
        # No provider response text, credentials or exception chain crosses this boundary.
        return dict(receipt, status="unknown" if data_started else "failed")
