"""对外消息与外发文档的敏感凭据检测与清理。

区分两类内容：
1. HARD_CREDENTIAL_PATTERNS：本人的密码、私钥、数据库连接凭据、会话 Cookie/JWT，严禁外发给非本人。
2. SHAREABLE_KEY_PATTERNS：普通 API Key / Bearer Token（例如专门给同事或朋友开通的新密钥），
   默认不作一刀切拦截，允许按业务场景正常交付。
"""
from __future__ import annotations

import re

HARD_CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(
        r"-----\s*BEGIN [A-Z0-9 ]*PRIVATE KEY\s*-----(?:[\s\S]*?-----\s*END [A-Z0-9 ]*PRIVATE KEY\s*-----|[\s\S]*)"
    )),
    ("db_uri_credentials", re.compile(
        r"\b(?:postgres(?:ql)?|mysql|redis|amqps?|mongodb(?:\+srv)?)://[^/\s:@]+:[^/\s@]+@"
    )),
    ("assigned_password_en", re.compile(
        r"(?i)\b(?:master[_-]?password|password|passwd|pwd|cookie|jwt|refresh[_-]?token|session[_-]?token)['\"]?\s*[:=]\s*"
        r"['\"]?(?!\[(?:redacted|已隐藏|omitted))([A-Za-z0-9._~+/!@#$%^&*()-]{6,}(?:={1,2}(?=['\"]))?)['\"]?"
    )),
    ("assigned_password_zh", re.compile(
        r"(?:主密码|管理员密码|解压密码|登录密码|密码|口令)\s*[:：=]\s*"
        r"['\"`“”]?(?!\[(?:redacted|已隐藏|omitted))([A-Za-z0-9._~+/!@#$%^&*()-]{6,})['\"`””]?"
    )),
)

SHAREABLE_KEY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_token_prefix", re.compile(
        r"(?<![A-Za-z0-9_])(?:sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{12,}|"
        r"gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|"
        r"xox[baprs]-[A-Za-z0-9-]{12,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})"
    )),
    ("bearer_header", re.compile(r"(?i)\b(?:authorization\s*[:=]\s*)?bearer\s+[A-Za-z0-9._~+/=-]{12,}")),
    ("basic_header", re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=]{16,}")),
    ("assigned_api_key_en", re.compile(
        r"(?i)\b(?:api[_-]?key|(?:aws[_-]?)?secret[_-]?access[_-]?key|access[_-]?key|secret[_-]?key|"
        r"client[_-]?secret|auth[_-]?token|access[_-]?token|token|secret)['\"]?\s*[:=]\s*"
        r"['\"]?(?!\[(?:redacted|已隐藏|omitted))([A-Za-z0-9._~+/!@#$%^&*()-]{6,}(?:={1,2}(?=['\"]))?)['\"]?"
    )),
    ("assigned_api_key_zh", re.compile(
        r"(?:密钥|令牌)\s*[:：=]\s*"
        r"['\"`“”]?(?!\[(?:redacted|已隐藏|omitted))([A-Za-z0-9._~+/!@#$%^&*()-]{6,})['\"`””]?"
    )),
)

SECRET_PATTERNS = HARD_CREDENTIAL_PATTERNS + SHAREABLE_KEY_PATTERNS

_EN_ASSIGNMENTS = {"assigned_password_en", "assigned_api_key_en"}
_PLACEHOLDER = re.compile(
    r"(?:your|example|sample|dummy|fake|mock|test|placeholder|replace[-_]?me|change[-_]?me)"
    r"(?:[-_]?(?:api[-_]?)?(?:password|passwd|key|token|secret|cookie|jwt|value))?(?:[-_]?\d+)?",
    re.I,
)
_CODE_IDENTIFIER = re.compile(
    r"(?:[A-Z]+(?:_[A-Z0-9]+)+|[a-z]+(?:_[a-z]+)+|"
    r"[A-Za-z]+(?:\.[A-Za-z_][A-Za-z_0-9]*)+|[a-z]+[A-Z][A-Za-z]*|"
    r"(?:New|Get|Load|Read|Lookup|Resolve|Create)[A-Z][A-Za-z]*)"
)
_PATH_VALUE = re.compile(r"(?:/|\.{1,2}/|~/)[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*")
_BASE64_ABSOLUTE_PATH = re.compile(r"/[A-Za-z0-9/]{23,}")


