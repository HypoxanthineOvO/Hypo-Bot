"""Core operations used by inbox capture, sticker tools and typing notifications."""
from .attachments import attachment_adapter, refetch
from .contact_requests import adapter_call, is_primary_director, wechat_channel
from .wechat_actions import article
from .wechat_query import channel_for, visible_message


async def update_typing(ctx, channel, place, active):
    await adapter_call(ctx, channel, "PUT", "/v1/wechat/typing",
                       {"channel_id": channel.id, "conversation_id": place, "active": active, "mode": "typing"},
                       timeout_cap=2.0)
