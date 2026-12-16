import os
import re
from pathlib import Path

import yaml
from pydantic import ValidationError

from hypo_agent.brand import profile_path
from .errors import ConfigLoadError, field_error, yaml_error
from .models import ChannelsConfig
from .runtime import ADAPTER_PORTS, Snapshot

FILES = tuple(name for name in Snapshot.model_fields if name != "adapters")
OPTIONAL_FILES = {"features", "proactive"}
ENV_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")
PACKAGE_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = PACKAGE_DIR.parent


def read_yaml(path):
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        position = f"第 {mark.line + 1} 行 {mark.column + 1} 列" if mark else "内容"
        raise yaml_error(path.name, mark.line + 1 if mark else None,
                         f"{path.name}: {position}的 YAML 格式不正确") from None
    except (OSError, UnicodeError):
        raise ConfigLoadError(f"{path.name} 无法读取", f"{path.name}: 文件无法读取") from None
    return {} if raw is None else raw


def expand_env(data, filename):
    missing = set()
    active = set()

    def variable(match):
        name, default = match.groups()
        value = os.environ.get(name)
        if value:
            return value
        if default is not None:
            return default
        missing.add(name)
        return ""

    def visit(value):
        if isinstance(value, str):
            return ENV_VAR.sub(variable, value)
        if isinstance(value, (dict, list)):
            if id(value) in active:
                raise ConfigLoadError(f"{filename} 含循环引用", f"{filename}: YAML 含循环引用")
            active.add(id(value))
            result = ({key: visit(item) for key, item in value.items()} if isinstance(value, dict)
                      else [visit(item) for item in value])
            active.remove(id(value))
            return result
        return value

    result = visit(data)
    if missing:
        names = "、".join(sorted(missing))
        raise ConfigLoadError("缺少必需环境变量", f"{filename}: 请设置环境变量 {names}")
    return result


def validate(model, data, filename, *, profile=False):
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False, include_url=False)
        fields = [".".join(map(str, error["loc"])) or "root" for error in errors]
        issues = [f"{field}: {error['msg']}" for field, error in zip(fields, errors)]
        detail = "、".join(fields) if profile else "; ".join(issues)
        raise field_error(filename, fields, f"{filename}: {detail}") from None


def resource(repo_path, installed_path):
    source = REPO_DIR / repo_path
    return source if source.exists() else PACKAGE_DIR / "_resources" / installed_path


def resolve_paths(directory, model, *fields):
    for field in fields:
        if value := getattr(model, field):
            setattr(model, field, str(directory / Path(value).expanduser()))


def load_profile(directory):
    path = profile_path(directory)
    raw = expand_env(read_yaml(path), path.name)
    if not isinstance(raw, dict):
        raise field_error(path.name, ["root"], f"{path.name}: 顶层须为配置块")

    notice = {"channel_id": "console", "place_id": "owner"}
    defaults = {
        "runtime": {"console_token": "", "modules_path": str(resource("architecture/modules.yaml", "modules.yaml"))},
        "channels": {"channels": []},
        "judges": read_yaml(Path(__file__).with_name("profile_judges.yaml")),
        "gate": {"dry_run": True},
        "notify": {tier: notice for tier in ("important", "nightly", "info")},
        "capabilities": {"capabilities": []},
    }
    data = {name: {**base, **raw.get(name, {})} if isinstance(raw.get(name, {}), dict)
            else raw[name] for name, base in defaults.items()}
    data.update({name: value for name, value in raw.items() if name not in defaults})
    for name in FILES:
        data.setdefault(name, {})
    if isinstance(adapters := data.get("adapters"), dict):
        data["adapters"] = {
            name: {"port": ADAPTER_PORTS[name], **value} if name in ADAPTER_PORTS and isinstance(value, dict) else value
            for name, value in adapters.items()
        }

    result = validate(Snapshot, data, path.name, profile=True)
    runtime = result.runtime
    resolve_paths(directory, runtime, "seed_dir", "prompts_dir", "fixtures_dir", "console_dist_dir", "modules_path",
                  "pi_socket", "pi_skills_dir", "pi_dynamic_skills_dir", "pi_sessions_dir", "auth_path", "pi_cpa_key_file",
                  "pi_claude_key_file", "pi_office_commands_file")
    resolve_paths(directory, runtime.logging, "directory")
    resolve_paths(directory, result.judges, "fixture", "api_key_file")
    for provider in (*runtime.pi_compat_providers, *result.judges.fallbacks):
        resolve_paths(directory, provider, "api_key_file")
    for profile in result.executors.model_profiles.values():
        resolve_paths(directory, profile, "provider_config_file")
    for machine in result.executors.machines:
        if machine.transport == "local":
            resolve_paths(directory, machine, "workspace")
    for name in ADAPTER_PORTS:
        resolve_paths(directory, getattr(result.adapters, name), "config_file", "presets_file")
    return result


def load_channels(directory):
    """Adapters still accept legacy directories containing only channels.yaml."""
    directory = Path(directory).expanduser().resolve()
    if profile_path(directory).is_file():
        return load(directory).channels
    path = directory / "channels.yaml"
    return validate(ChannelsConfig, read_yaml(path), path.name)


def load(directory):
    directory = Path(directory).expanduser().resolve()
    profile = profile_path(directory)
    single = profile.is_file()
    if single:
        result = load_profile(directory)
    else:
        data = {}
        for name in FILES:
            path = directory / f"{name}.yaml"
            if name in OPTIONAL_FILES and not path.exists():
                continue
            data[name] = validate(Snapshot.model_fields[name].annotation, read_yaml(path), path.name)
        result = Snapshot.model_validate(data)
        resolve_paths(directory, result.runtime, "auth_path")
    ids = {c.id for c in result.channels.channels} | {"console"}
    routes = [result.notify.important, result.notify.nightly, result.notify.info, *result.notify.fallbacks]
    for route in routes:
        if route.channel_id not in ids:
            filename = profile.name if single else "notify.yaml"
            field = "notify.channel_id" if single else "channel_id"
            raise field_error(filename, [field], f"{filename}: {field} 引用了未登记渠道")
    for section, objects in (("capabilities", result.capabilities.capabilities),
                             ("schedule", result.schedule.items)):
        if len({obj.id for obj in objects}) != len(objects):
            filename = profile.name if single else f"{section}.yaml"
            field = f"{section}.id" if single else "id"
            raise field_error(filename, [field], f"{filename}: {field} 不能重复")
    return result
