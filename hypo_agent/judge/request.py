"""Shared Judge request preparation and transport configuration."""
from functools import lru_cache
from hashlib import sha256
import inspect
import os
import stat
from pathlib import Path

from .actions import ACTION_IDS
from .constants import B2
from .protocol import questions_for


MAX_REQUEST_BYTES = 98_304  # Legacy Decisions and text-only fallback routes.
_FIELD_ORDER = ("candidates", "place", "owner_role_in_place", "group_purpose", "chime_in_rules", "group_size", "group_members",
                "place_context", "history", "speaker", "speaker_identities", "mentions",
                "last_message_at", "evaluated_at", "attachments", "info_class", "info_class_desc", "text")
_QUESTION_ORDER = (*B2, *ACTION_IDS, "owner_node", "gate_review")


def _ordered(keys, order):
    unique = dict.fromkeys(keys)
    return [k for k in order if k in unique] + sorted(unique.keys() - set(order))


def node_wire_id(identifier):
    return "node_" + sha256(identifier.encode("utf-8")).hexdigest()[:24]


def _wire_aliases(ids, inputs):
    if "owner_node" not in ids:
        return {}
    return {candidate["id"]: node_wire_id(candidate["id"]) for candidate in inputs.get("candidates", ())}


def resolve_judge_key(route):
    api_key_env = getattr(route, "api_key_env", None)
    if api_key_env:
        key = os.environ.get(api_key_env)
        if key:
            return key.strip()
    api_key_file = getattr(route, "api_key_file", None)
    if api_key_file:
        path = Path(api_key_file).expanduser()
        try:
            info = path.stat()
            if stat.S_ISREG(info.st_mode):
                return _read_key(path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        except OSError:
            pass
    return None


@lru_cache(maxsize=32)
def _read_key(path, dev, inode, size, mtime, ctime):
    return path.read_text(encoding="utf-8").strip() or None


def bind_http_client(http_for):
    if http_for is None:
        return lambda endpoint, http, direct: http
    try:
        accepts_direct = "direct" in inspect.signature(http_for).parameters
    except (TypeError, ValueError):
        accepts_direct = False
    if accepts_direct:
        return lambda endpoint, http, direct: http_for(endpoint, http, direct=direct)
    return lambda endpoint, http, direct: http_for(endpoint, http)


def prepare_payload(question_ids, inputs, cfg, *, gemini=False):
    ids = _ordered(question_ids, _QUESTION_ORDER)
    projection = inputs.get("_gemini_text_fields" if gemini else "_legacy_text_fields")
    if projection:
        inputs = {**inputs, **projection}
    questions = questions_for(ids, inputs, cfg)
    keys = _ordered((k for k in inputs if not k.startswith("_")), _FIELD_ORDER)
    public = {k: inputs[k] for k in keys}
    aliases = _wire_aliases(ids, inputs)
    if aliases:
        candidate_names = {
            c["id"]: c.get("name", "")
            for c in public.get("candidates", ())
            if isinstance(c, dict) and isinstance(c.get("id"), str)
        }
        public["candidates"] = [{**c, "id": aliases[c["id"]]} for c in public["candidates"]]
        for question in questions:
            if question["name"] == "owner_node":
                for choice in question.get("choices", ()):
                    original = choice["value"]
                    wire = aliases.get(original, original)
                    choice["value"] = wire
                    if original in aliases:
                        desc = str(choice.get("description") or "")
                        if desc == original or original in desc:
                            safe_name = str(candidate_names.get(original, "")).strip()
                            choice["description"] = safe_name or wire
    return questions, public


def unmap_owner_node(results, question_ids, inputs):
    if "owner_node" in results:
        reverse = {wire: internal for internal, wire in _wire_aliases(("owner_node",), inputs).items()}
        result = results["owner_node"]
        results["owner_node"] = type(result).model_validate({
            **result.model_dump(),
            "choice": reverse.get(result.choice, result.choice),
            "scores": [{"option": reverse.get(s.option, s.option), "p": s.p} for s in result.scores],
        })
    return results


