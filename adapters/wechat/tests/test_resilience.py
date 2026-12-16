"""单条坏事件、坏响应和意外异常都不能让收取循环停住。"""
import asyncio
import json
import re

import httpx
import pytest

from adapters.wechat.push import diagnostic_id
from .conftest import FakeCore
from .fake_hypo_wechat import local_message

FRIEND = "wxid_friend0000000003"


@pytest.mark.asyncio
async def test_event_without_timestamp_is_skipped_and_cursor_advances(fake, make_adapter, caplog):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    broken = local_message(1, FRIEND, FRIEND, "机密正文")
    broken.pop("timestamp")
    fake.state.add_event("wechat-local", broken)
    private_id = fake.state.events[-1]["id"] = "raw-private-event-18433"
    fake.state.events[-1].pop("occurredAt")                 # 兜底时间也没有 -> TypeError
    keyless = local_message(2, FRIEND, FRIEND, "没有类型")
    fake.state.add_event("wechat-local", keyless)
    fake.state.events[-1]["payload"] = {"message": dict(keyless, timestamp="不是时间")}  # ValueError
    fake.state.add_event("wechat-local", local_message(3, FRIEND, FRIEND, "正常"))
    with caplog.at_level("WARNING", logger="adapters.wechat"):
        await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["正常"]
    assert adapter.cursor() == "3" and adapter.last_error is None
    skipped = [r.getMessage() for r in caplog.records if "跳过" in r.getMessage()]
    ref = diagnostic_id(adapter.log_key, f"event:{private_id}")
    assert any(f"category=conversion ref={ref} cause=TypeError" in m for m in skipped)
    assert all(private_id not in entry for entry in skipped)
    assert adapter.store.db.execute("SELECT error FROM wechat_skipped WHERE event_id=?",
                                    (private_id,)).fetchone()[0] == "TypeError"
    assert all("机密正文" not in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_non_json_200_marks_error_then_recovers(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "在吗"))
    fake.state.broken_events = 1
    await adapter.step()
    assert adapter.last_error == "invalid_response" and core.events == []
    assert adapter.health("wechat_owner").ok is False
    await adapter.step()
    assert adapter.last_error is None
    assert [e["content"][0]["text"] for e in core.events] == ["在吗"]


@pytest.mark.asyncio
async def test_run_loop_survives_unexpected_exception(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    calls = []
    original = adapter.refresh_health

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise KeyError("accounts")
        await original()

    adapter.refresh_health = flaky
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "在吗"))
    task = asyncio.create_task(adapter.run())
    try:
        for _ in range(200):
            if core.events:
                break
            await asyncio.sleep(.02)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert len(calls) >= 2 and [e["content"][0]["text"] for e in core.events] == ["在吗"]


@pytest.mark.asyncio
async def test_history_events_only_advance_cursor_by_default(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "导入的"), origin="initial_import")
    fake.state.add_event("wechat-local", local_message(2, FRIEND, FRIEND, "补读的"), origin="catchup")
    fake.state.add_event("wechat-local", local_message(3, FRIEND, FRIEND, "实时的"))
    await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["实时的"]
    assert adapter.cursor() == "3" and adapter.store.pending("wechat_owner") == []


@pytest.mark.asyncio
async def test_forward_history_true_sends_history(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning", forward_history=True)
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "导入的"), origin="initial_import")
    fake.state.add_event("wechat-local", local_message(2, FRIEND, FRIEND, "补读的"), origin="catchup")
    fake.state.add_event("wechat-local", local_message(3, FRIEND, FRIEND, "实时的"))
    await app.state.adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["导入的", "补读的", "实时的"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "code", "cause", "status"), [
    ("read", "unavailable", "ReadTimeout", "-"),
    ("connect", "unavailable", "ConnectError", "-"),
    (503, "unavailable", "http_status", "503"),
    (429, "unavailable", "http_status", "429"),
    (422, "unavailable", "http_status", "422"),
    ("json", "unavailable", "invalid_json", "-"),
    ("schema", "unavailable", "invalid_schema", "-"),
    ("ack", "invalid_request", "unknown_ack", "-"),
])
async def test_flush_logs_exact_failed_batch_without_private_fields(fake, make_adapter, caplog,
                                                                   failure, code, cause, status):
    class FlakyCore(FakeCore):
        def handle(self, request):
            events = json.loads(request.content)["events"]
            if len(self.events) == 2 and not self.fail:
                self.fail = True
                if failure == "read":
                    raise httpx.ReadTimeout("私有异常内容", request=request)
                if failure == "connect":
                    raise httpx.ConnectError("私有异常内容", request=request)
                if isinstance(failure, int):
                    return httpx.Response(failure, json={"message": "私有响应内容"})
                if failure == "json":
                    return httpx.Response(200, text="私有响应内容")
                if failure == "schema":
                    return httpx.Response(200, json={"accepted": "私有响应内容"})
                return httpx.Response(200, json={"accepted": ["私有响应内容"]})
            self.fail = False
            return super().handle(request)

    app, core = make_adapter(fake.url, core=FlakyCore(), start_from="beginning", push_batch_size=2)
    adapter = app.state.adapter
    for n in range(1, 6):
        fake.state.add_event("wechat-local", local_message(n, FRIEND, FRIEND, f"机密正文{n}"))
    with caplog.at_level("WARNING", logger="adapters.wechat"):
        await adapter.step()
    warnings = [r.getMessage() for r in caplog.records if "送核心失败" in r.getMessage()]
    assert len(warnings) == 1
    assert re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00 ", warnings[0])
    assert f"送核心失败（wechat_owner），下一轮重送：{code} cause={cause} http_status={status} " in warnings[0]
    pending = adapter.store.pending("wechat_owner")
    assert len(pending) == 3   # 首批已确认；失败批和未尝试的尾批都保留
    refs = ",".join(diagnostic_id("core-owner", e.dedup_key) for e in pending[:2])
    assert re.search(r"elapsed_ms=\d+ batch_size=2 event_refs=" + refs + "$", warnings[0])
    for secret in (FRIEND, "机密正文", "core-owner", "私有异常内容", "私有响应内容",
                   *(e.dedup_key for e in pending)):
        assert secret not in warnings[0]
    await adapter.step()
    assert adapter.store.pending("wechat_owner") == pending
    adapter.pusher.next_allowed_at["wechat_owner"] = 0
    await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == [f"机密正文{n}" for n in range(1, 6)]
    assert adapter.store.pending("wechat_owner") == []


