"""Dispatch plugin hooks with independent fault isolation and traceable decisions."""
import asyncio
import logging
from time import monotonic
from uuid import uuid4

from pydantic import TypeAdapter

from .models import Fragment, RouteVote

log = logging.getLogger("hypo_agent.behavior.audit")
log.setLevel(logging.INFO)
fragments = TypeAdapter(tuple[Fragment, ...])


class BehaviorHost:
    def __init__(self, audit, settings, plugins=(), *, timeout_s=.08):
        self.audit = audit
        self.settings = settings
        self.plugins = tuple(sorted(plugins, key=lambda item: (-item.spec.priority, item.spec.id)))
        self.timeout_s = timeout_s
        if len({plugin.spec.id for plugin in self.plugins}) != len(self.plugins):
            raise ValueError("duplicate behavior plugin")

    def effect(self, plugin_id, hook, meta, decision, reason):
        self._audit(plugin_id, "1", hook, meta.model_copy(update={"invocation_id": uuid4().hex}),
                    decision, reason, 0)

    def _audit(self, plugin, version, hook, meta, decision, reason, elapsed, *, exemptions=()):
        detail = {"invocation_id": meta.invocation_id, "plugin": plugin, "plugin_version": version,
                  "hook": hook, "decision": decision, "reason_code": reason,
                  "duration_ms": round(elapsed * 1000, 2), "exempt_reasons": list(exemptions)}
        failed = decision == "fault"
        try:
            self.audit(meta, detail, failed)
        except Exception:
            log.error("invocation_id=%s plugin=%s hook=%s journal_write_failed",
                      meta.invocation_id, plugin, hook)
        log.log(logging.WARNING if failed else logging.INFO,
                "invocation_id=%s trace=%s plugin=%s hook=%s decision=%s reason=%s",
                meta.invocation_id, meta.trace_id, plugin, hook, decision, reason)

    async def _call(self, hook, view, interpret):
        results = []
        for plugin in self.plugins:
            spec = plugin.spec
            if hook not in spec.hooks:
                continue
            meta = view.meta.model_copy(update={"invocation_id": uuid4().hex})
            payload = view.model_copy(update={"meta": meta})
            start = monotonic()
            exemptions = getattr(view, "exempt_reasons", ())
            try:
                settings = self.settings(spec.id, meta.config_version)
                if settings is None:
                    continue
                async with asyncio.timeout(self.timeout_s):
                    value = await getattr(plugin, hook)(payload, settings)
                decision, reason, result = interpret(value)
            except TimeoutError:
                decision, reason, result = "fault", "timeout", None
            except Exception as exc:
                decision, reason, result = "fault", type(exc).__name__, None
            self._audit(spec.id, spec.version, hook, meta, decision, reason, monotonic() - start,
                        exemptions=exemptions)
            if result is not None:
                results.append(result)
        return results

    async def on_message_received(self, view):
        await self._call("on_message_received", view, self._observe)

    async def after_message_sent(self, view):
        await self._call("after_message_sent", view, self._observe)

    @staticmethod
    def _observe(value):
        if value is not None:
            raise ValueError("observation hooks do not return a value")
        return "observe", "observed", None

    async def before_route_dispatch(self, view):
        def interpret(value):
            vote = RouteVote.model_validate(value)
            if view.exempt_reasons and vote.kind == "suppress":
                return "abstain", "protected_route", None
            if vote.kind == "offer_reply" and not view.eligible_optional_reply:
                return "abstain", "offer_ineligible", None
            if vote.kind == "suppress" and view.action in ("hold", "confirmation"):
                return "abstain", "protected_route", None
            return vote.kind, vote.reason_code or "no_change", vote

        votes = await self._call("before_route_dispatch", view, interpret)
        return next((vote for vote in votes if vote.kind == "suppress"),
                    next((vote for vote in votes if vote.kind == "offer_reply"), RouteVote()))

    async def before_context_render(self, view):
        def interpret(value):
            result = fragments.validate_python(value)
            return "fragment" if result else "abstain", "context", result

        groups = await self._call("before_context_render", view, interpret)
        result, remaining = {}, view.remaining_chars
        for group in groups:
            for part in group:
                size = len(part.key) + len(str(part.value))
                if part.key not in result and size <= remaining:
                    result[part.key] = part.value
                    remaining -= size
        return result
