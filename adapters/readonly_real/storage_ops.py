"""Storage inspection and maintenance via the configured helper."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from typing import Literal

from pydantic import Field, model_validator

from . import ReadError
from .config import Settings, Strict

SUDO_BIN = "/usr/bin/sudo"
USERNAME_PATTERN = r"^[a-z_][a-z0-9_-]{0,31}$"
TICKET_PATTERN = r"^sdt_[a-zA-Z0-9_-]{6,64}$"
HELPER_TIMEOUT_S = 6.5
MAINTENANCE_TIMEOUT_S = 30.0
# Four serial cleanup commands in the installed helper are bounded at 30+30+120+60s.
CACHE_CLEANUP_TIMEOUT_S = 255.0


def _validate_abs_path(value: str | None) -> None:
    if value is None:
        return
    if "\x00" in value or not value.startswith("/") or ".." in Path(value).parts:
        raise ValueError("path must be a clean absolute path without '..'")


class StorageOpsInspectArgs(Strict):
    action: Literal["status", "snapshot_refresh", "inspect_user"] = "status"
    user: str | None = Field(default=None, pattern=USERNAME_PATTERN)
    path: str | None = Field(default=None, min_length=1, max_length=512)
    top_n: int = Field(default=15, ge=1, le=30)

    @model_validator(mode="after")
    def validate_shape(self):
        _validate_abs_path(self.path)
        if self.action == "inspect_user":
            if not self.user:
                raise ValueError("inspect_user requires user")
        elif self.user is not None or self.path is not None:
            raise ValueError("user/path are only allowed for inspect_user")
        return self


class StorageOpsMaintainArgs(Strict):
    action: Literal["rebalance", "clean_cache", "delete_own_path"]
    mount: Literal["/home", "/", "/scratch"] = "/home"
    dry_run: bool = False
    stage: Literal["preview", "confirm"] | None = None
    user: str | None = Field(default=None, pattern=USERNAME_PATTERN)
    path: str | None = Field(default=None, min_length=1, max_length=512)
    ticket_id: str | None = Field(default=None, pattern=TICKET_PATTERN)

    @model_validator(mode="after")
    def validate_shape(self):
        _validate_abs_path(self.path)
        if self.action == "delete_own_path":
            if self.stage not in ("preview", "confirm"):
                raise ValueError("delete_own_path requires stage='preview' or 'confirm'")
            if not self.user or not self.path:
                raise ValueError("delete_own_path requires user and absolute path")
            if self.stage == "confirm" and not self.ticket_id:
                raise ValueError("stage='confirm' requires ticket_id from prior preview")
        else:
            if self.stage is not None or self.ticket_id is not None or self.user is not None or self.path is not None:
                raise ValueError("stage/ticket_id/user/path are only valid for delete_own_path")
        return self


class StorageOps:
    def __init__(self, settings: Settings, *, runner=subprocess.run):
        self.helper = settings.storage_ops_helper
        self.use_sudo = settings.storage_ops_use_sudo
        self.runner = runner

    def _run(self, sub_argv: list[str], *, timeout=HELPER_TIMEOUT_S, uncertain_on_timeout: bool = False) -> dict:
        if not self.helper or not Path(self.helper).is_file():
            raise ReadError("storage_ops_not_installed", 503)
        argv = ([SUDO_BIN, "-n", self.helper, *sub_argv] if self.use_sudo else [self.helper, *sub_argv])
        try:
            proc = self.runner(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                check=False,
                encoding="utf-8",
                errors="replace",
                env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
            )
        except subprocess.TimeoutExpired:
            raise ReadError("storage_ops_timeout", 504, uncertain=uncertain_on_timeout) from None
        except OSError:
            raise ReadError("storage_ops_unavailable", 503) from None

        parsed = None
        stdout = (proc.stdout or "").strip()
        if stdout:
            for line in reversed(stdout.splitlines()):
                try:
                    candidate = json.loads(line)
                    if isinstance(candidate, dict):
                        parsed = candidate
                        break
                except ValueError:
                    continue

        if proc.returncode == 0 and isinstance(parsed, dict) and parsed.get("ok") is True:
            if parsed.get("action") == "clean_cache":
                failures = sum(isinstance(step, dict) and step.get("ok") is False
                               for step in parsed.get("actions") or [])
                if failures:
                    raise ReadError("storage_ops_partial_failure", 502, details={"failed_steps": failures})
            return parsed

        stderr = (proc.stderr or "").strip()
        if parsed is None and ("password is required" in stderr.lower() or "not allowed to execute" in stderr.lower()):
            raise ReadError("storage_ops_sudo_required", 503)

        err_code = str((parsed or {}).get("error") or "storage_ops_failed")
        details = {"message": parsed.get("message")} if isinstance(parsed, dict) and parsed.get("message") else None
        if proc.returncode == 2 or err_code == "forbidden":
            raise ReadError(err_code, 403, details=details)
        if proc.returncode == 3 or err_code == "not_found":
            raise ReadError(err_code, 404, details=details)
        raise ReadError(err_code, 502, details=details)

    def inspect(self, args: StorageOpsInspectArgs) -> dict:
        if args.action == "status":
            return self._run(["status"])
        if args.action == "snapshot_refresh":
            return self._run(["snapshot-refresh"], timeout=MAINTENANCE_TIMEOUT_S)
        argv = ["inspect-user", "--user", args.user, "--top-n", str(args.top_n)]
        if args.path:
            argv.extend(["--path", args.path])
        return self._run(argv)

    def maintain(self, args: StorageOpsMaintainArgs) -> dict:
        if args.action == "rebalance":
            argv = ["rebalance", "--mount", args.mount]
            if args.dry_run:
                argv.append("--dry-run")
            return self._run(argv, timeout=MAINTENANCE_TIMEOUT_S, uncertain_on_timeout=not args.dry_run)
        if args.action == "clean_cache":
            argv = ["clean-cache"]
            if args.dry_run:
                argv.append("--dry-run")
            timeout = MAINTENANCE_TIMEOUT_S if args.dry_run else CACHE_CLEANUP_TIMEOUT_S
            return self._run(argv, timeout=timeout, uncertain_on_timeout=not args.dry_run)
        argv = ["delete-user-path", "--user", args.user, "--path", args.path]
        preview = args.stage == "preview" or args.dry_run
        if preview:
            argv.append("--dry-run")
        return self._run(argv, timeout=MAINTENANCE_TIMEOUT_S, uncertain_on_timeout=not preview)
