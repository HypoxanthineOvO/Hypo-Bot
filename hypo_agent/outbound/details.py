"""保存实际发送资料的快照，查询恢复不拿新配置改写上次去向。"""
import json
from hypo_agent.schema import AdapterContent, PlaceTarget, SendDetail
from hypo_agent.shared.secrets import detect_secrets
from .payload import PayloadFailure, expand_content
from .routing import channel_for


def readable_receipt(response):
    if not isinstance(response, dict) or "code" in response:
        return response
    if response.get("state") == "not_seen":
        return {**response, "confirmed": False, "note": "渠道未见过这条发送申请"}
    if response.get("state") == "sent" or "channel_message_id" in response:
        return {**response, "confirmed": True, "note": "渠道已确认收到"}
    return response


class SendRecords:
    def detail_snapshot(self, request):
        row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                                       ("send_detail:" + request.id,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_detail_snapshot(self, request, snapshot):
        self.ctx.store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            ("send_detail:" + request.id, json.dumps(snapshot, ensure_ascii=False)))

    def destination_snapshot(self, request, route, *, replay=False):
        previous = self.detail_snapshot(request)
        if replay and previous and previous["route"] == route:
            return previous
        channel_id, _, channel = channel_for(self.ctx, route)
        place = self.ctx.store.places.get(route)
        try:
            content = expand_content(self.ctx, request)
        except PayloadFailure:
            # 缺失附件仅保留申请里的引用，不捏造路径、名称等元数据。
            content = [AdapterContent(**part.model_dump()) for part in request.content]
        return {"route": route, "channel_kind": channel.kind if channel else None,
            "channel": {"id": channel_id,
                "name": channel.title if channel else "控制台" if channel_id == "console" else "通信总机" if channel_id == "comms" else ""},
            "place": {"id": route, "name": place.title if place else ""}, "topic": None,
            "content": [part.model_dump(mode="json") for part in content]}

    def capture_payload(self, request, route, body):
        snapshot = self.detail_snapshot(request) or self.destination_snapshot(request, route)
        snapshot["content"] = [part.model_dump(mode="json") for part in body.content]
        snapshot["topic"] = body.topic
        self.save_detail_snapshot(request, snapshot)

    def send_detail(self, request, phase, adapter_response):
        snapshot = self.detail_snapshot(request)
        if snapshot is None:
            route = self.ctx.store.get_send_route(request.id)
            if route is None and isinstance(request.target, PlaceTarget):
                route = request.target.place
            if route:
                snapshot = self.destination_snapshot(request, route)
            else:
                snapshot = {"channel": None, "place": None, "topic": None,
                    "content": [AdapterContent(**part.model_dump()).model_dump(mode="json")
                                for part in request.content]}
        error = request.last_error if phase in ("result", "query_result") else None
        content = snapshot["content"]
        if any(detect_secrets(part.text or "", include_shareable_keys=True) for part in request.content):
            content = [{**part, "text": "[已隐藏凭据内容]"} if part.get("text") else part for part in content]
        return SendDetail(channel_kind=snapshot.get("channel_kind"),
            channel=snapshot["channel"], place=snapshot["place"], topic=snapshot["topic"],
            content=content, adapter_response=readable_receipt(adapter_response),
            attempt=request.attempts, round=self.round_state(request)["number"], error=error,
            status=request.status, phase=phase, round_attempt=self.round_attempts(request)).model_dump(mode="json")

    def record(self, request, summary, *, phase, outcome="ok", adapter_response=None):
        titles = {"intent": "登记发送", "attempt": "调用适配器", "recover": "恢复发送",
                  "query_intent": "查询发送结果", "query_result": "发送查询结果", "result": "发送结果"}
        return self.ctx.store.sends.put(request, self.ctx.entry(
            request.trace_id, "A4", "send", titles[phase], outcome=outcome,
            detail=self.send_detail(request, phase, adapter_response), refs={"snd_id": request.id}))
