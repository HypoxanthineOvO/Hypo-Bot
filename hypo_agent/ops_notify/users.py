"""Resolve host account identifiers to names suitable for an operations card."""
import json
import os
from pathlib import Path
import re

_UID = re.compile(r"(?:user-?|u)?([0-9]+)(?:\.slice)?", re.IGNORECASE)
_SLICE_UID = re.compile(r"(?:^|/)(?:user-([0-9]+)\.slice|user@([0-9]+)\.service)(?:/|$)|/u([0-9]+)(?:/|$)")


def _name(entry):
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        for key in ("display_name", "name", "real_name", "chinese_name", "label", "username"):
            if isinstance(value := entry.get(key), str) and value.strip():
                return value.strip()
    return ""


class UserDirectory:
    def __init__(self, by_uid=None, by_username=None):
        self.by_uid = {str(key): value for key, value in (by_uid or {}).items()}
        self.by_username = dict(by_username or {})

    @classmethod
    def load(cls, path=None):
        path = path or os.environ.get("HYPO_OPS_USER_DIRECTORY") or "~/.config/hypo-agent/ops_users.json"
        try:
            data = json.loads(Path(path).expanduser().read_text())
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        by_uid, by_username = data.get("by_uid"), data.get("by_username")
        directory = cls(by_uid if isinstance(by_uid, dict) else None,
                        by_username if isinstance(by_username, dict) else None)
        try:
            lines = Path("/etc/passwd").read_text().splitlines()
        except OSError:
            lines = []
        for line in lines:
            fields = line.split(":")
            if len(fields) < 5 or not fields[2].isdigit() or int(fields[2]) < 1000:
                continue
            username, _, uid, _, gecos = fields[:5]
            fallback = _name(directory.by_username.get(username)) or gecos.split(",", 1)[0].strip() or username
            directory.by_uid.setdefault(uid, fallback)
            directory.by_username.setdefault(username, _name(directory.by_uid[uid]) or fallback)
        return directory

    def resolve_user(self, token) -> str:
        value = str(token).strip() if token is not None else ""
        if match := _SLICE_UID.search(value):
            value = next(uid for uid in match.groups() if uid is not None)
        entry = self.by_username.get(value)
        if match := _UID.fullmatch(value):
            entry = self.by_uid.get(str(int(match[1])), entry)
        name = _name(entry)
        # Some directory files use the username as the UID entry.
        return _name(self.by_username.get(name)) or name or "未知用户"

    @staticmethod
    def unit_hint(token) -> str:
        if not isinstance(token, str):
            return ""
        for part in reversed(token.split("/")):
            if part.endswith((".service", ".scope")) and not part.startswith("user@"):
                return part.rsplit(".", 1)[0].removeprefix("app-").split("@", 1)[0]
        return ""
