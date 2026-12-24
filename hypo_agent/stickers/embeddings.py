"""Optional local vector cache for ranking already-allowed stickers."""

import asyncio
from base64 import b64encode
from dataclasses import dataclass
from hashlib import sha256
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
from struct import Struct
from time import monotonic, time

import httpx

from hypo_agent.shared.media import image_mime
from hypo_agent.shared.paired_places import channel_pairs
from hypo_agent.schema import AgentError
from .settings import place_names


ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-2:embedContent"
DIMENSIONS = 768
VECTOR = Struct(f"<{DIMENSIONS}f")
TIMEOUT_S = 3.0
REQUEST_INTERVAL_S = 1.0
MAX_IMAGE_BYTES = 2 * 1024 * 1024
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp"}
SCHEMA = """CREATE TABLE IF NOT EXISTS sticker_embeddings (
    sticker_id TEXT PRIMARY KEY, content_hash TEXT NOT NULL,
    vector BLOB NOT NULL, updated_at REAL NOT NULL
)"""
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmbeddingInput:
    sticker_id: str
    content_hash: str
    text: str
    image: Path | None


DIGITS = str.maketrans("零一二三四五六七八九〇", "01234567890")


def search_terms(query):
    query = query.translate(DIGITS)
    terms = set(re.findall(r"[0-9]+[\u4e00-\u9fff]+|[\u4e00-\u9fff]+|[^\W\u4e00-\u9fff]+(?:[-.][^\W\u4e00-\u9fff]+)*", query.casefold()))
    # Keep the complete term, the number with its classifier, and Chinese bigrams.
    result = terms.copy()
    for word in terms:
        if match := re.fullmatch(r"([0-9]*)([\u4e00-\u9fff]+)", word):
            number, chinese = match.groups()
            if number:
                result.add(number + chinese[0])
            result.update(chinese[i:i+2] for i in range(len(chinese) - 1))
    return result


def keyword_score(sticker, terms, *, automatic=False):
    if not terms:
        return 0.0
    note = sticker.usage_note
    if automatic and "收集的表情包" in note:
        note = ""
    fields = (
        (" ".join(sticker.tags).casefold(), 1.2),
        ((sticker.pack_title or "").casefold(), .9),
        (note.casefold(), .8),
        (sticker.literal.casefold(), .6),
    )
    if not automatic:
        fields += ((sticker.id.casefold(), 1.0), (getattr(sticker.source, "packId", "").casefold(), .8))
    fields = [(value.translate(DIGITS), weight) for value, weight in fields]
    # Each term contributes at most the tag weight, regardless of how many fields match.
    matched = math.fsum(max((weight for value, weight in fields if term in value), default=0)
                        for term in terms)
    return .15 * min(1.0, matched / (1.2 * len(terms)))


