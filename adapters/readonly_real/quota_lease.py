"""Read and update the leases used by the proactive idle scheduler."""
from datetime import timedelta
from typing import Literal

from pydantic import Field

from hypo_agent.gate.secrets import redact_secrets
from hypo_agent.proactive.state import State, utc_now
from .config import Settings, Strict


class QuotaLeaseGetArgs(Strict):
    pool_id: str | None = None
    include_expired: bool = False


class QuotaLeaseSetArgs(Strict):
    pool_id: str = Field(min_length=1, max_length=80)
    mode: Literal["open", "reserved", "clear"]
    hours: float = Field(default=72.0, gt=0, le=336)
    budget_percent: float | None = Field(default=None, gt=0, le=100)
    note: str = Field(default="", max_length=200)


class QuotaLeaseService:
    def __init__(self, settings: Settings):
        self.state = State(settings.proactive_state_db_path)

    def get(self, args: QuotaLeaseGetArgs) -> dict:
        if args.pool_id is None:
            return {"leases": self.state.list_quota_leases(include_expired=args.include_expired)}
        return {"lease": self.state.get_quota_lease(args.pool_id, include_expired=args.include_expired)}

    def set(self, args: QuotaLeaseSetArgs) -> dict:
        if args.mode == "clear":
            return {"pool_id": args.pool_id, "cleared": self.state.clear_quota_lease(args.pool_id)}
        now = utc_now()
        return {"lease": self.state.set_quota_lease(
            args.pool_id, mode=args.mode, until_at=now + timedelta(hours=args.hours),
            budget_percent=args.budget_percent, note=redact_secrets(args.note), at=now,
        )}
