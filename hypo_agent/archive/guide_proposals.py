"""版本化保存判断方式并记录派送回执。"""
import hashlib
import json
from pydantic import ValidationError
from hypo_agent.schema import AgentError, ArchiveWriteResult, Delivery, Guide, guide_scopes, new_id
from hypo_agent.shared.provenance import _direct_identify
from hypo_agent.schema.guide_parameters import merge_guide_parameters
from .details import write_detail
from .guidance import distributable, guide_update_facts, node_scope_ids


def meta_get(ctx, key):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def meta_put(ctx, key, value):
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
                         (key, json.dumps(value, ensure_ascii=False)))


def check_owner_sources(ctx, refs):
    words = []
    for ref in refs:
        quote = ctx.store.quotes.get(ref) if ref.startswith("qt_") else None
        event = ctx.store.events.get(ref) if ref.startswith("evt_") else None
        if quote and quote.speaker == ctx.owner().id:
            words.append(quote.text)
        elif event and event.kind == "message" and _direct_identify(ctx, event, fast=True)[1]:
            words.extend(c.text for c in event.content if c.text)
        else:
            raise AgentError("invalid_request", "判断方式的来源必须是已保存的本人原话")
    if not words or not any(text.strip() for text in words):
        raise AgentError("invalid_request", "判断方式的来源缺少本人原话正文")


def apply_guide(ctx, guide, old, *, trace_id, node_id, effect_id, ask_id=None):
    refs = {"node_id": node_id}
    if ask_id:
        refs["ask_id"] = ask_id
    ctx.store.guides.put(guide, ctx.entry(trace_id, "F4", "archive_write", "判断方式已更新",
        refs=refs, detail=write_detail("guide", guide, guide.source_refs,
                                      before_version=old.version if old else 0)))
    notes = []
    if not distributable(ctx, guide):
        return notes
    scopes = guide_scopes(guide)
    for node in ctx.store.nodes.list(state="active", limit=None):
        if not node.session_ref or not ("global" in scopes or any(
                f"node:{item}" in scopes for item in node_scope_ids(ctx.store, node))):
            continue
        digest = hashlib.sha256(f"{effect_id}:{node.id}".encode()).hexdigest()
        note = Delivery(id="dlv_guide_" + digest, trace_id=trace_id,
                        node_id=node.id, events=[], expect="note", status="queued",
                        facts=guide_update_facts(guide, max_chars=ctx.config.current.runtime.delivery_facts_max_chars))
        ctx.store.deliveries.put(note)
        notes.append(note.id)
    return notes


async def enqueue_guide_notes(ctx, key):
    resolution = meta_get(ctx, key)
    if not resolution:
        return
    for note_id in resolution["notes"]:
        if note_id not in resolution["enqueued"]:
            await ctx.runtime.deliver(ctx.store.deliveries.require(note_id))
            resolution["enqueued"].append(note_id)
            meta_put(ctx, key, resolution)


def write_guide(ctx, args, node, trace_id, ask_id):
    fingerprint = hashlib.sha256(json.dumps([node.id, trace_id, args.model_dump()],
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    receipt_key = "guide_request:" + ask_id
    receipt = meta_get(ctx, receipt_key)
    if receipt:
        if receipt["fingerprint"] != fingerprint:
            raise AgentError("duplicate", "同一请示编号的判断方式提议不一致")
        resolution = meta_get(ctx, "guide_resolution:" + ask_id)
        if resolution:
            if resolution["status"] == "stale":
                raise AgentError("duplicate", "这条判断方式在此期间已被改过，这次修改没有生效")
            if resolution["status"] == "rejected":
                raise AgentError("forbidden", "这次修改没有被同意，没有生效")
            return ArchiveWriteResult(id=receipt["result"]["id"], version=resolution["version"],
                                      status="applied", ask_id=ask_id)
        return ArchiveWriteResult(**receipt["result"])
    check_owner_sources(ctx, args.source_refs)
    if ctx.store.asks.get(ask_id):
        raise AgentError("duplicate", "这个请示编号已经用于其他事项")
    data = dict(args.data)
    if args.scopes is not None:
        if data.get("scopes") is not None and data["scopes"] != args.scopes:
            raise AgentError("invalid_request", "scopes 与 data.scopes 不一致")
        data["scopes"] = args.scopes
    if data.get("scopes") is None:
        data.pop("scopes", None)
    infer_applies_to = "scopes" in data and "applies_to" not in data
    old = ctx.store.guides.require(data["id"]) if data.get("id") else None
    if old is None and node.kind == "director" and not data.get("scopes") and "applies_to" not in data:
        raise AgentError("invalid_request", "新建判断方式须明确指定适用范围")
    replace_scopes = old is not None and "applies_to" in data and "scopes" not in data
    if "parameters" in data:
        data["parameters"] = merge_guide_parameters(old.parameters if old else None, data["parameters"])
    data = {**(old.model_dump() if old else {}), **data}
    if node.kind == "manager":
        data.setdefault("applies_to", node.id)
    data.update(id=old.id if old else new_id("obj"), source_refs=args.source_refs,
                confirmed_at=ctx.now(), version=old.version + 1 if old else 1)
    try:
        guide = Guide.model_validate(data)
    except ValidationError:
        raise AgentError("invalid_request", "判断方式的标题、正文或适用范围格式不正确") from None
    if infer_applies_to and guide.scopes:
        guide.applies_to = guide.scopes[0]
    legacy_scope, = guide_scopes(guide.model_copy(update={"scopes": []}))
    if replace_scopes:
        guide.scopes = [legacy_scope]
    scopes = guide_scopes(guide)
    own_scope = (f"node:{node.id}",)
    if node.kind == "manager" and (scopes != own_scope or (legacy_scope,) != own_scope
                                    or (old and guide_scopes(old) != own_scope)):
        raise AgentError("forbidden", "部门经理只能保存适用于自己节点的判断方式，请由主任更新其他范围")
    for scope in {*scopes, legacy_scope}:
        if scope == "global":
            continue
        layer, _, target = scope.partition(":")
        if not target or layer not in {"node", "place", "tag", "person"}:
            raise AgentError("invalid_request", "判断方式的适用范围格式不正确")
        if layer == "node" and not ctx.store.nodes.get(target):
            raise AgentError("invalid_request", "判断方式需要指定已登记节点")
    notes = apply_guide(ctx, guide, old, trace_id=trace_id, node_id=node.id, effect_id=ask_id)
    result = ArchiveWriteResult(id=guide.id, version=guide.version)
    meta_put(ctx, receipt_key, {"fingerprint": fingerprint, "result": result.model_dump()})
    meta_put(ctx, "guide_direct_notes:" + ask_id, {"notes": notes, "enqueued": []})
    return result
