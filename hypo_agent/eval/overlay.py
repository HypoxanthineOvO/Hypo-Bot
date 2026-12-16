"""Compile a disposable external profile and verify all seven egress paths."""
from dataclasses import dataclass
import os
from pathlib import Path
from secrets import token_urlsafe
import shutil

import yaml

from hypo_agent.brand import CONFIG_FILENAME, profile_path
from hypo_agent.config import load
from hypo_agent.config.loader import PACKAGE_DIR, expand_env, read_yaml
from hypo_agent.config.runtime import Snapshot
from hypo_agent.stickers.catalog import Catalog
from hypo_agent.egress import EgressSealError as EgressSealError
from hypo_agent.egress import assert_l2_egress_sealed


def merge(base, patch):
    if not isinstance(base, dict) or not isinstance(patch, dict):
        return patch
    result = dict(base)
    for key, value in patch.items():
        result[key] = merge(result[key], value) if key in result else value
    return result


def write_yaml(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        yaml.safe_dump(data, stream, allow_unicode=True, sort_keys=False)


def source_path(profile, value):
    return str(profile / Path(expand_env(value, CONFIG_FILENAME)).expanduser())


@dataclass
class ShadowProfile:
    directory: Path
    snapshot: Snapshot
    presets: Path


def make_overlay(profile, root, sim_port, core_port, *, backend, overrides, seed_patch, fake_session_cases=()):
    profile, root = profile.resolve(), root.resolve()
    raw = read_yaml(profile_path(profile))
    if not isinstance(raw, dict):
        raise ValueError("外部配置包须包含配置块")
    raw = merge(raw, overrides)
    directory, sessions = root / "profile", root / "pi"
    directory.mkdir(mode=0o700)
    runtime = raw.setdefault("runtime", {})
    original_fixtures = source_path(profile, runtime.get("fixtures_dir", "fixtures"))
    for field, default in (("prompts_dir", "prompts"), ("modules_path", None), ("pi_cpa_key_file", None),
                           ("pi_claude_key_file", None), ("auth_path", None)):
        if value := runtime.get(field, default):
            runtime[field] = source_path(profile, value)
    for provider in runtime.get("pi_compat_providers", []):
        if provider.get("api_key_file"):
            provider["api_key_file"] = source_path(profile, provider["api_key_file"])
    source_seed = Path(source_path(profile, runtime.get("seed_dir", "seed")))
    seed = root / "seed"
    if seed_patch:
        from hypo_agent.seed.files import SEED_TABLES
        if not seed_patch.keys() <= set(SEED_TABLES):
            raise ValueError("seed_patch 含未知资料类型")
        seed.mkdir()
        if source_seed.is_dir():
            for path in sorted([*source_seed.glob("*.yaml"), *source_seed.glob("*.yml")]):
                (seed / path.name).write_bytes(path.read_bytes())
        write_yaml(seed / "l2-seed-patch.yaml", seed_patch)
    if backend == "fake":
        fixture_dir = root / "fixtures"
        if fake_session_cases:
            write_yaml(fixture_dir / "sessions" / "l2.yaml", {"node": "*", "cases": fake_session_cases})
        original_fixtures = str(fixture_dir)
    runtime.update(host="127.0.0.1", port=core_port, console_token=token_urlsafe(24),
                   test_hooks=True, endpoint=None, pi_endpoint=None, pi_socket=str(sessions / "host.sock"),
                   pi_sessions_dir=str(sessions), pi_auto_start=backend == "real",
                   pi_skills_dir=str(root / "skills"), pi_dynamic_skills_dir=str(root / "dynamic-skills"),
                   pi_office_commands_file=None, pi_agy_binary=None, acp_providers=[],
                   console_dist_dir=None, logging={"directory": str(root / "logs")},
                   fixtures_dir=original_fixtures, seed_dir=str(seed if seed_patch else source_seed))
    raw["adapters"] = {"sim": {"enabled": True, "port": sim_port}}
    channels = raw.get("channels", {}).get("channels", [])
    for channel in channels:
        channel.update(kind="simulated", endpoint=f"http://127.0.0.1:{sim_port}/{channel['id']}",
                       token=token_urlsafe(24))
    raw.setdefault("gate", {})
    if "dry_run" not in overrides.get("gate", {}):
        raw["gate"]["dry_run"] = False
    raw["gate"].update(vault_read_whitelist=[], worker_delegates=[])
    raw.setdefault("notify", {})["voice_bypass"] = None
    raw.setdefault("features", {})["comms"] = False
    raw.setdefault("transcribe", {})["endpoint"] = None
    raw.setdefault("capabilities", {})["capabilities"] = [
        cap for cap in raw.get("capabilities", {}).get("capabilities", [])
        if cap.get("transport", {}).get("type") == "fixture"
    ]
    raw["executors"] = {"machines": [], "vault_provider": "none"}
    judges = raw.setdefault("judges", {})
    # Use external-profile defaults for category/question definitions when omitted.
    if backend == "fake":
        runtime.update(backend="fake", auth_path=None, pi_compat_providers=[], pi_cpa_base_url=None, pi_cpa_key_file=None,
                       pi_claude_base_url=None, pi_claude_key_file=None)
        judges = {key: value for key, value in judges.items() if key not in
                  {"endpoint", "api_key_file", "api_key_env", "fallbacks"}}
        raw["judges"] = {**judges, "implementation": "fake", "fixture": None}
    else:
        for route in (judges, *judges.get("fallbacks", [])):
            if route.get("api_key_file"):
                route["api_key_file"] = source_path(profile, route["api_key_file"])
    if raw["judges"]:
        raw["judges"] = merge(read_yaml(PACKAGE_DIR / "config" / "profile_judges.yaml"), raw["judges"])
    if (path := profile / "stickers.yaml").is_file():
        sticker_cfg = read_yaml(path)
        catalog_path = Path(source_path(profile, sticker_cfg.get("catalog_path", "stickers/catalog.yaml")))
        if catalog_path.is_file():
            # Copy only the configured catalog and files it actually references.
            catalog = Catalog(catalog_path)
            dest = directory / "stickers"
            dest.mkdir()
            shutil.copyfile(catalog_path, dest / catalog_path.name)
            for sticker in catalog.read().stickers:
                if sticker.source.kind != "file":
                    continue
                relative = Path(sticker.source.path)
                source = (catalog.root / relative).resolve()
                if source.is_relative_to(catalog.root.resolve()) and source.is_file():
                    (dest / relative).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, dest / relative)
        sticker_cfg["catalog_path"] = f"stickers/{catalog_path.name}"
        write_yaml(directory / "stickers.yaml", sticker_cfg)
    presets = root / "presets.yaml"
    write_yaml(presets, {"channels": {}})
    write_yaml(directory / CONFIG_FILENAME, raw)
    snapshot = load(directory)
    assert_l2_egress_sealed(snapshot, sim_port, root)
    if backend == "real" and (snapshot.judges.implementation == "fake" or snapshot.runtime.backend != "pi"):
        raise ValueError("真实后端需要配置真实 Judge 和 Pi Host")
    return ShadowProfile(directory, snapshot, presets)
