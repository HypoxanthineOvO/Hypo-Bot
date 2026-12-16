"""Handle the owner's Works undo buttons on an allowlisted Telegram chat."""
import hashlib
import logging
from pathlib import Path

import httpx
from pydantic import ValidationError

from adapters.readonly_real import HTTP_ENDPOINT, WORKS_UNDO
from adapters.readonly_real.works_write import UndoArgs
from .client import TelegramError

log = logging.getLogger(__name__)
UNCONFIRMED = "\n撤销未确认，请核实后重试"


async def handle_works_undo(adapter, channel_id, query):
    query_id = query.get("id")
    if not isinstance(query_id, str):
        return
    binding = adapter.bindings[channel_id]
    settings = binding.works_undo
    client = adapter.clients[channel_id]
    owner = settings.owner_user_id if settings else None
    if owner is None and binding.agenda:
        owner = binding.agenda.owner_user_id
    user = query.get("from") or {}
    message = query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    if (not settings or type(user.get("id")) is not int or user["id"] != owner
            or chat_id not in binding.allowed_chat_ids or type(message_id) is not int):
        await client.answer_callback_query(query_id, "只有本人可以撤销 Works 变更。", show_alert=True)
        return
    try:
        args = UndoArgs(op_id=query["data"].removeprefix("works_undo:"))
    except ValidationError:
        await client.answer_callback_query(query_id, "无法识别这条 Works 变更。", show_alert=True)
        return

    try:
        await client.answer_callback_query(query_id, "正在撤销…")
    except Exception as exc:
        log.warning("Telegram 未确认撤销按钮应答（%s）", type(exc).__name__)
    cap_id = "cap_tg_undo_" + hashlib.sha256(query_id.encode()).hexdigest()[:32]
    transport = adapter.works_undo_transport
    if transport is None:
        transport = httpx.AsyncHTTPTransport(uds=str(Path(settings.unix_socket).expanduser()))
    async with adapter.works_undo_lock, httpx.AsyncClient(base_url=HTTP_ENDPOINT, transport=transport,
                                                        timeout=12, trust_env=False) as http:
        try:
            response = await http.post("/call", json={"cap_id": cap_id, "capability_id": WORKS_UNDO,
                                                     "args": args.model_dump()})
            if response.status_code == 409:
                rows = (message.get("reply_markup") or {}).get("inline_keyboard", [])
                text = message.get("text")
                conflict_note = "部分变更已撤销或与当前内容冲突，请在 Works 核对"
                if isinstance(text, str):
                    text = text.removesuffix(UNCONFIRMED)
                    if conflict_note not in text.splitlines():
                        text += "\n" + conflict_note
                    keyboard = [[b for b in row if b.get("callback_data") != query["data"]] for row in rows]
                    try:
                        await client.edit_message_text(chat_id, message_id, text=text,
                                                       reply_markup={"inline_keyboard": [row for row in keyboard if row]})
                    except TelegramError as exc:
                        if not exc.not_modified:
                            raise
                return
            response.raise_for_status()
            if response.json().get("opId") != args.op_id:
                raise ValueError("invalid undo receipt")
        except (httpx.HTTPError, ValueError, AttributeError):
            log.warning("Works 未确认撤销结果")
            if isinstance(message.get("text"), str):
                await client.edit_message_text(chat_id, message_id,
                    text=message["text"].removesuffix(UNCONFIRMED) + UNCONFIRMED,
                    reply_markup=message.get("reply_markup"))
            return
        rows = (message.get("reply_markup") or {}).get("inline_keyboard", [])
        text = message.get("text")
        label = next((button.get("text") for row in rows for button in row
                      if button.get("callback_data") == query["data"]), None)
        note = (label + " · 已撤销") if label and label != "撤销" else "已撤销"
        key = channel_id, chat_id, message_id
        adapter.store.db.execute("INSERT OR IGNORE INTO tg_works_undo VALUES(?,?,?,?,?)", (*key, query["data"], note))
        confirmed = dict(adapter.store.db.execute(
            "SELECT callback_data,note FROM tg_works_undo WHERE channel_id=? AND chat_id=? AND message_id=? ORDER BY rowid",
            key).fetchall())
        if isinstance(text, str):
            text = text.removesuffix(UNCONFIRMED)
            for note in confirmed.values():
                if note not in text.splitlines():
                    text += "\n" + note
            keyboard = [[button for button in row if button.get("callback_data") not in confirmed] for row in rows]
            try:
                await client.edit_message_text(chat_id, message_id, text=text,
                                               reply_markup={"inline_keyboard": [row for row in keyboard if row]})
            except TelegramError as exc:
                if not exc.not_modified:
                    raise
