"""Read-only discovery through the local PassBridge CLI."""
import json
import subprocess
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field

from hypo_agent.gate.secrets import redact_secrets
from . import ReadError
from .config import Strict


class VaultStatusArgs(Strict):
    pass


class VaultListArgs(Strict):
    query: str | None = Field(default=None, pattern=r"^(?:[^-\x00][^\x00]*)?$")
    category: Literal["account", "api", "login"] | None = None


def call_passbridge(*args: str):
    try:
        result = subprocess.run(
            ["passbridge", *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=8,
        )  # Inherit XDG_RUNTIME_DIR for the daemon socket.
    except (OSError, subprocess.TimeoutExpired):
        raise ReadError("vault_unavailable", 503) from None
    if result.returncode:
        if result.stderr.strip() == b"VAULT_LOCKED":
            raise ReadError("vault_locked", 503)
        raise ReadError("vault_unavailable", 503)
    try:
        return json.loads(result.stdout)
    except (ValueError, UnicodeError):
        raise ReadError("invalid_vault_response") from None


def safe_location(value: str) -> str:
    bare = "://" not in value and not value.startswith("//")
    parsed = urlsplit("//" + value if bare else value)
    # Credentials can be embedded in URL userinfo, queries and fragments.
    host = parsed.netloc.rsplit("@", 1)[-1]
    return redact_secrets(host + parsed.path if bare else urlunsplit((parsed.scheme, host, parsed.path, "", "")))


def metadata(entry: dict) -> dict:
    safe = {}
    for source, target in (("title", "name"), ("alias", "alias"), ("username", "username"),
                           ("notes", "description")):
        if isinstance(value := entry.get(source), str) and value:
            safe[target] = redact_secrets(value)
    if entry.get("category") in ("account", "api", "login"):
        safe["category"] = entry["category"]
    if isinstance(value := entry.get("url"), str) and value:
        try:
            safe["site"] = safe_location(value)
            if entry.get("category") == "api" and safe["site"].startswith(("http://", "https://")):
                safe["baseUrl"] = safe["site"]
                safe["site"] = urlsplit(safe["site"]).hostname or safe["site"]
        except ValueError:
            pass
    if isinstance(fields := entry.get("fields"), dict):
        field_names = [field for group in ("public", "protected")
                       if isinstance(names := fields.get(group), list)
                       for field in names if isinstance(field, str) and field not in ("title", "url", "notes")]
        safe["fields"] = [redact_secrets(field) for field in dict.fromkeys(field_names)]
    return safe


def matches_query(entry: dict, query: str) -> bool:
    for key in ("name", "alias", "username", "description", "site", "baseUrl"):
        if query in entry.get(key, "").casefold():
            return True
    for key in ("site", "baseUrl"):
        value = entry.get(key, "").casefold()
        try:
            host = urlsplit(value if "://" in value else "//" + value).hostname
            query_host = urlsplit(query if "://" in query else "//" + query).hostname
        except ValueError:
            continue
        if host and query_host and (host == query_host or query_host.endswith("." + host)
                                    or host.endswith("." + query_host)):
            return True
    return False


class Vault:
    def status(self, _args: VaultStatusArgs) -> dict:
        data = call_passbridge("status", "--json")
        if not isinstance(data, dict) or not all(type(data.get(key)) is bool for key in ("configured", "locked")):
            raise ReadError("invalid_vault_response")
        configured, locked = data["configured"], data["locked"]
        ready = configured and not locked
        return {"configured": configured, "available": ready, "ready": ready, "locked": locked,
                "externalEdit": False, "writingPaused": False}

    def list(self, args: VaultListArgs) -> dict:
        argv = ["list", "--json"]
        if args.category is not None:
            argv.extend(["--category", args.category])
        entries = call_passbridge(*argv)
        if not isinstance(entries, list):
            raise ReadError("invalid_vault_response")
        query = (args.query or "").strip().casefold()
        return {"entries": [safe for entry in entries if isinstance(entry, dict) and (safe := metadata(entry))
                            and (not query or matches_query(safe, query))]}
