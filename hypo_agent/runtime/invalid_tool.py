from time import perf_counter
from hypo_agent.schema import ToolCallDetail, Error


def redact(value, known_accounts, *, account_value=False):
    if isinstance(value, dict):
        hidden = {"token", "authorization", "password", "secret", "api_key", "access_token", "refresh_token"}
        return {key: "已隐藏" if str(key).lower() in hidden else redact(item, known_accounts,
                account_value=str(key).lower() in ("account", "accounts")) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, known_accounts, account_value=account_value) for item in value]
    if account_value and value is not None:
        return value if isinstance(value, str) and value in known_accounts else "未登记的账号"
    return value


def record_invalid_tool(ctx, delivery, event, node_id, result, started_at, clock):
    latency = max(0, (perf_counter() - clock) * 1000)
    arguments = event.data.get("arguments", {})
    arguments = arguments if isinstance(arguments, dict) else {"received": arguments}
    name = event.data.get("name")
    accounts = {account.account for person in ctx.store.persons.list(limit=None) for account in person.accounts}
    detail = ToolCallDetail(tool_name=name if isinstance(name, str) else "", arguments=redact(arguments, accounts),
                            result=result, latency_ms=latency, error=Error.model_validate(result),
                            caller_impl=ctx.runtime.impl, caller_backend=ctx.runtime.backend_name)
    entry = ctx.entry(delivery.trace_id, ctx.runtime.activity_module(node_id, delivery, name),
        "tool_call", "会话工具调用格式不正确", outcome="blocked",
        refs={"dlv_id": delivery.id, "node_id": node_id}, duration_ms=latency,
        detail=detail.model_dump(mode="json"))
    entry.at = started_at
    ctx.store.journal.put(entry)
