"""Local state for the proactive jobs and their delivery receipts."""
import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Literal
from unicodedata import normalize
from uuid import uuid4
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from hypo_agent.shared.owner_state import OWNER_STATE_KEY

IDLE_MAX_FAILURES = 3

DDL = """
CREATE TABLE IF NOT EXISTS owner_state (
    id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL, focus TEXT NOT NULL,
    evidence TEXT NOT NULL, updated_at TEXT NOT NULL, watermark TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pulse_watermarks (
    name TEXT PRIMARY KEY, scanned_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pulse_asked (
    question_hash TEXT PRIMARY KEY, related_title TEXT NOT NULL, asked_at TEXT NOT NULL,
    delivery_key TEXT);
CREATE TABLE IF NOT EXISTS pulse_pending (
    name TEXT PRIMARY KEY, scanned_at TEXT NOT NULL, plan TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mp_cursor (
    account TEXT, conversation TEXT, scanned_at TEXT NOT NULL, PRIMARY KEY(account, conversation));
CREATE TABLE IF NOT EXISTS mp_pending (
    article TEXT PRIMARY KEY, source TEXT UNIQUE NOT NULL, published TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mp_group_candidates (
    article TEXT PRIMARY KEY, published TEXT NOT NULL, collected_at TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mp_seen (
    article TEXT PRIMARY KEY, source TEXT UNIQUE NOT NULL, receipt TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS x_radar_seen (
    url TEXT PRIMARY KEY, first_seen_at TEXT NOT NULL, pushed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS x_radar_source_health (
    source TEXT PRIMARY KEY, status TEXT NOT NULL, changed_at TEXT NOT NULL,
    alerted_at TEXT, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS x_radar_selection_health (
    id INTEGER PRIMARY KEY CHECK(id=1), failures INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pulse_receipts (
    dedup_key TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS x_radar_pending (
    id TEXT PRIMARY KEY, selection TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS x_radar_delivered (
    batch_id TEXT NOT NULL, destination TEXT NOT NULL, PRIMARY KEY(batch_id, destination));
CREATE TABLE IF NOT EXISTS x_radar_group_deliveries (
    batch_id TEXT NOT NULL, target TEXT NOT NULL, day TEXT NOT NULL, item_count INTEGER NOT NULL,
    PRIMARY KEY(batch_id, target));
CREATE INDEX IF NOT EXISTS ix_x_radar_group_day ON x_radar_group_deliveries(target, day);
CREATE TABLE IF NOT EXISTS x_radar_group_pending (
    batch_id TEXT NOT NULL, target TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(batch_id, target));
CREATE TABLE IF NOT EXISTS x_radar_event_ttl (
    url TEXT PRIMARY KEY, hours REAL NOT NULL);
CREATE TABLE IF NOT EXISTS x_radar_share_cards (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS x_radar_share_queue (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    target TEXT NOT NULL,
    url TEXT NOT NULL,
    text TEXT NOT NULL,
    photos TEXT NOT NULL,
    image_first INTEGER NOT NULL DEFAULT 0,
    is_route INTEGER NOT NULL DEFAULT 1,
    score REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'pending',
    due_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    UNIQUE(target, url));
CREATE INDEX IF NOT EXISTS ix_x_radar_share_queue_pending
    ON x_radar_share_queue(status, target, due_at);
CREATE INDEX IF NOT EXISTS ix_x_radar_share_queue_sent
    ON x_radar_share_queue(target, status, sent_at);
CREATE TABLE IF NOT EXISTS x_radar_materials (
    id TEXT PRIMARY KEY,
    url TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    raw_excerpt TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_name TEXT NOT NULL,
    author TEXT NOT NULL,
    published_at TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    screenshot_path TEXT,
    topics TEXT NOT NULL,
    score REAL NOT NULL,
    worthy_for_group INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS family_care_schedule (
    target TEXT PRIMARY KEY, deliver_at TEXT NOT NULL, plan TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS family_care_facts (
    target TEXT NOT NULL, source_type TEXT NOT NULL, event_date TEXT NOT NULL,
    canonical_topic TEXT NOT NULL, entity TEXT NOT NULL, sent_at TEXT NOT NULL,
    PRIMARY KEY(target, source_type, event_date, canonical_topic, entity));
CREATE TABLE IF NOT EXISTS family_care_pending (
    target TEXT PRIMARY KEY, topic_hash TEXT NOT NULL, message_hash TEXT NOT NULL, message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS family_care_sent (
    target TEXT NOT NULL, sent_at TEXT NOT NULL, day TEXT NOT NULL, topic_hash TEXT NOT NULL, message_hash TEXT NOT NULL,
    PRIMARY KEY(target, topic_hash), UNIQUE(target, message_hash));
CREATE INDEX IF NOT EXISTS ix_family_care_day ON family_care_sent(target, day);
CREATE INDEX IF NOT EXISTS ix_family_care_latest ON family_care_sent(target, sent_at);
CREATE TABLE IF NOT EXISTS family_care_deliveries (
    target TEXT NOT NULL, sent_at TEXT NOT NULL, day TEXT NOT NULL, topic_hash TEXT NOT NULL, message_hash TEXT NOT NULL,
    PRIMARY KEY(target, message_hash));
CREATE INDEX IF NOT EXISTS ix_family_care_deliveries_day ON family_care_deliveries(target, day);
CREATE INDEX IF NOT EXISTS ix_family_care_deliveries_topic ON family_care_deliveries(target, topic_hash, sent_at);
CREATE TABLE IF NOT EXISTS idle_task_runs (
    task_id TEXT PRIMARY KEY, last_run_at TEXT NOT NULL, status TEXT NOT NULL,
    provider TEXT NOT NULL, summary TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idle_task_retry (
    task_id TEXT PRIMARY KEY, failed_attempts INTEGER NOT NULL, next_retry_at TEXT NOT NULL,
    task_hash TEXT, episode TEXT, alert_reason TEXT, alerted TEXT);
CREATE TABLE IF NOT EXISTS idle_task_proposals (
    task_id TEXT PRIMARY KEY, proposed_at TEXT NOT NULL, provider TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS idle_repo_audits (
    repo_path TEXT PRIMARY KEY, last_audited_at TEXT NOT NULL, status TEXT NOT NULL, summary TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idle_dynamic_proposals (
    proposal_key TEXT PRIMARY KEY,
    pool_id TEXT NOT NULL,
    proposed_at TEXT NOT NULL,
    summary TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS quota_leases (
    pool_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    until_at TEXT NOT NULL,
    budget_percent REAL,
    note TEXT NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idle_checkin_cycles (
    cycle_key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS idle_pool_snapshots (
    pool_id TEXT PRIMARY KEY,
    remaining REAL NOT NULL,
    resets_at REAL,
    observed_at TEXT NOT NULL);
"""

