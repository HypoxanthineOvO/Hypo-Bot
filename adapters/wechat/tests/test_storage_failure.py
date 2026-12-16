"""写库失败不能让消息被永久跳过：游标不动，下一轮重读，入队按 dedup_key 幂等。"""
import sqlite3
import pytest
from .conftest import client
from .fake_hypo_wechat import local_message

FRIEND = "wxid_friend0000000003"


def texts(core):
    return [e["content"][0]["text"] for e in core.events]


def fail_enqueue(adapter, times, when=lambda raw: True, exc=None):
    """让 store.enqueue 在满足 when 的前 times 次调用时抛存储异常。"""
    original = adapter.store.enqueue
    left = {"n": times}

    def flaky(channel, raw):
        if left["n"] > 0 and when(raw):
            left["n"] -= 1
            raise exc or sqlite3.OperationalError("database is locked")
        return original(channel, raw)

    adapter.store.enqueue = flaky
    return left


def pending_keys(adapter, channel="wechat_owner"):
    return [r[0] for r in adapter.store.db.execute(
        "SELECT dedup_key FROM pending WHERE channel=? ORDER BY rowid", (channel,))]


@pytest.mark.asyncio
async def test_operational_error_keeps_cursor_and_recovers_once(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "在吗"))
    fail_enqueue(adapter, 1)
    await adapter.step()
    assert adapter.cursor() == "0"                      # 游标不推进
    assert adapter.last_error == "storage"
    assert adapter.health("wechat_owner").ok is False
    assert core.events == [] and adapter.skipped_count() == 0   # 不算坏事件
    await adapter.step()                                # 恢复后从原游标重读
    assert adapter.cursor() == "1" and adapter.last_error is None
    await adapter.step()                                # 再来一轮也不会重复
    assert texts(core) == ["在吗"]
    assert len(pending_keys(adapter)) == 1


@pytest.mark.asyncio
async def test_os_error_on_enqueue_is_storage_failure(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "磁盘满"))
    fail_enqueue(adapter, 1, exc=OSError(28, "No space left on device"))
    await adapter.step()
    assert adapter.cursor() == "0" and adapter.last_error == "storage"
    await adapter.step()
    assert texts(core) == ["磁盘满"] and adapter.cursor() == "1"


@pytest.mark.asyncio
async def test_bad_event_is_skipped_recorded_and_counted(fake, make_adapter, caplog):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    broken = local_message(1, FRIEND, FRIEND, "机密正文")
    broken["timestamp"] = "不是时间"                     # 转换时 ValueError
    bad_id = fake.state.add_event("wechat-local", broken)
    fake.state.add_event("wechat-local", local_message(2, FRIEND, FRIEND, "正常"))
    with caplog.at_level("WARNING", logger="adapters.wechat"):
        await adapter.step()
    assert adapter.cursor() == "2" and adapter.last_error is None
    assert texts(core) == ["正常"]
    assert adapter.skipped_count() == 1
    last = adapter.last_skipped()
    assert last["event_id"] == bad_id and last["error"] == "ValueError" and last["page_cursor"] == "0"
    row = adapter.store.db.execute("SELECT * FROM wechat_skipped").fetchall()
    assert all("机密正文" not in str(v) for v in row[0])
    assert all("机密正文" not in r.getMessage() for r in caplog.records)
    async with client(app, "core-owner") as c:
        detail = (await c.get("/wechat_owner/v1/health/detail")).json()
        assert detail["skipped_events"] == 1 and detail["last_skipped"]["error"] == "ValueError"
        assert "机密正文" not in str(detail)
        # 核心读的 Health 不多出字段（核心模型 extra=forbid）。
        assert set((await c.get("/wechat_owner/v1/health")).json()) == {"ok", "last_received_at", "last_sent_at"}


