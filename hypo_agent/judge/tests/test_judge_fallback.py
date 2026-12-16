import asyncio
from types import SimpleNamespace
import json

import httpx
import pytest
from pydantic import ValidationError

from hypo_agent.config.models import JudgeRouteConfig
from hypo_agent.judge.chat_fallback import ChatFallbackJudge
from hypo_agent.schema import AgentError


def _setup_routes(ctx, monkeypatch):
    cfg = ctx.config.current.judges
    cfg.implementation = "decisions"
    cfg.endpoint = "https://api.openai.com/v1/decisions"
    cfg.model = "gpt-6-luna"
    cfg.api_key_env = "OPENAI_API_KEY"
    cfg.fallbacks = [
        JudgeRouteConfig(
            name="codex-luna",
            implementation="openai_responses",
            endpoint="http://127.0.0.1:8321/v1/responses",
            model="gpt-6-luna",
            api_key_env="CODEX_TEST_KEY",
            direct=True,
        ),
        JudgeRouteConfig(
            name="example-relay-deepseek",
            implementation="openai_chat",
            endpoint="https://api.example.test/v1/chat/completions",
            model="deepseek-v4.1-flash",
            api_key_env="EXAMPLE_RELAY_TEST_KEY",
            direct=True,
        ),
    ]
    monkeypatch.setenv("OPENAI_API_KEY", "test-primary-key")
    monkeypatch.setenv("CODEX_TEST_KEY", "test-codex-key")
    monkeypatch.setenv("EXAMPLE_RELAY_TEST_KEY", "test-example-relay-key")


def test_judge_route_config_validation():
    route = JudgeRouteConfig(
        name="direct-glm",
        implementation="openai_chat",
        endpoint="https://open.bigmodel.cn/api/coding/paas/v4/chat/completions/",
        model="glm-5.3-flash",
        api_key_env="ZAI_KEY",
        direct=True,
    )
    assert route.endpoint == "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions"

    with pytest.raises(ValidationError, match="api_key_env"):
        JudgeRouteConfig(
            implementation="openai_chat",
            endpoint="https://example.com/v1/chat/completions",
            model="glm-5.3-flash",
        )

    with pytest.raises(ValidationError, match="URL"):
        JudgeRouteConfig(
            implementation="openai_chat",
            endpoint="ftp://example.com/v1",
            model="glm-5.3-flash",
            api_key_env="K",
        )


@pytest.mark.asyncio
async def test_primary_failover_to_codex_responses_and_unmaps_owner_node(ctx, monkeypatch):
    _setup_routes(ctx, monkeypatch)
    seen_urls = []

    def handler(request: httpx.Request):
        seen_urls.append(str(request.url))
        if str(request.url) == "https://api.openai.com/v1/decisions":
            return httpx.Response(402, json={"error": "insufficient balance"})
        if str(request.url) == "http://127.0.0.1:8321/v1/responses":
            body = json.loads(request.content)
            payload = json.loads(body["input"])
            wire_node_id = payload["input"]["candidates"][0]["id"]
            assert wire_node_id.startswith("node_")
            assert wire_node_id != "nd_facts_infra"
            return httpx.Response(200, json={
                "id": "resp_1",
                "output": [{
                    "type": "message",
                    "role": "assistant",
                    "content": [{
                        "type": "output_text",
                        "text": json.dumps({
                            "answers": [
                                {"name": "matter", "choice": "task", "confidence": 0.92},
                                {"name": "owner_node", "choice": wire_node_id, "confidence": 0.88},
                            ]
                        }),
                    }],
                }],
                "usage": {"input_tokens": 120, "input_tokens_details": {"cached_tokens": 40}},
            })
        raise AssertionError(f"Unexpected URL {request.url}")

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    results = await ctx.judge.judge_many(
        ["matter", "owner_node"],
        {
            "text": "帮我重启一下 DemoHost 的 docker 服务",
            "candidates": [{"id": "nd_facts_infra", "name": "基础设施", "kind": "domain"}],
            "_options": {
                "matter": ["chat", "question", "task", "booking", "idea"],
                "owner_node": ["nd_facts_infra", "none"],
            },
        },
    )
    assert seen_urls == [
        "https://api.openai.com/v1/decisions",
        "http://127.0.0.1:8321/v1/responses",
    ]
    assert results["matter"].choice == "task"
    assert results["matter"].model == "codex-luna:gpt-6-luna"
    assert results["owner_node"].choice == "nd_facts_infra"
    assert results["owner_node"].input_tokens == 120
    assert results["owner_node"].cached_tokens == 40
    # 主判断器熔断中，但备用路由正常时，整体判断器保持可用且无阻塞冷却。
    assert ctx.judge.available is True
    assert ctx.judge._circuit().consecutive_failures == 1
    assert ctx.judge.cooldown_remaining() == 0


