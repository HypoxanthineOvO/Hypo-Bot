"""补差导入在核心持有的同一个连接里原子执行。"""
from pathlib import Path
import yaml
from hypo_agent import schema as s
from hypo_agent.schema.guide_parameters import merge_guide_parameters
from hypo_agent.store.account_verification import account_key, hold_unverified_accounts, strip_imported_refs
from .files import SEED_TABLES, RUNTIME_FIELDS, REVISION_FIELDS, comparable, portable, load_seed


def comparable_fields(table, obj):
    fields = comparable(table, obj)
    if table == "guides":
        params = fields.pop("parameters") or {}
        for group, values in params.items():
            if isinstance(values, dict):
                fields.update({f"parameters.{group}.{key}": value
                               for key, value in values.items() if value is not None})
            elif values:
                fields[f"parameters.{group}"] = values
    return fields


class SeedService:
    def __init__(self, store, *, config_version=1, info_class_names=None):
        self.store = store
        self.config_version = config_version
        self.info_class_names = info_class_names or {}

    def item(self, table, obj):
        repository = getattr(self.store, table)
        name = getattr(obj, "name", "") or getattr(obj, "title", "")
        if table == "rules":
            name = self.info_class_names.get(obj.info_class, "规章：" + obj.info_class)
        if not name:
            text = getattr(obj, "body", "") or getattr(obj, "text", "")
            name = ("判断方式：" if table == "guides" else "原话：") + text[:40]
        return s.SeedItem(table=table, id=str(getattr(obj, repository.key)), name=name)

    def diff(self, directory, *, fill_only=False, interview_overrides=False):
        incoming = self.read_overrides(directory) if interview_overrides else load_seed(directory)
        return self.compare(self.prepare_incoming(incoming, fill_only))

    def read_overrides(self, directory):
        file = Path(directory) / "overrides.yaml"
        try:
            if file.is_symlink():
                raise ValueError
            changes = yaml.safe_load(file.read_text(encoding="utf-8"))
            allowed = {"persons": {"profile"}, "places": {"profile", "audience_level"} | s.PLACE_SPEAK_FIELDS | s.PLACE_ATTENTION_FIELDS}
            profile_fields = {"persons": {"relationship", "is_teacher", "followup_tier", "priority"},
                              "places": {"purpose", "owner_role", "tone"}}
            if not isinstance(changes, dict) or not set(changes) <= {*allowed, "objects", "guides"}:
                raise ValueError
            result = {table: {} for table in SEED_TABLES}
            for table, fields in allowed.items():
                repository = getattr(self.store, table)
                for key, patch in changes.get(table, {}).items():
                    old = repository.require(key)
                    if not isinstance(patch, dict) or not set(patch) <= fields:
                        raise ValueError
                    patch = patch.copy()
                    if table == "places":
                        patch = s.compatible_speak_fields(patch, update=True)
                    if "profile" in patch:
                        if not isinstance(patch["profile"], dict) or not set(patch["profile"]) <= profile_fields[table]:
                            raise ValueError
                        patch["profile"] = {**(old.profile.model_dump() if old.profile else {}), **patch["profile"]}
                    result[table][key] = type(old).model_validate({**old.model_dump(), **patch})
            for value in changes.get("objects", []):
                obj = s.ObjectCard.model_validate(value)
                if (not obj.id.startswith("obj_interview_") or not obj.judge_context or obj.body
                        or obj.id in result["objects"]):
                    raise ValueError
                old = self.store.objects.get(obj.id)
                if old:
                    if not old.judge_context:
                        raise ValueError
                    # ID 只是定位键；审批只针对摘要，不能替换正文、来源、标签、作用域和时间。
                    context = old.judge_context.model_copy(update={"summary": obj.judge_context.summary})
                    obj = old.model_copy(update={"judge_context": context})
                result["objects"][obj.id] = obj
            for identifier, patch in changes.get("guides", {}).items():
                if not isinstance(identifier, str) or not isinstance(patch, dict) or not patch or not set(patch) <= {"summary", "parameters"}:
                    raise ValueError
                old = self.store.guides.require(identifier)
                patch = patch.copy()
                if "parameters" in patch:
                    patch["parameters"] = merge_guide_parameters(old.parameters, patch["parameters"])
                result["guides"][identifier] = s.Guide.model_validate({**old.model_dump(), **patch})
            return result
        except (OSError, ValueError, AttributeError, yaml.YAMLError):
            raise s.AgentError("invalid_request", "采访补差格式错误或包含未获准的字段") from None

    def prepare_incoming(self, incoming, fill_only):
        for identifier, place in incoming["places"].items():
            data = place.model_dump()
            if "chime_in" not in place.model_fields_set and (old := self.store.places.get(identifier)):
                data["chime_in"] = old.chime_in
            incoming["places"][identifier] = s.PlaceCard.model_validate(s.compatible_speak_fields(data))
        # 导入文件里的 confirmed_ref 不算核对证据；转正只能走控制台或请示的显式核对。
        for identifier, person in incoming["persons"].items():
            incoming["persons"][identifier] = strip_imported_refs(person, self.store.persons.get(identifier))
        if fill_only:
            incoming = self.fill_defaults(incoming)
        # 只有空库首次导入（persons 表为空）信任初始花名册；其余导入不可把账号自动升权。
        if not self.trusted_install(fill_only):
            for identifier, person in incoming["persons"].items():
                incoming["persons"][identifier] = hold_unverified_accounts(person, self.store.persons.get(identifier))
        return incoming

    def trusted_install(self, fill_only):
        return not fill_only and not self.store.persons.list(limit=1)

    def fill_defaults(self, incoming):
        # 只补新的判断资料。已登记的姓名、权限、身份、关系和档案原文不改。
        for table in ("persons", "places", "objects"):
            repository = getattr(self.store, table)
            for key, obj in incoming[table].items():
                old = repository.get(key)
                if old is None:
                    continue
                data = old.model_dump()
                if table == "objects":
                    incoming[table][key] = old
                    continue
                profile = obj.profile
                if profile and old.profile:
                    prior = old.profile.model_dump()
                    for field, value in profile.model_dump().items():
                        if prior[field] is None:
                            prior[field] = value
                    data["profile"] = prior
                elif profile:
                    data["profile"] = profile
                if table == "persons":
                    # 新账号可以补空；已有权限的身份在已登记的渠道上新增账号一律待核对。
                    reserved = {a.channel_id for a in old.accounts}
                    active = {account_key(a): a for a in old.accounts}
                    candidates = [a for a in obj.accounts if account_key(a) not in active]
                    data["accounts"] = [*old.accounts, *(a for a in candidates if a.channel_id not in reserved)]
                    pending = [*old.pending_accounts, *obj.pending_accounts,
                               *(a for a in candidates if a.channel_id in reserved)]
                    data["pending_accounts"] = list({account_key(a): a for a in pending}.values())
                else:
                    if old.speak_policy is None and old.allow_assistant_speak is None:
                        data.update(speak_policy=obj.speak_policy, allow_assistant_speak=obj.allow_assistant_speak)
                    # 旧版行没有显式关注状态；已登记 normal/digest/folded 均不覆盖。
                    has_attention = self.store.db.execute(
                        "SELECT json_type(data,'$.attention') FROM places WHERE id=?", (key,)).fetchone()[0]
                    if has_attention is None:
                        data["attention"] = obj.attention
                    # 新的调度策略只能由第二步的显式审批覆盖，补空不扩大执行范围。
                incoming[table][key] = type(obj).model_validate(data)
        return incoming

    def compare(self, incoming):
        result = s.SeedDiffResponse()
        for table in SEED_TABLES:
            repository = getattr(self.store, table)
            for identifier, obj in incoming[table].items():
                old = repository.get(identifier)
                item = self.item(table, obj)
                if old is None:
                    result.added.append(item)
                else:
                    before, after = comparable_fields(table, old), comparable_fields(table, obj)
                    changes = [s.SeedFieldChange(field=key, current=before.get(key), file=after.get(key))
                               for key in sorted(before.keys() | after.keys()) if before.get(key) != after.get(key)]
                    if table == "objects" and len(changes) == 1 and changes[0].field == "judge_context":
                        prev, next_ = changes[0].current, changes[0].file
                        if prev and next_ and prev | {"summary": next_["summary"]} == next_:
                            changes = [s.SeedFieldChange(field="judge_context.summary", current=prev["summary"], file=next_["summary"])]
                    if changes:
                        result.conflicts.append(s.SeedConflict(**item.model_dump(), fields=changes))
            for obj in repository.list(limit=None):
                if str(getattr(obj, repository.key)) not in incoming[table]:
                    result.database_only.append(self.item(table, obj))
        return result

    def export(self):
        return s.SeedExportResponse(tables={table: [portable(table, obj)
            for obj in getattr(self.store, table).list(limit=None)] for table in SEED_TABLES})

    def select(self, incoming, take_file):
        chosen = set()
        for selector in dict.fromkeys(take_file):
            matches = [(table, identifier) for table in SEED_TABLES for identifier in incoming[table]
                       if selector in (identifier, f"{table}:{identifier}")]
            if len(matches) != 1:
                raise s.AgentError("invalid_request", "--take-file 编号不存在或有歧义，请使用 表名:编号")
            chosen.add(matches[0])
        return chosen

    def validate_persons(self, operations):
        persons = {person.id: person for person in self.store.persons.list(limit=None)}
        persons.update({identifier: obj for table, identifier, obj in operations if table == "persons"})
        if sum(person.is_owner for person in persons.values()) != 1:
            raise s.AgentError("invalid_request", "导入后必须恰好有一位本人，身份交接须同时选择相关条目")
        accounts = set()
        for person in persons.values():
            for account in person.accounts:
                key = (account.channel_id, account.account)
                if key in accounts:
                    raise s.AgentError("invalid_request", "导入后人物账号重复，请先核对花名册")
                accounts.add(key)

    def validate_context_refs(self, operations):
        pending = {(table, identifier) for table, identifier, _ in operations}

        def require(table, identifier):
            if (table, identifier) not in pending and getattr(self.store, table).get(identifier) is None:
                raise s.AgentError("invalid_request", "判断资料关联的人物或场所尚未登记")

        for table, _, obj in operations:
            if table == "places" and obj.profile:
                for member in obj.profile.key_members:
                    require("persons", member.person_id)
            if table == "objects" and obj.judge_context:
                for identifier in obj.judge_context.person_ids:
                    require("persons", identifier)
                for identifier in obj.judge_context.place_keys:
                    require("places", identifier)

    def apply(self, directory, take_file=(), *, fill_only=False, interview_overrides=False):
        if sum((bool(take_file), fill_only, interview_overrides)) > 1:
            raise s.AgentError("invalid_request", "补空字段不能与覆盖条目同时使用")
        with self.store.transaction():
            incoming = self.read_overrides(directory) if interview_overrides else load_seed(directory)
            return self.apply_records(incoming, take_file, fill_only=fill_only, interview_overrides=interview_overrides)

    def apply_records(self, incoming, take_file=(), *, fill_only=False, interview_overrides=False):
        with self.store.transaction():
            trusted = not interview_overrides and self.trusted_install(fill_only) and bool(incoming["persons"])
            selected = self.select(incoming, take_file)
            incoming = self.prepare_incoming(incoming, fill_only)
            delta = self.compare(incoming)
            keys = {(item.table, item.id) for item in delta.added}
            overwritten = [item for item in delta.conflicts if (item.table, item.id) in selected or interview_overrides or (fill_only and item.table in {"persons", "places"})]
            keys.update((item.table, item.id) for item in overwritten)
            operations = [(table, identifier, incoming[table][identifier]) for table, identifier in sorted(keys)]
            self.validate_persons(operations)
            self.validate_context_refs(operations)
            snapshots = {}
            for index, (table, identifier, obj) in enumerate(operations):
                repository = getattr(self.store, table)
                old = repository.get(identifier)
                data = obj.model_dump()
                if old:
                    snapshots.setdefault(table, []).append(portable(table, old))
                    for field in RUNTIME_FIELDS.get(table, set()):
                        data[field] = getattr(old, field)
                    if table in REVISION_FIELDS:
                        data["version"] = old.version + 1
                        data["updated_at" if table == "objects" else "confirmed_at"] = s.now()
                operations[index] = (table, identifier, type(obj).model_validate(data))
            journal_id = s.new_id("jr")
            history_dir = None
            if snapshots:
                history_dir = str((self.store.path / "seed-history" / journal_id).resolve())
                Path(history_dir).mkdir(parents=True, mode=0o700)
                (Path(history_dir) / "previous.yaml").write_text(
                    yaml.safe_dump(snapshots, allow_unicode=True, sort_keys=False), encoding="utf-8")
            # 人物先撤旧本人，再设新本人，整个导入仍在同一事务里。
            demotions = {identifier for table, identifier, obj in operations if table == "persons"
                         and (old := self.store.persons.get(identifier)) and old.is_owner and not obj.is_owner}
            operations.sort(key=lambda op: (not (op[0] == "persons" and op[1] in demotions), op[0], op[1]))
            for table, identifier, obj in operations:
                repository = getattr(self.store, table)
                old = repository.get(identifier)
                if old and table not in REVISION_FIELDS:
                    revision = self.store.db.execute("SELECT COALESCE(MAX(version),0)+1 FROM history "
                        "WHERE table_name=? AND object_id=?", (table, identifier)).fetchone()[0]
                    self.store.db.execute("INSERT INTO history VALUES(?,?,?,?)",
                        (table, identifier, revision, old.model_dump_json()))
                repository.put(obj)
            self.queue_guide_notes(operations, journal_id)
            changed = [s.SeedItem(table=item.table, id=item.id, name=item.name) for item in overwritten]
            names = "、".join(item.name for item in changed) or "无"
            entry = s.JournalEntry(id=journal_id, at=s.now(), trace_id="system", module="core",
                action="archive_write", summary=f"资料补差导入：新增 {len(delta.added)} 条，覆盖：{names}",
                config_version=self.config_version, detail={"operation": "seed_apply", "added_count": len(delta.added),
                    "overwritten": [item.model_dump() for item in changed], "skipped_count": len(delta.conflicts) - len(changed)})
            self.store.journal.put(entry)
            if trusted:
                accounts = sum(len(p.accounts) for p in incoming["persons"].values())
                self.store.journal.put(s.JournalEntry(id=s.new_id("jr"), at=s.now(), trace_id="system", module="core",
                    action="archive_write", summary=f"首装受信：空库首次导入，初始花名册的 {accounts} 个账号直接生效",
                    config_version=self.config_version, detail={"operation": "seed_trusted_install",
                        "persons": len(incoming["persons"]), "accounts": accounts}))
            return s.SeedApplyResponse(added=delta.added, overwritten=changed,
                skipped=[s.SeedItem(table=item.table, id=item.id, name=item.name) for item in delta.conflicts
                         if item not in overwritten], journal_id=journal_id, history_dir=history_dir)

    def queue_guide_notes(self, operations, journal_id):
        from hypo_agent.archive.guidance import distributable, guide_update_facts, node_scope_ids

        for table, _, guide in operations:
            if table != "guides" or not distributable(self, guide):
                continue
            scopes = s.guide_scopes(guide)
            for node in self.store.nodes.list(state="active", limit=None):
                if node.session_ref and ("global" in scopes or any(
                        f"node:{item}" in scopes for item in node_scope_ids(self.store, node))):
                    import hashlib
                    identity = f"{journal_id}:{guide.id}:{node.id}"
                    identifier = "dlv_seed_" + hashlib.sha256(identity.encode()).hexdigest()[:26]
                    self.store.deliveries.put(s.Delivery(id=identifier, trace_id="system", node_id=node.id,
                        events=[], expect="note", facts=guide_update_facts(guide)))
