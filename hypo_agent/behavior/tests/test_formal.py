from hypo_agent.schema import AgentError, new_id


async def test_formality_config_error_keeps_render_and_sent_text_only(ctx, monkeypatch):
    from hypo_agent.schema import PlaceTarget, SendContent, SendRequest

    def broken(_route):
        raise AgentError("unavailable", "无法读取配置")

    monkeypatch.setattr(ctx.stickers, "formal", broken)
    route = "sim_qq:project-group"
    assert ctx.behavior.formal(route, None)
    observed = []

    async def observe(view):
        observed.append(view.formal)

    monkeypatch.setattr(ctx.behavior, "after_message_sent", observe)
    request = SendRequest(id=new_id("snd"), trace_id="system", from_node="core", kind="say",
                          target=PlaceTarget(place=route), status="sent", content_hash="fixture", channel_message_id="1",
                          content=[SendContent(type="text", text="完成")])
    ctx.behavior.queue_sent(request, route, "result")
    await ctx.behavior.drain_sent()
    assert observed == [True]
