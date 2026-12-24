"""Compile a disposable external profile and verify all seven egress paths."""
from dataclasses import dataclass
import os
from pathlib import Path
from secrets import token_urlsafe
import shutil

import yaml

from hypo_agent.brand import CONFIG_FILENAME, profile_path
from hypo_agent.config import load
from hypo_agent.config.loader import FILES, OPTIONAL_FILES, PACKAGE_DIR, expand_env, read_yaml, resource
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


def load_split_profile(profile):
    if not any((profile / f"{name}.yaml").is_file() for name in FILES):
        raise ValueError(f"外部配置包缺少 {CONFIG_FILENAME} 或拆分配置文件")
    raw = {}
    for name in FILES:
        path = profile / f"{name}.yaml"
        if name in OPTIONAL_FILES and not path.is_file():
            continue
        item = read_yaml(path)
        if not isinstance(item, dict):
            raise ValueError(f"{path.name} 顶层须为配置块")
        raw[name] = item
    return raw


def _assistant_channel_id(raw):
    channels = raw.get("channels", {}).get("channels", [])
    return next(
        (channel["id"] for channel in channels
         if channel.get("enabled", True) and channel.get("seen_from") == "assistant"),
        None,
    )


def _expand_channel_binding(value, assistant_id):
    if not assistant_id:
        return value
    if isinstance(value, str):
        return value.replace("$assistant_group_channel", assistant_id).replace("$assistant_channel", assistant_id)
    if isinstance(value, dict):
        return {key: _expand_channel_binding(item, assistant_id) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_channel_binding(item, assistant_id) for item in value]
    return value


@dataclass
class ShadowProfile:
    directory: Path
    snapshot: Snapshot
    presets: Path


def _bind_fallback_owner(seed_dir: Path, assistant_id: str | None, owner_account: str = "owner-demo") -> bool:
    if not assistant_id or not seed_dir.is_dir():
        return False
    for path in sorted([*seed_dir.glob("*.yaml"), *seed_dir.glob("*.yml")]):
        doc = read_yaml(path)
        if not isinstance(doc, dict) or not isinstance(doc.get("persons"), list):
            continue
        changed = False
        for person in doc["persons"]:
            if not isinstance(person, dict) or not person.get("is_owner"):
                continue
            accounts = person.setdefault("accounts", [])
            if any(isinstance(a, dict) and a.get("channel_id") == assistant_id for a in accounts):
                return False
            accounts.append({"channel_id": assistant_id, "account": owner_account})
            changed = True
            break
        if changed:
            path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
            return True
    return False


def _seed_has_owner_for(seed_dir: Path, assistant_id: str | None) -> bool:
    if not assistant_id or not seed_dir.is_dir():
        return True
    for path in sorted([*seed_dir.glob("*.yaml"), *seed_dir.glob("*.yml")]):
        doc = read_yaml(path)
        if not isinstance(doc, dict) or not isinstance(doc.get("persons"), list):
            continue
        for person in doc["persons"]:
            if isinstance(person, dict) and person.get("is_owner"):
                if any(isinstance(a, dict) and a.get("channel_id") == assistant_id for a in person.get("accounts") or ()):
                    return True
    return False