@pytest.mark.asyncio
async def test_malformed_first_fallback_fails_over_to_cn_chat_with_think_tags(ctx, monkeypatch):
    _setup_routes(ctx, monkeypatch)
    seen_urls = []

    def handler(request: httpx.Request):
        url = str(request.url)
        seen_urls.append(url)
        if url == "https://api.openai.com/v1/decisions":
            return httpx.Response(503, json={"error": "down"})
        if url == "http://127.0.0.1:8321/v1/responses":
            return httpx.Response(200, json={
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "not json at all"}]}],
            })
        if url == "https://api.example.test/v1/chat/completions":
            return httpx.Response(200, json={
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": '<think>分析一下...</think>\n```json\n{"answers":[{"name":"matter","choice":"question","confidence":0.3}]}\n```',
                    }
                }],
                "usage": {"prompt_tokens": 90, "prompt_tokens_details": {"cached_tokens": 10}},
            })
        raise AssertionError(url)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    results = await ctx.judge.judge_many(
        ["matter"],
        {"text": "明天几点开会？", "_options": {"matter": ["chat", "question", "task", "booking", "idea", "a", "b"]}},
    )
    assert seen_urls == [
        "https://api.openai.com/v1/decisions",
        "http://127.0.0.1:8321/v1/responses",
        "https://api.example.test/v1/chat/completions",
    ]
    assert results["matter"].choice == "question"
    assert results["matter"].model == "example-relay-deepseek:deepseek-v4.1-flash"
    assert abs(sum(s.p for s in results["matter"].scores) - 1.0) <= 1e-6


@pytest.mark.asyncio
async def test_primary_recovers_after_cooldown_while_fallback_kept_judge_healthy(ctx, monkeypatch):
    _setup_routes(ctx, monkeypatch)
    primary_up = False
    seen = []

    def handler(request: httpx.Request):
        url = str(request.url)
        seen.append(url)
        if url == "https://api.openai.com/v1/decisions":
            if not primary_up:
                return httpx.Response(429, headers={"Retry-After": "10"})
            return httpx.Response(200, json={
                "model": "gpt-6-luna",
                "answers": [{
                    "name": "matter",
                    "type": "choice",
                    "choice": "chat",
                    "confidence": 0.9,
                    "probabilities": [
                        {"value": "chat", "probability": 0.9},
                        {"value": "task", "probability": 0.1},
                    ],
                }],
            })
        if url == "http://127.0.0.1:8321/v1/responses":
            return httpx.Response(200, json={
                "output_text": '{"answers":[{"name":"matter","choice":"chat","confidence":0.85}]}'
            })
        raise AssertionError(url)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    r1 = await ctx.judge.judge_many(["matter"], {"text": "哈哈", "_options": {"matter": ["chat", "task"]}})
    assert r1["matter"].model == "codex-luna:gpt-6-luna"

    # 主路还在冷却期，不浪费调用主路，直接走备选。
    r2 = await ctx.judge.judge_many(["matter"], {"text": "好的", "_options": {"matter": ["chat", "task"]}})
    assert r2["matter"].model == "codex-luna:gpt-6-luna"
    assert seen.count("https://api.openai.com/v1/decisions") == 1

    # 冷却期结束后自动探测主路恢复。
    primary_up = True
    ctx.clock_offset_s += 11
    r3 = await ctx.judge.judge_many(["matter"], {"text": "辛苦啦", "_options": {"matter": ["chat", "task"]}})
    assert r3["matter"].model == "gpt-6-luna"
    assert ctx.judge._circuit().consecutive_failures == 0
    assert seen[-1] == "https://api.openai.com/v1/decisions"


