from hypo_agent.schema import effective_speak_policy


def channel_for(ctx, channel_id):
    return next((channel for channel in ctx.config.current.channels.channels
                 if channel.id == channel_id and channel.enabled), None)


def sendable(ctx, place_key):
    channel_id = place_key.split(":", 1)[0]
    place = ctx.store.places.get(place_key)
    if effective_speak_policy(place) == "silent":
        return False
    if channel_id == "console":
        return place_key == "console:owner"
    channel = channel_for(ctx, channel_id)
    return bool(channel and channel.seen_from == "assistant")
