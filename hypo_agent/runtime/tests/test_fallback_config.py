import asyncio
import json
import shutil

import pytest
from pydantic import ValidationError

from hypo_agent.config.loader import load
from hypo_agent.config.runtime import PiCompatProvider, RuntimeConfig
from hypo_agent.runtime.pi import PiHostClient


def test_pi_auth_path_relative_to_runtime_yaml(tmp_path):
    directory = tmp_path / "config"
    shutil.copytree("config", directory)
    with (directory / "runtime.yaml").open("a", encoding="utf-8") as stream:
        stream.write('\nauth_path: "  private/auth.json  "\n')
    assert load(directory).runtime.auth_path == str(directory / "private" / "auth.json")


def test_blank_pi_auth_path_is_unset():
    assert RuntimeConfig(console_token="tok", auth_path="   ").auth_path is None


def test_pi_compat_provider_validation():
    ok = PiCompatProvider(
        name="example-relay",
        base_url="https://api.example.test/v1/",
        api_key_env="EXAMPLE_RELAY_API_KEY",
        models=["deepseek-v4.1-flash"],
        direct=True,
    )
    assert ok.base_url == "https://api.example.test/v1"

    with pytest.raises(ValidationError, match="内置 provider"):
        PiCompatProvider(name="openai-compatible", base_url="https://example.com/v1", api_key_env="K", models=["m"])

    with pytest.raises(ValidationError, match="api_key_env"):
        PiCompatProvider(name="custom", base_url="https://example.com/v1", models=["m"])

    with pytest.raises(ValidationError, match="HTTP"):
        PiCompatProvider(name="custom", base_url="ftp://example.com/v1", api_key_env="K", models=["m"])

    with pytest.raises(ValidationError, match="模型"):
        PiCompatProvider(name="custom", base_url="https://example.com/v1", api_key_env="K", models=["bad model"])

    with pytest.raises(ValidationError, match="重复"):
        RuntimeConfig(
            console_token="tok",
            pi_compat_providers=[
                PiCompatProvider(name="dup", base_url="https://a.example/v1", api_key_env="K1", models=["m1"]),
                PiCompatProvider(name="dup", base_url="https://b.example/v1", api_key_env="K2", models=["m2"]),
            ],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_source", ["default", "environment", "config"])
async def test_pi_host_client_passes_ordered_fallbacks_compat_and_no_proxy(ctx, tmp_path, monkeypatch, auth_source):
    cfg = ctx.config.current.runtime
    cfg.pi_auto_start = True
    monkeypatch.delenv("HYPO_PI_AUTH_PATH", raising=False)
    expected_path = None
    if auth_source != "default":
        expected_path = str(tmp_path / "env" / "auth.json")
        monkeypatch.setenv("HYPO_PI_AUTH_PATH", expected_path)
    if auth_source == "config":
        expected_path = str(tmp_path / "private" / "auth.json")
        cfg.auth_path = expected_path
    cfg.pi_fallback_model = "openai-compatible/gpt-6.1-terra"
    cfg.pi_fallback_models = [
        "openai-compatible/gpt-6.1-terra",
        "example-relay/deepseek-v4.1-flash",
        "bigmodel-cn/glm-5.3-flash",
    ]
    key_file = tmp_path / "compat.key"
    secret_value = "super-secret-compat-key-123"
    key_file.write_text(secret_value, encoding="utf-8")
    cfg.pi_compat_providers = [
        PiCompatProvider(
            name="example-relay",
            api="openai-completions",
            base_url="https://api.example.test/v1",
            api_key_env="EXAMPLE_RELAY_API_KEY",
            models=["deepseek-v4.1-flash"],
            context_window=131072,
            max_tokens=16384,
            direct=True,
        ),
        PiCompatProvider(
            name="bigmodel-cn",
            api="openai-completions",
            base_url="https://open.bigmodel.cn/api/coding/paas/v4",
            api_key_file=str(key_file),
            models=["glm-5.3-flash"],
            direct=True,
        ),
    ]

    client = PiHostClient(ctx)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("EXAMPLE_RELAY_API_KEY", "sk-never-leak-in-compat-json")

    async def probe_seq():
        return False

    monkeypatch.setattr(client, "probe", probe_seq)
    captured_env = {}

    class FakeProc:
        returncode = None
        stdout = None

        async def wait(self):
            return 0

    async def fake_exec(*args, **kwargs):
        captured_env.update(kwargs["env"])
        monkeypatch.setattr(client, "probe", lambda: asyncio.sleep(0, result=True))
        return FakeProc()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    await client.start()

    assert captured_env.get("HYPO_PI_AUTH_PATH") == expected_path
    assert captured_env["HYPO_PI_FALLBACK_MODEL"] == "openai-compatible/gpt-6.1-terra"
    assert captured_env["HYPO_PI_FALLBACK_MODELS"] == (
        "openai-compatible/gpt-6.1-terra,example-relay/deepseek-v4.1-flash,bigmodel-cn/glm-5.3-flash"
    )
    compat = json.loads(captured_env["HYPO_PI_COMPAT_PROVIDERS"])
    assert len(compat) == 2
    assert secret_value not in captured_env["HYPO_PI_COMPAT_PROVIDERS"]
    assert "sk-never-leak-in-compat-json" not in captured_env["HYPO_PI_COMPAT_PROVIDERS"]
    assert compat[1]["api_key_file"] == str(key_file.resolve())
    no_proxy_hosts = captured_env["NO_PROXY"].split(",")
    assert "api.example.test" in no_proxy_hosts
    assert "open.bigmodel.cn" in no_proxy_hosts
