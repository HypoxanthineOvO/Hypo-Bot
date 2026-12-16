"""区分用来认人的账号和可继承人物权限的已核对账号。"""


def account_key(account):
    return account.channel_id, account.account


def privileged(person):
    return bool(person and (person.is_owner or person.confirmed_by_owner or person.global_level > 0 or person.relations))


def strip_imported_refs(person, previous=None):
    """导入的 confirmed_ref 只是字符串，不能当核对证据：一律丢掉，只保留库里同一账号已有的系统证据。"""
    stored = {account_key(a): a for a in previous.accounts} if previous else {}
    def clean(account):
        old = stored.get(account_key(account))
        return old if old and old.confirmed_ref else account.model_copy(update={"confirmed_ref": None})
    return person.model_copy(update={"accounts": [clean(a) for a in person.accounts],
                                     "pending_accounts": [a.model_copy(update={"confirmed_ref": None})
                                                          for a in person.pending_accounts]})


def verify_pending_account(ctx, person_id, channel_id, account, *, via="console"):
    """本人显式核对一个待核对账号后转正；证据编号和流水由系统生成。"""
    from hypo_agent.schema import AgentError
    with ctx.store.transaction():
        person = ctx.store.persons.require(person_id)
        key = (channel_id, account)
        match = next((a for a in person.pending_accounts if account_key(a) == key), None)
        if match is None:
            raise AgentError("not_found", "这个账号不在待核对列表里")
        for other in ctx.store.persons.list(limit=None):
            if other.id != person.id and any(account_key(a) == key for a in other.accounts):
                raise AgentError("invalid_request", "这个账号已经登记给其他人，请先核对身份")
        entry = ctx.entry("system", "F1", "archive_write", "本人已核对账号，账号转正", refs={"person_id": person.id},
                          detail={"operation": "account_verify", "channel_id": channel_id, "via": via})
        # 证据就是这条审批流水的编号，由系统生成，导入文件无法预先写出。
        entry.detail["confirmed_ref"] = "owner-account:" + entry.id
        verified = match.model_copy(update={"confirmed_ref": entry.detail["confirmed_ref"]})
        updated = person.model_copy(update={"accounts": [*person.accounts, verified],
            "pending_accounts": [a for a in person.pending_accounts if account_key(a) != key]})
        ctx.store.persons.put(updated, entry)
        return updated, entry.id


def hold_unverified_accounts(person, previous=None):
    # 未确认的零级联系人只用来认人。提升权限时，其未核对的存量账号也要移回候选。
    trusted = {account_key(a): a for a in previous.accounts} if privileged(previous) else {}
    active, pending = [], list(person.pending_accounts)
    for account in person.accounts:
        old = trusted.get(account_key(account))
        if account.confirmed_ref or old or not privileged(person):
            active.append(account if account.confirmed_ref or not old else old)
        else:
            pending.append(account)
    active_keys = {account_key(a) for a in active}
    remaining = {account_key(a): a for a in pending if account_key(a) not in active_keys}
    return person.model_copy(update={"accounts": active, "pending_accounts": list(remaining.values())})
