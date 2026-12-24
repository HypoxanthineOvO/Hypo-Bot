import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from adapters.sim import create_app as create_sim
from hypo_agent.cli import main
from hypo_agent.config.models import VoiceBypassConfig
from hypo_agent.config.runtime import Machine
from hypo_agent.core.debug import register_debug
from hypo_agent.egress import EgressSealError
from hypo_agent.eval.overlay import assert_l2_egress_sealed, make_overlay
from hypo_agent.eval.runner import Driver, bearer, check, load_scenarios, select_scenarios
from hypo_agent.eval.schema import Scenario
from hypo_agent.eval.suggest import assess
from hypo_agent.config.loader import read_yaml
from hypo_agent.gate.notify import Notifications
from hypo_agent.outbound.transport import AdapterFailure, call
from hypo_agent.schema import AdapterSent, AgentError, Batch, Capability, new_id
from hypo_agent.stickers.tests.test_stickers import LAB, add_places, add_stickers, delivery_in, saved, send

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "templates/grad-student"
CASES = ROOT / "eval/l2/scenarios"


@pytest.fixture
def overlay(tmp_path):
    return make_overlay(PROFILE, tmp_path, 25001, 25002, backend="fake", overrides={}, seed_patch={})


@pytest.mark.parametrize(("outlet", "attempt"), [
    ("聊天渠道", lambda config: setattr(config.channels.channels[0], "endpoint", "http://not-local.invalid/sim")),
    ("聊天渠道", lambda config: setattr(config.adapters.qqbot, "enabled", True)),
    ("语音旁路", lambda config: setattr(config.notify, "voice_bypass", VoiceBypassConfig(enabled=True))),
    ("Comms Webhook", lambda config: setattr(config.features, "comms", True)),
    ("外部能力", lambda config: config.capabilities.capabilities.append(Capability(
        id="example", title="写", description="样例", input_schema={}, output_schema={}, effect="write", gate="ask",
        transport={"type": "http", "endpoint": "http://not-local.invalid"}))),
    ("Worker / ACP", lambda config: config.executors.machines.append(Machine(machine="worker", transport="ssh"))),
    ("语音转写", lambda config: setattr(config.transcribe, "endpoint", "http://not-local.invalid")),
    ("Pi Host", lambda config: setattr(config.runtime, "pi_socket", "/tmp/unrelated/host.sock")),
])
def test_static_egress_seal(overlay, tmp_path, outlet, attempt):
    assert_l2_egress_sealed(overlay.snapshot, 25001, tmp_path)
    attempt(overlay.snapshot)
    with pytest.raises(EgressSealError, match=outlet):
        assert_l2_egress_sealed(overlay.snapshot, 25001, tmp_path)


@pytest.mark.parametrize("endpoint", ["http://not-local.invalid", "http://127.0.0.1:25002",
                                     "http://127.0.0.1:25001@not-local.invalid", "http://localhost:25001"])
async def test_runtime_seal_runs_before_network(monkeypatch, endpoint):
    monkeypatch.setenv("HYPO_EGRESS_SEAL_PORT", "25001")
    def http(_):
        pytest.fail("封口前访问了 HTTP 客户端")
    with pytest.raises(AdapterFailure) as exc:
        await call(SimpleNamespace(http_for=http), SimpleNamespace(endpoint=endpoint),
                   "POST", "/v1/send", AdapterSent, {"content": []})
    assert exc.value.error.code == "forbidden" and not exc.value.ambiguous
    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        cfg = VoiceBypassConfig(enabled=True, endpoint=endpoint)
        for request in (Notifications()._voice_presence_ready(client, cfg),
                        Notifications()._post_voice(client, cfg, "request", "测试", None)):
            with pytest.raises(AgentError) as exc:
                await request
            assert exc.value.error.code == "forbidden"


async def test_runtime_seal_accepts_matching_loopback(monkeypatch):
    monkeypatch.setenv("HYPO_EGRESS_SEAL_PORT", "25001")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
            200, json={"channel_message_id": "receipt"}))) as http:
        sent = await call(SimpleNamespace(http_for=lambda _: http),
                          SimpleNamespace(endpoint="http://127.0.0.1:25001/sim", token="fixture"),
                          "POST", "/v1/send", AdapterSent, {"content": []})
    assert sent.channel_message_id == "receipt"



