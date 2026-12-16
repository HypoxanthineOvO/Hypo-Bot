import json

import httpx
import pytest

from hypo_agent.core import create_app
from hypo_agent.issues.evidence import capture_evidence, git_sha
from hypo_agent.issues.render import render_board, text_length
from hypo_agent.issues.service import IssueService
from hypo_agent.schema import (
    AgentError, IssueCloseArgs, IssueCreateArgs, IssueRecord, IssueUpdateArgs, ToolInvocation,
)
from hypo_agent.switchboard.tests.helpers import accept, mock_effects, pump


async def test_capture_reads_real_batch_judges_route_and_journal(ctx):
    mock_effects(ctx)
    marker = "synthetic-" + "redaction-marker"
    batch = await pump(ctx, await accept(ctx, text=f"GPU 进展，junior-qq，密码：{marker}", place="unbound-issue-test"))
    route, = ctx.store.journal.list(trace_id=batch.id, module="B4", action="route")
    ctx.log(batch.id, "E1", "tool_call", "工具未执行", outcome="blocked", detail={
        "arguments": {"nested": [{"apiKey": marker}]},
        "result": {"text": f"token={marker}", "raw": json.dumps({"password": marker})},
    })
    ctx.log(batch.id, "E2", "capability", "能力调用失败", outcome="failed", detail={"arguments": {"query": "测试"}})
    ctx.log(batch.id, "A4", "send", "发送失败", outcome="failed", detail={"adapter_response": {"description": "拒绝"}})
    ctx.log("bat_other", "A4", "send", "无关错误", outcome="failed")

    evidence = capture_evidence(ctx, trace_id=batch.id)
    assert (evidence.bat_id, evidence.dlv_id, evidence.channel_id) == (batch.id, route.refs.dlv_id, "sim_qq")
    assert evidence.place_key == batch.place_key
    assert evidence.place_title == "测试场所" and evidence.speaker == "测试发言人"
    assert len(evidence.raw_messages) == 1 and "[已隐藏密钥]" in evidence.raw_messages[0]
    assert "junior-qq" not in evidence.raw_messages[0]
    assert {"B2", "B3"} <= {row["module"] for row in evidence.judge_summary if row["scores"]}
    assert evidence.route_summary["rule_number"] == route.detail["rule_number"]
    assert [entry["action"] for entry in evidence.tool_errors] == ["tool_call", "capability", "send"]
    assert evidence.tool_errors[0]["arguments"]["nested"] == [{"apiKey": "[已隐藏密钥]"}]
    assert marker not in evidence.model_dump_json()
    assert evidence.config_version == ctx.config.version and evidence.git_sha == git_sha()

    by_batch = capture_evidence(ctx, bat_id=batch.id)
    assert by_batch.model_dump(exclude={"captured_at"}) == evidence.model_dump(exclude={"captured_at"})


async def test_lookback_scope_and_explicit_reference_conflicts(ctx):
    first = await accept(ctx, place="issue-first", text="Match Me")
    again = await accept(ctx, place="issue-first", text="not the query")
    last = await accept(ctx, place="issue-last", text="most recent")
    assert capture_evidence(ctx).bat_id == last.id
    assert capture_evidence(ctx, place_key=first.place_key).bat_id == again.id
    assert capture_evidence(ctx, query="MATCH me").bat_id == first.id
    assert capture_evidence(ctx, place_key=last.place_key, query="Match Me").bat_id is None
    with pytest.raises(AgentError) as exc:
        capture_evidence(ctx, trace_id=first.id, bat_id=last.id)
    assert exc.value.error.code == "invalid_request"


