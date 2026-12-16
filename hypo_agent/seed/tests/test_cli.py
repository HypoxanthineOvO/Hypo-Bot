import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import httpx
import pytest
import yaml
from hypo_agent.core import create_app
from hypo_agent.store import Store


def setup_tree(tmp_path, config, demo_seed_dir):
    source = tmp_path / "seed"
    shutil.copytree(demo_seed_dir, source)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    path = config / "runtime.yaml"
    runtime = yaml.safe_load(path.read_text())
    runtime.update(port=port, seed_dir=str(source))
    path.write_text(yaml.safe_dump(runtime))
    path = config / "channels.yaml"
    channels = yaml.safe_load(path.read_text())
    for channel in channels["channels"]:
        channel["endpoint"] = f"http://127.0.0.1:{port}/unused/{channel['id']}"
    path.write_text(yaml.safe_dump(channels))
    return config, source, tmp_path / "data", port


def cli(action, config, source, data, *extra):
    return subprocess.run([sys.executable, "-m", "hypo_agent.seed", action, "--config-dir", str(config),
        "--seed-dir", str(source), "--data-dir", str(data), *map(str, extra)], capture_output=True, text=True, timeout=20)


def test_offline_apply_export_diff_and_second_writer_is_rejected(tmp_path, demo_config, demo_seed_dir):
    config, source, data, port = setup_tree(tmp_path, demo_config, demo_seed_dir)
    applied = cli("apply", config, source, data)
    assert applied.returncode == 0, applied.stderr
    assert "离线独占" in applied.stdout and "新增" in applied.stdout
    output = tmp_path / "exported"
    assert cli("export", config, source, data, output).returncode == 0
    result = cli("diff", config, output, data)
    assert result.returncode == 0 and "没有差别" in result.stdout
    store = Store(data)
    try:
        blocked = cli("apply", config, source, data)
        assert blocked.returncode == 1 and "已有写入者" in blocked.stderr
    finally:
        store.close()


def test_running_core_applies_through_admin_without_restart(tmp_path, demo_config, demo_seed_dir):
    config, source, data, port = setup_tree(tmp_path, demo_config, demo_seed_dir)
    with (tmp_path / "core.log").open("w") as log:
        process = subprocess.Popen([sys.executable,"-m","hypo_agent","--config-dir",str(config),"--data-dir",str(data)],
                                   stdout=log, stderr=subprocess.STDOUT)
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}",headers={"Authorization":"Bearer demo-console"},trust_env=False) as http:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        if http.get("/v1/admin/seed/status").is_success:
                            break
                    except httpx.ConnectError:
                        pass
                    assert time.monotonic() < deadline and process.poll() is None
                    time.sleep(.05)
                (source / "added.yaml").write_text(yaml.safe_dump({"persons":[{"id":"ps_live","name":"刚导入的同事"}]}))
                result = cli("apply", config, source, data)
                assert result.returncode == 0, result.stderr
                assert "核心接口" in result.stdout and "刚导入的同事" in result.stdout
                facets = http.get("/v1/console/facets").json()
                assert any(person["name"] == "刚导入的同事" for person in facets["persons"])
                assert cli("diff", config, source, data).returncode == 0
                output = tmp_path / "live-export"
                assert cli("export", config, source, data, output).returncode == 0
                assert "没有差别" in cli("diff", config, output, data).stdout
                wrong = cli("apply", config, source, tmp_path / "wrong-data")
                assert wrong.returncode == 1 and "另一个数据目录" in wrong.stderr
                assert not (tmp_path / "wrong-data").exists()
                assert http.get("/v1/admin/seed/status", headers={"Authorization":"Bearer wrong"}).status_code == 401
                assert process.poll() is None
        finally:
            process.terminate()
            process.wait(timeout=10)


def test_core_start_reports_missing_seed_directory(tmp_path, demo_config):
    missing = tmp_path / "missing-seed"
    runtime = demo_config / "runtime.yaml"
    settings = yaml.safe_load(runtime.read_text())
    settings["seed_dir"] = str(missing)
    runtime.write_text(yaml.safe_dump(settings))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        result = subprocess.run([sys.executable, "-m", "hypo_agent", "--config-dir", str(demo_config),
                                 "--data-dir", str(tmp_path / "data"), "--port", str(probe.getsockname()[1])],
                                capture_output=True, text=True, timeout=10)
    assert result.returncode == 1
    assert "核心启动失败：seed 目录不存在" in result.stderr
    assert str(missing) in result.stderr and "seed_dir" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.asyncio
async def test_admin_denies_nonlocal_clients_and_documents_routes(tmp_path, demo_config, demo_seed_dir):
    config, source, data, port = setup_tree(tmp_path, demo_config, demo_seed_dir)
    app = create_app(config, data)
    ctx = app.state.ctx
    try:
        assert "/v1/admin/seed/apply" in app.openapi()["paths"]
        transport = httpx.ASGITransport(app=app, client=("192.0.2.5", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://test",
                                   headers={"Authorization":"Bearer demo-console"}) as http:
            response = await http.post("/v1/admin/seed/apply", json={"seed_dir":str(source)})
            assert response.status_code == 403
    finally:
        await ctx.http.aclose()
        ctx.store.close()