@pytest.mark.asyncio
async def test_all_judge_routes_failing_opens_overall_circuit_and_uses_direct_client(ctx, monkeypatch):
    _setup_routes(ctx, monkeypatch)

    def handler(request: httpx.Request):
        return httpx.Response(503, json={"error": "all down"})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    with pytest.raises(AgentError):
        await ctx.judge.judge("matter", {"text": "test", "_options": {"matter": ["chat", "task"]}})
    assert ctx.judge.available is False
    assert ctx.judge.cooldown_remaining() >= 4.5

    # direct=True standalone routing selects direct_http instead of proxied http.
    seen_clients = []
    proxy_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: (seen_clients.append("proxy"), httpx.Response(500))[1]))
    direct_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: (seen_clients.append("direct"), httpx.Response(200, json={"choices": [{"message": {"content": '{"answers":[{"name":"matter","choice":"chat","confidence":0.9}]}'}}]}))[1]))
    try:
        route = ctx.config.current.judges.fallbacks[1]
        judge = ChatFallbackJudge(proxy_http, direct_http=direct_http)
        res = await judge.judge_many(["matter"], {"text": "hi", "_options": {"matter": ["chat", "task"]}}, ctx.config.current.judges, route=route)
        assert res["matter"].choice == "chat"
        assert seen_clients == ["direct"]
    finally:
        await proxy_http.aclose()
        await direct_http.aclose()