def test_git_fallback(monkeypatch):
    def no_git(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr("hypo_agent.issues.evidence.subprocess.run", no_git)
    assert git_sha() is None


async def test_persistence_frozen_evidence_and_repair_without_duplicate_candidate(ctx, monkeypatch):
    service = IssueService(ctx)
    batch = await accept(ctx, text="示例原话")
    first = service.create(IssueCreateArgs(title="渲染 | 异常", description="界面显示失败",
                                          expected_behavior="界面显示结果", bat_id=batch.id))
    second = service.create(IssueCreateArgs(title="单独处理", description="第二个问题", level="L4"))
    assert (first.id, second.id) == ("iss_0001", "iss_0002")
    updated = service.update(IssueUpdateArgs(issue_id=first.id, status="ready_for_verify", note="已复现"))
    assert updated.evidence == first.evidence
    assert updated.notes == [{"at": updated.updated_at.isoformat(), "text": "已复现"}]
    root = ctx.store.path / "issues"
    assert (root / ".gitignore").read_text() == "*\n"
    assert (root / "issues.json").stat().st_mode & 0o077 == 0
    assert r"渲染 \| 异常" in (root / "INDEX.md").read_text()
    assert "items/issue-0001.md" in (root / "INDEX.md").read_text()
    assert "#1 [L3·待验证] 渲染 | 异常" in service.render_tg_board()

    close = IssueCloseArgs(issue_id=first.id, resolution="重新验证通过", save_regression=True)
    with monkeypatch.context() as scoped:
        def interrupted(state, *, changed_item=None):
            raise OSError("模拟投影中断")

        scoped.setattr(service.store, "render", interrupted)
        with pytest.raises(OSError, match="模拟投影中断"):
            service.close(close)
    closed = service.close(close)
    assert closed.evidence == first.evidence and closed.closed_at
    candidates = (root / "regression-candidates.jsonl").read_text().splitlines()
    assert len(candidates) == 1 and json.loads(candidates[0]) == closed.regression_candidate
    assert closed.regression_candidate["input_scenario"] == ["示例原话"]
    document = (root / "items/issue-0001.md").read_text()
    for section in ("示例原话", "界面显示结果", "已复现", "重新验证通过"):
        assert section in document
    assert "最近 7 天关闭 1 条" in service.render_tg_board()
    assert service.board().open_count == 1
    assert json.loads((root / "issues.json").read_text())["next_seq"] == 3


def test_board_truncates_at_message_budget(ctx):
    at = ctx.now()
    items = [IssueRecord(id=f"iss_{i:04d}", seq=i, title="🧪" * 500, description="示例",
                         created_at=at, updated_at=at) for i in range(1, 80)]
    board = render_board(items, at)
    assert text_length(board.text) <= 3500
    assert "#1 [L3·待处理]" in board.text and "条未列出" in board.text
    assert board.open_count == board.total_count == 79


async def test_tool_replay_after_issue_commit_and_private_audit(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    marker = "synthetic-" + "report-only-marker"
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="register", name="issue.create",
                                arguments={"title": "问题", "description": f"password={marker}"})
    with monkeypatch.context() as scoped:
        def interrupted(*args):
            raise OSError("模拟工具结果提交中断")

        scoped.setattr(ctx.store, "save_tool_result", interrupted)
        with pytest.raises(AgentError) as exc:
            await ctx.tools.invoke(node.id, invocation)
        assert exc.value.error.retryable
    first = await ctx.tools.invoke(node.id, invocation)
    assert await ctx.tools.invoke(node.id, invocation) == first
    issue = IssueService(ctx).get(first["id"])
    assert issue.evidence.dlv_id == delivery.id
    assert issue.description == "password=[已隐藏密钥]"
    assert IssueService(ctx).list().total_count == 1
    journal = ctx.store.journal.list(trace_id=delivery.trace_id, action="tool_call")
    assert len(journal) == 3
    assert all(row.detail["arguments"] == {} and marker not in row.model_dump_json() for row in journal)
    intent, = ctx.store.db.execute("SELECT value FROM meta WHERE key LIKE 'tool_intent:%'").fetchone()
    assert marker not in intent


async def test_http_issue_routes_require_console_auth(demo_config, tmp_path):
    app = create_app(demo_config, tmp_path / "issue-api")
    ctx = app.state.ctx
    headers = {"Authorization": f"Bearer {ctx.config.current.runtime.console_token}"}
    try:
        async with httpx.AsyncClient(base_url="http://test", transport=httpx.ASGITransport(app=app)) as client:
            path = "/v1/issues"
            for method, suffix in (("GET", ""), ("GET", "/board"), ("GET", "/iss_0001"),
                                   ("POST", ""), ("PATCH", "/iss_0001"), ("POST", "/iss_0001/close")):
                assert (await client.request(method, path + suffix)).status_code == 401
            client.headers.update(headers)
            response = await client.post(path, json={"title": "问题", "description": "表现"})
            assert response.status_code == 200
            issue = response.json()
            assert (await client.get(path + "/iss_0001")).json() == issue
            patched = await client.patch(path + "/iss_0001", json={"status": "investigating"})
            assert patched.json()["status"] == "investigating"
            result = (await client.get(path, params={"status": "investigating", "level": "L3", "limit": 1})).json()
            assert result["total_count"] == 1 and result["items"][0]["id"] == "iss_0001"
            board = (await client.get(path + "/board")).json()
            assert board["open_count"] == board["total_count"] == 1 and "调查中 1" in board["text"]
            closed = await client.post(path + "/iss_0001/close", json={"resolution": "已验证", "save_regression": True})
            assert closed.json()["status"] == "closed"
            assert (await client.get(path + "/board")).json()["open_count"] == 0
            assert (await client.get(path + "/iss_9999")).status_code == 404
    finally:
        await ctx.close_http()
        ctx.store.close()
