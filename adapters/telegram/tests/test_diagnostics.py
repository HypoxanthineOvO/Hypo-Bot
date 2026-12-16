import asyncio
import re
import subprocess
import sys

import httpx
import pytest

from adapters.telegram.client import TelegramBotClient, TelegramError
from adapters.telegram.issues_board import IssuesBoardSync


def test_standalone_log_format():
    # Configure the real entry point in a fresh interpreter, isolated from pytest's handlers.
    result = subprocess.run([sys.executable, "-c", """
import logging
from adapters.telegram.__main__ import configure_logging
configure_logging()
try:
    raise ValueError("private payload")
except ValueError:
    logging.getLogger("adapters.telegram.client").exception("diagnostic")
"""], text=True, capture_output=True, check=True)
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ERROR adapters\.telegram\.client diagnostic ValueError\n",
                        result.stderr)


@pytest.mark.parametrize(("failure", "status", "api_code", "category"), [
    (httpx.ProxyError, None, None, "ProxyError"),
    (httpx.ConnectTimeout, None, None, "ConnectTimeout"),
    (httpx.ReadTimeout, None, None, "ReadTimeout"),
    (None, 200, 429, "TelegramAPIError"),
    (None, 502, 500, "TelegramAPIError"),
    (None, 503, None, "JSONDecodeError"),
])
async def test_poll_logs_http_and_api_errors_separately(caplog, failure, status, api_code, category):
    def bot(request):
        if failure:
            raise failure("private exception details", request=request)
        if api_code is None:
            return httpx.Response(status, text="private gateway response")
        return httpx.Response(status, json={"ok": False, "error_code": api_code, "description": "private details"})

    client = TelegramBotClient("1000:fixture", transport=httpx.MockTransport(bot))
    try:
        with pytest.raises(TelegramError):
            await client.get_updates(0, 0)
    finally:
        await client.aclose()
    assert f"method=getUpdates snd_id=- http_status={status} api_code={api_code} error={category}" in caplog.text
    assert "elapsed_ms=" in caplog.text
    assert "private" not in caplog.text and "1000:fixture" not in caplog.text


@pytest.mark.parametrize(("failure", "status", "category"), [
    (httpx.ConnectError, None, "ConnectError"),
    (httpx.ReadTimeout, None, "ReadTimeout"),
    (None, 503, "HTTPStatusError"),
])
async def test_board_fetch_logs_failure_before_publishing(caplog, failure, status, category):
    called = asyncio.Event()

    def core(request):
        assert request.url.path == "/v1/issues/board"
        called.set()
        if failure:
            raise failure("private Core details", request=request)
        return httpx.Response(status, text="private Core details")

    board = IssuesBoardSync(None, None, channel_id="tg", chat_id=1, thread_id=3)
    async with httpx.AsyncClient(transport=httpx.MockTransport(core)) as http:
        task = asyncio.create_task(board.run_loop(http, "http://127.0.0.1:18430", "fixture-bearer", 60))
        try:
            await asyncio.wait_for(called.wait(), timeout=1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert f"issues_board_fetch path=/v1/issues/board port=18430 http_status={status} error={category}" in caplog.text
    assert "elapsed_ms=" in caplog.text and "issues_board_sync" not in caplog.text
    assert "private" not in caplog.text and "fixture-bearer" not in caplog.text
