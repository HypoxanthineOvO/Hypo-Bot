"""流水账的统一账号替换；事件原件继续保留可信身份。"""
from functools import lru_cache
import re


@lru_cache(maxsize=64)
def _account_pattern(keys: tuple[str, ...]) -> re.Pattern[str]:
    # 不替换较长标识、邮件或点分名称中的片段；句末的句号仍算标点。
    return re.compile(
        r"(?<![A-Za-z0-9_@+-])(?<![A-Za-z0-9_]\.)"
        + "(?:" + "|".join(re.escape(key) for key in keys) + ")"
        + r"(?![A-Za-z0-9_@+-]|\.[A-Za-z0-9_])"
    )


def _sorted_keys(names: dict[str, str]) -> tuple[str, ...]:
    return tuple(sorted((key for key in names if key), key=lambda key: (-len(key), key)))


def _replace_with(value, names: dict[str, str], pattern: re.Pattern[str]):
    if isinstance(value, str):
        return pattern.sub(lambda match: names[match.group(0)], value) if value else value
    if isinstance(value, (list, tuple)):
        return [_replace_with(item, names, pattern) for item in value]
    if isinstance(value, dict):
        return {
            (pattern.sub(lambda match: names[match.group(0)], key) if key else key) if isinstance(key, str) else key:
            _replace_with(item, names, pattern)
            for key, item in value.items()
        }
    return value


def replace_accounts(text: str, names: dict[str, str]) -> str:
    if not text or not names:
        return text
    keys = _sorted_keys(names)
    if not keys:
        return text
    return _account_pattern(keys).sub(lambda match: names[match.group(0)], text)


def replace_values(value, names):
    if not names:
        return value
    keys = _sorted_keys(names)
    if not keys:
        return value
    return _replace_with(value, names, _account_pattern(keys))


class AccountPrivacyMixin:
    def _person_directory(self):
        revision = self.cache_revision("persons")
        if getattr(self, "_person_revision", None) != revision:
            senders, names = {}, {}
            owner = None
            for person in self.persons.list(limit=None):
                if person.is_owner and owner is None:
                    owner = person
                for account in person.accounts:
                    senders.setdefault((account.channel_id, account.account), person)
                    if account.account:
                        names[account.account] = person.name or "未登记的人"
            self._person_revision = revision
            self._person_cache = senders, names, owner
        return self._person_cache

    def person_by_account(self, channel_id, account):
        person = self._person_directory()[0].get((channel_id, account))
        return person.model_copy(deep=True) if person else None

    def owner_person(self):
        owner = self._person_directory()[2]
        return owner.model_copy(deep=True) if owner else None

    def account_names(self, trace_id: str | None = None) -> dict[str, str]:
        names = self._person_directory()[1].copy()
        if trace_id and trace_id != "system":
            rows = self.db.execute("SELECT json_extract(data,'$.sender.account') FROM events "
                                   "WHERE json_extract(data,'$.bat_id')=?", (trace_id,))
            for (account,) in rows:
                if account:
                    names.setdefault(account, "未登记的人")
        return names

    def sanitize_journal(self, entry):
        names = self.account_names(entry.trace_id)
        return entry.model_copy(update={
            "summary": replace_accounts(entry.summary, names),
            "detail": replace_values(entry.model_dump(mode="json")["detail"], names)})