@pytest.mark.asyncio
async def test_mixed_page_rereads_without_duplicates(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "第一条"))
    broken = local_message(2, FRIEND, FRIEND, "坏的")
    broken["timestamp"] = "不是时间"
    fake.state.add_event("wechat-local", broken)
    fake.state.add_event("wechat-local", local_message(3, FRIEND, FRIEND, "第三条"))
    fail_enqueue(adapter, 1, when=lambda raw: raw.content[0].text == "第三条")
    await adapter.step()
    # 第一条已入库并送出；第三条写库失败，整页游标不动。
    assert adapter.cursor() == "0" and adapter.last_error == "storage"
    assert texts(core) == ["第一条"]
    assert adapter.skipped_count() == 1
    await adapter.step()
    assert adapter.cursor() == "3" and adapter.last_error is None
    assert texts(core) == ["第一条", "第三条"]          # 重读整页，第一条不重复送
    assert len(pending_keys(adapter)) == 2
    assert adapter.skipped_count() == 1                  # 坏事件重读后也只记一次


@pytest.mark.asyncio
async def test_skip_record_failure_does_not_advance_cursor(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    broken = local_message(1, FRIEND, FRIEND, "坏的")
    broken["timestamp"] = "不是时间"
    fake.state.add_event("wechat-local", broken)
    original = adapter.record_skip
    calls = []

    def flaky(*args):
        calls.append(1)
        if len(calls) == 1:
            from adapters.wechat.service import storage
            with storage():
                raise sqlite3.OperationalError("database is locked")
        return original(*args)

    adapter.record_skip = flaky
    await adapter.step()
    assert adapter.cursor() == "0" and adapter.last_error == "storage"
    await adapter.step()
    assert adapter.cursor() == "1" and adapter.skipped_count() == 1


@pytest.mark.asyncio
async def test_cursor_write_failure_rereads_page_once(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    adapter.set_cursor("0")
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "在吗"))
    original = adapter.set_cursor
    calls = []

    def flaky(value):
        calls.append(value)
        if len(calls) == 1:
            from adapters.wechat.service import storage
            with storage():
                raise sqlite3.OperationalError("disk I/O error")
        return original(value)

    adapter.set_cursor = flaky
    await adapter.step()
    assert adapter.cursor() == "0" and adapter.last_error == "storage"
    await adapter.step()
    assert adapter.cursor() == "1" and texts(core) == ["在吗"]


@pytest.mark.asyncio
async def test_baseline_cursor_write_failure_retries(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="latest")
    adapter = app.state.adapter
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "旧消息"))
    original = adapter.set_cursor
    calls = []

    def flaky(value):
        calls.append(value)
        if len(calls) == 1:
            from adapters.wechat.service import storage
            with storage():
                raise sqlite3.OperationalError("database is locked")
        return original(value)

    adapter.set_cursor = flaky
    await adapter.step()
    assert adapter.cursor() is None and adapter.last_error == "storage"
    await adapter.step()
    assert adapter.cursor() == "1" and core.events == []   # 基线建好，历史不送
    fake.state.add_event("wechat-local", local_message(2, FRIEND, FRIEND, "新消息"))
    await adapter.step()
    assert texts(core) == ["新消息"]


@pytest.mark.asyncio
async def test_flush_storage_failure_does_not_block_other_channels(fake, make_adapter):
    from .fake_hypo_wechat import agent_message
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "大号"))
    fake.state.add_event("wechat", agent_message(2, FRIEND, FRIEND, "小号"))
    original = adapter.store.pending

    def flaky(channel, limit=None):
        if channel == "wechat_owner":
            raise sqlite3.OperationalError("database is locked")
        return original(channel, limit)

    adapter.store.pending = flaky
    await adapter.step()
    assert texts(core) == ["小号"] and adapter.last_error == "storage"
    adapter.store.pending = original
    await adapter.step()
    assert sorted(texts(core)) == ["大号", "小号"] and adapter.last_error is None


@pytest.mark.asyncio
async def test_has_more_without_new_cursor_does_not_spin(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    pages = iter([{"items": [], "nextCursor": None, "hasMore": True}])

    async def events(cursor, limit):
        return next(pages, {"items": [], "nextCursor": cursor, "hasMore": True})

    adapter.source.events = events
    adapter.set_cursor("5")
    assert await adapter.poll_once() is False
    assert await adapter.poll_once() is False
    assert adapter.cursor() == "5"
