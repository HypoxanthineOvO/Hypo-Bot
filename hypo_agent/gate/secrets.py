"""对外消息与外发文档的敏感凭据检测与清理（实现见 hypo_agent.shared.secrets）。"""
from collections import Counter
from math import log2

from hypo_agent.shared.secrets import (
    HARD_CREDENTIAL_PATTERNS, SECRET_PATTERNS, SHAREABLE_KEY_PATTERNS, _secret_matches,
    detect_secrets, redact_secrets,
)

__all__ = ["HARD_CREDENTIAL_PATTERNS", "SHAREABLE_KEY_PATTERNS", "SECRET_PATTERNS", "detect_secrets", "redact_secrets"]
_SHAREABLE_NAMES = frozenset(name for name, _ in SHAREABLE_KEY_PATTERNS)


def outbound_secret_hits(text):
    for name, match in _secret_matches(text, True):
        if name in _SHAREABLE_NAMES:
            yield name, False
        elif name.startswith("assigned_"):
            value = match[1]
            entropy = -sum((count / len(value)) * log2(count / len(value))
                           for count in Counter(value).values())
            yield name, len(value) >= 16 and entropy >= 3.4
        else:
            yield name, True
