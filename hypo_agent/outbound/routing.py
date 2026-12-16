from hypo_agent.schema import AgentError


def destinations(ctx, request):
    routes = list(dict.fromkeys(ctx.gate.resolve_target(request)))
    if not routes:
        raise AgentError("not_found", "找不到可以送达的私聊场所")
    for route in routes:
        if ":" not in route or not all(route.split(":", 1)):
            raise AgentError("invalid_request", "发送场所编号不完整")
    return routes


def channel_for(ctx, route):
    channel_id, place_id = route.split(":", 1)
    channel = next((c for c in ctx.config.current.channels.channels if c.id == channel_id), None)
    return channel_id, place_id, channel
