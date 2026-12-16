import re
from datetime import timedelta

from hypo_agent.gate.asks import owner_approved_ask_note
from hypo_agent.inbox.group_onboarding import related_places
from hypo_agent.schema import *
from hypo_agent.store.account_verification import account_key, hold_unverified_accounts, privileged, strip_imported_refs
from hypo_agent.store.timeline import event_place
from .wording import human, spaced


_ASK_CLAUSE = re.compile(r"[，,。！？!?；;、\n]+")
_WHO_SEPARATOR = re.compile(r"[、，,和与及跟/&／＆]")
_PARENTHETICAL_PAIR = re.compile(r'[^\s（）()、，,。！？!?；;]\s*[（(][^（）()\n]+[）)]')
_MULTI_PERSON_MARKER = re.compile(r"[和与及跟、俩们]|还有|两人|两位|几位|分别|各自|都是|均为")
_ACCOUNT_LABEL = r"(?:(?:群内|群|微信|(?i:qq)|新)?账号|(?:微信|(?i:qq))号)"
_ACCOUNT_BIND_ACTION = r"(?:并入|绑定|登记|建档)"


def _is_owner_direct(delivery) -> bool:
    return bool(delivery and delivery.expect != "note" and delivery.tags and delivery.tags.from_owner)


def _ask_text(ask):
    return "\n".join((ask.question, ask.context.who, ask.context.where, ask.context.quote, ask.context.guess))


def _mentions(text, value):
    value = value.strip()
    return bool(value and re.search(rf"(?<![A-Za-z0-9_.@-]){re.escape(value)}(?![A-Za-z0-9_.@-])", text))


def _explicit_pair(text, person=None, identifier=None):
    name = re.escape(person) if person is not None else r'[^（）()：:「」“”"【】]+?'
    value = re.escape(identifier) if identifier is not None else r'[^\s（）()「」“”"【】][^（）()「」“”"【】]*?'
    lead = r'(?:^|[\s「“"【])(?:(?:请)?(?:确认|核对)(?:一下)?\s*|请问\s*)?(?:把|将)?\s*[「“"【]?'
    label = rf'{lead}{name}[」”"】]?\s*'
    quoted_value = rf'[「“"【]?{value}[」”"】]?'
    return bool(re.search(
        rf"{label}(?:[（(]\s*{quoted_value}\s*[）)]|"
        rf"(?:[：:]|(?:的)?(?:账号|昵称)\s*(?:是|为|[：:]))\s*{quoted_value}\s*(?:吗|么|对吗)?\s*$)",
        text,
    ))


def _asks_to_bind_account(clauses, person_names, who):
    targets = [rf'[「“"【]?{re.escape(name)}[」”"】]?\s*(?:的\s*)?{_ACCOUNT_LABEL}' for name in person_names]
    if who in person_names:
        targets.append(rf"(?:(?:这个|此|该)\s*)?{_ACCOUNT_LABEL}")
    target = rf"(?:群里\s*)?(?:{'|'.join(targets)})"
    destination = r"(?:\s*(?:到|进|至)?\s*(?:档案|通讯录|名下))?"
    action = rf"(?:{_ACCOUNT_BIND_ACTION}|归并|加入){destination}"
    confirm = r"(?:确认|核对)(?:一下)?\s*"
    requests = [
        rf"(?:{confirm}|这是\s*){target}",
        rf"{_ACCOUNT_BIND_ACTION}(?:一下)?\s*{target}",
        rf"(?:{confirm})?(?:(?:要\s*)?(?:把|将)\s*)?{target}\s*(?:直接\s*)?{action}",
    ]
    lead = r"\s*(?:请(?:问)?\s*)?(?:(?:可以|能否|可否|是否|要不要)\s*)?"
    end = r"\s*(?:可以吗|对吗|行吗|吗|么)?\s*"
    pattern = re.compile(rf"{lead}(?:{'|'.join(requests)}){end}")
    return any(pattern.fullmatch(clause) for clause in clauses)


def _account_pairing(ask_text, person_names, senders, *, other_names, who, onboarding=False):
    observed, by_account, by_display = set(), {}, {}
    for channel_id, account, display in senders:
        key = (channel_id, account)
        observed.add(key)
        by_account.setdefault(account, set()).add(key)
        if display.strip():
            by_display.setdefault(display.strip(), set()).add(key)
    clauses = _ASK_CLAUSE.split(ask_text)
    who = who.strip()

    def pairs(account):
        key = account_key(account)
        identifiers = {f"{account.channel_id}:{account.account}"}
        if by_account.get(account.account, {key}) == {key}:
            identifiers.add(account.account)
        identifiers.update(display for display, keys in by_display.items() if keys == {key})
        if (not onboarding or key in observed) and any(
                _explicit_pair(clause, name, value) for clause in clauses
                for name in person_names for value in identifiers):
            return True
        return (
            observed == {key}
            and any(_mentions(ask_text, name) for name in person_names)
            and (not who or (who in person_names and not _WHO_SEPARATOR.search(who)))
            and not any(_mentions(ask_text, name) for name in other_names)
            and not _PARENTHETICAL_PAIR.search(ask_text)
            and not _MULTI_PERSON_MARKER.search(ask_text)
            and _asks_to_bind_account(clauses, person_names, who)
            and not any(_explicit_pair(clause, identifier=value) for clause in clauses for value in identifiers)
            and not any(_explicit_pair(clause, person=name) for clause in clauses for name in person_names)
        )

    return pairs


