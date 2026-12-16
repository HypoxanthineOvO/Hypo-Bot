"""档案的业务写入口。"""
from collections import deque
from copy import copy

from pydantic import TypeAdapter

from hypo_agent.schema import (AgentError, ArchiveItem, ArchiveReadResult,
    ArchiveSearchResult, ArchiveWriteResult, Label, ObjectCard, Quote, new_id)
from hypo_agent.shared.temporal import PROGRESS_TYPES, STATE_KINDS, assess, temporal_kind
from .policy import (check_sources, labels_for, readable, readable_labels, require_node, require_stable,
                     save_quote, unique, write_floor)
from .details import write_detail
from .articles import expand as expand_article
from .corrections import related_quote
from .recall import in_scope, quote_observed_at, source_refs

KINDS = {"quote": "quotes", "object": "objects", "guide": "guides",
         "person": "persons", "node": "nodes", "state_ref": "state_refs"}
LIFECYCLE_FIELDS = frozenset({"temporal_kind", "as_of", "expires_at", "superseded_by"})


class Archive:
    def __init__(self, ctx):
        self.ctx = ctx

    def lifecycle_links(self, kind, obj):
        if kind == "quote":
            return (related_quote(self.ctx, "previous", obj.id), related_quote(self.ctx, "next", obj.id))
        return None, getattr(obj, "superseded_by", None)

    def freshness(self, kind, obj, now, *, superseded):
        if kind in ("quote", "object"):
            fallback = self._object_fallback(obj) if kind == "object" else None
            observed = quote_observed_at(self.ctx, obj) if kind == "quote" else self._object_observed_at(obj)
            return assess(obj, now, fallback_kind=fallback, observed_at=observed, superseded=superseded)
        if kind == "state_ref":
            return {"temporal_kind": "live_reference", "as_of": obj.last_read_at,
                    "freshness_hint": "这是查询入口。请调用来源能力取得当前状态。"}
        return None

    def item(self, kind, obj, node_id, now=None, *, delivery=None):
        now = now if now is not None else self.ctx.now()
        previous, following = self.lifecycle_links(kind, obj)
        node = require_node(self.ctx, node_id) if previous or following else None

        def visible_link(link):
            if link is None:
                return None
            table = KINDS[kind]
            if node.kind != "chat" or not self.ctx.config.current.gate.enforce_label_levels:
                exists = self.ctx.store.db.execute(f"SELECT 1 FROM {table} WHERE id=?", (link,)).fetchone()
                return link if exists else None
            target = getattr(self.ctx.store, table).get(link)
            if target and readable_labels(self.ctx, node, labels_for(self.ctx, kind, target), delivery=delivery):
                return link
            return None

        following = visible_link(following)
        return ArchiveItem(id=obj.id, kind=kind, data=obj.model_dump(mode="json", exclude={"superseded_by"}),
            labels=labels_for(self.ctx, kind, obj), source_refs=source_refs(kind, obj),
            status="superseded" if following else None, supersedes=visible_link(previous),
            superseded_by=following, freshness=self.freshness(kind, obj, now, superseded=bool(following)))

    async def search(self, args, node_id, *, allow_item=None, delivery=None):
        now = self.ctx.now()
        query = args.query.casefold()
        all_words = args.all_words if args.all_words is not None else self.ctx.config.current.runtime.archive_search_all_words
        terms = (query.split() if all_words else []) or [query]
        require_node(self.ctx, node_id)
        if args.limit <= 0:
            return ArchiveSearchResult(items=[])

        def matches(archive_view, kind, sql, params, progress=None):
            repo = getattr(archive_view.ctx.store, KINDS[kind])
            cursor = archive_view.ctx.store.db.execute(sql, params)
            try:
                while rows := cursor.fetchmany(256):
                    for position, data in rows:
                        if progress is not None:
                            progress[0] = position
                        obj = repo.model.model_validate_json(data)
                        text = obj.model_dump_json(exclude={"superseded_by"}).casefold()
                        if not all(term in text for term in terms):
                            continue
                        if not in_scope(archive_view.ctx, args, kind, obj.id, obj):
                            continue
                        item = archive_view.item(kind, obj, node_id, now, delivery=delivery)
                        if (args.include_stale or not (item.freshness and item.freshness.stale)) and readable(
                                archive_view.ctx, node_id, item, delivery=delivery):
                            yield position, obj, item
            finally:
                cursor.close()

        include_quotes = not args.kinds or "quote" in args.kinds

        def scan(db, state):
            if db is not self.ctx.store.db and not db.in_transaction:
                db.execute("BEGIN")
            if db is self.ctx.store.db:
                view = self.ctx
                archive_view = self
            else:
                view = copy(self.ctx)
                view.store = self.ctx.store.readonly_snapshot(db)
                view.config = copy(self.ctx.config)
                view.config.store = view.store
                view.capability = copy(self.ctx.capability)
                view.capability.ctx = view
                archive_view = Archive(view)

            need, corr_done, next_quote, quotes_done, next_tables, done_tables = state
            next_tables = dict(next_tables)
            done_tables = dict(done_tables)
            batch = []
            extra_corrections = deque()
            if include_quotes and not corr_done:
                corrections = [
                    (obj.at, rowid, item)
                    for rowid, obj, item in matches(
                        archive_view, "quote",
                        """SELECT q.rowid, q.data
                           FROM quotes q
                           JOIN meta prev ON prev.key = 'archive_correction:previous:' || q.id
                           WHERE NOT EXISTS (
                               SELECT 1 FROM meta nxt WHERE nxt.key = 'archive_correction:next:' || q.id
                           )""",
                        (),
                    )
                ]
                corrections.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
                ordered = [item for _, _, item in corrections]
                batch.extend(ordered[:need])
                extra_corrections.extend(ordered[need:])
                corr_done = True

            if include_quotes and corr_done and not quotes_done and len(batch) < need:
                quote_pos = [next_quote]
                # Current corrections were handled above. Historical scans also allow predecessors.
                for _, _, item in matches(
                    archive_view, "quote",
                    """SELECT q.rowid, q.data
                       FROM quotes q
                       WHERE q.rowid > ?
                         AND (CASE WHEN EXISTS
                             (SELECT 1 FROM meta nxt WHERE nxt.key = 'archive_correction:next:' || q.id)
                           THEN ? ELSE NOT EXISTS
                             (SELECT 1 FROM meta prev WHERE prev.key = 'archive_correction:previous:' || q.id)
                           END)
                       ORDER BY q.rowid""",
                    (next_quote, args.include_stale), progress=quote_pos,
                ):
                    batch.append(item)
                    if len(batch) == need:
                        break
                else:
                    quotes_done = True
                next_quote = quote_pos[0]

            if (not include_quotes or quotes_done) and len(batch) < need:
                for kind, table in KINDS.items():
                    if len(batch) >= need:
                        break
                    if kind == "quote" or (args.kinds and kind not in args.kinds) or done_tables.get(kind):
                        continue
                    table_pos = [next_tables.get(kind, 0)]
                    for _, _, item in matches(
                        archive_view, kind,
                        f"SELECT rowid, data FROM {table} WHERE rowid > ? ORDER BY rowid",
                        (table_pos[0],), progress=table_pos,
                    ):
                        batch.append(item)
                        if len(batch) == need:
                            break
                    else:
                        done_tables[kind] = True
                    next_tables[kind] = table_pos[0]
            return batch, extra_corrections, (corr_done, next_quote, quotes_done, next_tables, done_tables)

        accepted = []
        pending_corrections = deque()
        corr_done = not include_quotes
        quotes_done = not include_quotes
        quote_cursor = 0
        table_cursors = {}
        done_tables = {}
        while len(accepted) < args.limit:
            if pending_corrections:
                item = pending_corrections.popleft()
                require_node(self.ctx, node_id)
                if readable(self.ctx, node_id, item, delivery=delivery) and (allow_item is None or allow_item(item)):
                    accepted.append(item)
                continue
            if corr_done and quotes_done and all(
                done_tables.get(kind) for kind in KINDS
                if kind != "quote" and (not args.kinds or kind in args.kinds)
            ):
                break
            state = (args.limit - len(accepted), corr_done, quote_cursor, quotes_done, table_cursors, done_tables)
            if self.ctx.store.db.in_transaction:
                batch, extra_corrections, (corr_done, quote_cursor, quotes_done, table_cursors, done_tables) = scan(
                    self.ctx.store.db, state)
            else:
                batch, extra_corrections, (corr_done, quote_cursor, quotes_done, table_cursors, done_tables) = (
                    await self.ctx.store.run_readonly(lambda db, st=state: scan(db, st))
                )
            if extra_corrections:
                pending_corrections.extend(extra_corrections)
            require_node(self.ctx, node_id)
            for item in batch:
                if readable(self.ctx, node_id, item, delivery=delivery) and (allow_item is None or allow_item(item)):
                    accepted.append(item)
                    if len(accepted) == args.limit:
                        break
        return ArchiveSearchResult(items=accepted)

    def check_search_result(self, args, node_id, result, *, delivery):
        require_node(self.ctx, node_id)
        now = self.ctx.now()
        items = []
        for saved in result["items"]:
            kind = saved["kind"]
            obj = getattr(self.ctx.store, KINDS[kind]).get(saved["id"])
            item = self.item(kind, obj, node_id, now, delivery=delivery) if obj else None
            if (item is None or not self.same_snapshot(item, saved)
                    or (not args.include_stale and item.freshness and item.freshness.stale)
                    or not in_scope(self.ctx, args, kind, item.id, obj)
                    or not readable(self.ctx, node_id, item, delivery=delivery)):
                raise AgentError("forbidden", "档案搜索结果已变更，请重新查询")
            items.append(item.model_dump(mode="json"))
        return {"items": items}

    @staticmethod
    def same_snapshot(item, saved):
        current = item.model_dump(mode="json", exclude={"freshness"})
        return current == {key: value for key, value in saved.items() if key != "freshness"}

    def refresh_read_result(self, node_id, saved, *, delivery):
        item = saved["item"]
        if item["kind"] not in KINDS:
            return saved
        current = self.read_item(item["id"], node_id, delivery=delivery)
        if not self.same_snapshot(current, item):
            raise AgentError("forbidden", "档案已变更，请重新读取")
        return {"item": current.model_dump(mode="json")}

    async def read(self, args, node_id, *, delivery=None):
        return ArchiveReadResult(item=self.read_item(args.id, node_id, delivery=delivery))

    def read_item(self, identifier, node_id, *, delivery=None):
        require_node(self.ctx, node_id)
        for kind, table in KINDS.items():
            obj = getattr(self.ctx.store, table).get(identifier)
            if obj:
                item = self.item(kind, obj, node_id, delivery=delivery)
                if not readable(self.ctx, node_id, item, delivery=delivery):
                    raise AgentError("forbidden", "这份档案超出所在场所的可见等级")
                expand_article(self.ctx.store, item)
                return item
        raise AgentError("not_found", "没有找到这份档案")

    async def write(self, args, node_id, trace_id, *, delivery_id=None, ask_id=None, notify=True):
        node = require_node(self.ctx, node_id)
        if node.kind == "chat":
            raise AgentError("forbidden", "发言人不能修改档案")
        if args.kind == "correction":
            raise AgentError("invalid_request", "纠正须通过派送中的 archive.write 提交")
        check_sources(args.source_refs)
        if args.kind not in ("object", "quote", "guide"):
            raise AgentError("invalid_request", "这种记录须通过派送中的 archive.write 提交")
        refs = args.source_refs
        event_id = args.data.get("event_id") if args.kind == "quote" else None
        if isinstance(event_id, str):
            refs = [*refs, event_id]
        if args.kind == "guide":
            from .guide_proposals import enqueue_guide_notes, write_guide
            from hypo_agent.shared.provenance import _is_all_owner_delivery
            ctx = self.ctx
            delivery = ctx.store.deliveries.get(delivery_id) if delivery_id else None
            if delivery_id and (not delivery or delivery.node_id != node_id or delivery.trace_id != trace_id):
                raise AgentError("forbidden", "判断方式的派送与调用来源不一致")
            if delivery and delivery.expect != "note" and _is_all_owner_delivery(ctx, delivery):
                # 私聊中以本次明确引用的本人原话为准，避免早先读取的无关内容挡住更新。
                write_floor(ctx, node.model_copy(update={"seen_labels": []}), None, refs, kind="guide")
            else:
                write_floor(ctx, node, delivery_id, refs, kind="guide")
            ask_id = ask_id or new_id("ask")
            with ctx.store.transaction():
                result = write_guide(ctx, args, node, trace_id, ask_id)
            if notify and result.status == "applied":
                await enqueue_guide_notes(ctx, "guide_direct_notes:" + ask_id)
            return result
        floor = write_floor(self.ctx, node, delivery_id, refs, kind=args.kind)
        data = dict(args.data)
        if args.kind == "quote":
            data.setdefault("id", new_id("qt"))
            data.setdefault("at", self.ctx.now())
            if self.ctx.store.quotes.get(data["id"]):
                raise AgentError("duplicate", "已经存下的原话不能改写")
            requested_labels = data.pop("labels", [])
            explicit = TypeAdapter(list[Label]).validate_python(requested_labels)
            obj, version = Quote.model_validate(data), 1
            if obj.as_of is None and temporal_kind(obj) in STATE_KINDS:
                if "at" not in args.data and not self.ctx.store.events.get(obj.event_id):
                    raise AgentError("invalid_request", "状态原话须填写观察时间或引用有时间的原始事件")
                obj.as_of = quote_observed_at(self.ctx, obj)
            floor = unique([*labels_for(self.ctx, "quote", obj), *explicit, *floor])
        else:
            data.setdefault("id", new_id("obj"))
            old = self.ctx.store.objects.get(data["id"])
            old_as_of = self._object_observed_at(old) if old else None
            if ("judge_context" in data or (old and old.judge_context)) and node.kind != "director":
                raise AgentError("forbidden", "仅主任可维护发给判断器的档案简述")
            if old:
                data = {**old.model_dump(), **data}
            if not old or "type" in args.data or "temporal_kind" in args.data:
                require_stable(data)
            data.update(source_refs=args.source_refs, version=old.version + 1 if old else 1,
                        updated_at=self.ctx.now())
            obj = ObjectCard.model_validate(data)
            new_observation = (not old or old.body != obj.body
                               or (obj.judge_context is not None and old.judge_context != obj.judge_context))
            snapshot = temporal_kind(obj, self._object_fallback(obj)) in STATE_KINDS
            if snapshot:
                self._date_snapshot(obj, old, old_as_of, args.data, new_observation)
            if old and not new_observation and (snapshot or args.data.keys() & LIFECYCLE_FIELDS):
                # With no original observation time, administrative sources must not date an undated state.
                obj.source_refs = (old.source_refs if snapshot and obj.as_of is None else
                                   list(dict.fromkeys([*old.source_refs, *obj.source_refs])))
            if obj.superseded_by != (old.superseded_by if old else None) and obj.superseded_by:
                self._check_replacement(obj)
            obj.labels = unique([*(old.labels if old else []), *obj.labels, *floor])
            if obj.judge_context:
                for person_id in obj.judge_context.person_ids:
                    self.ctx.store.persons.require(person_id)
                for place_key in obj.judge_context.place_keys:
                    self.ctx.store.places.require(place_key)
            version = obj.version
        entry = self.ctx.entry(trace_id, "F4", "archive_write", "档案已保存",
            refs={"node_id": node_id}, detail=write_detail(args.kind, obj, args.source_refs,
                before_version=version - 1))
        if args.kind == "quote":
            save_quote(self.ctx, obj, floor, entry)
        else:
            self.ctx.store.objects.put(obj, entry)
        return ArchiveWriteResult(id=obj.id, version=version)

    @staticmethod
    def _object_fallback(obj):
        return "status_snapshot" if obj.type in PROGRESS_TYPES else None

    def _object_observed_at(self, obj):
        if obj.as_of is not None:
            return obj.as_of
        if temporal_kind(obj, self._object_fallback(obj)) in STATE_KINDS:
            return self._source_observed_at(obj.source_refs)
        return None

    def _date_snapshot(self, obj, old, old_as_of, patch, new_observation):
        if patch.get("as_of") is not None:
            return
        if new_observation:
            observed = self._source_observed_at(obj.source_refs)
            if observed:
                obj.as_of = observed
            elif not old or not old_as_of or old.source_refs != obj.source_refs:
                raise AgentError("invalid_request", "状态快照须填 as_of 或引用有时间的原始记录")
            else:
                obj.as_of = old_as_of
        else:
            obj.as_of = old_as_of or self._source_observed_at(old.source_refs)

    def _source_observed_at(self, refs):
        observations = []
        for ref in refs:
            if ref.startswith("evt_") and (event := self.ctx.store.events.get(ref)):
                observations.append(event.occurred_at)
            elif ref.startswith("qt_") and (quote := self.ctx.store.quotes.get(ref)):
                observations.append(quote_observed_at(self.ctx, quote))
        return max(observations, default=None)

    def _check_replacement(self, obj):
        seen = {obj.id}
        following = obj.superseded_by
        while following:
            if following in seen:
                raise AgentError("invalid_request", "替代记录不能形成循环")
            seen.add(following)
            following = self.ctx.store.objects.require(following).superseded_by


def build(ctx):
    from .guide_hook import build_hook
    ctx.ask_hooks.append(build_hook(ctx))
    return Archive(ctx)
