"""只由出口在本人答复或过期后调用；工具不能直接改权限。"""
import json
from hypo_agent.gate.asks import _is_owner_approval
from hypo_agent.schema import AgentError, Person, PLACE_ATTENTION_FIELDS, PLACE_SPEAK_FIELDS, compatible_speak_fields
from .proposals import merge_profile, validate_accounts
from hypo_agent.store.account_verification import account_key, hold_unverified_accounts, privileged


def apply_person(ctx, obj, fields, ask_id):
    candidate = Person.model_validate(merge_profile(obj.model_dump(mode="json"), fields))
    if "accounts" in fields and privileged(candidate):
        legacy = {account_key(a) for a in obj.accounts} if privileged(obj) else set()
        candidate.accounts = [a if a.confirmed_ref or account_key(a) in legacy else
            a.model_copy(update={"confirmed_ref": ask_id}) for a in candidate.accounts]
    candidate = hold_unverified_accounts(candidate, obj)
    validate_accounts(ctx, candidate)
    if obj.is_owner and not candidate.is_owner:
        raise AgentError("invalid_request", "不能只取消本人身份，需要同时指明谁是本人")
    if candidate.is_owner:
        for owner in ctx.store.persons.list(is_owner=True):
            if owner.id != candidate.id:
                owner.is_owner = False
                ctx.store.persons.put(owner)
    ctx.store.persons.put(candidate)
    if sum(person.is_owner for person in ctx.store.persons.list()) != 1:
        raise AgentError("invalid_request", "全库必须恰有一位本人")


def build_hook(ctx):
    async def hook(ask):
        key = f"proposal:{ask.id}"
        row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if not row or ask.status == "open":
            return
        proposal = json.loads(row[0])
        approved = _is_owner_approval(ask)
        with ctx.store.transaction():
            ctx.gate.meta_put("gate:ask_bound:" + ask.id, {"kind": "proposal"})
            if approved:
                table = proposal["table"]
                allowed = {"persons": set(Person.model_fields) - {"id"},
                           "places": {"audience_level", "peer_person_id", "profile"} | PLACE_SPEAK_FIELDS | PLACE_ATTENTION_FIELDS,
                           "nodes": {"kind", "base_labels", "places"}}
                fields = proposal["fields"]
                if table not in allowed or not set(fields) <= allowed[table]:
                    raise AgentError("forbidden", "权限提议包含不能应用的字段")
                repository = getattr(ctx.store, table)
                obj = repository.require(proposal["id"])
                if proposal.get("merge_from"):
                    if table != "nodes" or fields:
                        raise AgentError("forbidden", "合并提议不能夹带其他权限修改")
                    from .merge import merge_nodes
                    merge_nodes(ctx, proposal["merge_from"], obj.id, ask.trace_id)
                elif table == "persons":
                    apply_person(ctx, obj, fields, ask.id)
                else:
                    if table == "places":
                        fields = compatible_speak_fields(fields, update=True)
                    data = merge_profile(obj.model_dump(mode="json"), fields)
                    if table == "nodes" and "base_labels" in fields:
                        removed = {(label["info_class"], label.get("node_id"))
                                   for label in proposal.get("removed_labels") or []}
                        data["base_labels"] = [label.model_dump(mode="json") for label in obj.base_labels
                            if (label.info_class, label.node_id) not in removed]
                    if table == "places" and fields.get("peer_person_id"):
                        ctx.store.persons.require(fields["peer_person_id"])
                    if table == "places":
                        for member in (fields.get("profile") or {}).get("key_members", []):
                            ctx.store.persons.require(member["person_id"])
                    repository.put(type(obj).model_validate(data))
            ctx.store.db.execute("DELETE FROM meta WHERE key=?", (key,))
            ctx.log(ask.trace_id, "F1", "archive_write",
                    "已按你的答复应用权限提议" if approved else "权限提议已丢弃，未改变权限",
                    refs={"ask_id": ask.id, "node_id": ask.from_node})
    return hook
