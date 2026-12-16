import asyncio
from dataclasses import dataclass
import logging
from time import perf_counter
from hypo_agent.fakes import FakeJudge
from hypo_agent.schema import AgentError
from .chat_fallback import ChatFallbackJudge
from .decisions import Decisions
from .protocol import question_options, questions_for, validate_results
from .recovery import Recovery
from .display import prepare_inputs
from .journal import TITLES, success_detail, failure_detail
from .constants import UNRELATED_URGENT
from .actions import ACTION_IDS, configured_questions


log = logging.getLogger("hypo_agent.judge")
SERVICE_ERRORS = {"unavailable", "timeout", "rate_limited", "unauthorized", "forbidden"}
MIN_COOLDOWN_S = 5
MAX_COOLDOWN_S = 300
DEGRADED_ALERT_COOLDOWN_S = 6 * 3600
DEGRADED_LONG_RETRY_S = 600
DEGRADED_FAILURE_THRESHOLD = 3
DEGRADED_ALERT_META_KEY = "judge:primary_degraded_notified_at"


@dataclass
class _RouteCircuit:
    available: bool = True
    consecutive_failures: int = 0
    circuit_open_until: float = 0.0
    generation: int = 0
    probe_in_flight: bool = False


def module_for(question):
    return "B3" if question == "owner_node" else "B2" if question in (
        "matter", "about_owner", "needs_action", "urgent", "mention_intent", "chime_in") else "E1"


