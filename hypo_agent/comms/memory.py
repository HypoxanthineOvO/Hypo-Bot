"""外部 Agent 可读的全局记忆检索（只读并按隐私规则过滤）。"""
from datetime import datetime, timedelta
import json
from typing import get_args

from hypo_agent.archive.policy import labels_for
from hypo_agent.core.labels import registered_rule
from hypo_agent.issues.service import IssueService
from hypo_agent.knowledge import all_entries as knowledge_entries, entry_freshness, get as get_knowledge
from hypo_agent.core.owner_state import owner_state_record
from hypo_agent.schema import AgentError, Freshness, IssueListArgs
from hypo_agent.shared.text_budget import fit_text

from .models import MemoryKind, MemoryReadResponse, MemorySearchItem, MemorySearchResponse
from .store import safe

VALID_KINDS = tuple(get_args(MemoryKind))
BLOCKED_INFO_CLASSES = frozenset({"private", "secret", "password", "credential"})
TEMPORAL_KINDS = frozenset({"object", "quote", "knowledge"})


TITLE_CHARS = 1000
SNIPPET_CHARS = 4000


def _clip(text: str, limit: int, item_id: str = "") -> str:
    clean = " ".join((text or "").split())
    return fit_text(clean, limit, how=f"memory.read(id={item_id})" if item_id else "memory.read")


def _label_names(labels) -> list[str]:
    return [label.info_class for label in labels]


def _is_blocked(ctx, labels) -> bool:
    for label in labels:
        info_class = label.info_class.casefold()
        if info_class in BLOCKED_INFO_CLASSES:
            return True
        rule = registered_rule(ctx.store, label)
        if rule and rule.never:
            return True
    return False


def _parse_kinds(kinds: list[str] | str | None) -> tuple[MemoryKind, ...]:
    if kinds is None or kinds == "":
        return VALID_KINDS
    raw = [part.strip() for part in (kinds.split(",") if isinstance(kinds, str) else kinds) if part.strip()]
    if not raw:
        return VALID_KINDS
    invalid = [item for item in raw if item not in VALID_KINDS]
    if invalid:
        raise AgentError("invalid_request", f"不支持的记忆类别：{', '.join(invalid)}")
    return tuple(dict.fromkeys(raw))


def _owner_state_record(ctx) -> tuple[dict, bool] | None:
    state = owner_state_record(ctx)
    if not isinstance(state, dict):
        return None
    stale = True
    raw_updated = state.get("updated_at")
    if isinstance(raw_updated, str):
        try:
            age = ctx.now() - datetime.fromisoformat(raw_updated)
            stale = not (timedelta() <= age < timedelta(hours=4))
        except (TypeError, ValueError):
            stale = True
    return safe({**state, "stale": stale}), stale


def _iter_kind(ctx, kind: MemoryKind, *, item_id=None):
    if kind == "object":
        for obj in ([ctx.store.objects.get(item_id)] if item_id else ctx.store.objects.list(limit=None)):
            if obj is None:
                continue
            labels = labels_for(ctx, "object", obj)
            yield obj.id, obj.title, obj.body, labels, obj.updated_at.isoformat(), obj
    elif kind == "person":
        for person in ctx.store.persons.list(limit=None):
            labels = labels_for(ctx, "person", person)
            profile_bits = []
            if person.profile:
                profile_bits = [
                    part for part in (
                        person.profile.relationship,
                        person.profile.role,
                        *person.profile.aliases,
                    ) if part
                ]
            snippet = "；".join(part for part in (person.note, " / ".join(profile_bits)) if part) or "联系人档案"
            yield person.id, person.name, snippet, labels, None, person
    elif kind == "guide":
        for guide in ctx.store.guides.list():
            labels = labels_for(ctx, "guide", guide)
            title = guide.title or guide.applies_to
            snippet = guide.summary or guide.body
            yield guide.id, title, snippet, labels, guide.confirmed_at.isoformat(), guide
    elif kind == "quote":
        for quote in ([ctx.store.quotes.get(item_id)] if item_id else ctx.store.quotes.list(limit=None)):
            if quote is None:
                continue
            labels = labels_for(ctx, "quote", quote)
            yield quote.id, f"{quote.speaker} 原话", quote.text, labels, quote.at.isoformat(), quote
    elif kind == "knowledge":
        for entry in ([get_knowledge(ctx, item_id)] if item_id else knowledge_entries(ctx)):
            if entry is None or entry.status == "rejected":
                continue
            quotes = "；".join(ev.quote for ev in entry.evidence if ev.quote)
            snippet = f"[{entry.category}/{entry.status}] {entry.place_title or entry.place_key}：{quotes}".strip("：")
            yield entry.id, entry.title, snippet, [], entry.updated_at.isoformat(), entry
    elif kind == "owner_state":
        loaded = _owner_state_record(ctx)
        if loaded is not None:
            state, stale = loaded
            mode = str(state.get("mode") or "unknown")
            focus = str(state.get("focus") or "")
            updated_at = state.get("updated_at") if isinstance(state.get("updated_at"), str) else None
            suffix = "（已过期）" if stale else ""
            yield "current", f"主人状态：{mode}{suffix}", focus, [], updated_at, state
    elif kind == "issue" and ctx.config.current.features.issues:
        issues = IssueService(ctx)
        records = list(reversed(issues.store.load().records))
        for item in records:
            snippet = f"[{item.level}/{item.status}] {item.description}"
            yield item.id, f"#{item.seq} {item.title}", snippet, [], item.updated_at.isoformat(), item


