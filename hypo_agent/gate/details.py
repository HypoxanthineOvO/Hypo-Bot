"""出口明细直接取本次检查的输入与结果，不从摘要反推。"""
from hypo_agent.core.labels import delivery_groups
from hypo_agent.schema import *
from hypo_agent.schema.journal_details import *
from .levels import Levels


class Details(Levels):
    def entity(self, item, id=None, name=""):
        return DetailEntity(id=getattr(item, "id", None) or id,
            name=getattr(item, "name", None) or getattr(item, "title", None) or name) if item or id else None

    def detail_label(self, label):
        node = self.ctx.store.nodes.get(label.node_id) if label.node_id else None
        return DetailLabel(info_class=label.info_class,
            name=self.ctx.config.current.gate.info_class_names.get(label.info_class, "受限信息"),
            node_id=label.node_id, node_name=node.name if node else "")

    def label_sources(self, request):
        ctx = self.ctx
        node = ctx.store.nodes.get(request.from_node)
        attachments = [label for part in request.content if part.type in ("file", "sticker") and part.file_id
            for label in (ctx.store.files.require(part.file_id).labels or [Label(info_class="unclassified")])]
        origin = ctx.store.sends.get(request.origin_snd_id) if request.origin_snd_id else None
        reads, source = delivery_groups(ctx.store, request.dlv_id)
        groups = [("node_default", node.base_labels if node else []),
            ("delivery_read", [*reads, *source]),
            ("session_seen", node.seen_labels if node else []), ("attachment", attachments),
            ("session_extra", request.extra_labels), ("origin_request", origin.labels if origin else [])]
        return [GateLabelSource(label=self.detail_label(label), sources=[source for source, labels in groups
            if any((other.info_class, other.node_id) == (label.info_class, label.node_id) for other in labels)])
            for label in request.labels]

    def recipient_detail(self, request):
        ctx = self.ctx
        target = request.target
        if self.owner_target(request):
            place_id = getattr(target, "place", None)
            place = ctx.store.places.get(place_id) if place_id else None
            return GateRecipient(kind="owner", person=self.entity(ctx.owner()),
                place=self.entity(place, place_id, "控制台" if place_id and place_id.startswith("console:") else ""))
        if isinstance(target, PersonTarget):
            return GateRecipient(kind="person", person=self.entity(ctx.store.persons.get(target.person_id), target.person_id, "未登记的人"))
        place = ctx.store.places.get(target.place)
        if place and place.kind == "direct":
            peer = ctx.store.persons.get(place.peer_person_id) if place.peer_person_id else None
            return GateRecipient(kind="person", person=self.entity(peer, place.peer_person_id, "未登记的人"),
                place=self.entity(place, target.place))
        origin = self.source_delivery(request)
        same = origin and any(event.kind == "message" and event.place
            and f"{event.channel_id}:{event.place.id}" == target.place for event in origin.events)
        return GateRecipient(kind="group" if place else "unknown", place=self.entity(place, target.place, "未登记的场所"),
            speaker=self.entity(self.delivery_person(request)) if same else None)

    def record_verdict(self, request, verdict, detail):
        detail.decision, detail.reason = verdict.decision, verdict.reason
        self._decisions[request.id] = detail.model_dump(mode="json")
        return verdict

    def owner_gate_detail(self, request):
        return GateDetail(labels=self.label_sources(request), recipient=self.recipient_detail(request),
            checks=[], decision=request.verdict.decision, reason=request.verdict.reason).model_dump(mode="json")

    def stored_gate_detail(self, request, reason=None):
        raw = self.meta_get("gate:detail:" + request.id)
        if not raw:
            return None
        detail = GateDetail.model_validate(raw)
        detail.decision = request.verdict.decision if request.verdict else request.status
        detail.reason = reason or (request.verdict.reason if request.verdict else detail.reason)
        return detail.model_dump(mode="json")