class Judge(Recovery):
    def __init__(self, ctx):
        self.ctx = ctx
        self.fakes = {}
        self.decisions = Decisions(ctx.http, ctx.http_for)
        self.chat_fallback = ChatFallbackJudge(ctx.http, ctx.http_for, direct_http=getattr(ctx, "loopback_http", None))
        self._available = self._fake_available = True
        self.circuits: dict[str, _RouteCircuit] = {"primary": _RouteCircuit()}
        self.recovery_tasks = set()
        self.alert_task = None
        self.recovery_slots = asyncio.Semaphore(4)

    def _circuit(self, key: str = "primary") -> _RouteCircuit:
        circuit = self.circuits.get(key)
        if circuit is None:
            circuit = _RouteCircuit()
            self.circuits[key] = circuit
        return circuit

    @property
    def available(self):
        return self._fake_available if self.ctx.config.current.judges.implementation == "fake" else self._available

    def set_available(self, available):
        self._fake_available = available
        for fake in self.fakes.values():
            fake.set_available(available)
        if available:
            self.signal_recovery()

    async def judge(self, question_id, inputs):
        return (await self.judge_many([question_id], inputs))[question_id]

    @staticmethod
    def _route_key(index: int, route) -> str:
        return f"fallback:{index}:{route.name or route.implementation}:{route.model}"

    def _routes(self, cfg):
        fallbacks = getattr(cfg, "fallbacks", ()) or ()
        return [("primary", None), *((self._route_key(idx, fb), fb) for idx, fb in enumerate(fallbacks))]

    def _any_route_available(self, cfg) -> bool:
        return any(self._circuit(key).available for key, _ in self._routes(cfg))

    def _route_cooldown(self, key: str = "primary") -> float:
        circuit = self._circuit(key)
        remaining = circuit.circuit_open_until - self.ctx.now().timestamp()
        cooldown = max(remaining, MIN_COOLDOWN_S if circuit.probe_in_flight else 0)
        return cooldown if cooldown > 0 else 0

    def cooldown_remaining(self, cfg=None):
        target_cfg = cfg if cfg is not None else self.ctx.config.current.judges
        cooldowns = [self._route_cooldown(key) for key, _ in self._routes(target_cfg)]
        if any(cd == 0 for cd in cooldowns):
            return 0
        return min(cooldowns) if cooldowns else 0

    def _record_route_outcome(self, key: str, generation: int, error=None) -> bool:
        circuit = self._circuit(key)
        # 熔断前已发出的请求可能晚于探针返回，避免旧结果覆盖新状态。
        if generation != circuit.generation:
            return False
        if error is not None:
            circuit.generation += 1
            circuit.consecutive_failures += 1
            delay = min(MAX_COOLDOWN_S, MIN_COOLDOWN_S * 2 ** min(circuit.consecutive_failures - 1, 6))
            circuit.circuit_open_until = self.ctx.now().timestamp() + max(delay, error.retry_after_s or 0)
            circuit.available = False
        else:
            circuit.consecutive_failures = 0
            circuit.circuit_open_until = 0
            circuit.available = True
        return True

    def _maybe_alert_primary_degraded(self, cfg, error, circuit):
        cooldown = max(0.0, circuit.circuit_open_until - self.ctx.now().timestamp())
        log.warning(
            "primary judge route degraded: model=%s code=%s failures=%d cooldown_s=%.0f retry_after_s=%s",
            cfg.model, error.code, circuit.consecutive_failures, cooldown, error.retry_after_s,
        )
        should_alert = (
            cooldown >= DEGRADED_LONG_RETRY_S
            or (error.code in ("unauthorized", "forbidden", "rate_limited")
                and circuit.consecutive_failures >= DEGRADED_FAILURE_THRESHOLD)
        )
        if not should_alert or (self.alert_task and not self.alert_task.done()):
            return
        gate = getattr(self.ctx, "gate", None)
        notify = getattr(gate, "notify_owner", None)
        if not notify:
            return
        now_ts = self.ctx.now().timestamp()
        row = self.ctx.store.db.execute(
            "SELECT value FROM meta WHERE key=?", (DEGRADED_ALERT_META_KEY,)
        ).fetchone()
        if row:
            try:
                if now_ts - float(row[0]) < DEGRADED_ALERT_COOLDOWN_S:
                    return
            except ValueError:
                pass
        mins = max(1, round(cooldown / 60))
        text = (
            f"主判断器（{cfg.model}）已触发降级，当前改走备用模型：原因 {error.code}"
            f"（熔断约 {mins} 分钟，连续失败 {circuit.consecutive_failures} 次），请核对 API 额度或密钥。"
        )
        self.alert_task = asyncio.create_task(self._send_degraded_alert(notify, text))

    async def _send_degraded_alert(self, notify, text):
        try:
            receipt = await notify("info", text, trace_id="system")
            if receipt.status == "sent":
                with self.ctx.store.transaction():
                    self.ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
                                              (DEGRADED_ALERT_META_KEY, str(self.ctx.now().timestamp())))
            else:
                log.warning("primary judge alert unconfirmed: status=%s", receipt.status)
        except Exception:
            log.warning("failed to send primary judge degraded alert", exc_info=True)

    async def stop(self):
        if self.alert_task:
            self.alert_task.cancel()
            await asyncio.gather(self.alert_task, return_exceptions=True)
            self.alert_task = None
        await super().stop()

    async def _call_route(self, route, ids, inputs, cfg):
        target = route or cfg
        if target.implementation == "gemini_decisions":
            if route is None:
                return await self.decisions.judge_many(ids, inputs, cfg, gemini=True)
            return await self.decisions.judge_many(ids, inputs, cfg, route=route, gemini=True)
        if target.implementation == "decisions":
            if route is None:
                return await self.decisions.judge_many(ids, inputs, cfg)
            return await self.decisions.judge_many(ids, inputs, cfg, route=route)
        return await self.chat_fallback.judge_many(ids, inputs, cfg, route=target)

    async def judge_auxiliary(self, questions, inputs, *, decisions_route=None, gemini=False):
        """Use the selected Judge with trusted definitions supplied by a feature."""
        cfg = self.ctx.config.current.judges
        cfg = cfg.model_copy(update={"questions": {**questions, **cfg.questions}})
        ids = list(questions)
        if decisions_route is not None:
            answers = await self.decisions.judge_many(ids, inputs, cfg, route=decisions_route, gemini=gemini)
            return validate_results(ids, answers, inputs, cfg)
        return await self._decide(ids, inputs, cfg)

    async def _decide(self, ids, inputs, cfg):
        routes = self._routes(cfg)
        last_error = None
        min_cooldown = None
        for key, route in routes:
            cooldown = self._route_cooldown(key)
            if cooldown > 0:
                min_cooldown = cooldown if min_cooldown is None else min(min_cooldown, cooldown)
                continue
            circuit = self._circuit(key)
            probe = not circuit.available
            generation = circuit.generation
            if probe:
                circuit.probe_in_flight = True
            try:
                try:
                    results = await self._call_route(route, ids, inputs, cfg)
                    validate_results(ids, results, inputs, cfg)
                except AgentError as exc:
                    failover_codes = SERVICE_ERRORS | {"unauthorized", "forbidden"}
                    if route is not None:
                        failover_codes = failover_codes | {"invalid_request"}
                    if exc.error.code in failover_codes:
                        recorded = self._record_route_outcome(key, generation, exc.error)
                        if recorded and key == "primary" and len(routes) > 1:
                            self._maybe_alert_primary_degraded(cfg, exc.error, circuit)
                        last_error = exc
                        continue
                    if self._record_route_outcome(key, generation):
                        if self._any_route_available(cfg):
                            self.service_availability(True, cfg.implementation)
                    raise
                if self._record_route_outcome(key, generation):
                    if self._any_route_available(cfg):
                        self.service_availability(True, cfg.implementation)
                return results
            finally:
                if probe:
                    circuit.probe_in_flight = False

        if not self._any_route_available(cfg):
            self.service_availability(False, cfg.implementation)
        if len(routes) == 1 and last_error is not None:
            raise last_error
        earliest = self.cooldown_remaining(cfg)
        if last_error is not None:
            err = AgentError("unavailable", "所有判断器路由当前均不可用", True)
            err.error.retry_after_s = earliest
            raise err
        err = AgentError("unavailable", "判断器熔断冷却中", True)
        err.error.retry_after_s = earliest or min_cooldown or MIN_COOLDOWN_S
        raise err

    async def judge_many(self, question_ids, inputs):
        ids = list(dict.fromkeys(question_ids))
        if not ids:
            return {}
        version = inputs.get("_config_version") or self.ctx.config.version
        snapshot = self.ctx.config.at(version)
        cfg = configured_questions(snapshot.judges)
        if cfg.implementation != "fake" and (remaining := self.cooldown_remaining(cfg)):
            # 在准备输入和写日志之前拦截冷却期请求。
            error = AgentError("unavailable", "判断器熔断冷却中", True)
            error.error.retry_after_s = remaining
            raise error
        trace = inputs.get("_trace_id", "system")
        started_at, started = self.ctx.now(), perf_counter()
        attempted = False
        try:
            inputs = prepare_inputs(self.ctx, ids, inputs, snapshot)
            questions = questions_for(ids, inputs, cfg)
            attempted = True
            if cfg.implementation == "fake":
                if cfg.fixture not in self.fakes:
                    self.fakes[cfg.fixture] = FakeJudge(cfg.fixture)
                    self.fakes[cfg.fixture].set_available(self._fake_available)
                options = {q["name"]: question_options(q) for q in questions}
                results = await self.fakes[cfg.fixture].judge_many(ids, {**inputs, "_options": options})
                validate_results(ids, results, inputs, cfg)
            else:
                results = await self._decide(ids, inputs, cfg)
        except AgentError as exc:
            if not inputs.get("_silent_failure", False):
                elapsed = (perf_counter() - started) * 1000
                with self.ctx.store.transaction():
                    logged = (id for id in ids if not cfg.action_judging or id not in ACTION_IDS)
                    for index, id in enumerate(logged):
                        detail = failure_detail(id, cfg, inputs, exc.error, elapsed, attempted, shared=index > 0)
                        self.write_judgement(id, "这次判断请求没有完成", detail, trace, version,
                                             started_at, elapsed, outcome="failed")
            raise
        elapsed = (perf_counter() - started) * 1000
        with self.ctx.store.transaction():
            shared = False
            for id in ids:
                results[id].latency_ms = elapsed
                if cfg.action_judging and id in ACTION_IDS:
                    continue
                ignored = (cfg.apply_question_rules and id == "urgent" and "about_owner" in results
                           and results["about_owner"].choice in ("否", "no"))
                self.log_result(id, results[id], cfg, trace, version, inputs, started_at,
                                ignored=ignored, shared=shared)
                shared = True
        return results

    def log_result(self, id, result, cfg, trace, version, inputs, started_at, *, ignored=False, shared=False):
        detail = success_detail(id, result, cfg, inputs, shared=shared)
        self.write_judgement(id, UNRELATED_URGENT if ignored else TITLES.get(id, "判断结果"), detail, trace, version, started_at,
                             result.latency_ms, confidence=result.confidence, outcome="skipped" if ignored else "ok")

    def write_judgement(self, id, title, detail, trace, version, started_at, elapsed, **kwargs):
        entry = self.ctx.entry(trace, module_for(id), "judge", title, duration_ms=elapsed,
            config_version=version, detail=detail.model_dump(mode="json"), **kwargs)
        entry.at = started_at
        self.ctx.store.journal.put(entry)


def build(ctx):
    return Judge(ctx)
