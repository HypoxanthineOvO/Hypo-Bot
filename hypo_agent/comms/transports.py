"""通信回调和通知传输。"""
import hashlib

import httpx

from hypo_agent.outbound.transport import call
from hypo_agent.schema import AdapterSent, AgentError, TelegramNotifyRequest

from .destinations import channel_for
from .models import webhook_url


async def post_webhook(client, inquiry):
    url = webhook_url(inquiry.return_to.webhook_url)
    response = await client.post(url, json=inquiry.model_dump(mode="json"),
                                 headers={"Idempotency-Key": inquiry.id}, follow_redirects=False,
                                 timeout=10)
    response.raise_for_status()


async def edit_telegram(ctx, notice, text, send_id):
    channel = channel_for(ctx, notice.channel_id)
    if not channel or not notice.message_id:
        raise AgentError("unavailable", "Telegram 通知句柄不可用")
    body = TelegramNotifyRequest(snd_id=send_id, place_id=notice.place_key.split(":", 1)[1],
        text=text, parse_mode=None, edit_message_id=notice.message_id,
        reply_markup={"inline_keyboard": []}, silent=True)
    await call(ctx, channel, "POST", "/v1/notify", AdapterSent, body.model_dump(mode="json"))


def content_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def webhook_client():
    return httpx.AsyncClient(trust_env=False, follow_redirects=False)
