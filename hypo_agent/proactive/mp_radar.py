"""Read explicitly subscribed WeChat conversations and deliver only to the owner's TG topic."""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import yaml

from hypo_agent.config.adapter_profile import adapter_settings
from hypo_agent.config.adapter_specs import WechatSpec
from hypo_agent.capability.transports import HttpTransport
from hypo_agent.ops_notify.deliver import OpsNotifier
from hypo_agent.schema import AdapterSent, AgentError, TelegramNotifyRequest, new_id
from .link_thumbnails import first_cover
from .state import State, stable_key
from .x_radar import Highlight, format_tg_item


def _article(raw):
    url = raw.strip().replace("&amp;", "&")
    if len(url) > 4000 or re.search(r"[\s\x00-\x1f\\]", url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.netloc.lower() != "mp.weixin.qq.com":
        return None
    short = re.fullmatch(r"/s/[\w-]+/?", parts.path, re.ASCII)
    if not short and parts.path != "/s":
        return None
    params = parse_qsl(parts.query, keep_blank_values=True)
    # Drop login and sharing context before handing the public link to another service.
    public = [(k, v) for k, v in params if k in {
        "__biz", "mid", "idx", "sn", "chksm", "timestamp", "signature", "src", "ver", "uin_type",
    }]
    if not short and not any(k in {"mid", "sn", "signature"} and v for k, v in public):
        return None
    base = "https://mp.weixin.qq.com" + parts.path.rstrip("/")
    link = base + ("?" + urlencode(public) if public else "")
    if len(link) > 4000:
        return None
    values = dict(public)
    identity = [values.get(k) for k in ("__biz", "mid", "idx")]
    key = identity if all(identity) else [base, sorted(public)]
    return stable_key(key), link


def _matches(cfg, title, summary):
    text = (title + "\n" + summary).casefold()
    if any(word.casefold() in text for word in cfg.exclude if word):
        return False
    return not cfg.include or any(word.casefold() in text for word in cfg.include if word)


def _expand(cfg, account, conversation, row, published):
    if row.get("direction") not in ("in", "incoming") or row.get("senderId") != conversation:
        return
    metadata = row.get("metadata") or {}
    shard = (row.get("sourceIds") or {}).get("shard") or metadata.get("shard", "")
    if not (conversation.startswith("gh_") or str(shard).startswith("biz_message_")):
        return
    app = metadata.get("app") or {}
    if app:
        items = app.get("items") or [app]
    else:
        link = metadata.get("link")
        if not isinstance(link, dict) or not link:
            return
        items = [link]
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError("invalid article")
        title = (item.get("title") or "").strip()
        summary = (item.get("summary") or item.get("des") or item.get("digest") or item.get("description") or "").strip()
        article = _article(item.get("url") or "")
        if not title or not article or not _matches(cfg, title, summary):
            continue
        key, url = article
        sources = (item, app, metadata.get("link")) if index == 0 else (item,)
        cover = first_cover(sources,
                            ("thumbnailUrl", "thumbnail_url", "thumburl", "cover", "cover_1_1"), url)
        yield dict(article=key, source=stable_key([account, conversation, row["id"], index]),
                   account=account, conversation=conversation, published=published.isoformat(),
                   title=title, summary=summary, url=url, thumbnail_url=cover,
                   author=(item.get("sourceName") or app.get("sourceName") or conversation)[:120])


class _IncompleteHistory(Exception):
    """The reader reported unavailable or partial history."""


def _check_coverage(page, account):
    coverage = page.get("coverage", {})
    if not isinstance(coverage, (str, dict)):
        raise ValueError("invalid coverage")

    biz = page.get("bizCoverage")
    details = biz if isinstance(biz, dict) else {}
    status = details.get("status", details.get("state", biz))
    for field in (coverage, details):
        if isinstance(field, dict):
            partial = field.get("partial", False)
            if not isinstance(partial, bool):
                raise ValueError("invalid partial flag")
            if partial:
                raise _IncompleteHistory
    if biz is None and account != "wechat-local":
        return
    if status in ("absent", "partial", "unavailable", "degraded"):
        raise _IncompleteHistory
    if status not in ("ok", "complete"):
        raise ValueError("invalid bizCoverage")
    if "shards" in details:
        shards = details["shards"]
        if not isinstance(shards, dict) or not all(isinstance(v, str) for v in shards.values()):
            raise ValueError("invalid shards")
        if not shards or any(v != "ok" for v in shards.values()):
            raise _IncompleteHistory
    elif account == "wechat-local" and isinstance(biz, dict) and status == "ok":
        raise _IncompleteHistory


async def _collect(http, channel, cfg, account, conversation, since, at):
    cursor, visited, items = None, set(), []
    while True:
        params = {"conversationId": conversation, "limit": 200}
        if cursor:
            params["cursor"] = cursor
        http.cookies.clear()
        response = await http.get(channel.endpoint.rstrip("/") + "/v1/wechat/messages", params=params,
                                  headers={"Authorization": f"Bearer {channel.token}"})
        response.raise_for_status()
        page = response.json()
        rows = page["items"]
        if not isinstance(rows, list):
            raise ValueError("invalid items")
        _check_coverage(page, account)
        if cursor and not rows:
            raise ValueError("empty continuation")
        outside = False
        for row in rows:
            if row["accountId"] != account or row["conversationId"] != conversation or not row["id"]:
                raise ValueError("unexpected source")
            published = datetime.fromisoformat(row["timestamp"])
            if published.tzinfo is None:
                raise ValueError("missing timezone")
            published = published.astimezone(timezone.utc)
            if published < since:
                outside = True
            elif published <= at:
                items.extend(_expand(cfg, account, conversation, row, published))
        more, cursor = page.get("hasMore"), page.get("nextCursor")
        if more is not None and not isinstance(more, bool):
            raise ValueError("invalid hasMore")
        if more is True and not cursor:
            raise ValueError("missing cursor")
        if outside or more is False or (more is None and "nextCursor" in page and cursor is None):
            return items
        if not isinstance(cursor, str) or not cursor or cursor in visited or not rows:
            raise ValueError("missing page")
        visited.add(cursor)


def _channel(snapshot, channel_id):
    channel, = [c for c in snapshot.channels.channels if c.enabled and c.kind == "real" and c.id == channel_id]
    return channel


def _owner_target(snapshot, directory, cfg):
    channel = _channel(snapshot, "tg")
    notifier = OpsNotifier(config_dir=directory)
    binding = notifier._telegram_binding()
    if (not cfg.owner_only or channel.seen_from != "assistant" or not binding
            or not binding.allow_send or not cfg.tg_topic.strip() or cfg.tg_topic.strip().isdigit()):
        raise ValueError("owner topic required")
    chat = binding.allowed_chat_ids[0]
    thread, _ = notifier._topic(binding, cfg.tg_topic.strip(), chat)
    private = snapshot.gate.owner_private_places
    if f"tg:{chat}" not in private and f"tg:{chat}:{thread}" not in private:
        raise ValueError("not an owner-private place")
    return channel, f"{chat}:{thread}"


def _card(item):
    body = (item["author"].strip() or item["conversation"]) + "\n" + item.get("excerpt", item["summary"])
    return format_tg_item(Highlight(title=item["title"][:500], highlight=body[:1121], url=item["url"],
                                    score=1, worthy_for_group=False))


async def _deliver_mp(http, target, topic, item):
    channel, place = target
    html, _ = _card(item)
    # Explicit chat:thread prevents adapter defaults. Never archive through Core.
    request = TelegramNotifyRequest(snd_id="mp-radar:" + item["article"], place_id=place,
                                    topic=topic, text=html, silent=True)
    response = await http.post(channel.endpoint.rstrip("/") + "/v1/notify", json=request.model_dump(mode="json"),
                               headers={"Authorization": f"Bearer {channel.token}"})
    response.raise_for_status()
    return AdapterSent.model_validate(response.json()).channel_message_id.strip()


async def _enrich(snapshot, cfg, items, failures, transport):
    if not cfg.fetch_body or not cfg.max_body_per_run:
        return
    short = [item for item in items if len(item["summary"]) < 40]
    if not short:
        return
    cap = next((c for c in snapshot.capabilities.capabilities if c.id == "wechat.article.read"
                and c.effect == "read" and c.gate == "free" and c.transport.type == "http"), None)
    if cap is None:
        failures.append("reader_unavailable")
        return
    for item in short[:cfg.max_body_per_run]:
        try:
            # Fresh client: never share the adapter's cookies or credentials.
            async with httpx.AsyncClient(trust_env=False, timeout=30, transport=transport) as http:
                result = await HttpTransport(http).call(cap, new_id("cap"), {"url": item["url"]})
            if result.get("needs_human") or any(result.get(k) in ("needs_human", "captcha")
                                                for k in ("status", "error", "code")):
                failures.append("needs_human")
                break
            body = result.get("markdown") or result.get("text") or result.get("content")
            if isinstance(body, str) and ("请输入验证码" in body or "完成验证后" in body):
                failures.append("needs_human")
                break
            if not isinstance(body, str) or not body.strip():
                raise ValueError("missing body")
            item["excerpt"] = body.strip()[:500]
        except (AgentError, httpx.HTTPError, ValueError):
            failures.append("reader_failed")
            break


@contextmanager
def _private_http_logs():
    # HTTPX logs full request URLs at INFO, including conversation IDs and cursors.
    task = asyncio.current_task()
    logger = logging.getLogger("httpx")

    def other_task(record):
        return getattr(record, "taskName", None) != task.get_name()

    logger.addFilter(other_task)
    try:
        yield
    finally:
        logger.removeFilter(other_task)


async def run_mp_radar(snapshot, directory, *, dry_run=False, at=None, transport=None):
    cfg = snapshot.proactive.mp_radar
    failures = []
    result = dict(status="dry_run" if dry_run else "ok", sent=0, failures=failures)
    if not cfg.enabled and not dry_run:
        return dict(result, status="disabled")
    if not cfg.owner_only:
        return dict(result, failures=["owner_only_required"])
    allowed = {(account, place) for account, rule in cfg.accounts.items() for place in rule.allow
               if place.strip() and place not in rule.deny and not place.endswith("@chatroom")}
    if not allowed:
        return result
    at = (at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    state = State(cfg.state_db_path)
    directory = Path(directory)
    async with state.locked("mp_radar", dry_run=dry_run), httpx.AsyncClient(
            transport=transport, trust_env=False, timeout=30) as http:
        completed, fresh = [], []
        try:
            path = snapshot.adapters.wechat.config_file or directory / "wechat.yaml"
            bindings = adapter_settings(path, WechatSpec, directory).channels
        except (ValueError, OSError, yaml.YAMLError):
            bindings = []
            failures.append("wechat_config")
        for account, conversation in sorted(allowed):
            watermark = state.mp_cursor(account, conversation)
            since = (watermark - timedelta(minutes=cfg.overlap_minutes) if watermark
                     else at - timedelta(hours=cfg.max_age_hours))
            try:
                binding, = [b for b in bindings if b.account == account]
                channel = _channel(snapshot, binding.channel_id)
            except ValueError:
                failures.append("wechat_config")
                continue
            try:
                with _private_http_logs():
                    fresh.extend(await _collect(http, channel, cfg, account, conversation, since, at))
                completed.append((account, conversation))
            except _IncompleteHistory:
                failures.append("incomplete_history")
            except httpx.HTTPError:
                failures.append("wechat_read_failed")
            except (KeyError, TypeError, ValueError, AttributeError):
                failures.append("invalid_response")

        pending = state.pending_mp()
        articles = {item["article"] for item in pending}
        sources = {item["source"] for item in pending}
        new = []
        for item in sorted(fresh, key=lambda i: i["published"], reverse=True):
            key, source = item["article"], item["source"]
            if key in articles or source in sources or state.mp_seen(key, source):
                continue
            articles.add(key)
            sources.add(source)
            new.append(item)
        queue = [item for item in pending + new if (item["account"], item["conversation"]) in allowed
                 and _matches(cfg, item["title"], item["summary"])]
        queue.sort(key=lambda i: i["published"], reverse=True)
        batch = queue[:cfg.max_per_run]
        result["matched"] = len(queue)
        if dry_run:
            return dict(result, preview=[_card(item)[1] for item in batch])
        state.stage_mp(new, completed, at, group_since=(
            at - timedelta(hours=cfg.max_age_hours) if cfg.feed_into_group_radar else None
        ))
        if batch:
            try:
                target = _owner_target(snapshot, directory, cfg)
            except (OSError, ValueError, TypeError, yaml.YAMLError):
                return dict(result, failures=failures + ["owner_target_invalid"])
            unprepared = [item for item in batch if not item.get("prepared")]
            await _enrich(snapshot, cfg, unprepared, failures, transport)
            if unprepared:
                state.prepare_mp(unprepared)
            http.cookies.clear()
            for item in batch:
                try:
                    receipt = await _deliver_mp(http, target, cfg.tg_topic, item)
                except (httpx.HTTPError, ValueError):
                    receipt = None
                if receipt:
                    state.confirm_mp(item["article"], receipt)
                    result["sent"] += 1
                else:
                    failures.append("telegram_unconfirmed")
        return result


def group_candidates(cfg, at):
    """Only expose public article fields, rechecking current subscriptions on read."""
    if not cfg.enabled or not cfg.feed_into_group_radar or not cfg.owner_only:
        return []
    posts = []
    for item in State(cfg.state_db_path).recent_mp_candidates(at - timedelta(hours=cfg.max_age_hours)):
        rule = cfg.accounts.get(item["account"])
        place = item["conversation"]
        if not rule or place not in rule.allow or place in rule.deny or not _matches(cfg, item["title"], item["summary"]):
            continue
        author = item["author"] if item["author"] != place else "公众号"
        posts.append(dict(source="mp", feed_name=author, handle=author, author=author, url=item["url"],
                          text=item["title"] + "\n" + item["summary"], timestamp=item["published"],
                          collected_at=item["collected_at"]))
        if item.get("thumbnail_url"):
            posts[-1]["thumbnail_url"] = item["thumbnail_url"]
    return posts
