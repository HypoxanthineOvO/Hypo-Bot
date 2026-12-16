from types import SimpleNamespace

import pytest

from hypo_agent.config.runtime import RuntimeConfig
from hypo_agent.runtime.pi import PiHostClient


def test_runtime_config_dynamic_skills_are_opt_in():
    assert RuntimeConfig(console_token="fixture").pi_dynamic_skills_dir is None
    cfg = RuntimeConfig(console_token="fixture", pi_dynamic_skills_dir="/var/lib/hypo/dynamic")
    assert RuntimeConfig.model_validate(cfg.model_dump()).pi_dynamic_skills_dir == cfg.pi_dynamic_skills_dir


@pytest.mark.parametrize("configured", [False, True])
async def test_pi_auto_start_passes_the_opt_in_directory(tmp_path, monkeypatch, configured):
    monkeypatch.delenv("HYPO_PI_DYNAMIC_SKILLS_DIR", raising=False)
    value = str(tmp_path / "dynamic") if configured else None
    ctx = SimpleNamespace(
        config=SimpleNamespace(current=SimpleNamespace(runtime=RuntimeConfig(
            console_token="fixture", pi_auto_start=True, pi_dynamic_skills_dir=value,
        ))),
        store=SimpleNamespace(path=tmp_path),
    )
    client = PiHostClient(ctx, http=object())
    answers = iter([False, True])
    child_env = {}

    async def probe():
        return next(answers)

    async def spawn(*args, env, **kwargs):
        child_env.update(env)
        return SimpleNamespace(returncode=None)

    monkeypatch.setattr(client, "probe", probe)
    monkeypatch.setattr(client, "_open_host_log", lambda path: None)
    monkeypatch.setattr("hypo_agent.runtime.pi.asyncio.create_subprocess_exec", spawn)
    await client.start()
    assert child_env.get("HYPO_PI_DYNAMIC_SKILLS_DIR") == value