@pytest.mark.asyncio
async def test_stale_response_and_config_snapshot_and_chain_exhaustion_edges(ctx, monkeypatch):
    import asyncio
    from copy import deepcopy
    from hypo_agent.judge.decisions import build_request

    from hypo_agent.schema import JudgeResult

    _setup_routes(ctx, monkeypatch)

    # 1) Stale early response returning after newer request opens all 3 circuits cannot flip available=True.
    late_started, late_release = asyncio.Event(), asyncio.Event()

    async def slow_dec(ids, inputs, cfg, *, route=None):
        if inputs.get("_trace_id") == "late":
            late_started.set()
            await late_release.wait()
            return {
                "matter": JudgeResult(
                    choice="chat",
                    confidence=0.9,
                    model="gpt-6-luna",
                    scores=[{"option": "chat", "p": 0.9}, {"option": "task", "p": 0.1}],
                )
            }
        raise AgentError("unavailable", "down", True)

    monkeypatch.setattr(ctx.judge.decisions, "judge_many", slow_dec)
    monkeypatch.setattr(
        ctx.judge.chat_fallback,
        "judge_many",
        lambda *_a, **_kw: (_ for _ in ()).throw(AgentError("unavailable", "fb down", True)),
    )

    late_task = asyncio.create_task(ctx.judge.judge("matter", {"_trace_id": "late", "_options": {"matter": ["chat", "task"]}}))
    await asyncio.wait_for(late_started.wait(), 1)
    with pytest.raises(AgentError):
        await ctx.judge.judge("matter", {"_trace_id": "newer", "_options": {"matter": ["chat", "task"]}})
    assert ctx.judge.available is False

    late_release.set()
    res = await late_task
    assert res.choice == "chat"
    assert ctx.judge.available is False

    # 2) owner_node choice descriptions never retain raw internal node IDs.
    _, raw_bytes = build_request(
        ["owner_node"],
        {
            "candidates": [{"id": "nd_facts_infra", "name": "基础设施", "kind": "domain"}],
            "_options": {"owner_node": ["nd_facts_infra", "none"]},
        },
        ctx.config.current.judges,
    )
    assert b"nd_facts_infra" not in raw_bytes

    # 3) Config snapshot cooldown_remaining + chain exhaustion earliest retry + non-dict JSON handling.
    old_snap = deepcopy(ctx.config.current)
    old_snap.judges.fallbacks = []
    old_ver = "v_old_snap"
    ctx.config.at = lambda version=None: old_snap if version == old_ver else ctx.config.current
    assert ctx.judge.cooldown_remaining(old_snap.judges) >= 4.5
    with pytest.raises(AgentError, match="熔断冷却中"):
        await ctx.judge.judge_many(["matter"], {"_config_version": old_ver, "_options": {"matter": ["chat", "task"]}})

    # Reset circuits and test list JSON on responses + 429 Retry-After 120 on last fallback.
    ctx.judge.circuits.clear()
    ctx.judge._available = True

    def edge_handler(request: httpx.Request):
        url = str(request.url)
        if url == "https://api.openai.com/v1/decisions":
            return httpx.Response(503, json={"error": "primary 503"})
        if url == "http://127.0.0.1:8321/v1/responses":
            return httpx.Response(200, json=["unexpected-list"])
        if url == "https://api.example.test/v1/chat/completions":
            return httpx.Response(429, headers={"Retry-After": "120"})
        raise AssertionError(url)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(edge_handler))
    ctx.judge = type(ctx.judge)(ctx)

    with pytest.raises(AgentError) as exc_info:
        await ctx.judge.judge_many(["matter"], {"text": "test", "_options": {"matter": ["chat", "task"]}})
    assert exc_info.value.error.code == "unavailable"
    assert exc_info.value.error.retry_after_s <= 6.0

    # 4) If primary's cooldown expires while waiting for a slow fallback returning Retry-After 120,
    #    chain exhaustion must report retry_after_s == 0 instead of 120.
    ctx.judge.circuits.clear()
    ctx.judge._available = True
    ctx.config.current.judges.fallbacks = [ctx.config.current.judges.fallbacks[1]]

    def slow_edge_handler(request: httpx.Request):
        url = str(request.url)
        if url == "https://api.openai.com/v1/decisions":
            return httpx.Response(503, json={"error": "primary 503"})
        if url == "https://api.example.test/v1/chat/completions":
            ctx.clock_offset_s += 6
            return httpx.Response(429, headers={"Retry-After": "120"})
        raise AssertionError(url)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(slow_edge_handler))
    ctx.judge = type(ctx.judge)(ctx)

    with pytest.raises(AgentError) as slow_exc:
        await ctx.judge.judge_many(["matter"], {"text": "test", "_options": {"matter": ["chat", "task"]}})
    assert slow_exc.value.error.code == "unavailable"
    assert slow_exc.value.error.retry_after_s == 0
    assert ctx.judge.cooldown_remaining() == 0