QUOTA_LEASE_FIELDS = ("pool_id", "mode", "until_at", "budget_percent", "note", "source", "updated_at")
QUOTA_LEASE_SELECT = "SELECT " + ", ".join(QUOTA_LEASE_FIELDS) + " FROM quota_leases"
RADAR_SHARE_FIELDS = (
    "id", "batch_id", "target", "url", "text", "photos", "image_first",
    "is_route", "score", "status", "due_at", "expires_at", "created_at", "sent_at", "attempts",
)
RADAR_SHARE_SELECT = "SELECT " + ", ".join(RADAR_SHARE_FIELDS) + " FROM x_radar_share_queue"


def utc_now():
    return datetime.now(timezone.utc)


def parse_time(value):
    return datetime.fromisoformat(value)


def _utc(at: datetime) -> datetime:
    return at.astimezone(timezone.utc) if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _utc_iso(at: datetime) -> str:
    return _utc(at).replace(microsecond=0).isoformat()


def _radar_share_dict(row) -> dict:
    item = dict(zip(RADAR_SHARE_FIELDS, row))
    item["photos"] = json.loads(item["photos"]) if item["photos"] else []
    item["image_first"] = bool(item["image_first"])
    item["is_route"] = bool(item["is_route"])
    item["score"] = float(item["score"])
    item["attempts"] = int(item["attempts"])
    return item


def stable_key(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


_X_HOSTS = frozenset({"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"})
_TRACKING_PARAMS = frozenset({"fbclid", "gclid", "spm", "ref", "ref_src", "ref_url", "oc"})
_X_TRACKING_PARAMS = frozenset({"s", "t"})


def canonical_url(url: str) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        return cleaned
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return cleaned
    if host in _X_HOSTS:
        host = "x.com"
    host_netloc = f"[{host}]" if ":" in host else host
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host_netloc}:{port}"
    else:
        netloc = host_netloc
    path = parsed.path.rstrip("/") or "/"
    drop_params = _TRACKING_PARAMS | (_X_TRACKING_PARAMS if host == "x.com" else frozenset())
    kept_params = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in drop_params
    ]
    query = urlencode(sorted(kept_params))
    return urlunsplit((scheme, netloc, path, query, ""))


def _ask_norm(value):
    return "".join(char for char in normalize("NFKC", str(value or "")).casefold() if char.isalnum())


def ask_similarity(a, b):
    """两段已归一化文本的相近度：取字符二元组重合度与 difflib 比例中较大的一个。"""
    from difflib import SequenceMatcher
    if not a or not b:
        return 0.0
    numbers = lambda text: set(re.findall(r"\d+|[一二三四五六七八九十日]", text))
    if numbers(a) != numbers(b) and numbers(a) and numbers(b):
        return 0.0  # 周三课件和周五课件、第 3 讲和第 4 讲是两件事
    grams = lambda text: {text[i:i + 2] for i in range(max(1, len(text) - 1))}
    left, right = grams(a), grams(b)
    jaccard = len(left & right) / len(left | right)
    return max(jaccard, SequenceMatcher(None, a, b).ratio())


def question_key(question, related_title):
    value = related_title or question
    normalized = normalize("NFKC", value).casefold()
    return stable_key("".join(char for char in normalized if char.isalnum()))


@contextmanager
def core_db(path, mode="ro"):
    uri = Path(path).expanduser().resolve().as_uri()
    with closing(sqlite3.connect(f"{uri}?mode={mode}", uri=True, timeout=5)) as db, db:
        yield db