def _visible_link(ctx, kind, identifier):
    if kind == "knowledge":
        target = get_knowledge(ctx, identifier)
        return target is not None and target.status != "rejected"
    repo = ctx.store.quotes if kind == "quote" else ctx.store.objects
    target = repo.get(identifier)
    return target is not None and not _is_blocked(ctx, labels_for(ctx, kind, target))


def _memory_data(ctx, kind, record, now, *, searching):
    if kind == "owner_state":
        return None if searching and record["stale"] else record
    if kind not in TEMPORAL_KINDS:
        return record.model_dump(mode="json")
    previous, following = ctx.archive.lifecycle_links(kind, record)
    freshness = (entry_freshness(ctx, record, now) if kind == "knowledge" else
                 ctx.archive.freshness(kind, record, now, superseded=bool(following)))
    if searching and freshness["stale"]:
        return None
    links = {key: target for key, target in (("supersedes", previous), ("superseded_by", following))
             if target and _visible_link(ctx, kind, target)}
    data = record.model_dump(mode="json", exclude={"superseded_by"})
    return {**data, **links, "freshness": Freshness.model_validate(freshness).model_dump(mode="json")}


def search_memory(ctx, *, query: str = "", kinds: list[str] | str | None = None, limit: int = 20) -> MemorySearchResponse:
    selected_kinds = _parse_kinds(kinds)
    terms = [term for term in (query or "").casefold().split() if term]
    items: list[MemorySearchItem] = []
    now = ctx.now()
    for kind in selected_kinds:
        for item_id, title, snippet, labels, updated_at, record in _iter_kind(ctx, kind):
            if _is_blocked(ctx, labels):
                continue
            data = _memory_data(ctx, kind, record, now, searching=True)
            if data is None:
                continue
            title, snippet = safe(title), safe(snippet)
            if terms:
                haystack = json.dumps({"title": title, "snippet": snippet, "data": safe(data)}, ensure_ascii=False).casefold()
                if not all(term in haystack for term in terms):
                    continue
            items.append(MemorySearchItem(
                kind=kind,
                id=item_id,
                title=_clip(title, TITLE_CHARS, item_id),
                snippet=_clip(snippet, SNIPPET_CHARS, item_id),
                labels=_label_names(labels),
                updated_at=updated_at,
            ))
    return MemorySearchResponse(items=items[:limit], total=len(items))


def read_memory(ctx, kind: str, item_id: str) -> MemoryReadResponse:
    selected_kind = _parse_kinds([kind])[0]
    for current_id, title, _, labels, _, record in _iter_kind(ctx, selected_kind, item_id=item_id):
        if current_id == item_id:
            if _is_blocked(ctx, labels):
                raise AgentError("forbidden", "该记忆条目属于受限隐私类别")
            data = _memory_data(ctx, selected_kind, record, ctx.now(), searching=False)
            return MemoryReadResponse(
                kind=selected_kind, id=current_id, title=safe(title),
                data=safe(data), labels=_label_names(labels),
            )
    raise AgentError("not_found", "未找到该记忆条目")
