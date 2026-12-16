import asyncio
import json
from pathlib import Path
import signal
import socket
import subprocess
import sys
from types import SimpleNamespace
import httpx
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
async def running_core(tmp_path, demo_config):
    directory = demo_config
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    path = directory / "runtime.yaml"
    runtime = yaml.safe_load(path.read_text())
    runtime.update(port=port, console_token="shutdown-test-token")
    path.write_text(yaml.safe_dump(runtime))
    path = directory / "channels.yaml"
    channels = yaml.safe_load(path.read_text())
    for channel in channels["channels"]:
        channel["enabled"] = False
    path.write_text(yaml.safe_dump(channels))
    with (tmp_path / "core.log").open("w") as log:
        process = subprocess.Popen([sys.executable, "-m", "hypo_agent", "--config-dir", str(directory),
            "--data-dir", str(tmp_path / "data")], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True)
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=20,
                    headers={"Authorization": "Bearer shutdown-test-token"}, trust_env=False) as client:
                async with asyncio.timeout(15):
                    while True:
                        assert process.poll() is None
                        try:
                            response = await client.get("/v1/console/facets")
                            if response.status_code == 200:
                                break
                        except httpx.RequestError:
                            pass
                        await asyncio.sleep(.05)
                yield SimpleNamespace(process=process, client=client, directory=directory)
        finally:
            if process.poll() is None:
                process.kill()
            await asyncio.to_thread(process.wait, 5)


async def next_frame(lines):
    frame = []
    async for line in lines:
        if not line:
            return "\n".join(frame) + "\n\n"
        frame.append(line)
    raise AssertionError("实时流提前结束")


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
async def test_core_exits_with_open_stream_within_five_seconds(running_core, stop_signal):
    core = running_core
    async with core.client.stream("GET", "/v1/console/stream") as response:
        response.raise_for_status()
        lines = response.aiter_lines()
        assert await next_frame(lines) == ": connected\n\n"
        started = asyncio.get_running_loop().time()
        core.process.send_signal(stop_signal)
        assert await asyncio.to_thread(core.process.wait, 5) == 0
        assert asyncio.get_running_loop().time() - started < 5
        async with asyncio.timeout(1):
            _ = [line async for line in lines]


@pytest.mark.asyncio
async def test_live_idle_heartbeat_preserves_last_event_id(running_core):
    core = running_core
    overview = (await core.client.get("/v1/console/overview")).json()
    cursor = next(entry["id"] for entry in overview["system_journal"]
                  if entry["module"] == "core" and entry["action"] == "accept")
    headers = {"Last-Event-ID": cursor}
    async with core.client.stream("GET", "/v1/console/stream", headers=headers) as response:
        response.raise_for_status()
        lines = response.aiter_lines()
        assert await next_frame(lines) == ": connected\n\n"
        started = asyncio.get_running_loop().time()
        async with asyncio.timeout(17):
            heartbeat = await next_frame(lines)
        assert 10 <= asyncio.get_running_loop().time() - started < 17
        assert heartbeat == ": heartbeat\n\n"
        assert all(field not in heartbeat for field in ("id:", "event:", "data:"))
        path = core.directory / "routing.yaml"
        routing = yaml.safe_load(path.read_text())
        routing["direct_threshold"] = .81
        path.write_text(yaml.safe_dump(routing))
        async with asyncio.timeout(5):
            changed = await next_frame(lines)
        entry = json.loads(changed.split("data: ", 1)[1])
        assert entry["action"] == "config_change" and entry["id"] != cursor
    async with core.client.stream("GET", "/v1/console/stream", headers=headers) as response:
        lines = response.aiter_lines()
        assert await next_frame(lines) == ": connected\n\n"
        assert f'id: {entry["id"]}\n' in await next_frame(lines)
