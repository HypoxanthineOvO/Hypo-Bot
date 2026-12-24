"""Read the public JSON item contract of agent-reach without exposing command output in logs."""
import asyncio
from contextlib import suppress
from datetime import datetime, timezone
from itertools import zip_longest
import json
import logging
from urllib.parse import parse_qsl, urlsplit

from hypo_agent.config.proactive import AgentReachSource, XRadarConfig
from hypo_agent.gate.secrets import redact_secrets

from .link_thumbnails import first_cover

log = logging.getLogger(__name__)
_METRICS = ("play", "view", "duration", "bvid", "likes", "like", "liked_count", "comments", "comment_count",
            "collected_count", "share", "shares", "share_count", "reply", "replies", "favorite", "coin", "danmaku")


class SourceUnavailable(RuntimeError):
    """The channel reported ok=false."""


def parse_items(payload, source: AgentReachSource):
    if isinstance(payload, dict) and payload.get("ok") is False:
        raise SourceUnavailable("ok=false")
    if not isinstance(payload, dict) or payload.get("ok") is not True or not isinstance(payload.get("items"), list):
        raise ValueError("unsuccessful response")
    rows = []
    for item in payload["items"][:source.limit]:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        try:
            parsed = urlsplit(url) if isinstance(url, str) else None
            if (not parsed or parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                    or parsed.port == 0 or any(c.isspace() or ord(c) < 32 for c in url)):
                continue
            if source.channel == "xiaohongshu":
                url = parsed._replace(query="", fragment="").geturl()
            if url != redact_secrets(url) or any(k.lower().endswith("token") for k, _ in parse_qsl(urlsplit(url).query)):
                continue
        except ValueError:
            continue
        text = "\n".join(dict.fromkeys(v.strip() for v in (item.get("title"), item.get("text"))
                                      if isinstance(v, str) and v.strip()))
        if not text:
            continue
        raw = item.get("raw") if isinstance(item.get("raw"), dict) else {}
        stats = raw.get("stats") if isinstance(raw.get("stats"), dict) else {}
        metrics = {}
        for key in _METRICS:
            value = stats.get(key, raw.get(key, item.get(key)))
            if isinstance(value, (str, float, int)):
                metrics[key] = redact_secrets(str(value)[:80]) if isinstance(value, str) else value
        published = item.get("published_at")
        if isinstance(published, (int, float)):
            try:
                # Modern Unix milliseconds have at least 12 digits.
                seconds = published / 1000 if abs(published) >= 100_000_000_000 else published
                published = datetime.fromtimestamp(seconds, timezone.utc).isoformat()
            except (ValueError, OverflowError, OSError):
                published = ""
        name = source.name or source.channel
        rows.append(dict(url=url, text=text[:6000], timestamp=str(published or ""), source=source.channel,
                         author=str(item.get("author") or ""), handle=name, feed_name=name, engagement=metrics,
                         topics=source.topics, target_routes=source.target_routes, max_age_hours=source.max_age_hours))
        if cover := first_cover((item, raw), ("thumbnail_url", "thumbnail", "cover", "pic", "image"), url):
            rows[-1]["thumbnail_url"] = cover
    return rows


async def collect_agent_reach(config: XRadarConfig):
    semaphore = asyncio.Semaphore(3)

    async def collect(source):
        args = [config.agent_reach_bin, source.channel, source.action]
        if source.action == "search":
            args.append(source.query.strip())
        args.extend(["--limit", str(source.limit)])
        try:
            async with semaphore, asyncio.timeout(config.feed_timeout_s):
                proc = await asyncio.create_subprocess_exec(
                    *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    data, _ = await proc.communicate()
                finally:
                    if proc.returncode is None:
                        with suppress(ProcessLookupError):
                            proc.kill()
                        await proc.wait()
                rows = parse_items(json.loads(data), source)
                if proc.returncode:
                    raise RuntimeError("nonzero exit")
                return rows
        except (OSError, RuntimeError, ValueError, RecursionError) as exc:
            log.warning("stage=x_radar.agent_reach channel=%s action=%s code=%s",
                        source.channel, source.action, type(exc).__name__)
            return []

    batches = await asyncio.gather(*(collect(source) for source in config.agent_reach_sources))
    return [row for group in zip_longest(*batches) for row in group if row]