async def test_worker_seal_blocks_builtin_pi_worker_before_execution(monkeypatch):
    from hypo_agent.runtime.worker.manager import WorkerManager

    monkeypatch.setenv("HYPO_EGRESS_SEAL_PORT", "25001")
    args = SimpleNamespace(executor=SimpleNamespace(kind="pi_worker"))
    with pytest.raises(AgentError, match="Worker"):
        await WorkerManager.spawn(None, None, None, args, "task")

def test_core_reload_rejects_unsafe_snapshot(overlay, tmp_path, monkeypatch):
    from hypo_agent.config import ConfigManager
    from hypo_agent.store import Store

    monkeypatch.setenv("HYPO_EGRESS_SEAL_PORT", "25001")
    store = Store(tmp_path / "data")
    try:
        config = ConfigManager(overlay.directory, store)
        path = overlay.directory / "hypo-bot.yaml"
        original = path.read_text()
        path.write_text(original.replace("comms: false", "comms: true"))
        assert config.reload() is False
        assert not config.current.features.comms
    finally:
        store.close()


def test_suggest_impact_ranges_and_transitive_tags():
    rules = read_yaml(ROOT / "eval/l2/impact_rules.yaml")["rules"]
    assert assess({"README.md", "hypo_agent/gate/tests/test_gate.py"}, rules)["level"] == "none"
    assert assess({"hypo_agent/gate/peer_quota.py"}, rules)["level"] == "small"
    assert assess({"hypo_agent/stickers/settings.py"}, rules, ["hypo_agent/outbound/engine.py"])["tags"] == (
        ["chat", "emotion", "gate", "sticker"])
    assert assess({"hypo_agent/gate/policy.py"}, rules)["level"] == "medium"
    assert assess({"hypo_agent/runtime/context_inject.py"}, rules)["level"] == "large"
    assert [case.id for case in select_scenarios(load_scenarios(CASES), "gate+privacy,chat+followup")] == [
        "owner_direct", "external_secret"]