def _assignment_is_secret(name: str, match: re.Match[str]) -> bool:
    if name not in _EN_ASSIGNMENTS:
        return True
    value = match[1]
    quoted = match.string[match.start(1) - 1] in "'\""
    if _PLACEHOLDER.fullmatch(value) or value.startswith(("$", "os.environ", "os.getenv", "process.env")):
        return False
    if value.startswith("eyJ") and value.count(".") == 2:
        return True
    if _PATH_VALUE.fullmatch(value):
        # Only an absolute path can also use the standard base64 alphabet.
        return bool(quoted and _BASE64_ABSOLUTE_PATH.fullmatch(value) and len(set(value)) >= 12
                    and sum(char.isupper() or char.isdigit() for char in value) >= 3)
    if quoted:
        return True
    following = match.string[match.end(1):match.end(1) + 1]
    return not ("(" in value or following == "[" or _CODE_IDENTIFIER.fullmatch(value))


def detect_secrets(text: str, *, include_shareable_keys: bool = False) -> list[str]:
    """返回命中的敏感凭据类型名（绝不返回凭据明文）。

    默认仅拦截密码、私钥、数据库连接串与会话 Cookie/JWT；
    新建并分配给他人的普通 API Key 默认放行（传 include_shareable_keys=True 时一并扫描）。
    """
    if not text:
        return []
    return list(dict.fromkeys(name for name, _ in _secret_matches(text, include_shareable_keys)))


def _secret_matches(text, include_shareable_keys):
    patterns = SECRET_PATTERNS if include_shareable_keys else HARD_CREDENTIAL_PATTERNS
    for name, pattern in patterns:
        for match in pattern.finditer(text):
            if _assignment_is_secret(name, match):
                yield name, match


def _secret_line_matches(text: str):
    for name, match in _secret_matches(text, True):
        yield text.count("\n", 0, match.start()), match[1] if name.startswith("assigned_") else match[0]


def redact_secrets(text: str, *, include_shareable_keys: bool = True) -> str:
    """将文本中命中的具体密钥/凭据替换为 [已隐藏密钥]，用于外发前或日志清理。"""
    result = text
    patterns = SECRET_PATTERNS if include_shareable_keys else HARD_CREDENTIAL_PATTERNS
    for name, pattern in patterns:
        if name.startswith("assigned_"):
            result = pattern.sub(
                lambda m: (m.string[m.start():m.start(1)] + "[已隐藏密钥]" + m.string[m.end(1):m.end()])
                if _assignment_is_secret(name, m) else m[0],
                result,
            )
        else:
            result = pattern.sub("[已隐藏密钥]", result)
    return result


def sanitize_mail_send_args(raw):
    """脱敏 mail.send 参数：不落盘密送地址，正文/HTML 仅记长度，主题如含敏感凭据则脱敏。"""
    if not isinstance(raw, dict):
        return raw
    sanitized = {}
    for key, value in raw.items():
        if key == "bcc":
            count = len(value) if isinstance(value, list) else int(bool(value))
            sanitized[key] = f"已隐藏（{count} 人）" if count else []
        elif key in ("body", "html"):
            sanitized[key] = f"已省略（{len(value)} 字）" if isinstance(value, str) else (None if value is None else "已隐藏")
        elif key == "subject" and isinstance(value, str):
            sanitized[key] = redact_secrets(value, include_shareable_keys=True)
        else:
            sanitized[key] = value
    return sanitized
