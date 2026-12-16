"""Private SQLite storage for fetched mail and its triage outcome."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
import sqlite3

DEFAULT_MAIL_ARCHIVE_DB = "~/.local/share/hypo-agent/mail_archive.db"
MAX_BODY_CHARS = 65536
OTP_REDACTION = "（验证码邮件，正文已脱敏不存档）"
OTP_SUBJECT_TOKEN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{4,8}(?![A-Za-z0-9])")
SUMMARY_COLUMNS = f"""mail_id, account_id, account_label,
    CASE WHEN is_otp THEN '验证码邮件' ELSE subject END AS subject,
    sender, date_iso, received_iso, is_important, severity,
    CASE WHEN is_otp THEN '{OTP_REDACTION}' ELSE snippet END AS snippet"""


def default_archive_path(env=None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("HYPO_MAIL_ARCHIVE_DB") or DEFAULT_MAIL_ARCHIVE_DB).expanduser()


def mail_id_for(fingerprint: str) -> str:
    return "mail_" + hashlib.sha256(fingerprint.encode("utf-8", errors="ignore")).hexdigest()[:16]


def _utc_iso(stamp: datetime) -> str:
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _redact_otp_subject(subject: str) -> str:
    return OTP_SUBJECT_TOKEN.sub(lambda token: "[已脱敏]" if any(c.isdigit() for c in token[0]) else token[0], subject)


def _mail_row(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["is_important"] = bool(result["is_important"])
    return result


class MailStore:
    def __init__(self, path: str | Path, *, read_only: bool = False):
        self.path = Path(path).expanduser().absolute()
        self.read_only = read_only
        if read_only:
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS mails (
                    fingerprint TEXT PRIMARY KEY, mail_id TEXT UNIQUE NOT NULL,
                    account_id TEXT NOT NULL, account_label TEXT NOT NULL, uid TEXT, message_id TEXT,
                    subject TEXT NOT NULL, sender TEXT NOT NULL, date_iso TEXT NOT NULL,
                    received_iso TEXT NOT NULL, snippet TEXT NOT NULL, body_text TEXT NOT NULL,
                    is_otp INTEGER NOT NULL DEFAULT 0, is_important INTEGER NOT NULL DEFAULT 0,
                    severity TEXT, archived_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS mails_received ON mails (received_iso DESC);
                CREATE INDEX IF NOT EXISTS mails_account_received ON mails (account_id, received_iso DESC);
            """)

    def _connect(self):
        mode = "ro" if self.read_only else "rw"
        db = sqlite3.connect(f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        db.create_function("casefold", 1, str.casefold, deterministic=True)
        return db

    def upsert(self, *, fingerprint: str, account_id: str, account_label: str, uid: str | None = None,
               message_id: str | None = None, subject: str, sender: str, date_iso: str, received_iso: str,
               snippet: str, body_text: str, is_otp: bool = False, is_important: bool | None = None,
               severity: str | None = None) -> str:
        mail_id = mail_id_for(fingerprint)
        if is_otp:
            subject = _redact_otp_subject(subject)
            snippet = body_text = OTP_REDACTION
        values = dict(fingerprint=fingerprint, mail_id=mail_id, account_id=account_id, account_label=account_label,
                      uid=uid, message_id=message_id, subject=subject, sender=sender, date_iso=date_iso,
                      received_iso=_utc_iso(datetime.fromisoformat(received_iso)), snippet=snippet,
                      body_text=body_text[:MAX_BODY_CHARS], is_otp=is_otp, is_important=is_important,
                      severity=severity, archived_at=_utc_iso(datetime.now(timezone.utc)))
        with closing(self._connect()) as db, db:
            db.execute("""
                INSERT INTO mails (fingerprint, mail_id, account_id, account_label, uid, message_id, subject,
                                   sender, date_iso, received_iso, snippet, body_text, is_otp, is_important,
                                   severity, archived_at)
                VALUES (:fingerprint, :mail_id, :account_id, :account_label, :uid, :message_id, :subject,
                        :sender, :date_iso, :received_iso, :snippet, :body_text, :is_otp, COALESCE(:is_important, 0),
                        :severity, :archived_at)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    account_id=excluded.account_id, account_label=excluded.account_label,
                    uid=excluded.uid, message_id=excluded.message_id, sender=excluded.sender,
                    date_iso=excluded.date_iso, received_iso=excluded.received_iso,
                    subject=CASE WHEN mails.is_otp AND NOT excluded.is_otp THEN mails.subject ELSE excluded.subject END,
                    snippet=CASE WHEN mails.is_otp AND NOT excluded.is_otp THEN mails.snippet ELSE excluded.snippet END,
                    body_text=CASE WHEN mails.is_otp AND NOT excluded.is_otp THEN mails.body_text ELSE excluded.body_text END,
                    is_otp=MAX(mails.is_otp, excluded.is_otp),
                    is_important=COALESCE(:is_important, mails.is_important),
                    severity=CASE WHEN :is_important IS NULL AND :severity IS NULL THEN mails.severity ELSE :severity END,
                    archived_at=excluded.archived_at
            """, values)
        return mail_id

    def search(self, query: str = "", *, account: str | None = None, sender: str | None = None,
               days: int | None = 30, important_only: bool = False, limit: int = 10) -> list[dict]:
        clauses, params = [], []
        if days is not None:
            clauses.append("received_iso >= ?")
            params.append(_utc_iso(datetime.now(timezone.utc) - timedelta(days=days)))
        if important_only:
            clauses.append("is_important = 1")
        if account:
            clauses.append("(instr(casefold(account_id), ?) OR instr(casefold(account_label), ?))")
            params.extend([account.casefold()] * 2)
        if sender:
            clauses.append("instr(casefold(sender), ?)")
            params.append(sender.casefold())
        for term in query.casefold().split():
            clauses.append("instr(casefold(CASE WHEN is_otp THEN '验证码邮件' || char(10) || sender "
                           "ELSE subject || char(10) || sender || char(10) || body_text END), ?)")
            params.append(term)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT {SUMMARY_COLUMNS} FROM mails{where} ORDER BY received_iso DESC, mail_id LIMIT ?",
                              (*params, max(0, limit)))
            return [_mail_row(row) for row in rows]

    def read(self, mail_id: str, *, max_chars: int = 12000) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute(f"SELECT {SUMMARY_COLUMNS}, uid, message_id, "
                             f"CASE WHEN is_otp THEN '{OTP_REDACTION}' ELSE body_text END AS body_text FROM mails "
                             "WHERE mail_id=? OR fingerprint=?", (mail_id, mail_id)).fetchone()
        if row is None:
            return None
        result = _mail_row(row)
        body = result["body_text"]
        return dict(result, body_text=body[:max_chars], truncated=len(body) > max_chars, total_chars=len(body))
