"""拦截同一次派送中改写正文或拆分附件后的重发。"""
from datetime import timedelta
from difflib import SequenceMatcher
from functools import lru_cache
import hashlib
import os
import re
import stat
import unicodedata

from hypo_agent.outbound.payload import PayloadFailure, original_topic
from hypo_agent.outbound.routing import destinations
from hypo_agent.schema import AgentError


IN_FLIGHT = {"sending", "unknown", "approved", "received", "waiting_ask", "deferred"}
PROTECTED = IN_FLIGHT | {"sent", "dry_run"}
NUMBER_SEPARATOR = re.compile(r"(?<=\d)[:./-](?=\d)")


def canonical_place(ctx, route):
    route = route.strip()
    channel, sep, alias = route.partition(":")
    if not sep or ctx.store.places.get(route):
        return route
    alias = alias.strip().casefold()
    people = {person.id: person for person in ctx.store.persons.list(limit=None)}
    matches = {
        place.place_key for place in ctx.store.places.list(limit=None)
        if place.place_key.startswith(channel + ":")
        and (place.title.strip().casefold() == alias
             or ((person := people.get(place.peer_person_id)) and person.name.strip().casefold() == alias))
    }
    matches.update(f"{channel}:{account.account}" for person in people.values()
                   if person.name.strip().casefold() == alias
                   for account in person.accounts if account.channel_id == channel)
    return matches.pop() if len(matches) == 1 else route


def route_keys(ctx, request, canonicalize, persisted=None):
    try:
        routes = [persisted] if persisted else destinations(ctx, request)
    except AgentError:
        return set()
    keys = set()
    for route in routes:
        try:
            topic = original_topic(ctx, request, route) if persisted else ctx.gate.resolve_topic(request, route)
        except PayloadFailure:
            # 老记录缺话题时无法定位，不能用今天的配置猜测。
            continue
        route = canonicalize(route)
        channel, _, destination = route.partition(":")
        if channel in ("tg", "sim_tg") and ":" in destination:
            route, thread = route.rsplit(":", 1)
            topic = topic or thread
        keys.add((route, topic_key(topic)))
    return keys


def topic_key(topic):
    """Direct topic addresses, stored outbound topics and configured ids compare as one string form."""
    if topic is None or isinstance(topic, bool):
        return None
    text = str(topic).strip()
    return (text.lstrip("0") or "0") if text.isdigit() else text or None


