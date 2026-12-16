"""Read owner signals without mutating the database (including read-only contexts)."""
from datetime import datetime, timedelta
import json

from .meta import load

OWNER_STATE_KEY = "owner_state:current"
DELEGATION_KEY = "owner:delegation"
AGENDA_KEY = "owner:agenda"


def owner_state_record(ctx):
    for key in (OWNER_STATE_KEY, "owner_state"):
        try:
            record = load(ctx, key)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            return record
    return None


def current_owner_state(ctx, now=None):
    state = owner_state_record(ctx)
    if not state:
        return None
    try:
        age = (now or ctx.now()) - datetime.fromisoformat(state["updated_at"])
        if timedelta() <= age < timedelta(hours=4) and all(isinstance(state[key], str) for key in ("mode", "focus")):
            return {key: state[key] for key in ("mode", "focus", "updated_at")}
    except (KeyError, TypeError, ValueError):
        pass
    return None


def active_delegation(ctx, now):
    try:
        item = load(ctx, DELEGATION_KEY)
        if (isinstance(item, dict) and item.get("active") is True
                and item["mode"] in ("hard_unavailable", "soft_busy")
                and isinstance(item["reason"], str) and isinstance(item["target_person_ids"], list)
                and datetime.fromisoformat(item["created_at"]) <= now < datetime.fromisoformat(item["until"])):
            return item
    except (ValueError, TypeError, KeyError):
        pass
    return None
