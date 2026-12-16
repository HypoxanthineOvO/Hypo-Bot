import asyncio
import os
import sys
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from hypo_agent.config.models import LlmProviderConfig
from hypo_agent.proactive import llm


async def test_command_failure_preserves_only_redacted_stderr_tail(caplog):
    fixture = "FixturePass123456!"
    script = "import sys; sys.stderr.write('x' * 3000 + ' password=' + sys.argv[1] + '\\nuseful error'); sys.exit(2)"
    with pytest.raises(llm.LlmError) as caught:
        await llm.command_text([sys.executable, "-c", script, fixture], os.environ.copy())
    stderr = caught.value.stderr
    assert stderr.endswith("password=[已隐藏密钥]\nuseful error")
    assert len(stderr.encode()) <= 2048
    assert fixture not in str(caught.value) + caplog.text
    assert "useful error" in caplog.text


@pytest.mark.parametrize(("options", "expected"), [({}, 1200), ({"timeout_s": 300.0}, 300)])
async def test_zcode_uses_idle_default_unless_provider_sets_timeout(monkeypatch, options, expected):
    captured = []

    @asynccontextmanager
    async def timeout(seconds):
        captured.append(seconds)
        yield

    command = AsyncMock(return_value='{"response": "completed"}')
    monkeypatch.setattr(asyncio, "timeout", timeout)
    monkeypatch.setattr(llm, "command_text", command)
    provider = LlmProviderConfig(kind="zcode_cli", **options)
    response = await llm.invoke_model("zcode/research", {"zcode": provider}, "system", "user", default_timeout_s=1200)
    assert captured == [expected] and response.text == "completed"
    assert "--sandbox" not in command.await_args.args[0]
