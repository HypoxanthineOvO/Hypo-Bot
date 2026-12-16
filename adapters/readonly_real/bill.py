"""Read-only projection adapter for Hypo-Bill (configured ledger API v1)."""
from datetime import datetime
import json
import os
from pathlib import Path
import stat
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field, field_validator

from . import ReadError
from .config import Settings, Strict

MAX_RESPONSE = 8 * 1024 * 1024
LOCAL_ZONE = ZoneInfo("Asia/Shanghai")
READONLY_OPERATIONS = frozenset({"ledger.query", "ledger.explain", "balances.position"})


class BillQueryArgs(Strict):
    operation: Literal["ledger.query", "ledger.explain", "balances.position"] = "ledger.query"
    view: Literal["all", "gross", "net", "pure", "cash"] | None = None
    date_from: str | None = None
    date_to: str | None = None
    start: str | None = None
    end: str | None = None
    at: str | None = None
    category: str | None = Field(default=None, max_length=100)
    account: str | None = Field(default=None, max_length=100)
    beneficiary: str | None = Field(default=None, max_length=100)
    transaction_id: int | None = None
    detail: bool | None = None
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)

    @field_validator("date_from", "date_to", "start", "end", "at")
    @classmethod
    def validate_iso_day(cls, value):
        if value is not None:
            parsed = datetime.strptime(value, "%Y-%m-%d").date()
            if parsed.isoformat() != value:
                raise ValueError("use YYYY-MM-DD")
        return value