def normalized_text(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    numeric = {match.start() for match in NUMBER_SEPARATOR.finditer(text)}
    return "".join(char for idx, char in enumerate(text)
                   if idx in numeric or (not char.isspace() and not unicodedata.category(char).startswith("P")))


def text_segments(content):
    return [normalized_text(part.text or "") for part in content if part.type == "text"]


def overlaps_text(first, second, status):
    left, right = "".join(first), "".join(second)
    if left and left == right:
        return True
    if status not in IN_FLIGHT:
        return False
    if status in ("sending", "unknown") and (set(first) & set(second)) - {""}:
        return True
    if min(len(left), len(right)) < 30:
        return False
    if (len(left) >= 40 and left[:60] in right) or (len(right) >= 40 and right[:60] in left):
        return True
    return SequenceMatcher(None, left, right).ratio() >= 0.70


def file_ids(content):
    return {part.file_id for part in content if part.type in ("file", "sticker") and part.file_id}


def sticker_ids(content):
    return {("catalog", part.sticker_id) if part.sticker_id else (part.source.kind, part.source.model_dump_json())
            for part in content if part.type == "sticker" and (part.sticker_id or part.source)}


def file_digest(path):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
            if stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return hashlib.file_digest(handle, "sha256").digest()
    except OSError:
        pass
    return None


CROSS_SKIP_PREFIXES = ("snd_ack_", "snd_commentary_", "snd_auto_sticker_", "snd_notice_")


def partial_or_unconfirmed(send):
    return send.status == "failed" and send.last_error is not None and send.last_error.code == "duplicate"


def protected_file_ids(ctx, old, content):
    # 只为纯原文件补发排除明确失败的那张图。其余段照常按编号和内容防重，
    # 包括同一文件在之前的段落已经发过的情况。
    if partial_or_unconfirmed(old) and all(part.type == "file" and part.as_file for part in content):
        snapshot = ctx.outbound.detail_snapshot(old) or {}
        failure = snapshot.get("partial_failure") or {}
        index = failure.get("file_index")
        if (failure.get("failed_kind") == "image" and failure.get("confirmed_not_sent") is True
                and type(index) is int and 0 <= index <= failure.get("accepted_parts", -1)):
            attachments = [part for part in old.content if part.type == "file"]
            if index < len(attachments) and not attachments[index].as_file:
                return file_ids(part for part in old.content if part is not attachments[index])
    return file_ids(old.content)


def cross_duplicate(ctx, content, joined, files, stickers, old):
    """Only the same attachment or the same normalized text (ignoring spacing, punctuation and case).

    Any substantive wording change — “北楼”改“南楼”、“201”改“305” — is a correction and goes out.
    """
    if files & protected_file_ids(ctx, old, content) or stickers & sticker_ids(old.content):
        return True
    return bool(joined) and len(joined) >= 6 and joined == "".join(text_segments(old.content))


def reject_cross_delivery_send(ctx, request, pending=()):
    """Concurrent director lanes (or a retried turn) must not post the same thing twice to one place.

    Only sends from other deliveries to the same destination within the configured window count:
    another node's (a parallel director lane, a manager), or the same batch re-handled elsewhere.
    `pending` holds requests already admitted by this process but not yet recorded (the Gate may
    still be reviewing them), so two concurrent identical sends cannot both pass the check.
    Only exact repeats (after normalization) and the same attachment are rejected.
    """
    window = ctx.config.current.routing.send_dedupe_window_s
    if window <= 0 or request.from_node == "core" or request.id.startswith(CROSS_SKIP_PREFIXES):
        return

    @lru_cache(maxsize=None)
    def canonicalize(route):
        return canonical_place(ctx, route)

    target = route_keys(ctx, request, canonicalize)
    # Telegram topics are stored either as the full "tg:<chat>:<topic>" route or as the base chat
    # plus an outbound topic; the timeline exposes both as the full topic address.
    places = {route for route, _ in target} | {f"{route}:{topic}" for route, topic in target
                                               if topic is not None and topic.isdigit()}
    if not places:
        return
    since = ctx.now() - timedelta(seconds=window)
    joined = "".join(text_segments(request.content))
    files, stickers = file_ids(request.content), sticker_ids(request.content)
    recorded = [row.send for row in ctx.store._timeline_sends(places=places, since=since,
                                                              statuses=tuple(sorted(PROTECTED | {"failed"})))
                if (row.at is None or row.at >= since)
                and (row.send.status in PROTECTED or partial_or_unconfirmed(row.send))]
    known = {old.id for old in recorded}
    candidates = [*recorded, *(old for old in pending if old.id not in known)]
    for old in candidates:
        if (old.id == request.id or old.dlv_id == request.dlv_id or old.from_node == "core"
                or old.id.startswith(CROSS_SKIP_PREFIXES)):
            continue
        # 同一会话节点按顺序处理不同问题时，可能正当地说同样的话；只拦并发的另一条线，
        # 或同一批消息被转交/重派后的再次回复。
        same_line = old.from_node == request.from_node and old.trace_id != request.trace_id
        if same_line and not set(old.source_refs) & set(request.source_refs):
            continue
        previous = route_keys(ctx, old, canonicalize, ctx.store.get_send_route(old.id))
        if not (target & previous if target and previous else old.target == request.target):
            continue
        if cross_duplicate(ctx, request.content, joined, files, stickers, old):
            ctx.log(request.trace_id, "E4", "gate", "跨派送重复发送已拦截", outcome="blocked",
                    refs={"snd_id": request.id, "node_id": request.from_node},
                    detail={"duplicate_of": old.id, "duplicate_dlv_id": old.dlv_id, "window_s": window})
            raise AgentError("duplicate", f"刚才已有另一轮处理向该会话发过相同或高度相似的内容（snd_id={old.id}，"
                             f"状态 {old.status}），已拦截防重；不要重复发送，确需补充请只说新的信息")


def reject_overlapping_send(ctx, request, in_flight=None):
    prior = [old for old in ctx.store.sends.list(dlv_id=request.dlv_id, limit=None)
             if old.id != request.id]
    if not prior or any(old.target == request.target and old.content_hash == request.content_hash for old in prior):
        return  # Gate reuses the original request, including its current status.

    root = (ctx.store.path / "files").resolve()

    @lru_cache(maxsize=None)
    def file_location(file_id):
        ref = ctx.store.files.get(file_id)
        if ref:
            try:
                path = (root / ref.path).resolve()
                if path.is_relative_to(root):
                    return path, ref.size
            except (OSError, RuntimeError, ValueError):
                pass
        return None, None

    digest = lru_cache(maxsize=None)(file_digest)

    def same_file(first, second):
        left, left_size = file_location(first)
        right, right_size = file_location(second)
        if left is None or right is None:
            return False
        if left == right:
            return True
        return left_size == right_size and (checksum := digest(left)) is not None and checksum == digest(right)

    @lru_cache(maxsize=None)
    def canonicalize(route):
        return canonical_place(ctx, route)

    target = route_keys(ctx, request, canonicalize)
    text, files = text_segments(request.content), file_ids(request.content)
    stickers = sticker_ids(request.content)
    for old in prior:
        partial = partial_or_unconfirmed(old)
        if old.status not in PROTECTED and not partial:
            continue
        previous = route_keys(ctx, old, canonicalize, ctx.store.get_send_route(old.id))
        same_route = bool(target & previous) if target and previous else old.target == request.target
        if not same_route:
            continue
        previous_files = protected_file_ids(ctx, old, request.content)
        if files & previous_files or any(same_file(a, b) for a in files for b in previous_files):
            raise AgentError("duplicate", f"本轮向该对象已提交过相同附件（snd_id={old.id}，状态 {old.status}），"
                             "已拦截防重，严禁重复发送或拆分重发")
        if stickers & sticker_ids(old.content):
            raise AgentError("duplicate", f"本轮向该对象已提交过相同表情（snd_id={old.id}，状态 {old.status}），"
                             "已拦截防重，严禁重复发送或拆分重发")
        status = (in_flight or {}).get(old.id, old.status)
        if partial:
            status = "unknown"
        if overlaps_text(text, text_segments(old.content), status):
            if partial:
                raise AgentError("duplicate", f"本轮已提交过高度相似的正文（snd_id={old.id}）。{old.last_error.message}")
            raise AgentError("duplicate", f"本轮向该对象已提交过高度相似的正文（snd_id={old.id}，状态 {old.status}），"
                             "已拦截防重，严禁修改措辞或拆分重发")
