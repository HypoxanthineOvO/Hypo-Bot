"""发送权限的标签归并与逐类裁决。"""
from pathlib import Path
from hypo_agent.judge.display import gate_review_inputs
from hypo_agent.schema import (
    AgentError, GateVerdict, Label, OwnerTarget, PersonTarget, PlaceTarget, Rule,
)
from hypo_agent.core.labels import delivery_groups, key, registered_rule, unique
from hypo_agent.schema.journal_details import GateDetail, GateRuleCheck
from .secrets import outbound_secret_hits

HARD_SECRET_BLOCK_REASON = "拦下：对外内容检测到疑似密码或私密凭据，或附件无法检查"
OWNER_READONLY_BLOCK_REASON = "拦下：该渠道是本人只读账号，不能代本人发消息；如需提醒本人请改用 notify_owner"


def is_owner_target(ctx, target):
    if isinstance(target, OwnerTarget):
        return True
    if isinstance(target, PersonTarget):
        person = ctx.store.persons.get(target.person_id)
        return bool(person and person.is_owner)
    return ctx.is_owner_place(target.place)


class Policy:
    def collect_labels(self, request):
        ctx = self.ctx
        if not ctx.config.current.gate.enforce_label_levels:
            request.labels = []
            return set(), []
        node = ctx.store.nodes.get(request.from_node)
        reads, source = delivery_groups(ctx.store, request.dlv_id)
        labels = [*(node.base_labels if node else []), *reads, *source]
        attached = []
        for part in request.content:
            if part.type in ("file", "sticker") and part.file_id:
                file = ctx.store.files.require(part.file_id)
                attached.extend(file.labels or [Label(info_class="unclassified")])
        labels.extend(attached)
        if request.origin_snd_id:
            labels.extend(ctx.store.sends.require(request.origin_snd_id).labels)
        labels.extend(request.extra_labels)
        earlier = [label for label in (node.seen_labels if node else [])
                   if key(label) not in {key(item) for item in labels}]
        request.labels = unique([*labels, *earlier])
        return {key(label) for label in attached}, earlier

    def source_delivery(self, request):
        delivery = self.ctx.store.deliveries.get(request.dlv_id) if request.dlv_id else None
        visited = set()
        while delivery and delivery.origin_dlv_id:
            if delivery.id in visited:
                return None
            visited.add(delivery.id)
            delivery = self.ctx.store.deliveries.get(delivery.origin_dlv_id)
        return None if delivery and delivery.expect == "note" else delivery

    def delivery_person(self, request):
        delivery = self.source_delivery(request)
        person_id = None
        if delivery:
            person_id = delivery.person.person_id if delivery.person else None
            if not person_id and delivery.tags:
                person_id = delivery.tags.person.person_id
        return self.ctx.store.persons.get(person_id) if person_id else None

    def person_level(self, person, label, rule):
        if not person or not person.confirmed_by_owner:
            return 0
        if person.is_owner:
            return 4
        if rule.scope == "global":
            return person.global_level
        return next((r.level for r in person.relations if r.node_id == label.node_id), 0)

    def owner_target(self, request):
        return is_owner_target(self.ctx, request.target)

    @staticmethod
    def check_mail_text(text):
        if not isinstance(text, str):
            raise AgentError("invalid_request", "邮件文本格式不正确")
        if any(hard for _, hard in outbound_secret_hits(text)):
            raise AgentError("forbidden", HARD_SECRET_BLOCK_REASON)

    def external_secret_hits(self, request):
        if not self.ctx.config.current.gate.block_external_secrets:
            return []
        hits = []
        files_root = (self.ctx.store.path / "files").resolve()
        for part in request.content:
            if part.type == "text" and part.text:
                hits.extend(outbound_secret_hits(part.text))
            elif part.type not in ("text", "file", "sticker"):
                hits.extend(outbound_secret_hits(getattr(part, part.type).model_dump_json()))
            elif part.type in ("file", "sticker") and part.file_id:
                record = self.ctx.store.files.get(part.file_id)
                if not record or not record.path:
                    continue
                raw_path = Path(record.path)
                path = raw_path if raw_path.is_absolute() else (files_root / raw_path)
                try:
                    resolved = path.resolve()
                    if not raw_path.is_absolute() and not resolved.is_relative_to(files_root):
                        hits.append(("unscannable_attachment", True))
                        continue
                    if not resolved.is_file():
                        continue
                    is_text_like = (
                        (record.mime or "").startswith("text/")
                        or (record.mime or "") in ("application/json", "application/x-yaml", "application/yaml")
                        or resolved.suffix.lower() in (".md", ".txt", ".log", ".json", ".yaml", ".yml", ".env", ".conf", ".ini", ".toml", ".py", ".sh")
                    )
                    if not is_text_like:
                        continue
                    if resolved.stat().st_size > 2 * 1024 * 1024:
                        hits.append(("unscannable_large_text_attachment", True))
                        continue
                    text = resolved.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    hits.append(("unscannable_attachment", True))
                    continue
                hits.extend(outbound_secret_hits(text))
        return list(dict.fromkeys(hits))

    def external_secret_review(self, request, *, approved=False):
        if self.owner_target(request):
            return None
        hits = self.external_secret_hits(request)
        hard = [name for name, is_hard in hits if is_hard]
        if hard:
            return GateVerdict(decision="block",
                reason=HARD_SECRET_BLOCK_REASON + "（" + "、".join(hard) + "）")
        if hits and not approved:
            return GateVerdict(decision="ask_owner",
                reason="需要本人特别授权：对外内容疑似包含凭据（" + "、".join(name for name, _ in hits) + "）")
        return None

    def readonly_owner_channel(self, request):
        if self.owner_target(request):
            return False
        target = request.target
        channels = {c.id: c for c in self.ctx.config.current.channels.channels}
        if isinstance(target, PlaceTarget):
            channel = channels.get(target.place.split(":", 1)[0])
            return bool(channel and channel.seen_from == "owner")
        if isinstance(target, PersonTarget):
            places = [p.place_key for p in self.ctx.store.places.list(
                kind="direct", peer_person_id=target.person_id, limit=None)]
            return bool(places) and all(
                (channel := channels.get(place_key.split(":", 1)[0])) is not None
                and channel.seen_from == "owner"
                for place_key in places)
        return False

    def recipient_level(self, request, label, rule):
        calculation, private = self.level_calculation(request, label, rule)
        return calculation.result, private

    def rule_for(self, label):
        return registered_rule(self.ctx.store, label) or Rule(
            info_class=label.info_class, min_level=4, scope="global")

    async def verdict(self, request, attached, earlier):
        suffix = "；含早先读过的" + self.label_names(earlier) if earlier else ""
        detail = GateDetail(labels=self.label_sources(request), recipient=self.recipient_detail(request),
            checks=[], decision="", reason="")
        if self.owner_target(request):
            nightly = isinstance(request.target, OwnerTarget) and request.target.owner_tier == "nightly"
            verdict = GateVerdict(decision="defer" if nightly else "allow",
                reason=("留待晚间汇总：接收方是本人，不逐类检查" if nightly else "发给本人，不逐类检查") + suffix)
            return self.record_verdict(request, verdict, detail)
        secret_review = self.external_secret_review(request)
        if secret_review and secret_review.decision == "block":
            return self.record_verdict(request, secret_review, detail)

        gate = self.ctx.config.current.gate
        comms = isinstance(request.target, PlaceTarget) and request.target.place.startswith("comms:")
        never = [label for label in request.labels if self.rule_for(label).never] if gate.enforce_label_levels else []
        if comms and never:
            verdict = GateVerdict(decision="block", failed_labels=never,
                reason="拦下：" + self.label_names(never) + "对本人以外一律不说" + suffix)
            return self.record_verdict(request, verdict, detail)
        if comms:
            verdict = GateVerdict(decision="allow", reason="本机外部 Agent 通信回传" + suffix)
            return self.record_verdict(request, secret_review or verdict, detail)
        if gate.block_owner_readonly_channels and self.readonly_owner_channel(request):
            verdict = GateVerdict(decision="block", reason=OWNER_READONLY_BLOCK_REASON + suffix)
            return self.record_verdict(request, verdict, detail)
        if not gate.enforce_label_levels or (not gate.ask_before_send and not never):
            return self.record_verdict(request, secret_review or GateVerdict(
                decision="allow", reason="对外发送检查通过" + suffix), detail)

        failed, private = [], False
        for label in request.labels:
            rule = self.rule_for(label)
            calculation, can_private = self.level_calculation(request, label, rule)
            level = calculation.result
            uncertain = label.info_class == "unclassified" or registered_rule(self.ctx.store, label) is None
            relaxed = not never and not uncertain and level < rule.min_level and await self.review_absent(request, label, attached)
            result = ("never" if rule.never else "pass" if not uncertain and (level >= rule.min_level or relaxed)
                      else "insufficient")
            detail.checks.append(GateRuleCheck(label=self.detail_label(label), required_level=rule.min_level,
                recipient_level=level, result=result, reviewed_relaxation=bool(relaxed), calculation=calculation))
            if result == "insufficient":
                failed.append(label)
                private |= can_private
        if never:
            verdict = GateVerdict(decision="block", failed_labels=never,
                reason="拦下：" + self.label_names(never) + "对本人以外一律不说" + suffix)
            return self.record_verdict(request, verdict, detail)
        if failed:
            reason = "需要本人同意：对方等级不足以接收" + self.label_names(failed)
            if secret_review:
                reason += "；" + secret_review.reason
            if private:
                reason += "；场所等级不够，发言人本人等级够，可改为私下答复"
            return self.record_verdict(request,
                GateVerdict(decision="ask_owner", failed_labels=failed, reason=reason + suffix), detail)
        reason = "逐类检查通过"
        if any(check.reviewed_relaxation for check in detail.checks):
            reason += "；发出前复查确认不含对应受限信息"
        return self.record_verdict(request, secret_review or GateVerdict(decision="allow", reason=reason + suffix), detail)

    async def review_absent(self, request, label, attached):
        cfg = self.ctx.config.current
        question = cfg.judges.questions.get("gate_review")
        if (not question or label.info_class not in cfg.gate.review_categories
                or label.info_class == "unclassified" or key(label) in attached):
            return False
        try:
            inputs = gate_review_inputs(cfg.gate, question.text, "\n".join(c.text or "" for c in request.content),
                                        info_class_id=label.info_class)
            result = await self.ctx.judge.judge("gate_review", inputs)
        except AgentError:
            return False
        return result.choice == "不含" and result.confidence >= question.threshold

    def label_names(self, labels):
        names = self.ctx.config.current.gate.info_class_names
        return "、".join(dict.fromkeys(names.get(l.info_class, "受限信息") for l in labels))