def _input(sticker, catalog):
    note = sticker.usage_note.strip()
    text = "\n".join(filter(None, ("" if "收集的表情包" in note else note, sticker.literal.strip(),
                                   " ".join(sticker.tags), sticker.pack_title)))
    image, version = None, None
    if sticker.source.kind == "file" and Path(sticker.source.path).suffix.lower() in IMAGE_SUFFIXES:
        try:
            path = catalog.file_path(sticker.source)
            stat = path.stat()
            if stat.st_size <= MAX_IMAGE_BYTES:
                image = path
                version = (sticker.source.path, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        except (AgentError, OSError):
            pass
    if not text and image is None:
        return None
    digest = sha256(repr((ENDPOINT, DIMENSIONS, text, version)).encode()).hexdigest()
    return EmbeddingInput(sticker.id, digest, text, image)


def _image_part(path):
    if path is None:
        return None
    with path.open("rb") as handle:
        data = handle.read(MAX_IMAGE_BYTES + 1)
    mime = image_mime(data[:16])
    if mime in IMAGE_MIMES and len(data) <= MAX_IMAGE_BYTES:
        return {"inline_data": {"mime_type": mime, "data": b64encode(data).decode("ascii")}}


def _cached(db, inputs):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'sticker_embeddings' AND type = 'table'").fetchone():
        return {}
    params = ",".join("?" for _ in inputs)
    rows = db.execute(f"""
        SELECT sticker_id, content_hash, vector FROM sticker_embeddings WHERE sticker_id IN ({params})
    """, tuple(inputs))
    return {sticker_id: VECTOR.unpack(blob) for sticker_id, digest, blob in rows
            if digest == inputs[sticker_id].content_hash and isinstance(blob, bytes) and len(blob) == VECTOR.size}


def _load_cache(db, candidates, catalog):
    inputs = {item.sticker_id: item for sticker in candidates if (item := _input(sticker, catalog))}
    return inputs, _cached(db, inputs) if inputs else {}


def _save(store, item, vector):
    store.db.execute("""
        INSERT INTO sticker_embeddings(sticker_id, content_hash, vector, updated_at) VALUES (?, ?, ?, ?)
        ON CONFLICT(sticker_id) DO UPDATE SET content_hash = excluded.content_hash,
            vector = excluded.vector, updated_at = excluded.updated_at
    """, (item.sticker_id, item.content_hash, VECTOR.pack(*vector), time()))


class StickerEmbeddings:
    def __init__(self, ctx):
        self.ctx = ctx
        self.fill_task = None
        self.next_request_at = 0.0
        self.failed_hashes = set()

    async def stop(self):
        if self.fill_task and not self.fill_task.done():
            self.fill_task.cancel()
            await asyncio.gather(self.fill_task, return_exceptions=True)

    async def _embed(self, parts, key):
        # The foreground query and the background index share the same request rate.
        while (delay := self.next_request_at - monotonic()) > 0:
            if delay >= TIMEOUT_S:
                raise TimeoutError
            await asyncio.sleep(delay)
        self.next_request_at = monotonic() + REQUEST_INTERVAL_S
        response = await self.ctx.http_for(ENDPOINT).post(
            ENDPOINT, json={"content": {"parts": parts}, "output_dimensionality": DIMENSIONS},
            headers={"x-goog-api-key": key}, timeout=TIMEOUT_S, follow_redirects=False,
        )
        if response.status_code == 429:
            self.next_request_at = monotonic() + 60
        response.raise_for_status()
        values = response.json()["embedding"]["values"]
        if len(values) != DIMENSIONS or any(type(value) not in (int, float) for value in values):
            raise ValueError("invalid sticker embedding")
        norm = math.hypot(*values)
        if not math.isfinite(norm) or not norm:
            raise ValueError("invalid sticker embedding")
        return [value / norm for value in values]

    async def _embed_sticker(self, item, key):
        try:
            image = await asyncio.to_thread(_image_part, item.image) if item.image else None
        except OSError:
            image = None
        async with asyncio.timeout(TIMEOUT_S):
            if image:
                parts = ([{"text": item.text}] if item.text else []) + [image]
                try:
                    return await self._embed(parts, key)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 400 or not item.text:
                        raise
            if item.text:
                return await self._embed([{"text": f"title: none | text: {item.text}"}], key)

    async def _fill(self, missing, key):
        try:
            await self.ctx.store.run_write(lambda store: store.db.execute(SCHEMA).close())
            for item in missing:
                try:
                    vector = await self._embed_sticker(item, key)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 400:
                        raise
                    self.failed_hashes.add(item.content_hash)
                    continue
                if vector is not None:
                    await self.ctx.store.run_write(_save, item, vector)
        except (TimeoutError, httpx.HTTPError):
            return
        except (sqlite3.Error, KeyError, TypeError, ValueError, OverflowError) as exc:
            log.debug("Sticker embedding cache fill skipped (%s)", type(exc).__name__)

    async def recall(self, candidates, catalog, route, draft, recent, settings):
        count = min(settings.recall_top_k, len(candidates), 255)
        terms = search_terms(draft)
        exact_places = place_names(route, pairs=channel_pairs(self.ctx)) - {"global", ""}
        similarities = {}
        if (count and self.ctx.config.current.judges.implementation != "fake"
                and not self.ctx.stopping.is_set() and self.next_request_at - monotonic() < TIMEOUT_S
                and (key := os.environ.get(settings.decisions_key_env, "").strip())):
            try:
                async with asyncio.timeout(TIMEOUT_S):
                    inputs, vectors = await self.ctx.store.run_readonly(
                        lambda db: _load_cache(db, candidates, catalog))
                    missing = [item for item in inputs.values()
                               if item.sticker_id not in vectors and item.content_hash not in self.failed_hashes]
                    if missing and (self.fill_task is None or self.fill_task.done()):
                        self.fill_task = asyncio.create_task(self._fill(missing, key))
                    if vectors:
                        query = f"适合表达这段回复情绪和态度的表情包：{draft}\n前文：{' '.join(recent)}"
                        vector = await self._embed([{"text": f"task: search result | query: {query}"}], key)
                        # Both cached and query vectors are normalized by _embed.
                        similarities = {sid: sum(a * b for a, b in zip(vector, cached, strict=True))
                                        for sid, cached in vectors.items()}
            except (TimeoutError, httpx.HTTPError, sqlite3.Error, KeyError, TypeError, ValueError, OverflowError) as exc:
                log.debug("Sticker recall using keywords only (%s)", type(exc).__name__)

        if not similarities:
            count = min(len(candidates), 255)

        def score(sticker):
            bonus = keyword_score(sticker, terms, automatic=True)
            if sticker.id not in similarities:
                return bonus
            return similarities[sticker.id] + bonus + (.03 if exact_places.intersection(sticker.scopes) else 0)

        ordered = sorted(candidates, key=score, reverse=True)
        ranked = ordered[:count]
        # While the vector index warms up, reserve a small share for lexical matches.
        if similarities and count >= 4:
            missing = [s for s in ordered if s.id not in similarities and score(s) > 0]
            reserved = missing[:max(1, count // 10)]
            extras = [s for s in reserved if s not in ranked]
            for item in extras:
                index = next(i for i in reversed(range(count)) if ranked[i] not in reserved)
                ranked.pop(index)
                ranked.append(item)
        return ranked
