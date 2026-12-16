"""The narrow Works changes needed by Telegram, using conditional API writes."""
from dataclasses import dataclass
from datetime import date
import hashlib
import json
from urllib.parse import urlsplit

import httpx


class WorksError(Exception):
    pass


class WorksConflict(WorksError):
    pass


class WorksUncertain(WorksError):
    pass


@dataclass(frozen=True)
class WorksState:
    data: dict
    revision: int
    csrf: str


def fingerprint(item):
    canonical = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def locate(data, ref):
    kind, _, identifier = ref.partition(":")
    if kind in ("task", "event"):
        for item in data[kind + "s"]:
            if item["id"] == identifier:
                return kind, item
    raise WorksConflict("这条安排已不存在，请刷新日程")


def item_status(item):
    for field, status in (("abandoned", "abandoned"), ("skip", "skipped"), ("done", "done")):
        if item.get(field):
            return status
    return "pending"


# Works compares whole entities against these defaults, and states as a single group.
ENTITY_DEFAULTS = {
    "tasks": {"notes": "", "important": False, "source": "user", "reviewRequired": False},
    "events": {"done": False, "skip": False, "important": False, "location": "",
               "time": "", "end": "", "notes": "", "reminders": []},
}
STATE_DEFAULTS = {"done": False, "skip": False, "abandoned": False,
                  "reviewRequired": False, "completedBy": None}
ABSENT = {"exists": False}


def box(value):
    return {"exists": True, "value": value}


def item_changes(data, ref, operation):
    kind, item = locate(data, ref)
    collection = kind + "s"
    path = [collection, item["id"]]
    changes = []

    def emit(path, before, after):
        if before != after:
            changes.append({"path": path, "before": before, "after": after})

    action = operation["action"]
    if action in ("done", "attendance"):
        before = {key: item.get(key, default) for key, default in STATE_DEFAULTS.items()}
        after = dict(before)
        if action == "done":
            if operation["value"] and (before["abandoned"] or before["skip"]):
                raise WorksError("已放弃或本次不去的安排不能标为完成")
            after["done"] = operation["value"]
            if kind == "task":
                after["completedBy"] = "user"
        else:
            if kind != "event" or before["abandoned"]:
                raise WorksError("这条安排不能修改参加状态")
            after["skip"] = operation["value"]
            if after["skip"]:
                after["done"] = False
        emit([*path, "$state"], box(before), box(after))
    elif action == "important":
        emit([*path, "important"], box(item.get("important", False)), box(operation["value"]))
    elif action in ("move", "delete"):
        target = None
        if action == "move":
            target = operation["date"]
            try:
                if date.fromisoformat(target).isoformat() != target:
                    raise ValueError
            except (TypeError, ValueError):
                raise WorksError("请选择有效日期") from None
            if target == item["date"]:
                return changes
            emit([*path, "date"], box(item["date"]), box(target))
        else:
            if operation.get("confirmed") is not True:
                raise WorksError("请先确认删除")
            emit(path, box({**ENTITY_DEFAULTS[collection], **item}), ABSENT)
            if kind == "task":
                for deadline in data["deadlines"]:
                    if deadline.get("taskId") == item["id"]:
                        deadline_path = ["deadlines", deadline["id"]]
                        emit([*deadline_path, "taskId"], box(item["id"]), box(None))
                        if (item.get("done") or item.get("abandoned")) and not deadline.get("resolved"):
                            before = box(deadline["resolved"]) if "resolved" in deadline else ABSENT
                            emit([*deadline_path, "resolved"], before, box(True))

        for day, refs in data["settings"].get("dayOrder", {}).items():
            kept = [old_ref for old_ref in refs if old_ref != ref]
            if day == target:
                kept.append(ref)
            emit(["settings", "dayOrder", day], box(refs), box(kept))
    else:
        raise WorksError("不支持的日程操作")
    return changes


class WorksClient:
    def __init__(self, url, *, transport=None):
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise ValueError("日程的 Works 地址必须为 HTTP loopback") from None
        if (parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1")
                or parts.username is not None or parts.password is not None
                or parts.path not in ("", "/") or parts.query or parts.fragment
                or "?" in url or "#" in url or port == 0):
            raise ValueError("日程的 Works 地址必须为 HTTP loopback")
        # Resolve localhost ourselves so the connection always uses a loopback literal.
        host = "[::1]" if parts.hostname == "::1" else "127.0.0.1"
        self._http = httpx.AsyncClient(
            base_url=f"http://{host}:{port or 80}", trust_env=False, follow_redirects=False,
            timeout=10, transport=transport,
        )

    async def aclose(self):
        await self._http.aclose()

    @staticmethod
    def _state(payload, csrf):
        data, revision = payload["data"], payload["revision"]
        if (not isinstance(csrf, str) or not csrf or type(revision) is not int or revision < 0
                or not isinstance(data, dict)
                or any(not isinstance(data.get(key), list) for key in ("tasks", "events", "deadlines"))
                or any(not isinstance(data.get(key), dict) for key in ("subtasks", "settings"))):
            raise ValueError("Works state is malformed")
        return WorksState(data, revision, csrf)

    async def read(self):
        try:
            response = await self._http.get("/api/state")
            response.raise_for_status()
            payload = response.json()
            return self._state(payload, payload["csrf"])
        except (httpx.HTTPError, TypeError, ValueError, KeyError):
            raise WorksError("暂时无法读取日程，请稍后刷新") from None

    async def apply(self, *, ref, expected, base_revision, operation, op_id):
        current = await self.read()
        _, item = locate(current.data, ref)
        if current.revision < base_revision or fingerprint(item) != expected:
            raise WorksConflict("这条安排已经变化，请刷新日程后再操作")
        # Unrelated revisions can advance between rendering and clicking a ticket.
        # The current revision and boxed before-values describe the same fresh snapshot.
        changes = item_changes(current.data, ref, operation)
        if not changes:
            return current
        try:
            response = await self._http.put("/api/changes", headers={"X-Works-CSRF": current.csrf}, json={
                "opId": op_id, "baseRevision": current.revision, "changes": changes,
            })
        except httpx.RequestError:
            raise WorksUncertain("保存结果待核对，请刷新日程") from None
        if response.status_code == 409:
            raise WorksConflict("日程保存冲突，请刷新后核对")
        if response.status_code >= 500:
            raise WorksUncertain("保存结果待核对，请刷新日程")
        if not response.is_success:
            raise WorksError("Works 拒绝了这次修改，请刷新日程")
        try:
            result = response.json()
            if result["conflicts"]:
                raise WorksConflict("日程保存冲突，请刷新后核对")
            if result["opId"] != op_id or result["applied"] != [change["path"] for change in changes]:
                raise ValueError("Works receipt is incomplete")
            state = self._state(result, current.csrf)
            if state.revision < current.revision:
                raise ValueError("Works revision went backwards")
            return state
        except (TypeError, ValueError, KeyError):
            raise WorksUncertain("保存结果待核对，请刷新日程") from None
