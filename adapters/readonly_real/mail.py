"""Hypo-Mail loopback reads and private attachment import."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
from urllib.parse import quote

from pydantic import Field, model_validator

from adapters.mail_send import InvalidMail, submit
from hypo_agent.ops_notify.mail_store import MailStore
from hypo_agent.ops_notify.mail_sync import MailHTTPError, mail_request
from hypo_agent.shared.text_budget import fit_text

from . import ReadError
from .config import Settings, Strict

SEARCH_BYTES = 24_000
MAX_DOWNLOAD = 100 * 1024 * 1024


class MailAccountsArgs(Strict):
    pass


class MailSyncArgs(Strict):
    account: str | None = Field(default=None, max_length=80)
    days: int = Field(default=7, ge=1, le=365)


class MailSearchArgs(MailSyncArgs):
    query: str = Field(default="", max_length=200)
    sender: str | None = Field(default=None, max_length=120)
    days: int = Field(default=30, ge=1, le=365)
    important_only: bool = False
    live: bool = False
    limit: int = Field(default=10, ge=1, le=30)


class MailIdArgs(Strict):
    mail_id: str = Field(min_length=4, max_length=128)

    @property
    def route(self):
        return "/v1/mails/" + quote(self.mail_id, safe="")


class MailReadArgs(MailIdArgs):
    max_chars: int = Field(default=12000, ge=200, le=65536)


class MailDownloadArgs(MailIdArgs):
    part_index: int | None = Field(default=None, ge=1)
    filename: str | None = Field(default=None, min_length=1, max_length=512)

    @model_validator(mode="after")
    def selector(self):
        if (self.part_index is None) == (self.filename is None):
            raise ValueError("choose exactly one attachment selector")
        return self


def _size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


def _bounded(result):
    rows = result.get("items")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ReadError("mail_invalid_response")
    output = dict(result, items=[])
    remaining = SEARCH_BYTES - _size(output) - 32
    for i, row in enumerate(rows):
        item = {k: v for k, v in row.items() if k != "body_text"}
        snippet = item.pop("snippet", "")
        room = remaining // (len(rows) - i) - _size(item) - 20
        if _size(snippet) > room:
            snippet = fit_text(snippet, max(0, room // 4), how="mail.read")
            output["truncated"] = True
        item["snippet"] = snippet
        remaining -= _size(item) + 2
        if remaining < 0:
            output["truncated"] = True
            break
        output["items"].append(item)
    if _size(output) > SEARCH_BYTES:
        raise ReadError("mail_response_too_large")
    return output


def _public(value):
    if isinstance(value, list):
        return [_public(item) for item in value]
    if isinstance(value, dict):
        return {k: _public(v) for k, v in value.items()
                if k not in {"cached_path", "path", "files", "content_base64"}}
    return value


class MailCapability:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.path = Path(settings.mail_archive_db_path).expanduser() if settings.mail_archive_db_path else None
        self.store = MailStore(self.path, read_only=True) if self.path else None
        self.smtp = {a.id for a in settings.mail_send.accounts} if settings.mail_send else set()

    def send(self, args, message_id):
        parent = None
        if args.reply_to_mail_id:
            if not self.settings.mail_origin:
                if self.store and self.path.is_file():
                    parent = self.store.read(args.reply_to_mail_id, max_chars=0)
                if not parent:
                    raise ReadError("mail_parent_unavailable", 404)
            else:
                parent = self._request(MailIdArgs(mail_id=args.reply_to_mail_id).route, params={"max_chars": 200})
        try:
            return submit(args, self.settings.mail_send, self.settings.mail_files_dir, message_id, parent)
        except InvalidMail as exc:
            raise ReadError(str(exc), 422) from None
        except (OSError, ValueError):
            raise ReadError("mail_invalid_message", 422) from None

    def _request(self, path, **options):
        if not self.settings.mail_origin:
            raise ReadError("mail_http_unconfigured", 503)
        try:
            return mail_request(self.settings.mail_origin, path, **options)
        except MailHTTPError as exc:
            code = {404: exc.code or "mail_not_found", 409: "mail_source_changed", 422: "mail_invalid_arguments",
                    403: "mail_forbidden", 400: "mail_invalid_arguments"}.get(exc.status)
            raise ReadError(code or "mail_unavailable", exc.status if code else 502) from None

    def accounts(self, args):
        rows = self._request("/v1/accounts").get("accounts")
        if not isinstance(rows, list):
            raise ReadError("mail_invalid_response")
        fields = ("account_id", "label", "host", "port", "folder", "use_ssl")
        return {"accounts": [dict({k: row[k] for k in fields if k in row},
                                  smtp_configured=row["account_id"] in self.smtp) for row in rows]}

    def sync(self, args):
        return _public(self._request("/v1/sync", method="POST", body=args.model_dump(), slow=True))

    def search(self, args):
        if self.settings.mail_origin or args.live:
            params = args.model_dump(exclude_none=True)
            params["important"] = params.pop("important_only")
            return _bounded(_public(self._request("/v1/mails", params=params, slow=args.live)))
        items = self.store.search(**args.model_dump(exclude={"live"})) if self.path and self.path.is_file() else []
        return _bounded({"source": "mail_archive", "items": items})

    def read(self, args):
        if self.settings.mail_origin:
            item = _public(self._request(args.route, params={"max_chars": args.max_chars}))
            if "attachments" not in item:
                item["attachments"] = self.attachments(args)["attachments"]
            return item
        item = self.store.read(args.mail_id, max_chars=args.max_chars) if self.path and self.path.is_file() else None
        if item is None:
            raise ReadError("mail_not_found", 404)
        return item

    def attachments(self, args):
        data = _public(self._request(args.route + "/attachments"))
        rows = data.get("attachments", data.get("items"))
        if not isinstance(rows, list):
            raise ReadError("mail_invalid_response")
        return {"mail_id": data.get("mail_id", args.mail_id), "attachments": rows}

    def download(self, args):
        listing = self.attachments(args)
        rows = listing["attachments"]
        matches = [a for a in rows if (a.get("filename") == args.filename if args.filename is not None
                                       else a.get("part_index") == args.part_index)]
        if not matches:
            raise ReadError("mail_attachment_not_found", 404)
        if len(matches) > 1:
            raise ReadError("mail_attachment_ambiguous", 409,
                            details={"part_indices": [a["part_index"] for a in matches]})
        part, = matches
        index = part["part_index"]
        if type(index) is not int or index < 1:
            raise ReadError("mail_invalid_response")
        size = part.get("size", part.get("size_bytes"))
        name = Path(part["filename"].replace("\\", "/")).name
        if not name or name == ".." or type(size) is not int or not 0 <= size <= MAX_DOWNLOAD:
            raise ReadError("mail_invalid_attachment", 422)
        result = self._request(f"{args.route}/attachments/{index}/download", method="POST", slow=True)
        cache = result.get("cached_path") or result.get("path")
        if not isinstance(cache, str) or not cache:
            raise ReadError("mail_invalid_response")
        if (result.get("mail_id", listing["mail_id"]) != listing["mail_id"]
                or result.get("part_index", index) != index or result.get("filename", part["filename"]) != part["filename"]):
            raise ReadError("mail_source_changed", 409)
        try:
            relative = self._import(Path(cache), listing["mail_id"], size)
        except (OSError, ValueError):
            raise ReadError("mail_unsafe_cache", 403) from None
        return {"files": [{"path": relative, "name": name,
                           "mime": part.get("content_type") or part.get("mime") or "application/octet-stream"}]}

    def _import(self, path, mail_id, size):
        root = Path(self.settings.mail_cache_dir).expanduser().resolve(strict=True)
        if (not path.is_absolute() or path.parent.parent != root or path.parent.name != mail_id
                or path.resolve(strict=True) != path):
            raise ValueError
        files = Path(self.settings.mail_files_dir).expanduser()
        files.mkdir(mode=0o700, parents=True, exist_ok=True)
        with ExitStack() as cleanup:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            cleanup.callback(os.close, directory)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            source = cleanup.enter_context(os.fdopen(fd, "rb"))
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_nlink != 1 or info.st_size != size):
                raise ValueError
            with ExitStack() as rollback, NamedTemporaryFile(dir=files, prefix="mail_", delete=False) as target:
                rollback.callback(Path(target.name).unlink, missing_ok=True)
                remaining = size
                while chunk := source.read(min(remaining + 1, 1024 * 1024)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError
                    target.write(chunk)
                if remaining:
                    raise ValueError
                target.flush()
                rollback.pop_all()
                return Path(target.name).name


class StagedAttachment(Strict):
    path: str = Field(min_length=1, max_length=1024)
    name: str = Field(min_length=1, max_length=512, pattern=r"^[^/\\]+$")
    mime: str = Field(pattern=r"^[a-zA-Z0-9.+_-]+/[a-zA-Z0-9.+_-]+$")
    size: int = Field(ge=0, le=20 * 1024 * 1024)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class MailSendArgs(Strict):
    account: str | None = Field(default=None, min_length=1, max_length=80)
    to: list[str] | str = Field(default_factory=list)
    cc: list[str] | str = Field(default_factory=list)
    bcc: list[str] | str = Field(default_factory=list)
    subject: str = Field(default="", max_length=998)
    body: str = Field(min_length=1, max_length=20 * 1024 * 1024)
    html: str | None = Field(default=None, max_length=20 * 1024 * 1024)
    reply_to_mail_id: str | None = Field(default=None, min_length=4, max_length=128)
    attachments: list[StagedAttachment] = Field(default_factory=list, max_length=100)
    dry_run: bool = False