@pytest.mark.parametrize("implementation", ["openai_chat", "openai_responses"])
async def test_standalone_openai_primary_handles_noul(ctx, monkeypatch, implementation):
    from hypo_agent.config.models import JudgesConfig, Question

    cfg = JudgesConfig(implementation=implementation, endpoint="https://judge.test/model",
                       model="configured-model", api_key_env="UNIT_TEST_JUDGE", categories={},
                       temperature=.2, response_format={"type": "json_object"},
                       questions={"approval": Question(text="有明确批准吗？", options=[])})
    ctx.config.current.judges = cfg
    monkeypatch.setenv("UNIT_TEST_JUDGE", "fixture")
    seen = []

    def handle(request):
        seen.append(request.url.host)
        payload = json.loads(request.content)
        assert payload["temperature"] == .2
        if implementation == "openai_chat":
            assert payload["response_format"] == {"type": "json_object"}
            user_text = payload["messages"][-1]["content"]
        else:
            assert payload["text"]["format"] == {"type": "json_object"}
            user_text = payload["input"]
        assert json.loads(user_text)["questions"] == [
            {"type": "noul", "name": "approval", "instructions": "有明确批准吗？"},
        ]
        choice = json.dumps({"answers": [{"name": "approval", "choice": "yes", "confidence": .9}]})
        return httpx.Response(200, json={"output_text": choice} if implementation == "openai_responses"
                              else {"choices": [{"message": {"content": choice}}]})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    result = await ctx.judge.judge("approval", {"text": "批准", "_noul_questions": ["approval"]})
    assert seen == ["judge.test"]
    assert result.choice == "yes" and result.confidence == .9
    assert {score.option for score in result.scores} == {"yes", "no"}


def test_action_defaults_preserve_configured_question():
    from hypo_agent.config.models import JudgesConfig, Question
    from hypo_agent.judge.actions import configured_questions

    custom = Question(text="Should someone be notified now?", options=["send", "skip"],
                      positive_option="send", threshold=.92)
    cfg = JudgesConfig(categories={}, questions={"notify_now": custom}, action_judging=True)
    questions = configured_questions(cfg).questions
    assert questions["notify_now"] == custom
    assert questions["follow_up"].options == ["是", "否"]


@pytest.mark.parametrize("reverse", [False, True])
async def test_conflicting_answers_are_rejected_in_either_order(ctx, monkeypatch, reverse):
    _setup_routes(ctx, monkeypatch)
    cfg = ctx.config.current.judges
    route = cfg.fallbacks[0]
    raw = [{"name": "matter", "choice": choice, "confidence": .9} for choice in ("question", "task")]
    if reverse:
        raw.reverse()

    def respond(_):
        return httpx.Response(200, json={"output_text": json.dumps({"answers": raw})})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(AgentError) as caught:
            await ChatFallbackJudge(client).judge_many(["matter"], {}, cfg, route=route)
    assert caught.value.error.code == "invalid_request"


async def test_primary_long_rate_limit_emits_low_noise_degraded_alert(ctx, monkeypatch):
    _setup_routes(ctx, monkeypatch)
    notices = []
    release = asyncio.Event()

    async def fake_notify(tier, text, *, topic=None, trace_id="system"):
        notices.append((tier, text))
        await release.wait()
        return SimpleNamespace(status="failed" if len(notices) == 1 else "sent")

    monkeypatch.setattr(ctx.gate, "notify_owner", fake_notify)

    def handle(request):
        if "decisions" in str(request.url):
            return httpx.Response(429, headers={"Retry-After": "3600"}, text="rate limited")
        body = json.dumps({"answers": [{"name": "matter", "choice": "chat", "confidence": .95}]})
        return httpx.Response(200, json={"output_text": body})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    res = await asyncio.wait_for(ctx.judge.judge("matter", {"text": "你好"}), 2)
    assert res.choice == "chat"
    await asyncio.sleep(0)
    assert len(notices) == 1 and not ctx.judge.alert_task.done()
    assert notices[0][0] == "info" and "rate_limited" in notices[0][1]
    key = "judge:primary_degraded_notified_at"
    assert not ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    release.set()
    await ctx.judge.alert_task
    assert not ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()

    ctx.clock_offset_s += 3601
    assert (await ctx.judge.judge("matter", {"text": "重试"})).choice == "chat"
    await ctx.judge.alert_task
    assert len(notices) == 2
    assert ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    ctx.clock_offset_s += 3601
    assert (await ctx.judge.judge("matter", {"text": "静默期"})).choice == "chat"
    await asyncio.sleep(0)
    assert len(notices) == 2
