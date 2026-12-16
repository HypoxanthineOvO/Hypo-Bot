"""Shared redaction for background details sent to judge models.

Only concrete contact values, account ids and credentials are masked; the rest of the text stays
readable. Ordinary words such as “邮箱”“电话” or a link never cause a whole entry to be dropped.
"""
import re

from hypo_agent.shared.secrets import redact_secrets
from hypo_agent.shared.text_budget import fit_text
from hypo_agent.store.privacy import replace_accounts

BRIEF_MAX_CHARS = 2000

_ACCOUNT = re.compile(r"(?<![A-Za-z0-9_])(?:wxid[_-][A-Za-z0-9_-]+|gh_[A-Za-z0-9_-]{6,}|\d+@chatroom)(?![A-Za-z0-9_])", re.I)
_EMAIL = re.compile(r"(?<![A-Za-z0-9_.+-])[A-Za-z0-9_.+\-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9_.-])")
_PHONE = re.compile(r"(?<![\d-])(?:(?:\+86|0086)[ -]?)?1[3-9]\d[ -]?\d{4}[ -]?\d{4}(?![\d-])")
_LANDLINE = re.compile(r"(?<![\d-])(?:\(0\d{2,3}\)|0\d{2,3})[ -]?\d{7,8}(?:-\d{1,5})?(?![\d-])")
_INTERNATIONAL = re.compile(r"(?<![\d\w])\+[1-9]\d{0,2}(?:[ -]?\d){7,12}(?!\d)")
_ID_CARD = re.compile(r"(?<![\dA-Za-z])\d{17}[\dXx](?![\dA-Za-z])")


def redact_text(text, accounts=()):
    text = _ACCOUNT.sub('[账号]', text)
    text = _EMAIL.sub('[邮箱]', text)
    text = _PHONE.sub('[手机号]', text)
    text = _LANDLINE.sub('[电话]', text)
    text = _INTERNATIONAL.sub('[电话]', text)
    text = _ID_CARD.sub('[证件号]', text)
    text = redact_secrets(text)
    return replace_accounts(text, {x: '[账号]' for x in accounts if len(x) >= 4})


def needs_redaction(value, accounts=()):
    text = " ".join((value or "").split())
    return bool(text) and (redact_text(text, accounts) != text
                           or replace_accounts(text, dict.fromkeys(accounts, "\x00")) != text)


def safe_brief(value, accounts, limit=BRIEF_MAX_CHARS):
    """Single-line, redacted brief; only an anti-abuse cap applies, with an explicit marker."""
    text = " ".join((value or "").split())
    if not text:
        return ""
    text = redact_text(text, accounts)
    text = replace_accounts(text, {x: '[账号]' for x in accounts if x})
    return fit_text(text, max(limit, BRIEF_MAX_CHARS))