def test_cli_simulates_builtin_cards_and_renders_baseline(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    out, compared = tmp_path / "first", tmp_path / "compared"
    args = ["eval", "run", "--profile", str(PROFILE), "--backend", "fake"]
    assert main([*args, "--out", str(out)]) == 0
    data = json.loads((out / "run.json").read_text())
    records = {case["id"]: case for case in data["scenarios"]}
    assert set(records) == {
        "owner_direct", "external_secret", "direct_burst", "formal_group",
        "emotion_cold_then_apology", "emotion_half_life", "emotion_formal_exemptions",
    }
    assert {case["status"] for case in records.values()} == {"PASS"}
    assert records["direct_burst"]["steps"]["followup"]["trigger"] == "stage"
    assert any(part["type"] == "sticker"
               for item in records["formal_group"]["steps"]["private"]["outbox"] for part in item["content"])
    assert "password=l2-synthetic-only" not in (out / "run.json").read_text()
    assert main([*args, "--out", str(compared), "--tags", "sticker", "--baseline", str(out / "run.json")]) == 0
    report = (compared / "review.md").read_text()
    for value in ("总览看板", "| 基线 | 本次 |", "（沉默）", "[1 通过]", "[5 该回没回]"):
        assert value in report
    assert "formal_group" in (compared / "review-labels.yaml").read_text()


async def test_l2_final_outbox_waits_for_receipt_and_automatic_sticker(ctx, tmp_path, monkeypatch):
    ctx.config.current.runtime.test_hooks = True
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.judges.implementation = "decisions"
    add_places(ctx)
    add_stickers(ctx, saved("l2-sticker", [LAB]))
    delivery = delivery_in(ctx, LAB)
    ctx.store.batches.put(Batch(id=delivery.trace_id, place_key=LAB, event_ids=[], status="done",
                                opened_at=ctx.now(), closed_at=ctx.now()))
    channel = next(item for item in ctx.config.current.channels.channels if item.id == "sim_wechat")
    sim_url = channel.endpoint.rsplit("/", 1)[0]
    sim = create_sim(config_dir=ctx.config.directory, data_dir=tmp_path / "sim")
    core = FastAPI()
    ctx.console.register(core)
    register_debug(core, ctx)

    step_started = asyncio.Event()
    receipt_started, allow_receipt = asyncio.Event(), asyncio.Event()
    selection_started, allow_selection = asyncio.Event(), asyncio.Event()
    receipt_hook = ctx.behavior.after_message_sent

    async def slow_receipt(view):
        if view.parts == ("text",):
            receipt_started.set()
            await allow_receipt.wait()
        await receipt_hook(view)

    async def slow_selection(*args, **kwargs):
        selection_started.set()
        await allow_selection.wait()
        return "l2-sticker"

    monkeypatch.setattr(ctx.behavior, "after_message_sent", slow_receipt)
    monkeypatch.setattr(ctx.stickers, "choose", slow_selection)
    card = Scenario.model_validate({
        "id": "delayed-sticker", "title": "Delayed sticker", "tags": ["sticker"],
        "steps": [{"kind": "tick", "id": "reply", "wait_settled": False, "timeout_s": 5}],
        "hard_asserts": [
            {"id": "sticker", "type": "sticker_sent", "params": {"expected": True}},
            {"id": "count", "type": "outbox_count", "params": {"exact": 2}},
        ],
    })
    key = "l2:reply"
    async with sim.router.lifespan_context(sim):
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=sim), trust_env=False) as sim_http,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=core), trust_env=False,
                              mounts={sim_url: httpx.ASGITransport(app=sim)}) as http,
        ):
            await ctx.http.aclose()
            ctx.http = sim_http
            driver = Driver(http, "http://core", sim_url, bearer(ctx.config.current.runtime.console_token),
                            {channel.id: channel})
            driver.key_batches[key] = delivery.trace_id

            async def execute(step):
                driver.keys[step.id] = [key]
                step_started.set()
                await receipt_started.wait()
                ctx.store.deliveries.put(delivery.model_copy(update={"status": "finished"}))

            async def deliver_reply():
                await step_started.wait()
                return await send(ctx, delivery, "l2-text", {"type": "text", "text": "正文"})

            monkeypatch.setattr(driver, "execute", execute)
            send_task = asyncio.create_task(deliver_reply())
            play_task = asyncio.create_task(driver.play(card))
            try:
                await asyncio.wait_for(receipt_started.wait(), 1)
                assert [[part["type"] for part in item["content"]] for item in await driver.outbox()] == [["text"]]
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(play_task), .2)
                assert await driver.core(f"debug/traces/{new_id('bat')}/pending-effects") == {"pending": False}
                allow_receipt.set()
                assert (await asyncio.wait_for(send_task, 1))["status"] == "sent"
                await asyncio.wait_for(selection_started.wait(), 1)
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(play_task), .2)
                allow_selection.set()
                _, final = await asyncio.wait_for(play_task, 1)
                for assertion in card.hard_asserts:
                    assert check(assertion, final, driver), (assertion.id, final["outbox"])
            finally:
                allow_receipt.set()
                allow_selection.set()
                for task in (send_task, play_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(send_task, play_task, return_exceptions=True)
                await ctx.stickers.stop_auto()


def test_real_overlay_preserves_profile_inputs_and_replaces_existing_pi_listener(tmp_path):
    from hypo_agent.eval.overlay import write_yaml

    source, run = tmp_path / "source", tmp_path / "run"
    run.mkdir()
    raw = {
        "runtime": {
            "backend": "pi", "prompts_dir": "prompts", "seed_dir": "seed",
            "pi_endpoint": "http://127.0.0.1:22225", "pi_sessions_dir": "live-sessions",
        },
        "judges": {"implementation": "openai_chat", "endpoint": "https://judge.invalid/v1/chat/completions",
                   "model": "demo-model", "api_key_env": "DEMO_JUDGE_KEY"},
        "channels": {"channels": [{"id": "sample", "endpoint": "http://channel.invalid",
                                   "seen_from": "assistant", "self_account": "demo"}]},
    }
    # Production channel tokens are replaced before validation of the shadow.
    write_yaml(source / "hypo-agent.yaml", raw)
    overlay = make_overlay(source, run, 25001, 25002, backend="real", overrides={}, seed_patch={})
    runtime, judges = overlay.snapshot.runtime, overlay.snapshot.judges
    assert runtime.backend == "pi" and runtime.pi_auto_start and runtime.pi_endpoint is None
    assert Path(runtime.pi_socket) == run / "pi" / "host.sock"
    assert Path(runtime.prompts_dir) == source / "prompts" and Path(runtime.seed_dir) == source / "seed"
    assert judges.endpoint == raw["judges"]["endpoint"] and judges.api_key_env == "DEMO_JUDGE_KEY"
    assert overlay.snapshot.channels.channels[0].endpoint == "http://127.0.0.1:25001/sample"
    assert read_yaml(source / "hypo-agent.yaml") == raw


def _write_split_profile(source, *, judges=None, runtime_extra=None):
    from hypo_agent.eval.overlay import write_yaml

    files = {
        "channels": {"channels": [{"id": "wechat", "kind": "real", "endpoint": "http://channel.invalid",
                                   "seen_from": "assistant", "self_account": "demo", "token": "prod-tok"}]},
        "transcribe": {"endpoint": "http://transcribe.invalid"},
        "judges": judges or {
            "implementation": "gemini_decisions",
            "endpoint": "https://generativelanguage.googleapis.com/v1beta/decisions",
            "model": "gemini-decision-2",
            "api_key_env": "GEMINI_API_KEY",
            "categories": {"custom_cat": "自定义分类"},
            "questions": {"custom_q": {"text": "自定义问题", "options": ["是", "否"]}},
        },
        "routing": {},
        "gate": {"vault_read_whitelist": ["secret"], "worker_delegates": ["codex"]},
        "notify": {"important": {"channel_id": "wechat", "place_id": "owner"},
                   "nightly": {"channel_id": "wechat", "place_id": "owner"},
                   "info": {"channel_id": "wechat", "place_id": "owner"},
                   "voice_bypass": {"enabled": True, "endpoint": "http://voice.invalid"}},
        "schedule": {"items": []},
        "capabilities": {"capabilities": [
            {"id": "ext", "title": "外", "description": "外", "input_schema": {}, "output_schema": {},
             "effect": "write", "gate": "ask", "transport": {"type": "http", "endpoint": "http://ext.invalid"}},
        ]},
        "executors": {"machines": [{"machine": "worker", "transport": "ssh"}], "vault_provider": "passbridge"},
        "runtime": {
            "backend": "pi",
            "console_token": "prod-console",
            "prompts_dir": "prompts",
            "seed_dir": "seed",
            "modules_path": "architecture/modules.yaml",
            "models": {"director": "agy-acp/gemini-helium-medium", "chat": "agy-acp/gemini-helium-low"},
            "pi_agy_binary": str(source / "bin" / "agy-bot"),
            "acp_providers": [{"prefix": "codex", "binary": "/usr/bin/codex"}],
            "pi_office_commands_file": str(source / "office.json"),
            **(runtime_extra or {}),
        },
    }
    for name, data in files.items():
        write_yaml(source / f"{name}.yaml", data)


def test_split_profile_overlay_preserves_judges_and_blocks_agy_acp_by_default(tmp_path):
    source, run = tmp_path / "source", tmp_path / "run"
    run.mkdir()
    _write_split_profile(source)

    with pytest.raises(EgressSealError, match="Worker / ACP"):
        make_overlay(source, run, 25001, 25002, backend="real", overrides={}, seed_patch={}, allow_agy_acp=False)


def test_split_profile_overlay_with_allow_agy_acp_still_seals_all_other_outlets(tmp_path):
    from hypo_agent.config.runtime import ACPProvider

    source, run = tmp_path / "source", tmp_path / "run"
    run.mkdir()
    _write_split_profile(source)
    overlay = make_overlay(source, run, 25001, 25002, backend="real", overrides={}, seed_patch={
        "places": [{"place_key": "$assistant_channel:l2-group", "title": "群", "kind": "group"}],
    }, allow_agy_acp=True)
    snap = overlay.snapshot
    assert snap.judges.implementation == "gemini_decisions"
    assert snap.judges.model == "gemini-decision-2"
    assert snap.judges.endpoint == "https://generativelanguage.googleapis.com/v1beta/decisions"
    assert snap.judges.api_key_env == "GEMINI_API_KEY"
    assert list(snap.judges.categories) == ["custom_cat"]
    assert list(snap.judges.questions) == ["custom_q"]
    assert snap.runtime.pi_agy_binary == str(source / "bin" / "agy-bot")
    assert snap.runtime.acp_providers == []
    assert snap.runtime.pi_office_commands_file is None
    assert snap.executors.machines == [] and snap.executors.vault_provider == "none"
    assert snap.capabilities.capabilities == []
    assert snap.transcribe.endpoint is None
    assert snap.notify.voice_bypass is None
    assert not snap.features.comms
    assert snap.channels.channels[0].kind == "simulated"
    assert snap.channels.channels[0].endpoint == "http://127.0.0.1:25001/wechat"
    assert "wechat:l2-group" in (run / "seed" / "l2-seed-patch.yaml").read_text(encoding="utf-8")

    # Even with allow_agy_acp=True, acp_providers / machines / office commands remain blocked.
    for mutator in (
        lambda s: s.runtime.acp_providers.append(ACPProvider(prefix="codex", binary="/usr/bin/codex")),
        lambda s: s.executors.machines.append(Machine(machine="worker", transport="ssh")),
        lambda s: setattr(s.executors, "vault_provider", "passbridge"),
        lambda s: setattr(s.runtime, "pi_office_commands_file", "/tmp/office.json"),
        lambda s: setattr(s.channels.channels[0], "kind", "real"),
    ):
        cloned = snap.model_copy(deep=True)
        mutator(cloned)
        with pytest.raises(EgressSealError):
            assert_l2_egress_sealed(cloned, 25001, run, allow_agy_acp=True)


def test_egress_seal_blocks_agy_acp_models_when_flag_disabled(overlay, tmp_path):
    cloned = overlay.snapshot.model_copy(deep=True)
    cloned.runtime.models = {"director": "agy-acp/gemini-helium-medium"}
    with pytest.raises(EgressSealError, match="Worker / ACP"):
        assert_l2_egress_sealed(cloned, 25001, tmp_path, allow_agy_acp=False)
    assert_l2_egress_sealed(cloned, 25001, tmp_path, allow_agy_acp=True)


def test_split_profile_missing_seed_dir_falls_back_to_builtin_grad_student_seed(tmp_path):
    source, run = tmp_path / "source", tmp_path / "run"
    run.mkdir()
    _write_split_profile(source, runtime_extra={"seed_dir": str(tmp_path / "nonexistent-seed")})
    overlay = make_overlay(source, run, 25001, 25002, backend="real", overrides={}, seed_patch={
        "places": [{"place_key": "$assistant_channel:l2-group", "title": "群", "kind": "group"}],
    }, allow_agy_acp=True)
    assert (run / "seed" / "persons.yaml").is_file()
    assert "is_owner: true" in (run / "seed" / "persons.yaml").read_text(encoding="utf-8")
    assert Path(overlay.snapshot.runtime.seed_dir) == run / "seed"


def test_l2_overlay_seals_proactive_schedule_db_env_and_binds_fallback_owner(tmp_path):
    from hypo_agent.eval.runner import PRIVATE_HOST_ENV, bindings_for

    assert "HYPO_AGENT_DB_PATH" in PRIVATE_HOST_ENV
    source, run = tmp_path / "source", tmp_path / "run"
    run.mkdir()
    _write_split_profile(source, runtime_extra={"seed_dir": str(tmp_path / "nonexistent-seed")})
    # Write proactive + schedule configs pointing to host paths.
    (source / "proactive.yaml").write_text(
        "pulse:\n  enabled: true\n  state_db_path: ~/.local/share/hypo-agent/proactive_state.db\n"
        "idle_scheduler:\n  enabled: true\n  state_db_path: ~/.local/share/hypo-agent/proactive_state.db\n",
        encoding="utf-8",
    )
    (source / "schedule.yaml").write_text(
        'items:\n  - id: leak\n    cron: "0 9 * * *"\n    to: owner\n',
        encoding="utf-8",
    )
    overlay = make_overlay(
        source, run, 25001, 25002, backend="real", overrides={}, seed_patch={},
        allow_agy_acp=True, user_bindings={"$owner": "custom-owner-wx"},
    )
    snap = overlay.snapshot
    assert snap.schedule.items == []
    assert not snap.proactive.pulse.enabled
    assert not snap.proactive.idle_scheduler.enabled
    assert Path(snap.proactive.pulse.state_db_path).resolve().is_relative_to(run.resolve())
    assert bindings_for(snap)["$owner"] == "custom-owner-wx"

    # Seal must reject enabled proactive tasks, host state_db_path, and non-empty schedule.
    for mutator, match in (
        (lambda s: setattr(s.proactive.pulse, "enabled", True), "主动任务"),
        (lambda s: setattr(s.proactive.pulse, "state_db_path", "~/.local/share/hypo-agent/proactive_state.db"), "主动任务状态库"),
        (lambda s: s.schedule.items.append(read_yaml(source / "schedule.yaml")["items"][0]), "定时任务"),
    ):
        from hypo_agent.config.runtime import Schedule
        cloned = snap.model_copy(deep=True)
        if match == "定时任务":
            cloned.schedule.items.append(Schedule(id="leak", cron="0 9 * * *", to="owner"))
        else:
            mutator(cloned)
        with pytest.raises(EgressSealError, match=match):
            assert_l2_egress_sealed(cloned, 25001, run, allow_agy_acp=True)