def make_overlay(profile, root, sim_port, core_port, *, backend, overrides, seed_patch, fake_session_cases=(),
                 allow_agy_acp=False, user_bindings=None):
    profile, root = profile.resolve(), root.resolve()
    single_path = profile_path(profile)
    if single_path.is_file():
        raw = read_yaml(single_path)
        if not isinstance(raw, dict):
            raise ValueError("外部配置包须包含配置块")
        single_file = True
    else:
        raw = load_split_profile(profile)
        single_file = False
    assistant_id = _assistant_channel_id(raw)
    overrides = _expand_channel_binding(overrides, assistant_id)
    seed_patch = _expand_channel_binding(seed_patch, assistant_id)
    raw = merge(raw, overrides)
    directory, sessions = root / "profile", root / "pi"
    directory.mkdir(mode=0o700)
    runtime = raw.setdefault("runtime", {})
    original_fixtures = source_path(profile, runtime.get("fixtures_dir", "fixtures"))
    for field, default in (("prompts_dir", "prompts"), ("modules_path", None), ("pi_cpa_key_file", None),
                           ("pi_claude_key_file", None), ("auth_path", None)):
        if value := runtime.get(field, default):
            resolved = source_path(profile, value)
            if not single_file and field == "modules_path" and not Path(resolved).exists():
                fallback = resource(value, "modules.yaml")
                if fallback.exists():
                    resolved = str(fallback)
            runtime[field] = resolved
    for provider in runtime.get("pi_compat_providers", []):
        if provider.get("api_key_file"):
            provider["api_key_file"] = source_path(profile, provider["api_key_file"])
    source_seed = Path(source_path(profile, runtime.get("seed_dir", "seed")))
    used_fallback_seed = False
    if not single_file and not source_seed.is_dir():
        builtin_seed = PACKAGE_DIR.parent / "templates" / "grad-student" / "seed"
        if builtin_seed.is_dir():
            source_seed = builtin_seed
            used_fallback_seed = True
    seed = root / "seed"
    need_owner_binding = bool(
        used_fallback_seed and assistant_id and not _seed_has_owner_for(source_seed, assistant_id)
    )
    if seed_patch or need_owner_binding:
        from hypo_agent.seed.files import SEED_TABLES
        if seed_patch and not seed_patch.keys() <= set(SEED_TABLES):
            raise ValueError("seed_patch 含未知资料类型")
        seed.mkdir()
        if source_seed.is_dir():
            for path in sorted([*source_seed.glob("*.yaml"), *source_seed.glob("*.yml")]):
                (seed / path.name).write_bytes(path.read_bytes())
        if need_owner_binding:
            owner_account = (user_bindings or {}).get("$owner", "owner-demo")
            _bind_fallback_owner(seed, assistant_id, owner_account)
        if seed_patch:
            write_yaml(seed / "l2-seed-patch.yaml", seed_patch)
    if backend == "fake":
        fixture_dir = root / "fixtures"
        if fake_session_cases:
            write_yaml(fixture_dir / "sessions" / "l2.yaml", {"node": "*", "cases": fake_session_cases})
        original_fixtures = str(fixture_dir)
    pi_agy_binary = (
        source_path(profile, runtime["pi_agy_binary"])
        if allow_agy_acp and runtime.get("pi_agy_binary")
        else None
    )
    runtime.update(host="127.0.0.1", port=core_port, console_token=token_urlsafe(24),
                   test_hooks=True, endpoint=None, pi_endpoint=None, pi_socket=str(sessions / "host.sock"),
                   pi_sessions_dir=str(sessions), pi_auto_start=backend == "real",
                   pi_skills_dir=str(root / "skills"), pi_dynamic_skills_dir=str(root / "dynamic-skills"),
                   pi_office_commands_file=None, pi_agy_binary=pi_agy_binary, acp_providers=[],
                   console_dist_dir=None, logging={"directory": str(root / "logs")},
                   fixtures_dir=original_fixtures, seed_dir=str(seed if (seed_patch or need_owner_binding) else source_seed))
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
    raw["schedule"] = {"items": []}
    proactive_db = str(root / "data" / "proactive_state.db")
    raw["proactive"] = {
        "llm_providers": {},
        "pulse": {"enabled": False, "state_db_path": proactive_db, "core_db_path": None},
        "mp_radar": {"enabled": False, "state_db_path": proactive_db},
        "x_radar": {"enabled": False, "state_db_path": proactive_db},
        "family_care": {"enabled": False, "state_db_path": proactive_db, "core_db_path": str(root / "data" / "core.db")},
        "idle_scheduler": {
            "enabled": False,
            "state_db_path": proactive_db,
            "core_db_path": None,
            "prototype_worktree_root": str(root / "data" / "idle-worktrees"),
            "active_audit": {"enabled": False},
            "tasks": [],
        },
    }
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
    if single_file and raw["judges"]:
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
    assert_l2_egress_sealed(snapshot, sim_port, root, allow_agy_acp=allow_agy_acp)
    if backend == "real" and (snapshot.judges.implementation == "fake" or snapshot.runtime.backend != "pi"):
        raise ValueError("真实后端需要配置真实 Judge 和 Pi Host")
    return ShadowProfile(directory, snapshot, presets)
