import re

from hypo_agent.gate.secrets import redact_secrets
from hypo_agent.schema import JournalEntry


SECRET_FIELDS = {
    "token", "authorization", "password", "passwd", "pwd", "secret", "apikey",
    "accesstoken", "refreshtoken", "authtoken", "sessiontoken", "clientsecret",
    "secretkey", "accesskey", "privatekey", "cookie", "setcookie", "jwt",
    "bottoken", "telegrambottoken", "xapikey", "consoletoken", "proxyauthorization",
    "令牌", "密钥", "密码", "口令",
}
QUOTED_FIELD = re.compile(r'(?P<field>"(?P<key>[\w-]+)"\s*:\s*)"(?:\\.|[^"\\])*"')
BOT_TOKEN = re.compile(r'(?:\bbot[0-9]+(?::|%3a)[A-Za-z0-9_-]+|\b[0-9]+:[A-Za-z0-9_-]{20,})', re.I)


def secret_field(key):
    return re.sub(r"[_\-\s]", "", key.casefold()) in SECRET_FIELDS


def redact_text(text):
    text = QUOTED_FIELD.sub(
        lambda match: match["field"] + '"[已隐藏密钥]"' if secret_field(match["key"]) else match[0], text)
    return BOT_TOKEN.sub("[已隐藏密钥]", redact_secrets(text))


def redact_value(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, dict):
        return {
            redact_text(str(key)): "[已隐藏密钥]" if secret_field(str(key)) else redact_value(item)
            for key, item in value.items()
        }
    return value


def sanitize(ctx, fields: dict, trace_id: str | None = None) -> dict:
    entry = JournalEntry(id="issue_snapshot", at=ctx.now(), trace_id=trace_id or "system",
                         module="issues", action="tool_call", summary="",
                         detail={"values": redact_value(list(fields.values()))},
                         config_version=ctx.config.version)
    safe, = ctx.store.sanitize_journal(entry).detail.values()
    # Account display names can also contain strings matching a credential pattern.
    return dict(zip(fields, redact_value(safe), strict=True))