@pytest.mark.asyncio
async def test_at_all_and_short_names_do_not_count_as_owner_mention(fake, make_adapter):
    from .fake_hypo_wechat import agent_message
    group = "10000000001@chatroom"
    app, core = make_adapter(fake.url, start_from="beginning", channels=[
        {"channel_id": "wechat_owner", "account": "wechat-local", "owner_names": ["林", " ", "小林"]},
        {"channel_id": "wechat", "account": "wechat"}])
    s = fake.state
    s.add_event("wechat-local", local_message(1, group, FRIEND, "@所有人 明天开会",
                                              mentions={"all": True, "self": True}))
    s.add_event("wechat-local", local_message(2, group, FRIEND, "贺老师好"))           # 单字称呼忽略
    s.add_event("wechat-local", local_message(3, group, FRIEND, "小林来一下"))
    s.add_event("wechat-local", local_message(4, group, FRIEND, "@我", mentions={"self": True}))
    all_msg = agent_message(5, "10000000002@chatroom", FRIEND, "@所有人 交表", self_=True)
    all_msg["mentions"]["all"] = True
    s.add_event("wechat", all_msg)
    await app.state.adapter.step()
    by_id = {e["dedup_key"].rsplit(":", 1)[-1]: e for e in core.events}
    assert not by_id["1"].get("mentions_owner")
    assert not by_id["2"].get("mentions_owner")
    assert by_id["3"]["mentions_owner"] is True
    assert by_id["4"]["mentions_owner"] is True
    assert not by_id["up-5"].get("mentions_assistant") and not by_id["up-5"].get("mentions_owner")


@pytest.mark.asyncio
async def test_directory_failures_fall_back_to_wxid(fake, make_adapter):
    app, core = make_adapter(fake.url, start_from="beginning")
    adapter = app.state.adapter
    fake.state.conversations["wechat-local"] = [{"id": FRIEND, "title": None, "sourceId": 5}]
    fake.state.contacts["wechat-local"] = "不是列表"                     # 坏名录：逐项取字段时 AttributeError，消息也照送
    fake.state.add_event("wechat-local", local_message(1, FRIEND, FRIEND, "第一条"))
    await adapter.step()

    async def broken(*_):
        raise RuntimeError("名录炸了")
    adapter.directory.title = broken
    fake.state.add_event("wechat-local", local_message(2, FRIEND, FRIEND, "第二条"))
    await adapter.step()
    assert [e["content"][0]["text"] for e in core.events] == ["第一条", "第二条"]
    assert all(e["sender"]["display_name"] == FRIEND and e["place"]["title"] == FRIEND for e in core.events)


async def test_member_directory_failure_logs_only_a_keyed_reference(fake, make_adapter, caplog, monkeypatch):
    from adapters.wechat.source import SourceError

    app, _ = make_adapter(fake.url)
    adapter = app.state.adapter
    group = "private-group-12345789@chatroom"
    account = "private-account"

    async def pages(path):
        if path.endswith("/members"):
            raise SourceError(group, f"raw path: {path}")
        yield []

    monkeypatch.setattr(adapter.source, "pages", pages)
    with caplog.at_level("WARNING", logger="adapters.wechat"):
        assert await adapter.directory.name(account, group, FRIEND) is None
        assert await adapter.directory.name(account, group, FRIEND) is None
        assert len(caplog.records) == 1  # 重试退避期间只记录第一次失败。
        adapter.directory.loaded["members", account, group] -= adapter.directory.retry_after_s
        assert await adapter.directory.name(account, group, FRIEND) is None
    ref = diagnostic_id(adapter.log_key, f"directory:members:{account}:{group}")
    assert [r.getMessage() for r in caplog.records] == [
        f"读取微信名录失败：category=members ref={ref} cause=SourceError"] * 2


@pytest.mark.parametrize("code,status", [("auth_required", None), ("logged_out", None), ("login_required", None), ("unauthorized", None), ("http_error", 401)])
def test_auth_errors_are_nonretryable(code, status):
    from adapters.wechat.service import _to_agent_error
    from adapters.wechat.source import SourceError
    error = _to_agent_error(SourceError(code, "failure", status))
    assert error.error.code == "unauthorized" and error.error.retryable is False
    if code in ("unauthorized", "http_error"):
        assert "令牌" in error.error.message and "扫码" not in error.error.message
    else:
        assert "auth_required" in error.error.message

def test_diagnostics_account_state(fake, make_adapter):
    app, _ = make_adapter(fake.url)
    adapter = app.state.adapter
    adapter.accounts["wechat-local"] = {"collectionState": "auth_required"}
    detail = adapter.diagnostics("wechat_owner")
    assert detail["account_state"] == "auth_required"
    assert detail["send_ready"] == adapter.can_send("wechat_owner")