def _is_adapter_sender(event):
    return bool(event.kind in ("message", "member_joined") and event.channel_id and event.place and event.sender
                and event.seen_from and event.disposition == "accepted"
                and not (event.seen_from == "assistant" and event.from_self))


def _account_evidence(ctx, delivery):
    """Collect recorded people and sender evidence for an unstructured answer."""
    trace_id = delivery.trace_id
    deliveries = [item for item in ctx.store.deliveries.list(trace_id=trace_id, limit=None) if item.id != delivery.id]
    events = {event.id: event for event in ctx.store.events.list(bat_id=trace_id, limit=None)}
    people = set()
    onboarding = []
    for item in deliveries:
        if item.person:
            people.add(item.person.person_id)
        if item.tags and item.tags.person.person_id:
            people.add(item.tags.person.person_id)
        for ref in item.events:
            if ref.id not in events and (event := ctx.store.events.get(ref.id)):
                events[event.id] = event
        facts = item.facts or {}
        if facts.get("type") == "group_onboarding":
            onboarding.append((facts.get("source_event_id"), item.submitted_at or item.finished_at))
    for event in events.values():
        if event.kind == "system" and (event.payload or {}).get("type") == "group_onboarding":
            onboarding.append((event.payload.get("source_event_id"), event.received_at))
    senders = {event.id: event for event in events.values() if _is_adapter_sender(event)}
    windows = {source_id: at for source_id, at in onboarding if isinstance(source_id, str)}
    for source_id, at in windows.items():
        source = ctx.store.events.get(source_id)
        if not source or not _is_adapter_sender(source) or source.place.kind != "group":
            continue
        key = event_place(source)
        senders[source.id] = source
        at = at or source.received_at
        card = ctx.store.places.get(key)
        keys = [place.place_key for place in related_places(ctx, source, card)] if card else [key]
        for key in keys:
            for row in ctx.store.search_timeline(place_key=key, before=at + timedelta(microseconds=1), limit=30):
                event = row.event
                if event and _is_adapter_sender(event) and event.received_at <= at:
                    senders[event.id] = event
    observed = [(event.channel_id, event.sender.account, event.sender.display_name) for event in senders.values()]
    return people, observed, bool(windows)


def validate_accounts(ctx, candidate):
    accounts = {(a.channel_id, a.account) for a in candidate.accounts}
    if len(accounts) != len(candidate.accounts):
        raise AgentError("invalid_request", "人物草案有重复账号")
    for person in ctx.store.persons.list(limit=None):
        if person.id != candidate.id and accounts.intersection(
                (a.channel_id, a.account) for a in person.accounts):
            raise AgentError("invalid_request", "这个账号已经登记给其他人，请先核对身份")


def verify_accounts(ctx, delivery, candidate, old):
    if _is_owner_direct(delivery) and privileged(candidate):
        legacy = {account_key(account) for account in old.accounts} if privileged(old) else set()
        candidate.accounts = [
            account if account.confirmed_ref or account_key(account) in legacy
            else account.model_copy(update={"confirmed_ref": f"owner-account:owner_direct:{delivery.id}"})
            for account in candidate.accounts
        ]
        return
    ask = owner_approved_ask_note(ctx, delivery)
    if not ask or candidate.is_owner or (old and old.is_owner):
        return
    seen_people, senders, onboarding = _account_evidence(ctx, delivery)
    ask_text = _ask_text(ask)
    if onboarding:
        ask_text += "\n" + "\n".join(filter(None, (ask.answer.choice, ask.answer.note)))
    names = {person.name.strip() for person in (candidate, old) if person and person.name.strip()}
    if not any(_mentions(ask_text, name) for name in names):
        names.update(alias.strip() for person in (candidate, old) if person and person.profile
                     for alias in person.profile.aliases if alias.strip())
    if not (any(_mentions(ask_text, name) for name in names)
            or (old and old.id in seen_people)):
        return
    other_names = {
        name.strip() for person in ctx.store.persons.list() if person.id != candidate.id
        for name in (person.name, *(person.profile.aliases if person.profile else ())) if name.strip()
    }
    pairs_account = _account_pairing(ask_text, names, senders, other_names=other_names,
                                     who=ask.context.who, onboarding=onboarding)
    candidate.accounts = [
        account.model_copy(update={"confirmed_ref": f"owner-account:ask:{ask.id}"})
        if not account.confirmed_ref and pairs_account(account) else account
        for account in candidate.accounts
    ]


