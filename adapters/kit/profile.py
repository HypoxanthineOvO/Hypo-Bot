"""Read adapter settings with the external profile's interpolation and path rules."""
from pathlib import Path

from hypo_agent.brand import profile_path
from hypo_agent.config.loader import expand_env, read_yaml, resolve_paths, validate


def adapter_settings(path, model, profile_dir):
    path = Path(path)
    raw = read_yaml(path)
    directory = Path(profile_dir).expanduser().resolve()
    if not profile_path(directory).is_file():
        return validate(model, raw, path.name)
    config = validate(model, expand_env(raw, path.name), path.name, profile=True)
    for field in ("token_file", "client_config", "core_files_dir"):
        if field in config.model_fields_set:
            resolve_paths(directory, config, field)
    for binding in config.channels:
        for field in ("send_token_file", "credentials_env_file"):
            if hasattr(binding, field):
                resolve_paths(directory, binding, field)
    return config