class Bill:
    def __init__(self, settings: Settings, *, transport=None):
        self.settings = settings
        self.transport = transport

    def _origin(self) -> str:
        origin = self.settings.bill_origin
        if not origin:
            raise ReadError("bill_not_configured", 503)
        return origin.rstrip("/")

    def _load_token(self) -> str | None:
        if self.settings.bill_token_file:
            path = Path(self.settings.bill_token_file).expanduser()
            try:
                info = path.stat()
            except OSError:
                raise ReadError("bill_token_missing", 503) from None
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise ReadError("bill_token_insecure_permissions", 503)
            try:
                raw = path.read_text(encoding="utf-8").strip()
            except OSError:
                raise ReadError("bill_token_unreadable", 503) from None
            if raw.startswith("{"):
                try:
                    data = json.loads(raw)
                    for key in ("agent_key", "agent_token", "token", "access_token"):
                        val = data.get(key)
                        if isinstance(val, str) and val.strip():
                            return val.strip()
                except ValueError:
                    raise ReadError("bill_token_invalid", 503) from None
            return raw or None
        if self.settings.bill_token_env:
            token = os.environ.get(self.settings.bill_token_env, "").strip()
            return token or None
        return None

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        token = self._load_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        origin = self._origin()
        try:
            with httpx.Client(
                base_url=origin,
                trust_env=False,
                follow_redirects=False,
                transport=self.transport,
                timeout=self.settings.bill_timeout_s,
            ) as http:
                with http.stream(method, path, json=payload, headers=self._headers()) as response:
                    if response.status_code in (400, 422):
                        raise ReadError("bill_invalid_arguments", response.status_code)
                    if response.status_code in (401, 403):
                        raise ReadError("bill_access_denied", response.status_code)
                    if response.status_code == 404:
                        raise ReadError("bill_not_found", 404)
                    response.raise_for_status()
                    body = bytearray()
                    for chunk in response.iter_bytes(chunk_size=65536):
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE:
                            raise ReadError("bill_response_too_large", 502)
            result = json.loads(body)
        except ReadError:
            raise
        except (httpx.HTTPError, ValueError, UnicodeError):
            raise ReadError("bill_unavailable", 502) from None
        if not isinstance(result, dict):
            raise ReadError("bill_invalid_response", 502)
        return result

    def probe_status(self) -> dict:
        data = self._request("GET", "/api/agent/status")
        if data.get("ok") is False:
            raise ReadError("bill_upstream_error", 502)
        return {"source": "hypo_bill_readonly", "ok": True, "status": data.get("status", data)}

    def _build_arguments(self, args: BillQueryArgs) -> dict:
        if args.operation == "ledger.explain":
            if args.transaction_id is None:
                raise ReadError("bill_invalid_arguments", 422)
            return {"transaction_id": args.transaction_id}
        if args.operation == "balances.position":
            day = args.at or datetime.now(LOCAL_ZONE).date().isoformat()
            return {"at": day}
        out: dict = {}
        start = args.start or args.date_from
        end = args.end or args.date_to
        if args.view is not None:
            out["view"] = args.view
        if start is not None:
            out["start"] = start
        if end is not None:
            out["end"] = end
        if args.account is not None:
            out["account"] = args.account
        if args.category is not None:
            out["category"] = args.category
        if args.beneficiary is not None:
            out["beneficiary"] = args.beneficiary
        if args.detail is not None:
            out["detail"] = args.detail
        out["limit"] = args.limit
        if args.offset:
            out["offset"] = args.offset
        return out

    def query(self, args: BillQueryArgs) -> dict:
        if args.operation not in READONLY_OPERATIONS:
            raise ReadError("bill_operation_not_allowed", 403)
        envelope = {"arguments": self._build_arguments(args)}
        raw = self._request("POST", f"/api/agent/call/{args.operation}", payload=envelope)
        if raw.get("ok") is False or "error" in raw:
            raise ReadError("bill_upstream_error", 502)
        data = raw.get("result") if isinstance(raw.get("result"), dict) else raw

        # 验证返回符合 Hypo-Bill 账本契约，避免未知错误对象被缓存为“空账单成功”。
        known_keys = {
            "view", "ledger_version", "consumption_cents", "income_cents",
            "months", "categories", "events", "records", "items",
            "summary", "explanation", "transaction", "accounts", "balances",
        }
        if not any(key in data for key in known_keys):
            raise ReadError("bill_invalid_response", 502)

        raw_rows = (
            data.get("events") if isinstance(data.get("events"), list)
            else data.get("records") if isinstance(data.get("records"), list)
            else data.get("items") if isinstance(data.get("items"), list)
            else []
        )
        projected = []
        for row in raw_rows[: args.limit]:
            if not isinstance(row, dict):
                continue
            amount = row.get("amount")
            if amount is None and isinstance(row.get("amount_cents"), int):
                amount = round(row["amount_cents"] / 100.0, 2)
            projected.append({
                "id": row.get("id"),
                "date": row.get("date") or row.get("occurred_at"),
                "amount": amount,
                "currency": row.get("currency", "CNY"),
                "category": row.get("category"),
                "account": row.get("account"),
                "counterparty": row.get("counterparty") or row.get("merchant"),
                "summary": row.get("summary") or row.get("note") or row.get("title"),
            })

        summary = dict(data["summary"]) if isinstance(data.get("summary"), dict) else {}
        for field in ("view", "ledger_version", "cutoff", "consumption_cents", "income_cents",
                      "reimbursement_income_cents", "huabei_pending_cents"):
            if field in data and field not in summary:
                summary[field] = data[field]

        return {
            "source": "hypo_bill_readonly",
            "operation": args.operation,
            "as_of": datetime.now(LOCAL_ZONE).date().isoformat(),
            "records": projected,
            "total": data.get("total", len(raw_rows)),
            "summary": summary,
            "months": data.get("months") if isinstance(data.get("months"), list) else [],
            "categories": data.get("categories") if isinstance(data.get("categories"), list) else [],
            "explanation": data.get("explanation") if isinstance(data.get("explanation"), str) else None,
            "raw_detail": data if args.operation != "ledger.query" else None,
            "truncated": (len(raw_rows) > args.limit or data.get("truncated") is True
                          or data.get("has_more") is True
                          or type(data.get("total")) is int and args.offset + len(projected) < data["total"]),
        }
