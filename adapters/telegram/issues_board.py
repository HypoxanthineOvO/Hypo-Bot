import asyncio
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import logging
import sqlite3
from time import monotonic

import httpx

from hypo_agent.schema import IssueBoardResult
from .client import TelegramError
from .diagnostics import elapsed_ms


log = logging.getLogger(__name__)


@dataclass
class BoardMessage:
    chat_id: int
    thread_id: int
    message_id: int | None
    fingerprint: str
    pinned: bool = False


class IssuesBoardSync:
    def __init__(self, bot, store, *, channel_id, chat_id, thread_id):
        self.bot, self.store = bot, store
        self.chat_id, self.thread_id = chat_id, thread_id
        self.key = f"issues_board:{channel_id}"
        self.lock = asyncio.Lock()

    def _load(self):
        row = self.store.db.execute("SELECT value FROM tg_state WHERE key=?", (self.key,)).fetchone()
        if row:
            try:
                state = BoardMessage(**json.loads(row[0]))
                if (type(state.chat_id) is not int or type(state.thread_id) is not int
                        or not isinstance(state.fingerprint, str) or type(state.pinned) is not bool
                        or state.message_id is not None and (type(state.message_id) is not int or state.message_id <= 0)):
                    raise ValueError
            except (TypeError, ValueError):
                raise TelegramError("问题总表记录损坏，请核实", category="InvalidBoardState") from None
            if (state.chat_id, state.thread_id) == (self.chat_id, self.thread_id):
                if state.message_id is None:
                    raise TelegramError("问题总表发送结果待核实", ambiguous=True, category="PendingBoardSend")
                return state
        return None

    def _save(self, state):
        self.store.db.execute("INSERT OR REPLACE INTO tg_state VALUES (?,?)",
                              (self.key, json.dumps(asdict(state))))

    async def _send(self, text, fingerprint):
        self._save(BoardMessage(self.chat_id, self.thread_id, None, fingerprint))
        try:
            receipt = await self.bot.send_message(self.chat_id, text, message_thread_id=self.thread_id,
                                                  disable_notification=True)
        except TelegramError as exc:
            if not exc.ambiguous:
                self.store.db.execute("DELETE FROM tg_state WHERE key=?", (self.key,))
            raise
        message_id = receipt.get("message_id") if isinstance(receipt, dict) else None
        if type(message_id) is not int or message_id <= 0:
            raise TelegramError("Telegram 未返回问题总表消息编号", ambiguous=True)
        state = BoardMessage(self.chat_id, self.thread_id, message_id, fingerprint)
        self._save(state)
        return state

    async def sync_once(self, text: str):
        fingerprint = sha256(text.encode()).hexdigest()
        async with self.lock:
            state = self._load()
            if state is None:
                state = await self._send(text, fingerprint)
            elif state.fingerprint != fingerprint:
                try:
                    await self.bot.edit_message_text(state.chat_id, state.message_id, text=text)
                except TelegramError as exc:
                    if exc.not_found and not exc.not_editable:
                        state = await self._send(text, fingerprint)
                    elif not exc.not_modified:
                        raise
                state.fingerprint = fingerprint
                self._save(state)
            if not state.pinned:
                try:
                    result = await self.bot.pin_chat_message(state.chat_id, state.message_id)
                except TelegramError as exc:
                    if exc.status == 400 and not exc.not_found:
                        log.warning("Telegram 话题暂不支持或无权置顶问题总表，改为仅原地编辑更新")
                        state.pinned = True
                        self._save(state)
                        return state.message_id
                    if not exc.not_found:
                        raise
                    state = await self._send(text, fingerprint)
                    result = await self.bot.pin_chat_message(state.chat_id, state.message_id)
                if result is not True:
                    raise TelegramError("Telegram 未确认置顶问题总表", ambiguous=True)
                state.pinned = True
                self._save(state)
            return state.message_id

    async def run_loop(self, http, core_url, token, interval):
        port = httpx.URL(core_url).port
        while True:
            started = monotonic()
            pause = interval
            status = None
            try:
                response = await http.get(core_url + "/v1/issues/board",
                                          headers={"Authorization": f"Bearer {token}"},
                                          timeout=httpx.Timeout(15.0, connect=3.0))
                status = response.status_code
                response.raise_for_status()
                board = IssueBoardResult.model_validate_json(response.content)
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("issues_board_fetch path=/v1/issues/board port=%s http_status=%s error=%s elapsed_ms=%d",
                            port, status, type(exc).__name__, elapsed_ms(started))
            else:
                log.info("issues_board_fetch path=/v1/issues/board port=%s http_status=%d elapsed_ms=%d",
                         port, status, elapsed_ms(started))
                try:
                    message_id = await self.sync_once(board.text)
                    log.info("issues_board_sync topic=%d message_id=%d elapsed_ms=%d",
                             self.thread_id, message_id, elapsed_ms(started))
                except TelegramError as exc:
                    pause = max(pause, exc.retry_after or 0)
                    log.warning("issues_board_sync topic=%d error=%s status=%s", self.thread_id, exc.category, exc.status)
                except (ValueError, sqlite3.Error) as exc:
                    log.warning("issues_board_sync topic=%d error=%s", self.thread_id, type(exc).__name__)
            await asyncio.sleep(pause)
