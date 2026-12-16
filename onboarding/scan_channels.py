#!/usr/bin/env python3
"""只扫描选中的本机微信或个人 QQ 名录。请显式传 --wechat 或 --qq，省略渠道时扫描配置包启用的渠道，无配置包则尝试两者。仅用模拟器、邮件、QQ Bot 或 Telegram 时无需扫描。"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from ipaddress import ip_address
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import tomllib
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import zlib

DEFAULT_PORTS = {"wechat": 6180, "qq": 6280}
TITLES = {"wechat": "微信", "qq": "QQ"}
MAX_AVATAR_BYTES = 2 * 1024 * 1024
MAX_JSON_BYTES = 8 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(ProxyHandler({}), NoRedirect())


@dataclass(frozen=True)
class Entry:
    kind: str
    channel: str
    account: str
    identifier: str
    name: str
    avatar: str | None = None


@dataclass(frozen=True)
class Source:
    channel: str
    url: str
    token: str | None

    def fetch(self, url, limit):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        with OPENER.open(Request(url, headers=headers), timeout=4) as response:
            body = response.read(limit + 1)
            if len(body) > limit:
                raise ValueError("响应超过大小上限")
            return body

    def get(self, endpoint, **params):
        url = self.url + endpoint
        if params:
            url += "?" + urlencode(params)
        data = json.loads(self.fetch(url, MAX_JSON_BYTES))
        if not isinstance(data, dict):
            raise ValueError("接口响应格式不符")
        return data

    def pages(self, endpoint):
        cursor, seen = None, set()
        for _ in range(100):
            params = {"limit": 200}
            if cursor is not None:
                params["cursor"] = cursor
            page = self.get(endpoint, **params)
            items = page.get("items")
            if not isinstance(items, list):
                raise ValueError("名录接口缺少 items 列表")
            yield from (item for item in items if isinstance(item, dict))
            cursor = page.get("nextCursor")
            if cursor is None or cursor == "":
                return
            if not isinstance(cursor, (str, int)) or cursor in seen:
                raise ValueError("名录返回了无效分页游标")
            seen.add(cursor)
        raise ValueError("名录超过分页上限")

    def download_avatar(self, value):
        url = urljoin(self.url + "/", value)
        if origin(url) != origin(self.url):
            return None
        return self.fetch(url, MAX_AVATAR_BYTES)


def origin(url):
    target = urlsplit(url)
    if not target.hostname or target.username is not None or target.password is not None:
        return None
    if target.scheme not in {"http", "https"}:
        return None
    return target.scheme, target.hostname, target.port or (443 if target.scheme == "https" else 80)


def profile_source(channel, args, profile):
    from hypo_agent.config.adapter_profile import adapter_settings
    if channel == "wechat":
        from adapters.wechat.config import WechatConfig as Model, resolve_token, resolve_url
    else:
        from adapters.qq.config import QQConfig as Model, resolve_token, resolve_url

    process = getattr(profile.adapters, channel)
    spec = adapter_settings(process.config_file or args.profile / f"{channel}.yaml", Model, args.profile)
    active = {item.id for item in profile.channels.channels if item.enabled}
    accounts = getattr(args, f"{channel}_account") or [
        binding.account for binding in spec.channels if binding.channel_id in active
    ]
    if not accounts or not all(account.strip() for account in accounts):
        raise ValueError("没有已启用的账号绑定")
    url = getattr(args, f"{channel}_url") or resolve_url(spec)
    file = getattr(args, f"{channel}_token_file")
    token = file.expanduser().read_text(encoding="utf-8").strip() if file else resolve_token(spec)
    return local_source(channel, url, token), accounts


def source_settings(channel, args):
    prefix = f"HYPO_{channel.upper()}"
    config_path = Path(os.environ.get(f"{prefix}_CLIENT_CONFIG",
                                     f"~/.config/hypo-{channel}/client.toml")).expanduser()
    explicit_url = getattr(args, f"{channel}_url") or os.environ.get(f"{prefix}_URL")
    explicit_file = getattr(args, f"{channel}_token_file") or os.environ.get(f"{prefix}_TOKEN_FILE")
    token = os.environ.get(f"{prefix}_TOKEN")
    config = {}
    if (not explicit_url or not (explicit_file or token)) and config_path.is_file():
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    url = explicit_url or config.get("url") or f"http://127.0.0.1:{DEFAULT_PORTS[channel]}"
    file = explicit_file or (config.get("token_file") if not token else None)
    if file:
        path = Path(file).expanduser()
        if not explicit_file:
            path = config_path.parent / path
        token = path.read_text(encoding="utf-8").strip()
    return local_source(channel, url, token)


def local_source(channel, url, token):
    endpoint = origin(url)
    if not endpoint or urlsplit(url).query or urlsplit(url).fragment:
        raise ValueError("渠道地址须为本机 HTTP(S) 地址")
    host = endpoint[1]
    if host != "localhost" and ("%" in host or not ip_address(host).is_loopback):
        raise ValueError("渠道地址须为本机 HTTP(S) 地址")
    return Source(channel, url.rstrip("/"), token.strip() if token else None)


def first_text(row, *keys):
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if type(value) is int:
            return str(value)
    return ""


def avatar_url(row):
    if value := first_text(row, "avatarUrl", "avatar_url", "avatarPath", "avatar"):
        return value
    nested = row.get("avatar")
    return (first_text(nested, "url", "path") or None) if isinstance(nested, dict) else None


def normalize(channel, account, row, group):
    identifier = first_text(row, "id", "sourceId")
    source_id = first_text(row, "sourceId")
    if channel == "wechat":
        metadata = row.get("metadata")
        deleted = (row.get("deleted") is True or row.get("status") == "deleted"
                   or isinstance(metadata, dict) and metadata.get("deleted") is True)
        if not group and (deleted or row.get("kind") == "group"
                          or any(value.endswith("@chatroom") for value in (identifier, source_id))):
            return None
        if not group or source_id.endswith("@chatroom"):
            identifier = source_id or identifier
        if group and row.get("kind") != "group" and not identifier.endswith("@chatroom"):
            return None
    elif group and row.get("kind") != "group" and not identifier.startswith("group:"):
        return None
    if channel == "qq" and not group and identifier.startswith("c2c:"):
        identifier = (source_id or identifier).removeprefix("c2c:")
    if not identifier:
        return None
    name = first_text(row, "title") if group else first_text(row, "remark", "displayName", "nickname", "name")
    return Entry("G" if group else "P", channel, account, identifier, name or identifier, avatar_url(row))


def scan(source, selected, entries):
    if selected:
        accounts = selected
    else:
        health = source.get("/v1/health")
        accounts = health.get("accounts")
        if not isinstance(accounts, dict) or not accounts:
            raise ValueError("健康接口没有返回账号。请登录或显式指定服务账号 ID")
    problems = 0
    successful = 0
    for account in sorted(set(accounts)):
        root = f"/v1/accounts/{quote(account, safe='')}"
        for endpoint, group in (("conversations", True), ("contacts", False)):
            try:
                for row in source.pages(f"{root}/{endpoint}"):
                    if entry := normalize(source.channel, account, row, group):
                        key = (entry.kind, entry.channel, entry.account, entry.identifier)
                        prior = entries.get(key)
                        if prior is None or (not prior.avatar and entry.avatar):
                            entries[key] = entry
                successful += 1
            except (OSError, ValueError, TypeError) as exc:
                warn(source.channel, "群聊列表" if group else "联系人列表", exc)
                problems += 1
    return successful, problems


def warn(channel, operation, exc):
    detail = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
    print(f"{TITLES[channel]}{operation}读取失败（{detail}）。请检查服务、登录状态和只读令牌。", file=sys.stderr)


def demo_entries():
    return [
        Entry("G", "wechat", "wechat-demo", "demo-team@chatroom", "示例学习小组"),
        Entry("G", "qq", "qq-demo", "group:demo-project", "示例项目群"),
        Entry("P", "wechat", "wechat-demo", "wxid_demo_contact", "示例同学"),
        Entry("P", "qq", "qq-demo", "demo-colleague", "示例同事"),
    ]


def avatar_extension(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    return None


def demo_avatar(color):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    header = struct.pack(">IIBBBBB", 24, 24, 8, 2, 0, 0, 0)
    pixels = (b"\x00" + bytes(color) * 24) * 24
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")


def write_private(path, contents):
    fd, temporary = tempfile.mkstemp(prefix=".scan-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(contents)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def markdown_cell(value):
    text = " ".join(str(value).split())
    for char, escape in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ("\\", "&#92;"),
                         ("|", "&#124;"), ("[", "&#91;"), ("]", "&#93;"), ("`", "&#96;"),
                         ("*", "&#42;"), ("~", "&#126;")):
        text = text.replace(char, escape)
    return text


def report(out_dir, entries, sources, *, demo, problems):
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = out_dir / "contacts-and-groups.md"
    avatars = out_dir / "avatars"
    if path.exists() or path.is_symlink() or avatars.is_symlink():
        raise FileExistsError("输出清单已存在")
    lines = [
        "# 联系人与群聊采访清单", "",
        "这份清单含账号与名录，请保存在本机。编号在本次扫描内使用。", "",
    ]
    if demo:
        lines.extend(("本清单为虚构数据。", ""))
    if problems:
        lines.extend(("部分名录读取失败，请查看终端提示并补扫。", ""))
    missed_avatars = 0
    for kind, title in (("G", "群聊"), ("P", "联系人")):
        lines += [f"## {title}", "",
                  "| 编号 | 渠道 | 服务账号 | 名称 | 账号 ID / 会话 ID | 头像 | 关系 | 群定位 | 发言权限 |",
                  "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        group = sorted((entry for entry in entries if entry.kind == kind),
                       key=lambda entry: (entry.channel, entry.account, entry.identifier))
        for number, entry in enumerate(group, 1):
            label = f"{kind}{number:02d}"
            avatar = "—"
            try:
                if demo:
                    data = demo_avatar((60, 95, 150) if kind == "G" else (54, 133, 105))
                else:
                    data = sources[entry.channel].download_avatar(entry.avatar) if entry.avatar else None
                if data and (extension := avatar_extension(data)):
                    filename = f"{label}{extension}"
                    avatars.mkdir(mode=0o700, exist_ok=True)
                    write_private(avatars / filename, data)
                    avatar = f"![头像](avatars/{filename})"
            except (OSError, ValueError):
                pass
            if avatar == "—":
                missed_avatars += 1
            cells = [label, TITLES[entry.channel], entry.account, entry.name, entry.identifier]
            lines.append("| " + " | ".join(map(markdown_cell, cells)) + f" | {avatar} |  |  |  |")
        lines.append("")
    # Exclusive creation protects an interview worksheet if two scans target the same directory.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output:
        output.write(("\n".join(lines) + "\n").encode())
    return path, missed_avatars


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, help="从个人配置包读取渠道、服务账号和只读令牌")
    parser.add_argument("--demo", action="store_true", help="使用虚构名录与头像，离线运行")
    parser.add_argument("--out-dir", type=Path, required=True, help="保存本地采访清单的目录")
    for name, title in TITLES.items():
        parser.add_argument(f"--{name}", action="store_true", help=f"扫描{title}")
        parser.add_argument(f"--{name}-url", help=f"{title}服务地址")
        parser.add_argument(f"--{name}-account", action="append", help=f"{title}服务账号 ID，可重复")
        parser.add_argument(f"--{name}-token-file", type=Path, help=f"{title}只读令牌文件")
    args = parser.parse_args(argv)
    selected = [name for name in TITLES if any(
        getattr(args, f"{name}{suffix}") for suffix in ("", "_url", "_account", "_token_file")
    )]
    out_dir = args.out_dir.expanduser()
    if (out_dir / "contacts-and-groups.md").exists():
        parser.error("输出清单已存在。请使用新的 --out-dir 保留已填写的内容")
    sources = {}
    problems = 0
    if args.demo:
        entries = demo_entries()
    else:
        found = {}
        successful = 0
        profile = None
        if args.profile:
            from hypo_agent.config import load
            args.profile = args.profile.expanduser().resolve()
            try:
                profile = load(args.profile)
            except (OSError, ValueError):
                parser.error("无法加载个人配置包，请检查配置路径、字段和环境变量")
            selected = selected or [name for name in TITLES if getattr(profile.adapters, name).enabled]
            if not selected:
                parser.error("配置包未启用微信或个人 QQ")
        for channel in selected or TITLES:
            try:
                if profile is None:
                    source, accounts = source_settings(channel, args), getattr(args, f"{channel}_account")
                else:
                    source, accounts = profile_source(channel, args, profile)
                sources[channel] = source
                scans, failures = scan(source, accounts, found)
                successful += scans
                problems += failures
            except (OSError, ValueError, TypeError) as exc:
                warn(channel, "账号或配置", exc)
                problems += 1
        if not successful and not found:
            return 1
        entries = found.values()
    try:
        path, missed = report(out_dir, entries, sources, demo=args.demo, problems=problems)
    except OSError:
        parser.exit(1, "无法写入采访清单。请检查输出目录权限，或改用新目录。\n")
    print(f"已保存 {len(entries)} 条名录 · {path} · {missed} 条缺少头像")
    return int(bool(problems))


if __name__ == "__main__":
    raise SystemExit(main())