def table_exists(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _ensure_idle_retry_columns(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(idle_task_retry)")}
    for name in ("task_hash", "episode", "alert_reason", "alerted"):
        if name not in columns:
            db.execute(f"ALTER TABLE idle_task_retry ADD COLUMN {name} TEXT")


class State:
    def __init__(self, path):
        self.path = Path(path).expanduser()

    @contextmanager
    def open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.executescript(DDL)
            yield db

    @asynccontextmanager
    async def locked(self, name, *, dry_run):
        if dry_run:
            yield
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.path.with_name(self.path.name + "." + name + ".lock")
        path.touch(mode=0o600, exist_ok=True)
        with path.open("rb") as handle:
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(.1)
            yield

    def read(self, sql, params=(), *, table=None):
        if not self.path.is_file():
            return []
        with core_db(self.path) as db:
            if table and not table_exists(db, table):
                return []
            return db.execute(sql, params).fetchall()

    def mp_cursor(self, account, conversation):
        rows = self.read("SELECT scanned_at FROM mp_cursor WHERE account=? AND conversation=?",
                         (account, conversation), table="mp_cursor")
        return parse_time(rows[0][0]) if rows else None

    def mp_seen(self, article, source):
        return bool(self.read("SELECT 1 FROM mp_seen WHERE article=? OR source=?",
                              (article, source), table="mp_seen"))

    def recent_mp_candidates(self, since):
        rows = self.read("SELECT payload, collected_at FROM mp_group_candidates WHERE published >= ? ORDER BY published DESC",
                         (_utc_iso(since),), table="mp_group_candidates")
        return [dict(json.loads(payload), collected_at=stamp) for payload, stamp in rows]

    def stage_mp(self, items, completed, at, *, group_since=None):
        with self.open() as db:
            for item in items:
                db.execute("""INSERT OR IGNORE INTO mp_pending
                    SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM mp_seen WHERE article=? OR source=?)""",
                    (item["article"], item["source"], item["published"], json.dumps(item),
                     item["article"], item["source"]))
            if group_since is not None:
                db.execute("DELETE FROM mp_group_candidates WHERE published < ?", (_utc_iso(group_since),))
                db.executemany("INSERT OR IGNORE INTO mp_group_candidates VALUES (?,?,?,?)",
                               [(item["article"], _utc_iso(parse_time(item["published"])), _utc_iso(at),
                                 json.dumps(item)) for item in items])
            db.executemany("""INSERT INTO mp_cursor VALUES(?,?,?) ON CONFLICT(account, conversation)
                DO UPDATE SET scanned_at=max(scanned_at, excluded.scanned_at)""",
                [(account, conversation, _utc_iso(at)) for account, conversation in completed])

    def pending_mp(self):
        return [json.loads(payload) for payload, in self.read(
            "SELECT payload FROM mp_pending ORDER BY published DESC,rowid", table="mp_pending")]

    def prepare_mp(self, items):
        # Freeze the first attempt's text so a retry uses the same Telegram request.
        with self.open() as db:
            db.executemany("UPDATE mp_pending SET payload=? WHERE article=?",
                           [(json.dumps(dict(item, prepared=True)), item["article"]) for item in items])

    def confirm_mp(self, article, receipt):
        if not receipt:
            raise ValueError("Missing Telegram receipt")
        with self.open() as db:
            db.execute("INSERT INTO mp_seen SELECT article,source,? FROM mp_pending WHERE article=?",
                       (receipt, article))
            db.execute("DELETE FROM mp_pending WHERE article=?", (article,))

    def watermark(self, name):
        rows = self.read("SELECT scanned_at FROM pulse_watermarks WHERE name=?", (name,))
        return parse_time(rows[0][0]) if rows else None

    def advance(self, name, at):
        with self.open() as db:
            db.execute("""INSERT INTO pulse_watermarks VALUES(?,?) ON CONFLICT(name)
                DO UPDATE SET scanned_at=max(scanned_at, excluded.scanned_at)""", (name, at.isoformat()))
            db.execute("DELETE FROM pulse_pending WHERE name=?", (name,))

    def stage_pulse_receipt(self, key, payload):
        with self.open() as db:
            db.execute("INSERT OR IGNORE INTO pulse_receipts VALUES(?,?)", (key, json.dumps(payload)))

    def pulse_receipts(self):
        return [(key, json.loads(payload)) for key, payload in self.read(
            "SELECT dedup_key,payload FROM pulse_receipts ORDER BY rowid", table="pulse_receipts",
        )]

    def finish_pulse_receipt(self, key):
        with self.open() as db:
            db.execute("DELETE FROM pulse_receipts WHERE dedup_key=?", (key,))

    def pulse_plan(self, name):
        rows = self.read("SELECT scanned_at,plan FROM pulse_pending WHERE name=?", (name,))
        return (parse_time(rows[0][0]), json.loads(rows[0][1])) if rows else None

    def stage_pulse(self, name, at, plan):
        with self.open() as db:
            db.execute("INSERT INTO pulse_pending VALUES(?,?,?)", (name, at.isoformat(), json.dumps(plan)))

    def save_owner_state(self, data, *, updated_at, watermark, core_path=None):
        payload = {**data, "updated_at": updated_at.isoformat(), "watermark": watermark.isoformat()}
        with self.open() as db:
            db.execute("""INSERT INTO owner_state VALUES(1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                mode=excluded.mode, focus=excluded.focus, evidence=excluded.evidence,
                updated_at=excluded.updated_at, watermark=excluded.watermark
                WHERE excluded.watermark >= owner_state.watermark""",
                (data["mode"], data["focus"], json.dumps(data["evidence"], ensure_ascii=False),
                 payload["updated_at"], payload["watermark"]))
        if core_path:
            with core_db(core_path, "rw") as db:
                db.execute("""INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value
                    WHERE json_extract(excluded.value,'$.watermark') >= json_extract(meta.value,'$.watermark')
                       OR json_extract(meta.value,'$.watermark') IS NULL""", (OWNER_STATE_KEY, json.dumps(payload)))

    def get_owner_state(self) -> dict | None:
        rows = self.read("SELECT mode,focus,evidence,updated_at,watermark FROM owner_state WHERE id=1",
                         table="owner_state")
        if not rows:
            return None
        mode, focus, evidence, updated_at, watermark = rows[0]
        return dict(mode=mode, focus=focus, evidence=json.loads(evidence), updated_at=updated_at, watermark=watermark)

    def idle_task_last_run(self, task_id) -> dict | None:
        rows = self.read("SELECT last_run_at,status,provider,summary FROM idle_task_runs WHERE task_id=?",
                         (task_id,), table="idle_task_runs")
        if not rows:
            return None
        last_run_at, status, provider, summary = rows[0]
        result = dict(task_id=task_id, last_run_at=last_run_at, status=status, provider=provider, summary=summary)
        if status == "failed":
            result.update(failed_attempts=0, next_retry_at=last_run_at, task_hash=None,
                          episode=None, alert_reason=None, alerted=None)
            with core_db(self.path) as db:
                if table_exists(db, "idle_task_retry"):
                    db.row_factory = sqlite3.Row
                    retry = db.execute("SELECT * FROM idle_task_retry WHERE task_id=?", (task_id,)).fetchone()
                    if retry:
                        result.update(dict(retry))
        return result

    def bind_idle_retry(self, task_id, task_hash):
        """Keep pre-upgrade failures and give their pending alert a stable identity."""
        with self.open() as db:
            _ensure_idle_retry_columns(db)
            db.execute("""UPDATE idle_task_retry SET task_hash=COALESCE(task_hash,?),
                          episode=COALESCE(episode,?) WHERE task_id=?""", (task_hash, uuid4().hex, task_id))

    def confirm_idle_alert(self, task_id, episode, kind):
        with self.open() as db:
            db.execute("UPDATE idle_task_retry SET alerted=? WHERE task_id=? AND episode=?", (kind, task_id, episode))

    def list_idle_task_runs(self) -> dict[str, dict]:
        """Expose the latest execution or proposal to the chat adapter."""
        if not self.path.is_file():
            return {}
        with core_db(self.path) as db:
            db.execute("BEGIN")
            if not table_exists(db, "idle_task_runs"):
                return {}
            query = "SELECT task_id,last_run_at,status,provider,summary FROM idle_task_runs"
            columns = {row[1] for row in db.execute("PRAGMA table_info(idle_task_proposals)")}
            if {"provider", "summary"} <= columns:
                query += """ UNION ALL SELECT task_id,proposed_at,'proposed',provider,summary
                    FROM idle_task_proposals WHERE provider IS NOT NULL AND summary IS NOT NULL"""
            rows = db.execute(f"""SELECT * FROM ({query})
                ORDER BY task_id,julianday(last_run_at),status='proposed' DESC""").fetchall()
        return {
            task_id: dict(task_id=task_id, last_run_at=last_run_at, status=status, provider=provider, summary=summary)
            for task_id, last_run_at, status, provider, summary in rows
        }

    def record_idle_task_run(self, task_id, at, status, provider, summary, *, task_hash=None,
                             reason=None, blocked=False):
        attempts = 0
        with self.open() as db:
            if status == "proposed":
                db.execute("BEGIN IMMEDIATE")
                columns = {row[1] for row in db.execute("PRAGMA table_info(idle_task_proposals)")}
                if "provider" not in columns:
                    db.execute("ALTER TABLE idle_task_proposals ADD COLUMN provider TEXT")
                if "summary" not in columns:
                    db.execute("ALTER TABLE idle_task_proposals ADD COLUMN summary TEXT")
                db.execute("""INSERT INTO idle_task_proposals(task_id,proposed_at,provider,summary)
                    VALUES(?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET proposed_at=excluded.proposed_at,
                    provider=excluded.provider,summary=excluded.summary""", (task_id, at.isoformat(), provider, summary))
                return
            previous = db.execute("SELECT last_run_at FROM idle_task_runs WHERE task_id=? AND status='proposed'",
                                  (task_id,)).fetchone()
            if previous:
                db.execute("INSERT OR IGNORE INTO idle_task_proposals(task_id,proposed_at) VALUES(?,?)",
                           (task_id, previous[0]))
            if status == "failed":
                _ensure_idle_retry_columns(db)
                retry = db.execute("""SELECT failed_attempts,episode,alert_reason,alerted FROM idle_task_retry
                                      WHERE task_id=? AND failed_attempts>0 AND (task_hash IS NULL OR task_hash=?)""",
                                   (task_id, task_hash)).fetchone()
                previous_count, episode, alert_reason, alerted = retry or (0, None, None, None)
                attempts = previous_count + 1
                if attempts >= IDLE_MAX_FAILURES or blocked:
                    alert_reason = reason or summary
                next_retry_at = at + timedelta(hours=2 ** min(attempts - 1, 3))
                db.execute("""INSERT OR REPLACE INTO idle_task_retry
                    (task_id,failed_attempts,next_retry_at,task_hash,episode,alert_reason,alerted)
                    VALUES(?,?,?,?,?,?,?)""", (task_id, attempts, next_retry_at.isoformat(), task_hash,
                                               episode or uuid4().hex, alert_reason, alerted))
            else:
                db.execute("DELETE FROM idle_task_retry WHERE task_id=?", (task_id,))
            db.execute("""INSERT INTO idle_task_runs VALUES(?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET
                last_run_at=excluded.last_run_at, status=excluded.status,
                provider=excluded.provider, summary=excluded.summary""",
                (task_id, at.isoformat(), status, provider, summary))

        return attempts

    def idle_task_proposed_at(self, task_id):
        rows = self.read("SELECT proposed_at FROM idle_task_proposals WHERE task_id=?",
                         (task_id,), table="idle_task_proposals")
        if rows:
            return rows[0][0]
        legacy = self.idle_task_last_run(task_id)
        return legacy["last_run_at"] if legacy and legacy["status"] == "proposed" else None

    def idle_repo_audit_times(self) -> dict[str, datetime]:
        return {path: _utc(parse_time(at)) for path, at in self.read(
            "SELECT repo_path,last_audited_at FROM idle_repo_audits", table="idle_repo_audits",
        )}

    def record_idle_repo_audit(self, repo_path: Path, at: datetime, status: str, summary: str) -> None:
        with self.open() as db:
            db.execute("""INSERT INTO idle_repo_audits VALUES(?,?,?,?) ON CONFLICT(repo_path) DO UPDATE SET
                last_audited_at=excluded.last_audited_at, status=excluded.status, summary=excluded.summary""",
                (str(repo_path), at.isoformat(), status, summary))

    def idle_dynamic_proposal_last_at(self, proposal_key: str) -> datetime | None:
        rows = self.read("SELECT proposed_at FROM idle_dynamic_proposals WHERE proposal_key=?",
                         (proposal_key,), table="idle_dynamic_proposals")
        if not rows:
            return None
        proposed_at = parse_time(rows[0][0])
        return proposed_at if proposed_at.tzinfo else proposed_at.replace(tzinfo=timezone.utc)

    def idle_dynamic_proposal_recent(self, proposal_key: str, *, now: datetime, dedup_hours: int,
                                     once_per_cycle: bool = False) -> bool:
        proposed_at = self.idle_dynamic_proposal_last_at(proposal_key)
        if proposed_at is None or once_per_cycle:
            return proposed_at is not None
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return proposed_at > now - timedelta(hours=dedup_hours)

    def idle_checkin_cycle_seen(self, cycle_key: str) -> bool:
        return bool(self.read("SELECT 1 FROM idle_checkin_cycles WHERE cycle_key=?", (cycle_key,),
                              table="idle_checkin_cycles"))

    def record_idle_dynamic_proposal(self, proposal_key: str, pool_id: str, at: datetime, summary: str, *,
                                     checkin_cycle_key: str | None = None) -> None:
        with self.open() as db:
            db.execute("""INSERT INTO idle_dynamic_proposals VALUES(?,?,?,?) ON CONFLICT(proposal_key) DO UPDATE SET
                proposed_at=excluded.proposed_at, summary=excluded.summary""",
                (proposal_key, pool_id, at.isoformat(), summary))
            if checkin_cycle_key is not None:
                db.execute("INSERT OR IGNORE INTO idle_checkin_cycles VALUES(?)", (checkin_cycle_key,))

    def get_quota_lease(self, pool_id: str, *, now: datetime | None = None,
                        include_expired: bool = False) -> dict | None:
        rows = self.read(QUOTA_LEASE_SELECT + " WHERE pool_id=?", (pool_id,), table="quota_leases")
        if not rows:
            return None
        lease = dict(zip(QUOTA_LEASE_FIELDS, rows[0]))
        return lease if include_expired or parse_time(lease["until_at"]) > _utc(now or utc_now()) else None

    def list_quota_leases(self, *, now: datetime | None = None, include_expired: bool = False) -> list[dict]:
        rows = self.read(QUOTA_LEASE_SELECT + " ORDER BY pool_id", table="quota_leases")
        current = _utc(now or utc_now())
        leases = [dict(zip(QUOTA_LEASE_FIELDS, row)) for row in rows]
        return [lease for lease in leases if include_expired or parse_time(lease["until_at"]) > current]

    def set_quota_lease(self, pool_id: str, *, mode: Literal["open", "reserved"], until_at: datetime,
                        budget_percent: float | None = None, note: str = "", source: str = "owner",
                        at: datetime | None = None) -> dict:
        values = (pool_id, mode, _utc(until_at).isoformat(), budget_percent, note, source, _utc(at or utc_now()).isoformat())
        with self.open() as db:
            # A matcher response may arrive after the owner has already granted or reserved this pool.
            db.execute("""INSERT INTO quota_leases VALUES(?,?,?,?,?,?,?) ON CONFLICT(pool_id) DO UPDATE SET
                mode=excluded.mode, until_at=excluded.until_at, budget_percent=excluded.budget_percent,
                note=excluded.note, source=excluded.source, updated_at=excluded.updated_at
                WHERE excluded.source != 'context_auto' OR quota_leases.until_at <= excluded.updated_at""", values)
            row = db.execute(QUOTA_LEASE_SELECT + " WHERE pool_id=?", (pool_id,)).fetchone()
        return dict(zip(QUOTA_LEASE_FIELDS, row))

    def clear_quota_lease(self, pool_id: str) -> bool:
        with self.open() as db:
            return db.execute("DELETE FROM quota_leases WHERE pool_id=?", (pool_id,)).rowcount == 1

    def get_pool_snapshot(self, pool_id: str) -> dict | None:
        rows = self.read(
            "SELECT remaining, resets_at, observed_at FROM idle_pool_snapshots WHERE pool_id=?",
            (pool_id,),
            table="idle_pool_snapshots",
        )
        if not rows:
            return None
        remaining, resets_at, observed_at = rows[0]
        return dict(
            pool_id=pool_id,
            remaining=float(remaining),
            resets_at=float(resets_at) if resets_at is not None else None,
            observed_at=observed_at,
        )

    def record_pool_snapshot(self, pool_id: str, *, remaining: float,
                             resets_at: float | None, at: datetime) -> None:
        with self.open() as db:
            db.execute(
                """INSERT INTO idle_pool_snapshots VALUES(?,?,?,?) ON CONFLICT(pool_id) DO UPDATE SET
                    remaining=excluded.remaining, resets_at=excluded.resets_at, observed_at=excluded.observed_at""",
                (pool_id, float(remaining), float(resets_at) if resets_at is not None else None, _utc(at).isoformat()),
            )

    def asked_recently(self, key, at, hours):
        rows = self.read("SELECT asked_at FROM pulse_asked WHERE question_hash=?", (key,))
        return bool(rows and parse_time(rows[0][0]) > at - timedelta(hours=hours))

    def similar_asked_recently(self, text, at, hours, threshold=0.85):
        """同一件事换了说法也算问过：和窗口内已问事项的标题足够相近就跳过。"""
        probe = _ask_norm(text)
        if len(probe) < 4:
            return False
        rows = self.read("SELECT related_title, asked_at FROM pulse_asked", (), table="pulse_asked")
        for title, asked_at in rows:
            if not title or title.startswith("coding:") or parse_time(asked_at) <= at - timedelta(hours=hours):
                continue
            if ask_similarity(probe, _ask_norm(title)) >= threshold:
                return True
        return False

    def record_ask(self, key, title, at, delivery_key):
        with self.open() as db:
            db.execute("INSERT OR REPLACE INTO pulse_asked VALUES(?,?,?,?)", (key, title, at.isoformat(), delivery_key))

    def seen(self, url):
        norm = canonical_url(url)
        return bool(self.read("SELECT 1 FROM x_radar_seen WHERE url IN (?, ?)", (url, norm), table="x_radar_seen"))

    def record_radar_selection_failure(self) -> int:
        with self.open() as db:
            return db.execute("""INSERT INTO x_radar_selection_health VALUES(1,1)
                ON CONFLICT(id) DO UPDATE SET failures=failures+1 RETURNING failures""").fetchone()[0]

    def reset_radar_selection_failures(self):
        with self.open() as db:
            db.execute("DELETE FROM x_radar_selection_health WHERE id=1")

    def record_source_blocked(self, source: str, status: str, detail: str, *, at: datetime,
                              cooldown_seconds: int = 21600, alert: bool = True) -> bool:
        stamp = at.isoformat()
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT status,changed_at,alerted_at FROM x_radar_source_health WHERE source=?",
                                  (source,)).fetchone()
            old_status, changed_at, alerted_at = previous if previous else (None, stamp, None)
            should_alert = alert and (old_status == "ok" or alerted_at is None
                            or _utc(at) - _utc(parse_time(alerted_at)) >= timedelta(seconds=cooldown_seconds))
            db.execute("""INSERT INTO x_radar_source_health VALUES(?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET
                status=excluded.status, changed_at=excluded.changed_at, alerted_at=excluded.alerted_at,
                detail=excluded.detail""",
                (source, status, changed_at if old_status == status else stamp,
                 stamp if should_alert else alerted_at, detail))
        return should_alert

    def record_source_ok(self, source: str, *, at: datetime, detail: str = "ok") -> bool:
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT alerted_at FROM x_radar_source_health WHERE source=?", (source,)).fetchone()
            db.execute("""INSERT INTO x_radar_source_health VALUES(?, 'ok', ?, NULL, ?)
                ON CONFLICT(source) DO UPDATE SET status='ok', alerted_at=NULL, detail=excluded.detail,
                changed_at=CASE WHEN status='ok' THEN changed_at ELSE excluded.changed_at END""",
                (source, at.isoformat(), detail))
        return previous is not None and previous[0] is not None

    def stage_radar(self, key, urls, selection, at):
        all_urls = list(dict.fromkeys(candidate for url in urls for candidate in (url, canonical_url(url)) if candidate))
        with self.open() as db:
            db.executemany("INSERT OR IGNORE INTO x_radar_seen VALUES(?,?,0)", ((url, at.isoformat()) for url in all_urls))
            db.execute("INSERT INTO x_radar_pending VALUES(?,?)", (key, json.dumps(selection)))

    def pending_radar(self):
        return [(key, json.loads(selection)) for key, selection
                in self.read("SELECT id,selection FROM x_radar_pending ORDER BY rowid", table="x_radar_pending")]

    def radar_delivered(self, key, destination):
        return bool(self.read("SELECT 1 FROM x_radar_delivered WHERE batch_id=? AND destination=?",
                              (key, destination), table="x_radar_delivered"))

    def radar_group_count(self, target, day):
        rows = self.read("SELECT COALESCE(SUM(item_count),0) FROM x_radar_group_deliveries WHERE target=? AND day=?",
                         (target, day), table="x_radar_group_deliveries")
        return rows[0][0] if rows else 0

    def radar_group_pending(self, key, target):
        rows = self.read("SELECT payload FROM x_radar_group_pending WHERE batch_id=? AND target=?", (key, target),
                         table="x_radar_group_pending")
        return json.loads(rows[0][0]) if rows else None

    def stage_radar_group_delivery(self, key, target, urls, text="", photos=()):
        with self.open() as db:
            db.execute("INSERT OR REPLACE INTO x_radar_group_pending VALUES(?,?,?)",
                       (key, target, json.dumps([list(urls), text, list(photos)])))

    def record_radar_delivery(self, key, destination, urls=(), *, group_day=None, group_target=None):
        urls = tuple(urls)
        with self.open() as db:
            inserted = db.execute("INSERT OR IGNORE INTO x_radar_delivered VALUES(?,?)", (key, destination)).rowcount
            if inserted and group_day is not None:
                row_target = group_target or destination
                db.execute(
                    """INSERT INTO x_radar_group_deliveries VALUES(?,?,?,?)
                       ON CONFLICT(batch_id, target) DO UPDATE SET
                           day=excluded.day,
                           item_count=x_radar_group_deliveries.item_count + excluded.item_count""",
                    (key, row_target, group_day, len(urls)),
                )
            seen_urls = tuple(dict.fromkeys(candidate for url in urls for candidate in (url, canonical_url(url)) if candidate))
            db.executemany("UPDATE x_radar_seen SET pushed=1 WHERE url=?", ((url,) for url in seen_urls))

    def finish_radar(self, key):
        with self.open() as db:
            db.execute("DELETE FROM x_radar_pending WHERE id=?", (key,))
            db.execute("DELETE FROM x_radar_group_pending WHERE batch_id=?", (key,))

    def has_actionable_radar_shares(self, at: datetime) -> bool:
        stamp = _utc_iso(at)
        return bool(self.read(
            "SELECT 1 FROM x_radar_share_queue WHERE status IN ('pending','queued') AND (due_at <= ? OR expires_at <= ?) LIMIT 1",
            (stamp, stamp),
            table="x_radar_share_queue",
        ))

    def list_radar_share_queue(self, *, target: str | None = None, status: str | None = "pending") -> list[dict]:
        clauses, params = [], []
        if target is not None:
            clauses.append("target=?")
            params.append(target)
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.read(
            f"{RADAR_SHARE_SELECT}{where} ORDER BY due_at ASC, created_at ASC, id ASC",
            tuple(params),
            table="x_radar_share_queue",
        )
        return [_radar_share_dict(row) for row in rows]

    def last_radar_share_sent(self, target: str) -> datetime | None:
        rows = self.read(
            "SELECT MAX(sent_at) FROM x_radar_share_queue WHERE target=? AND status='sent'",
            (target,),
            table="x_radar_share_queue",
        )
        if not rows or not rows[0][0]:
            return None
        return _utc(parse_time(rows[0][0]))

    @staticmethod
    def _radar_deadlines(db, hours, target=None):
        # Old queues may have been extended many times. Only explicit event sources get extra time.
        events = table_exists(db, "x_radar_event_ttl")
        event_join = "LEFT JOIN x_radar_event_ttl e ON e.url=q.url" if events else ""
        rows = db.execute(f"""SELECT q.id, q.created_at, q.expires_at, m.collected_at, s.first_seen_at,
                   {"e.hours" if events else "NULL"}
            FROM x_radar_share_queue q LEFT JOIN x_radar_materials m ON m.url=q.url
            LEFT JOIN x_radar_seen s ON s.url=q.url {event_join}
            WHERE q.status IN ('pending','queued') AND (? IS NULL OR q.target=?)""", (target, target))
        deadlines = {}
        for key, created, expiry, collected, seen, event_hours in rows:
            start = min(_utc(parse_time(t)) for t in (created, collected, seen) if t)
            deadlines[key] = min(_utc(parse_time(expiry)), start + timedelta(hours=event_hours or hours))
        return deadlines

    def radar_deadlines(self, hours):
        if not self.path.is_file():
            return {}
        with core_db(self.path) as db:
            return self._radar_deadlines(db, hours) if table_exists(db, "x_radar_share_queue") else {}

    @classmethod
    def _expire_radar_shares(cls, db, at, hours, target=None):
        deadlines = cls._radar_deadlines(db, hours, target)
        db.executemany("""UPDATE x_radar_share_queue SET expires_at=?
            WHERE id=? AND expires_at > ?""",
            [(_utc_iso(expiry), key, _utc_iso(expiry)) for key, expiry in deadlines.items()])
        return db.execute("""UPDATE x_radar_share_queue SET status='expired'
            WHERE status IN ('pending','queued') AND expires_at <= ? AND (? IS NULL OR target=?)""",
            (_utc_iso(at), target, target)).rowcount

    def prune_expired_radar_shares(self, at: datetime, *, hours=24) -> int:
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._expire_radar_shares(db, at, hours)

    def enqueue_radar_shares(self, target: str, items: list[dict], *, max_pending: int, at: datetime, hours=24) -> dict:
        inserted = 0
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            for item in items:
                cur = db.execute(
                    """INSERT OR IGNORE INTO x_radar_share_queue(
                        id, batch_id, target, url, text, photos, image_first, is_route,
                        score, status, due_at, expires_at, created_at, sent_at, attempts
                    ) VALUES(?,?,?,?,?,?,?,?,?,'queued',?,?,?,NULL,0)""",
                    (
                        item["id"],
                        item["batch_id"],
                        target,
                        item["url"],
                        item["text"],
                        json.dumps(list(item.get("photos") or []), ensure_ascii=False),
                        1 if item.get("image_first") else 0,
                        1 if item.get("is_route", True) else 0,
                        float(item.get("score") or 0.0),
                        _utc_iso(item["due_at"]),
                        _utc_iso(item["expires_at"]),
                        _utc_iso(item.get("created_at") or at),
                    ),
                )
                inserted += cur.rowcount
                if cur.rowcount and item.get("event_hours"):
                    db.execute("INSERT OR IGNORE INTO x_radar_event_ttl VALUES (?,?)", (item["url"], item["event_hours"]))
                if cur.rowcount and item.get("card"):
                    db.execute("INSERT INTO x_radar_share_cards VALUES (?,?)",
                               (item["id"], json.dumps(item["card"], ensure_ascii=False)))
            self._expire_radar_shares(db, at, hours, target)
            self._promote_radar_shares(db, max_pending, target=target)
            queued, pending = db.execute(
                """SELECT COUNT(CASE WHEN status='queued' THEN 1 END), COUNT(CASE WHEN status='pending' THEN 1 END)
                   FROM x_radar_share_queue WHERE target=?""", (target,),
            ).fetchone()
        return {"inserted": inserted, "queued": queued, "pending": pending}

    @staticmethod
    def _promote_radar_shares(db, max_pending, *, target=None):
        db.execute("""UPDATE x_radar_share_queue SET status='pending' WHERE id IN (
            SELECT id FROM (
                SELECT id, status, ROW_NUMBER() OVER (
                    PARTITION BY target ORDER BY status='pending' DESC, due_at, score DESC, created_at, id
                ) AS position
                FROM x_radar_share_queue WHERE status IN ('pending','queued') AND (? IS NULL OR target=?)
            ) WHERE status='queued' AND position <= ?
        )""", (target, target, max_pending))

    def promote_radar_shares(self, max_pending):
        with self.open() as db:
            self._promote_radar_shares(db, max_pending)

    def defer_radar_shares(self, due_at, *, at, target=None):
        with self.open() as db:
            return db.execute("""UPDATE x_radar_share_queue SET due_at=?
                WHERE status IN ('pending','queued') AND due_at < ? AND expires_at > ?
                AND (? IS NULL OR target=?)""",
                (_utc_iso(due_at), _utc_iso(due_at), _utc_iso(at), target, target)).rowcount

    def due_radar_shares_by_target(self, at: datetime) -> list[dict]:
        stamp = _utc_iso(at)
        rows = self.read(
            f"""{RADAR_SHARE_SELECT}
               WHERE status='pending' AND due_at <= ? AND expires_at > ?
               ORDER BY due_at ASC, score DESC, created_at ASC, id ASC""",
            (stamp, stamp),
            table="x_radar_share_queue",
        )
        by_target = {}
        for row in rows:
            item = _radar_share_dict(row)
            by_target.setdefault(item["target"], item)
        for item in by_target.values():
            card = self.read("SELECT payload FROM x_radar_share_cards WHERE id=?", (item["id"],),
                             table="x_radar_share_cards")
            item["card"] = json.loads(card[0][0]) if card else {}
        return list(by_target.values())

    def complete_radar_share(self, item_id: str, *, batch_id: str, target: str, url: str,
                             at: datetime, group_day: str | None = None, is_route: bool = True) -> None:
        destination = f"{target}#item:{stable_key(url)[:16]}"
        stamp = _utc_iso(at)
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE x_radar_share_queue SET status='sent', sent_at=? WHERE id=?",
                (stamp, item_id),
            )
            inserted = db.execute(
                "INSERT OR IGNORE INTO x_radar_delivered VALUES(?,?)",
                (batch_id, destination),
            ).rowcount
            if inserted and is_route and group_day is not None:
                db.execute(
                    "INSERT OR IGNORE INTO x_radar_group_deliveries VALUES(?,?,?,1)",
                    (f"drip:{item_id}", target, group_day),
                )
            seen_urls = tuple(dict.fromkeys(candidate for candidate in (url, canonical_url(url)) if candidate))
            db.executemany("UPDATE x_radar_seen SET pushed=1 WHERE url=?", ((candidate,) for candidate in seen_urls))

    def reschedule_radar_share(self, item_id: str, *, due_at: datetime,
                               increment_attempts: bool = False) -> None:
        with self.open() as db:
            db.execute("""UPDATE x_radar_share_queue
                SET due_at=?, attempts=attempts+?
                WHERE id=? AND status='pending'""",
                (_utc_iso(due_at), int(increment_attempts), item_id))

    def mark_radar_share_status(self, item_id: str, status: str, *, increment_attempts: bool = False) -> None:
        with self.open() as db:
            if increment_attempts:
                db.execute(
                    "UPDATE x_radar_share_queue SET status=?, attempts=attempts+1 WHERE id=?",
                    (status, item_id),
                )
            else:
                db.execute(
                    "UPDATE x_radar_share_queue SET status=? WHERE id=?",
                    (status, item_id),
                )

    def cancel_pending_radar_shares(self, target: str) -> int:
        with self.open() as db:
            return db.execute(
                "UPDATE x_radar_share_queue SET status='cancelled' WHERE target=? AND status IN ('pending','queued')",
                (target,),
            ).rowcount

    def update_radar_share_due_times(self, updates: list[tuple[str, datetime]]) -> None:
        if not updates:
            return
        with self.open() as db:
            db.executemany(
                "UPDATE x_radar_share_queue SET due_at=? WHERE id=? AND status='pending'",
                [(_utc_iso(due_at), item_id) for item_id, due_at in updates],
            )

    def save_materials(self, materials: list[dict], *, jsonl_path: str | Path | None = None) -> int:
        if not materials:
            return 0
        inserted_records: list[dict] = []
        with self.open() as db:
            for item in materials:
                url = str(item.get("url") or "").strip()
                if not url:
                    continue
                topics = [str(topic).strip() for topic in (item.get("topics") or []) if str(topic).strip()]
                record = {
                    "id": str(item.get("id") or ("mat_" + stable_key(url)[:16])),
                    "url": url,
                    "title": str(item.get("title") or ""),
                    "content": str(item.get("content") or ""),
                    "raw_excerpt": str(item.get("raw_excerpt") or ""),
                    "source_kind": str(item.get("source_kind") or "x"),
                    "source_name": str(item.get("source_name") or ""),
                    "author": str(item.get("author") or ""),
                    "published_at": str(item.get("published_at") or ""),
                    "collected_at": str(item.get("collected_at") or utc_now().isoformat()),
                    "screenshot_path": item.get("screenshot_path"),
                    "topics": topics,
                    "score": float(item.get("score") or 0.0),
                    "worthy_for_group": bool(item.get("worthy_for_group", False)),
                }
                cur = db.execute(
                    """INSERT OR IGNORE INTO x_radar_materials(
                        id, url, title, content, raw_excerpt, source_kind, source_name, author,
                        published_at, collected_at, screenshot_path, topics, score, worthy_for_group
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        record["id"], record["url"], record["title"], record["content"], record["raw_excerpt"],
                        record["source_kind"], record["source_name"], record["author"], record["published_at"],
                        record["collected_at"], record["screenshot_path"],
                        json.dumps(record["topics"], ensure_ascii=False), record["score"],
                        1 if record["worthy_for_group"] else 0,
                    ),
                )
                if cur.rowcount == 1:
                    inserted_records.append(record)
        if inserted_records and jsonl_path is not None:
            target = Path(jsonl_path).expanduser()
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with target.open("a", encoding="utf-8") as handle:
                for record in inserted_records:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return len(inserted_records)

    def list_materials(self, limit: int = 50) -> list[dict]:
        rows = self.read(
            """SELECT id, url, title, content, raw_excerpt, source_kind, source_name, author,
                      published_at, collected_at, screenshot_path, topics, score, worthy_for_group
               FROM x_radar_materials ORDER BY collected_at DESC, rowid DESC LIMIT ?""",
            (limit,),
            table="x_radar_materials",
        )
        return [
            {
                "id": row[0],
                "url": row[1],
                "title": row[2],
                "content": row[3],
                "raw_excerpt": row[4],
                "source_kind": row[5],
                "source_name": row[6],
                "author": row[7],
                "published_at": row[8],
                "collected_at": row[9],
                "screenshot_path": row[10],
                "topics": json.loads(row[11]) if row[11] else [],
                "score": float(row[12]),
                "worthy_for_group": bool(row[13]),
            }
            for row in rows
        ]

    def recent_radar_materials(self, *, since: datetime, limit: int = 60) -> list[dict]:
        rows = self.read(
            """SELECT title, content, url, collected_at, topics
               FROM x_radar_materials
               ORDER BY rowid DESC LIMIT ?""",
            (max(limit * 3, 120),),
            table="x_radar_materials",
        )
        cutoff = _utc(since)
        items: list[dict] = []
        for title, content, url, collected_at, _topics in rows:
            if not collected_at:
                continue
            try:
                if _utc(parse_time(collected_at)) < cutoff:
                    continue
            except ValueError:
                continue
            items.append({
                "title": title,
                "summary": content or "",
                "url": url,
                "collected_at": collected_at,
            })
            if len(items) >= limit:
                break
        return items

    def recent_radar_group_shares(self, target: str, *, since: datetime, limit: int = 25) -> list[dict]:
        rows = self.read(
            """SELECT status, sent_at, created_at, url, text
               FROM x_radar_share_queue
               WHERE target=? AND status IN ('sent', 'pending', 'queued')
               ORDER BY rowid DESC LIMIT ?""",
            (target, max(limit * 4, 100)),
            table="x_radar_share_queue",
        )
        cutoff = _utc(since)
        items: list[dict] = []
        for status, sent_at, created_at, url, text in rows:
            stamp = sent_at or created_at
            if not stamp:
                continue
            try:
                if _utc(parse_time(stamp)) < cutoff:
                    continue
            except ValueError:
                continue
            items.append({
                "status": status,
                "at": stamp,
                "url": url,
                "text": text or "",
            })
            if len(items) >= limit:
                break
        return items

    def family_care_delivery_status(self, target, day):
        count, latest = 0, None
        for table in ("family_care_sent", "family_care_deliveries"):
            rows = self.read(f"SELECT COUNT(CASE WHEN day=? THEN 1 END), MAX(sent_at) FROM {table} WHERE target=?",
                             (day, target), table=table)
            if rows:
                count += rows[0][0]
                if rows[0][1]:
                    stamp = _utc(parse_time(rows[0][1]))
                    latest = max(latest, stamp) if latest else stamp
        return count, latest

    def family_care_duplicate(self, target, topic_hash, message_hash, *, at):
        return any(self.read(f"""SELECT 1 FROM {table} WHERE target=?
            AND (message_hash=? OR (topic_hash=? AND julianday(sent_at) > julianday(?))) LIMIT 1""",
            (target, message_hash, topic_hash, (at - timedelta(days=30)).isoformat()), table=table)
            for table in ("family_care_sent", "family_care_deliveries"))

    def family_care_pending(self, target):
        rows = self.read("SELECT topic_hash,message_hash,message FROM family_care_pending WHERE target=?",
                         (target,), table="family_care_pending")
        return rows[0] if rows else None

    def family_care_plan(self, target):
        rows = self.read("SELECT deliver_at,plan FROM family_care_schedule WHERE target=?",
                         (target,), table="family_care_schedule")
        return dict(json.loads(rows[0][1]), deliver_at=rows[0][0]) if rows else None

    def family_care_shared(self, target, since):
        return set(self.read("""SELECT source_type,event_date,canonical_topic,entity FROM family_care_facts
            WHERE target=? AND event_date>=?""", (target, since), table="family_care_facts"))

    def stage_family_care(self, target, plan):
        with self.open() as db:
            db.execute("INSERT OR REPLACE INTO family_care_schedule VALUES(?,?,?)",
                       (target, plan["deliver_at"], json.dumps(plan, ensure_ascii=False)))

    def clear_family_care_pending(self, target):
        with self.open() as db:
            db.execute("DELETE FROM family_care_schedule WHERE target=?", (target,))
            db.execute("DELETE FROM family_care_pending WHERE target=?", (target,))

    def record_family_care_delivery(self, target, at, day, plan):
        with self.open() as db:
            db.execute("INSERT INTO family_care_deliveries VALUES(?,?,?,?,?)",
                       (target, _utc(at).isoformat(), day, plan["topic_hash"], plan["message_hash"]))
            db.executemany("INSERT INTO family_care_facts VALUES(?,?,?,?,?,?)",
                           [(target, *fact, _utc_iso(at)) for fact in plan["facts"]])
            db.execute("DELETE FROM family_care_schedule WHERE target=?", (target,))
