import json
from pathlib import Path
import yaml
from hypo_agent.schema import SessionEvent, AgentError, new_id


class FakeSessions:
    name = "fake"
    implementation = "fake"
    tools_via = "events"
    refresh_bootstrap = False
    manages_node_tokens = False
    client = None
    from .session_script import script, expand, events

    def __init__(self, fixtures_dir, state_path):
        self.fixtures = Path(fixtures_dir) / "sessions"
        self.path = Path(state_path)
        try:
            self.sessions = json.loads(self.path.read_text()) if self.path.exists() else {}
        except json.JSONDecodeError:
            self.sessions = {}
        if not isinstance(self.sessions, dict):
            self.sessions = {}
        self.mode = "normal"
        self.disconnected = set()
        self.cancel_result = "cancelled"
        self.cancel_calls = []

    async def start(self):
        pass

    async def stop(self):
        pass

    def save(self):
        self.path.write_text(json.dumps(self.sessions, ensure_ascii=False))

    def set_mode(self, mode):
        if mode not in ("normal", "repeat", "disconnect", "missing"):
            raise AgentError("invalid_request", "未知假会话模式")
        self.mode = mode
        if mode == "missing":
            self.sessions.clear()
            self.save()

    async def ensure(self, node, bootstrap):
        ref = node.session_ref
        if await self.status(ref) == "missing":
            ref = f"fake-{node.id}-{new_id('dlv')}"
            self.sessions[ref] = {"node": node.model_dump(mode="json"), "deliveries": {}, "events": []}
            self.save()
        return ref

    async def rebuild(self, node, bootstrap):
        if node.session_ref:
            self.sessions.pop(node.session_ref, None)
        node = node.model_copy(update={"session_ref": None})
        return await self.ensure(node, bootstrap)

    async def status(self, ref, *, health=False):
        session = self.sessions.get(ref)
        valid = (isinstance(session, dict) and isinstance(session.get("events"), list)
                 and isinstance(session.get("deliveries"), dict))
        return "idle" if valid else "missing"

    async def cancel(self, ref, dlv_id):
        self.cancel_calls.append((ref, dlv_id))
        if self.cancel_result not in ("cancelled", "not_running", "unsupported"):
            raise AgentError("invalid_request", "未知假会话取消结果")
        if self.cancel_result == "unsupported":
            return "unsupported"
        session = self.sessions.get(ref)
        if not session or dlv_id not in session["deliveries"]:
            return "not_running"
        session["deliveries"][dlv_id] = "finished"
        self.save()
        return self.cancel_result

    async def has_delivery(self, ref, dlv_id):
        return self.sessions.get(ref, {}).get("deliveries", {}).get(dlv_id, "absent")

    def record_tool_result(self, ref, dlv_id, tool_call_id, result):
        session = self.sessions[ref]
        number = session.get("tool_numbers", {}).get(dlv_id, {}).get(tool_call_id)
        if number is not None:
            session.setdefault("tool_results", {}).setdefault(dlv_id, {})[str(number)] = result
            self.save()

    async def submit(self, ref, delivery):
        if ref not in self.sessions:
            raise AgentError("unavailable", "会话不存在", True)
        session = self.sessions[ref]
        payload = delivery.model_dump(mode="json", exclude={
            "status", "attempts", "submitted_at", "finished_at", "last_error"})
        payloads = session.setdefault("payloads", {})
        if delivery.id in session["deliveries"]:
            if delivery.id in payloads and payloads[delivery.id] != payload:
                raise AgentError("duplicate", "同一派送编号的内容不一致")
            return
        payloads[delivery.id] = payload
        script = self.script(session["node"], delivery)
        tool_numbers = session.setdefault("tool_numbers", {}).setdefault(delivery.id, {})
        for index, step in enumerate(script):
            data = self.expand(step.get("data", {}), delivery)
            if step["type"] == "tool_call":
                data["tool_call_id"] = f"step-{index}"
                tool_numbers[data["tool_call_id"]] = len(tool_numbers)
            session["events"].append(SessionEvent(session_ref=ref,
                seq=len(session["events"]) + 1, type=step["type"],
                dlv_id=delivery.id, data=data).model_dump(mode="json"))
        session["events"].append(SessionEvent(session_ref=ref,
            seq=len(session["events"]) + 1, type="turn_end", dlv_id=delivery.id).model_dump(mode="json"))
        session["deliveries"][delivery.id] = "finished"
        self.save()
