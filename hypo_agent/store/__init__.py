"""单进程 SQLite 存储，连接归各自线程所有，SQLite 串行化写事务。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import copy
import json
import os
import sqlite3
from contextlib import ExitStack, contextmanager
from pathlib import Path
from .tables import TABLES, DDL, MIGRATIONS, SCHEMA_VERSION
from .repository import Repository
from .delivery_labels import DeliveryLabelsMixin
from .send_routes import SendRoutesMixin
from .privacy import AccountPrivacyMixin
from .timeline import (EVENT_RECEIPT, EVENT_RECEIPT_TAIL, EVENT_TIME, RECEIPT_TAIL_LENGTH,
                       SEND_RECEIPT, SEND_RECEIPT_TAIL, SEND_WITH_RECEIPT, TimelineMixin,
                       short_receipt_predicate)
from .send_index import install_send_index
from .locking import WriterLock
from .readonly import open_readonly_db
from hypo_agent.schema import AgentError, Event, ObjectCard


class Store(DeliveryLabelsMixin, SendRoutesMixin, AccountPrivacyMixin, TimelineMixin):
    def __init__(self, data_dir: str | Path, *, db_path: str | Path | None = None):
        self.path = Path(data_dir)
        self.path.mkdir(parents=True, exist_ok=True)
        override = db_path if db_path is not None else os.environ.get("HYPO_AGENT_DB_PATH") or None
        self.db_path = Path(override).expanduser().resolve() if override is not None else self.path / "core.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        database = self.db_path.resolve()
        # A default database and an override pointing to it must use the same lock.
        db_lock = ".writer.lock" if database.name == "core.db" else f".{database.name}.writer.lock"
        lock_paths = {self.path.resolve() / ".writer.lock", database.parent / db_lock}
        with ExitStack() as locks:
            for path in sorted(lock_paths):
                locks.callback(WriterLock(path.parent, filename=path.name).close)
            try:
                self._open()
            except BaseException:
                if hasattr(self, "db"):
                    self.db.close()
                raise
            self._writers = locks.pop_all()
        self._write_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="core-sqlite")
        self._pending_writes = set()
        self._worker_store = None

    def _connect(self):
        db = sqlite3.connect(self.db_path, isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA wal_autocheckpoint=1000")
            db.execute("PRAGMA journal_size_limit=67108864")
            db.execute("PRAGMA cache_size=-65536")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA busy_timeout=5000")
        except BaseException:
            db.close()
            raise
        return db

    def _bind_repositories(self):
        for table, (model, key) in TABLES.items():
            setattr(self, table, Repository(self, table, model, key))

    def _open(self):
        (self.path / "files").mkdir(exist_ok=True)
        self.db = self._connect()
        self.db.executescript(DDL)
        self.depth = 0
        self._transaction_task = None
        self._write_idle = asyncio.Event()
        self._write_idle.set()
        for table, (model, _) in TABLES.items():
            self.db.execute(f"CREATE TABLE IF NOT EXISTS {table}(id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            for field in ("status", "trace_id", "dedup_key", "bat_id", "channel_message_id",
                          "node_id", "origin_dlv_id", "origin"):
                if field in model.model_fields:
                    unique = "UNIQUE " if field == "dedup_key" else ""
                    self.db.execute(f"CREATE {unique}INDEX IF NOT EXISTS ix_{table}_{field} "
                                    f"ON {table}(json_extract(data,'$.{field}'))")
        self._bind_repositories()
        self.db.execute("""CREATE INDEX IF NOT EXISTS ix_events_place_history ON events(
            json_extract(data,'$.channel_id'), json_extract(data,'$.place.id'),
            julianday(json_extract(data,'$.occurred_at')))""")
        self.db.execute(f"""CREATE INDEX IF NOT EXISTS ix_events_reply_suffix ON events(
            json_extract(data,'$.channel_id'), json_extract(data,'$.place.id'), {EVENT_RECEIPT_TAIL}, {EVENT_TIME})
            WHERE json_extract(data,'$.kind') = 'message'""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS ix_events_last_spoke ON events(
            json_extract(data,'$.channel_id'), json_extract(data,'$.place.id'),
            julianday(json_extract(data,'$.received_at')))
            WHERE json_extract(data,'$.seen_from') = 'assistant' AND json_extract(data,'$.from_self') = 1""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS ix_batches_place_status ON batches(
            json_extract(data,'$.place_key'), json_extract(data,'$.status'))""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS ix_journal_dlv ON journal(
            json_extract(data,'$.refs.dlv_id')) WHERE json_extract(data,'$.refs.dlv_id') IS NOT NULL""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS ix_sends_dlv ON sends(
            json_extract(data,'$.dlv_id')) WHERE json_extract(data,'$.dlv_id') IS NOT NULL""")
        self.db.execute(f"""CREATE INDEX IF NOT EXISTS ix_sends_receipt_tail
            ON sends({SEND_RECEIPT_TAIL.replace("s.data", "data")})
            WHERE {SEND_WITH_RECEIPT.replace("s.data", "data")}""")
        # Index exact short suffixes, including the leading colon. Partial indexes
        # keep longer receipts out unless they have a matching colon boundary.
        send_receipt = SEND_RECEIPT.replace("s.data", "data")
        for width in range(2, RECEIPT_TAIL_LENGTH):
            self.db.execute(f"""CREATE INDEX IF NOT EXISTS ix_events_reply_suffix_{width} ON events(
                json_extract(data,'$.channel_id'), json_extract(data,'$.place.id'),
                substr({EVENT_RECEIPT}, -{width}), {EVENT_TIME})
                WHERE json_extract(data,'$.kind') = 'message' AND {short_receipt_predicate(EVENT_RECEIPT, width)}""")
            self.db.execute(f"""CREATE INDEX IF NOT EXISTS ix_sends_receipt_tail_{width}
                ON sends(substr({send_receipt}, -{width}))
                WHERE {SEND_WITH_RECEIPT.replace("s.data", "data")} AND {short_receipt_predicate(send_receipt, width)}""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS ix_sent_target_place ON sends(
            json_extract(data,'$.target.place')) WHERE json_extract(data,'$.status') = 'sent'""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS ix_meta_send_route_place ON meta(value)
            WHERE key GLOB 'send_route:*'""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS ix_journal_module_at ON journal(
            json_extract(data,'$.module'), json_extract(data,'$.at'))""")
        self.db.execute("""CREATE INDEX IF NOT EXISTS ix_journal_send ON journal(
            json_extract(data,'$.refs.snd_id'), json_extract(data,'$.module'))
            WHERE json_extract(data,'$.refs.snd_id') IS NOT NULL""")
        self.migrate()
        install_send_index(self)
        self._track_cache_changes()

    def _track_cache_changes(self):
        # Shared revisions become visible on commit, including worker and raw SQL
        # writes. Random values cannot repeat a cached revision after rollback.
        self.db.execute("CREATE TABLE IF NOT EXISTS cache_revisions (source TEXT PRIMARY KEY, revision BLOB)")
        for table in ("persons", "events", "sends", "places", "nodes", "meta",
                      "guides", "files", "rules"):
            self.db.execute("INSERT OR IGNORE INTO cache_revisions VALUES(?, randomblob(16))", (table,))
            for operation in ("INSERT", "UPDATE", "DELETE"):
                when = ""
                if table == "meta":
                    keys = {"INSERT": ("new.key",), "DELETE": ("old.key",),
                            "UPDATE": ("old.key", "new.key")}[operation]
                    when = "WHEN " + " OR ".join(
                        f"{key} GLOB '{prefix}:*'" for key in keys
                        for prefix in ("paired_place", "send_route", "outbound_topic"))
                self.db.execute(f"""CREATE TRIGGER IF NOT EXISTS cache_{table}_{operation}
                    AFTER {operation} ON main.{table} {when}
                    BEGIN
                        UPDATE cache_revisions SET revision = randomblob(16) WHERE source = '{table}';
                    END""")

    def cache_revision(self, source=None):
        if source:
            return self.db.execute("SELECT revision FROM cache_revisions WHERE source=?", (source,)).fetchone()
        return tuple(self.db.execute("""SELECT revision FROM cache_revisions
            WHERE source IN ('persons','events','sends','places','meta') ORDER BY source"""))

    def migrate(self):
        current = self.db.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] or 1
        if current > SCHEMA_VERSION:
            raise AgentError("internal", "数据库版本比程序新，请升级程序")
        for version in range(current + 1, SCHEMA_VERSION + 1):
            with self.transaction():
                self.db.execute(MIGRATIONS[version])
                self.db.execute("INSERT OR IGNORE INTO schema_version VALUES(?)", (version,))

    def open_readonly(self):
        return open_readonly_db(self.db_path)

    def readonly_snapshot(self, db):
        reader = copy(self)
        reader.db = db
        reader.depth = 0
        reader.read_only = True
        # Keep connection-local caches isolated from the event-loop Store.
        reader._index_cache = {}
        reader._person_revision = None
        reader._place_revision = None
        reader._bind_repositories()
        return reader

    async def run_readonly(self, fn):
        def run():
            with self.open_readonly() as db:
                return fn(db)

        return await asyncio.to_thread(run)

    def _run_in_writer(self, fn, args, kwargs):
        if self._worker_store is None:
            writer = object.__new__(Store)
            writer.path, writer.db_path = self.path, self.db_path
            writer.depth = 0
            writer._write_idle = None
            writer.db = writer._connect()
            try:
                writer._bind_repositories()
            except BaseException:
                writer.db.close()
                raise
            self._worker_store = writer
        writer = self._worker_store
        try:
            return fn(writer, *args, **kwargs)
        finally:
            if writer.db.in_transaction:
                writer.db.rollback()

    async def run_write(self, fn, /, *args, **kwargs):
        """Run a synchronous operation with the worker's thread-local Store.

        A callback owns its transaction boundaries and returns materialized data.
        """
        if self.depth and self._transaction_task is asyncio.current_task():
            raise RuntimeError("run_write cannot run inside the calling task's transaction")
        while self.depth:
            await self._write_idle.wait()
        if self.db.in_transaction:
            raise RuntimeError("run_write cannot run inside an unmanaged foreground transaction")
        work = self._write_executor.submit(self._run_in_writer, fn, args, kwargs)
        pending = asyncio.wrap_future(work)
        self._pending_writes.add(pending)
        pending.add_done_callback(self._write_finished)
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            # A running callback owns its transaction until it commits or rolls back.
            if not work.cancel():
                await asyncio.wait((pending,))
            raise

    def _write_finished(self, pending):
        self._pending_writes.discard(pending)
        if not pending.cancelled():
            pending.exception()

    async def wait_for_write_idle(self):
        """Wait for the foreground transaction and submitted writer work to finish.

        On the Core event loop, enter transaction() without another await to
        start a top-level transaction after this returns.
        """
        while self.depth or self._pending_writes:
            if self.depth:
                await self._write_idle.wait()
            else:
                await asyncio.wait(tuple(self._pending_writes))

    @contextmanager
    def transaction(self):
        outer = self.depth == 0
        name = f"nested_{self.depth}"
        self.db.execute("BEGIN IMMEDIATE" if outer else f"SAVEPOINT {name}")
        track_idle = outer and self._write_idle is not None
        if track_idle:
            try:
                self._transaction_task = asyncio.current_task()
            except RuntimeError:
                self._transaction_task = None
            self._write_idle.clear()
        self.depth += 1
        try:
            yield self
        except BaseException:
            self.db.execute("ROLLBACK" if outer else f"ROLLBACK TO {name}")
            if not outer:
                self.db.execute(f"RELEASE {name}")
            raise
        else:
            try:
                self.db.execute("COMMIT" if outer else f"RELEASE {name}")
            except BaseException:
                if outer and self.db.in_transaction:
                    self.db.rollback()
                raise
        finally:
            self.depth -= 1
            if track_idle:
                self._transaction_task = None
                self._write_idle.set()

    def messages_before(self, anchor: Event, limit: int) -> list[Event]:
        if not anchor.channel_id or not anchor.place or limit <= 0:
            return []
        rows = self.db.execute("""SELECT data FROM events WHERE
            json_extract(data,'$.channel_id') = ? AND json_extract(data,'$.place.id') = ?
            AND json_extract(data,'$.kind') = 'message'
            AND coalesce(json_extract(data,'$.disposition'), 'accepted') = 'accepted'
            AND json_extract(data,'$.bat_id') <> ?
            AND rowid < (SELECT rowid FROM events WHERE id = ?)
            AND julianday(json_extract(data,'$.occurred_at')) <= julianday(?)
            ORDER BY julianday(json_extract(data,'$.occurred_at')) DESC, rowid DESC LIMIT ?""",
            (anchor.channel_id, anchor.place.id, anchor.bat_id, anchor.id, anchor.occurred_at.isoformat(), limit)).fetchall()
        return [Event.model_validate_json(row[0]) for row in reversed(rows)]

    def scoped_judge_objects(self, person_ids, place_key, before, at):
        if before is None or at is None:
            return []
        rows = self.db.execute("""SELECT data FROM objects WHERE
            json_type(data, '$.judge_context') = 'object'
            AND julianday(json_extract(data, '$.judge_context.observed_at')) < julianday(?)
            AND julianday(json_extract(data, '$.judge_context.expires_at')) > julianday(?)
            AND (EXISTS (SELECT 1 FROM json_each(data, '$.judge_context.place_keys') WHERE value = ?)
                 OR EXISTS (SELECT 1 FROM json_each(data, '$.judge_context.person_ids')
                            WHERE value IN (SELECT value FROM json_each(?))))
            ORDER BY julianday(json_extract(data, '$.judge_context.observed_at')) DESC, id""",
            (before.isoformat(), at.isoformat(), place_key, json.dumps(sorted(person_ids))))
        return [ObjectCard.model_validate_json(row[0]) for row in rows]

    def tool_result(self, key: str, fingerprint: str):
        row = self.db.execute("SELECT fingerprint,result FROM tool_results WHERE key=?", (key,)).fetchone()
        if row and row[0] != fingerprint:
            raise AgentError("duplicate", "同一幂等键的内容不一致")
        return json.loads(row[1]) if row else None

    def save_tool_result(self, key: str, fingerprint: str, result: dict):
        self.db.execute("INSERT INTO tool_results VALUES(?,?,?)", (key, fingerprint, json.dumps(result)))

    def backup(self, path: str | Path):
        with sqlite3.connect(path) as target:
            self.db.backup(target)

    def close(self):
        try:
            executor, self._write_executor = self._write_executor, None
            if executor is not None:
                with executor:
                    if self._pending_writes or self._worker_store is not None:
                        executor.submit(self._close_worker).result()
        finally:
            try:
                self.db.close()
            finally:
                self._writers.close()

    def _close_worker(self):
        if self._worker_store is not None:
            self._worker_store.db.close()
            self._worker_store = None


def build(data_dir):
    return Store(data_dir)
