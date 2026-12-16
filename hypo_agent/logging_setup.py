"""Configurable Core log files with bounded rotation and credential redaction."""
from __future__ import annotations

import copy
from datetime import datetime
import gzip
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import tempfile

from hypo_agent.shared.secrets import redact_secrets
from hypo_agent.timezones import get_timezone

REDACTED = "[REDACTED]"
_SECRET_FIELD = re.compile(
    r"""(?ix)
    (?P<field>
        \b(?:[a-z0-9]+[_-])*(?:api[_-]?key|token|secret|password|passwd|pwd|cookie|authorization)
        (?:[_-](?:key|token|secret|password))? ['"]? \s*[:=]\s*
    )
    (?P<value>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\[REDACTED\]|[^\s,;&}\])]+)
    """
)
_SECRET_QUERY = re.compile(r"(?i)([?&](?:key|token|api_key|secret|password)=)[^&#\s\'\"]+")
_BEARER = re.compile(r"(?i)\b(Bearer|Basic)\s+[a-z0-9._~+/=-]+")


def redact_log_text(text: str) -> str:
    text = _SECRET_QUERY.sub(lambda match: match[1] + REDACTED, text)
    text = _BEARER.sub(lambda match: f"{match[1]} {REDACTED}", text)
    text = _SECRET_FIELD.sub(lambda match: match["field"] + REDACTED, text)
    return redact_secrets(text)


class SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> logging.LogRecord:
        sanitized = copy.copy(record)
        sanitized.msg = redact_log_text(record.getMessage())
        sanitized.args = ()
        if record.exc_info:
            sanitized.exc_text = redact_log_text(logging.Formatter().formatException(record.exc_info))
            sanitized.exc_info = None
        elif record.exc_text:
            sanitized.exc_text = redact_log_text(record.exc_text)
        if record.stack_info:
            sanitized.stack_info = redact_log_text(record.stack_info)
        return sanitized


class BoundedFormatter(logging.Formatter):
    def __init__(self, max_bytes: int, timezone: str | None):
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s")
        self.max_bytes = max_bytes
        self.zone = get_timezone(timezone)

    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, self.zone).isoformat(timespec="milliseconds")

    def format(self, record):
        message = super().format(record)
        encoded = message.encode("utf-8", errors="backslashreplace")
        limit = self.max_bytes - 1  # Reserve space for the newline.
        if len(encoded) <= limit:
            return encoded.decode("utf-8")
        suffix = b" [truncated]"
        if limit <= len(suffix):
            return encoded[:limit].decode("utf-8", errors="ignore")
        return encoded[:limit - len(suffix)].decode("utf-8", errors="ignore") + suffix.decode()


class CoreLogLevel(logging.Filter):
    def __init__(self, minimum):
        super().__init__()
        self.minimum = logging.getLevelName(minimum)

    def filter(self, record):
        return record.levelno >= self.minimum or record.name == "hypo_agent.behavior.audit"


class CoreLogHandler(RotatingFileHandler):
    def _open(self):
        return open(self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors,
                    opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, 0o600))

    def shouldRollover(self, record):
        self.stream.seek(0, os.SEEK_END)
        size = self.stream.tell()
        length = len(self.format(record).encode("utf-8")) + len(self.terminator)
        return bool(size and size + length > self.maxBytes)

    def doRollover(self):
        if self.backupCount == 0:
            self.stream.seek(0)
            self.stream.truncate()
        else:
            super().doRollover()


def _gzip_archive(source: str, target: str) -> None:
    with tempfile.NamedTemporaryFile(dir=Path(target).parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            with open(source, "rb") as original, gzip.GzipFile(fileobj=output, filename="", mode="wb", mtime=0) as archive:
                shutil.copyfileobj(original, archive)
            output.flush()
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    Path(source).unlink()


def setup_logging(data_dir, config, *, timezone: str | None = None) -> Path:
    directory = Path(data_dir) / (Path(config.directory).expanduser() if config.directory else "logs")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = logging.getLogger()
    levels = (("core.log", logging.INFO), ("errors.log", logging.WARNING))
    handlers = []
    try:
        for filename, minimum in levels:
            handler = CoreLogHandler(directory / filename, maxBytes=config.max_bytes,
                                     backupCount=config.backup_count, encoding="utf-8")
            handlers.append(handler)
            handler.setLevel(minimum)
            if filename == "core.log":
                handler.addFilter(CoreLogLevel(config.level))
            handler.addFilter(SecretRedactingFilter())
            handler.setFormatter(BoundedFormatter(config.max_bytes, timezone))
            if config.compress:
                handler.namer = lambda name: name + ".gz"
                handler.rotator = _gzip_archive
        console = logging.StreamHandler()
        console.setLevel(config.level)
        console.addFilter(SecretRedactingFilter())
        console.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        handlers.append(console)
    except BaseException:
        for handler in handlers:
            handler.close()
        raise
    for handler in tuple(root.handlers):
        if getattr(handler, "_hypo_handler", False):
            root.removeHandler(handler)
            handler.close()
    for handler in handlers:
        handler._hypo_handler = True
        root.addHandler(handler)
    root.setLevel(min(logging.WARNING, logging.getLevelName(config.level)))
    return directory
