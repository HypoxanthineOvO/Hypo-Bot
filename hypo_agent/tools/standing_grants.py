import hashlib
import re

from pydantic import TypeAdapter, ValidationError

from hypo_agent.config.models import VaultWhitelistRule
from hypo_agent.gate.asks import owner_approved_ask_note
from hypo_agent.gate.capabilities import _is_all_owner_delivery
from hypo_agent.gate.secrets import redact_secrets
from hypo_agent.schema import AgentError, StandingGrantResult


STANDING_VAULT_KEY = "gate:standing_vault_grants"
_RULES = TypeAdapter(list[VaultWhitelistRule])


def read_standing_vault_grants(ctx):
    saved = ctx.gate.meta_get(STANDING_VAULT_KEY)
    return _RULES.validate_python(saved) if saved is not None else []


def standing_grant(ctx, node, delivery, args):
    direct = delivery.expect != "note" and _is_all_owner_delivery(ctx, delivery, allow_group_owner_messages=True)
    approved_list = args.action == "list" and owner_approved_ask_note(ctx, delivery)
    if node.kind != "director" or not (direct or approved_list):
        raise AgentError("forbidden", "只有本人可管理长期 Vault 授权")
    if args.action != "list":
        identifiers = [args.entry or args.id, *args.fields, *args.machines]
        if any(not re.fullmatch(r"[\w ./@:-]+", value) or value != value.strip()
               or value.startswith("-") or redact_secrets(value) != value for value in identifiers):
            raise AgentError("invalid_request", "长期授权只接受条目别名、字段名、机器名和规则编号")
    if args.action == "add_vault":
        if not args.fields:
            raise AgentError("invalid_request", "长期 Vault 授权必须列出具体字段")
        local_machines = {machine.machine for machine in ctx.config.current.executors.machines
                          if machine.transport == "local"}
        machines = args.machines or (list(local_machines) if len(local_machines) == 1 else [])
        if not machines or not set(machines) <= local_machines:
            raise AgentError("invalid_request", "长期 Vault 授权只能指定已登记的 Core 本机执行机器")
    with ctx.store.transaction():
        try:
            old = read_standing_vault_grants(ctx)
        except (ValidationError, ValueError):
            raise AgentError("unavailable", "长期 Vault 授权记录格式错误") from None
        grants = old
        if args.action == "add_vault":
            # One scope per entry, with a stable rule ID across updates.
            existing = next((rule for rule in old if rule.entry.casefold() == args.entry.casefold()), None)
            rule = VaultWhitelistRule(
                id=existing.id if existing else "standing:" + hashlib.sha256(
                    args.entry.casefold().encode()).hexdigest()[:32],
                entry=args.entry, fields=list(dict.fromkeys(args.fields)),
                machines=list(dict.fromkeys(machines)), description=redact_secrets(args.description),
            )
            grants = [rule if item == existing else item for item in old] if existing else [*old, rule]
        elif args.action == "remove_vault":
            grants = [item for item in old if not (
                item.id == args.id or (args.entry and item.entry.casefold() == args.entry.casefold()))]
        changed = grants != old
        if changed:
            ctx.gate.meta_put(STANDING_VAULT_KEY, [rule.model_dump(mode="json") for rule in grants])
            ctx.log(delivery.trace_id, "C4", "config_change", "已更新长期 Vault 授权",
                    refs={"node_id": node.id, "dlv_id": delivery.id}, detail={"action": args.action})
    return StandingGrantResult(grants=grants, changed=changed)
