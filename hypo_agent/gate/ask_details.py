"""请示日志保存当时的完整快照及被卡对象摘要。"""
import json
from hypo_agent.schema import SendBlock, CapBlock, TaskBlock
from hypo_agent.schema.journal_details import AskDetail, AskBlockedObject
from .display import readable, send_part_text


class AskDetails:
    def ask_detail(self, ask, **phase):
        ctx = self.ctx
        blocked = None
        if isinstance(ask.blocks, SendBlock):
            request = ctx.store.sends.require(ask.blocks.snd_id)
            recipient = self.recipient_detail(request)
            target = recipient.person or recipient.place
            parts = [send_part_text(ctx, part) for part in request.content]
            blocked = AskBlockedObject(kind="send", id=request.id,
                name="发送给" + (target.name if target else "未指定接收方") + "：" + readable(ctx, "；".join(parts)))
        elif isinstance(ask.blocks, CapBlock):
            call = ctx.store.cap_calls.require(ask.blocks.cap_id)
            capability = next((cap for cap in ctx.capability.list() if cap.id == call.capability_id), None)
            blocked = AskBlockedObject(kind="capability", id=call.id,
                name=(capability.title if capability else "未登记的能力") + "：" + json.dumps(
                    readable(ctx, call.args, value_names=capability.value_names if capability else None), ensure_ascii=False))
        elif isinstance(ask.blocks, TaskBlock):
            task = ctx.store.tasks.get(ask.blocks.tsk_id)
            action_labels = {
                "config_change": "修改配置",
                "service_restart": "重启服务",
                "data_write": "写入业务数据",
                "office_write": "执行办公写入",
                "vault_access": "使用凭据执行",
                "other": "敏感执行动作",
            }
            label = action_labels.get(ask.blocks.action_kind, "敏感执行动作")
            blocked = AskBlockedObject(
                kind="task",
                id=ask.blocks.tsk_id,
                name=f"{label}：{task.title if task else ask.blocks.tsk_id}",
            )
        return AskDetail(ask_id=ask.id, code=ask.code, question=ask.question, context=ask.context,
            options=ask.options, urgency=ask.urgency, expires_at=ask.expires_at, blocks=blocked,
            answer=ask.answer, via=ask.answer.via if ask.answer else None,
            status=ask.status, change=ask.change, **phase).model_dump(mode="json")