async def people(ctx, node, delivery, args, *, ask_id=None, notify=True):
    with ctx.store.transaction():
        data = args.draft.model_dump(mode="json", exclude_unset=True)
        id = data.pop("id", None)
        old = ctx.store.persons.require(id) if id else None
        if not old and not data.get("name"):
            raise AgentError("invalid_request", "新人物需要姓名或备注名")
        base = old or Person(id=new_id("ps"), name=data["name"])
        data = {field: value for field, value in data.items() if value is not None or field == "profile"}
        if base.is_owner and data.get("is_owner") is False:
            raise AgentError("invalid_request", "不能只取消本人身份，需要同时指明谁是本人")
        person = strip_imported_refs(Person.model_validate(merge_profile(base.model_dump(mode="json"), data)), old)
        validate_accounts(ctx, person)
        if "accounts" in data or (privileged(person) and not privileged(old)):
            verify_accounts(ctx, delivery, person, old)
        proposed_accounts = {account_key(account) for account in person.accounts}
        person = hold_unverified_accounts(person, old)
        if "accounts" in data and privileged(old) and proposed_accounts - {account_key(a) for a in person.accounts}:
            # 已登记账号保留到替换账号获得核对，避免一次草案切断现有入口。
            active = {account_key(account): account for account in person.accounts}
            person.accounts = list({**{account_key(account): account for account in old.accounts}, **active}.values())
            person.pending_accounts = [account for account in person.pending_accounts
                                       if account_key(account) not in {account_key(a) for a in person.accounts}]
        if person.is_owner:
            for owner in ctx.store.persons.list(is_owner=True):
                if owner.id != person.id:
                    owner.is_owner = False
                    ctx.store.persons.put(owner)
        ctx.store.persons.put(person, ctx.entry(delivery.trace_id, "F1", "archive_write",
            spaced("人物档案已更新：" + human(person.name, "人物条目")),
            refs={"person_id": person.id, "node_id": node.id}))
        if sum(person.is_owner for person in ctx.store.persons.list(is_owner=True, limit=None)) != 1:
            raise AgentError("invalid_request", "全库必须恰有一位本人")
    return ProposeResult(id=person.id, status="applied")


def trusted_place(ctx, place_key):
    channel, separator, place_id = place_key.partition(":")
    if separator:
        for event in reversed(ctx.store.events.list(channel_id=channel, limit=None)):
            if event.place and event.place.id == place_id:
                return PlaceCard(place_key=place_key, title=event.place.title,
                                 kind=event.place.kind).model_dump(mode="json")
    raise AgentError("invalid_request", "这个场所尚无适配器事件，不能凭草案登记场所类型")


def merge_profile(current, fields):
    merged = {**current, **fields}
    if isinstance(fields.get("profile"), dict) and current.get("profile") is not None:
        merged["profile"] = {**current["profile"], **fields["profile"]}
    return merged


async def node_or_place(ctx, node, delivery, args, *, ask_id=None, notify=True):
    with ctx.store.transaction():
        if args.merge_into:
            from .merge import merge_nodes
            if args.kind != "node" or not args.draft.id:
                raise AgentError("invalid_request", "合并需要来源节点编号")
            return merge_nodes(ctx, args.draft.id, args.merge_into, delivery.trace_id)
        data = args.draft.model_dump(mode="json", exclude_unset=True)
        if args.kind == "node":
            id = data.pop("id", None)
            old = ctx.store.nodes.require(id) if id else None
            base = old.model_dump(mode="json") if old else {"id": new_id("nd")}
            data = {field: value for field, value in data.items() if value is not None or field == "parent_id"}
            card = NodeCard.model_validate({**base, **data})
            ctx.store.nodes.put(card, ctx.entry(delivery.trace_id, "F3", "archive_write",
                spaced("节点已更新：" + human(card.name, "节点条目"))))
            return ProposeResult(id=card.id, status="applied")

        id = data["place_key"]
        old = ctx.store.places.get(id)
        base = old.model_dump(mode="json") if old else trusted_place(ctx, id)
        data.pop("kind", None)  # 场所类型只信核心收到的适配器报告。
        nullable = {"peer_person_id", "profile", "mention_followup_tier"} | (PLACE_SPEAK_FIELDS - {"chime_in"})
        data = {field: value for field, value in data.items() if value is not None or field in nullable}
        card = PlaceCard.model_validate(merge_profile(base, compatible_speak_fields(data, update=True)))
        if card.peer_person_id:
            ctx.store.persons.require(card.peer_person_id)
        if card.profile:
            for member in card.profile.key_members:
                ctx.store.persons.require(member.person_id)
        ctx.store.places.put(card, ctx.entry(delivery.trace_id, "F3", "archive_write",
            spaced("场所已更新：" + human(card.title, "场所条目"))))
        return ProposeResult(id=id, status="applied")
