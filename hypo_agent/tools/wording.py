"""摘要中的中西文间距和内部标识过滤。"""
import re
from hypo_agent.schema import TOOL_MODELS

_BOUNDARY = re.compile(r"(?<=[\u3400-\u9fff])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[\u3400-\u9fff])")
_INTERNAL_ID = re.compile(r"\b(?:evt|bat|jr|dlv|snd|ask|tsk|cap|nd|ps|obj|qt|fil)_[A-Za-z0-9_]+\b")


def spaced(text):
    return _BOUNDARY.sub(" ", text)


def human(value, fallback):
    text = " ".join(value.split()) if isinstance(value, str) else ""
    if not text or _INTERNAL_ID.search(text) or any(name in text for name in TOOL_MODELS):
        return fallback
    return text
