"""助手微信社交、群管理和会话控制。"""
from contextlib import ExitStack

from pydantic import ValidationError

from hypo_agent.schema import AgentError, Capability, CapabilityCallResult, RawContent, Transport
from hypo_agent.shared.attachments import register_content
from hypo_agent.shared.wechat_social import MODELS, Search
from hypo_agent.shared.wechat_moments import ListMoments, Moments, Post
from .attachments import authorize_file_ref
from .wechat_query import channel_for
from .contact_requests import adapter_call, wechat_channel

DESCRIPTIONS = {
    "wechat.moments.list": ("查看微信朋友圈", "feed 按 author 查看相册，省略则看动态流。before 用上一页 next。"
                            "detail 和 media 传 moment_id，media_index 从 0 起，thumb 取缩略图，返回附件 file。"),
    "wechat.moments.interact": ("微信朋友圈互动", "按 moment_id 点赞、取消、评论、删评。reply_to 用评论 ID，"
                                "删评用 comment_id。notices 查询通知，mark_notices_read 标记全部已读。"),
    "wechat.moments.post": ("发布或删除朋友圈", "publish 发文字、图文、视频或分享。图片和视频使用 file_paths 或 file_ids，"
                            "分享用 kind=share 和 share.kind。delete 需 moment_id。异步操作看 state 和 result。"),
    "wechat.contacts.search": ("精确搜索微信用户", "用微信号或 @openim 搜人，返回 recipientRef 和到期时间 expiresAt。"),
    "wechat.contact_requests.send": ("发送微信好友申请", "用搜索所得 recipient_ref 和 message 申请添加好友，可指定隐私。"),
    "wechat.contacts.manage": ("管理微信联系人", "按 contact_id 查询、刷新、获取头像、设置备注、朋友圈隐私、星标、拉黑、标签或删除。"
                               "lookup 用 contact_ids。设置时默认自动获取版本。avatar 可传 refresh_avatar 刷新。"),
    "wechat.contact_labels": ("管理微信好友标签", "列出、创建、重命名、删除或刷新标签。重命名与删除用 label_id。"),
    "wechat.groups.manage": ("管理微信群", "列出、建群或按 group_id 查询群、成员和二维码，refresh 可传 refresh_members。"
                             "增减成员用 members，update 单传 name、remark 或 saved_to_contacts。"
                             "群内昵称用 display_name，群公告用 text，也可清公告或退群。检查 result 中逐人结果。"),
    "wechat.threads.manage": ("控制微信会话", "按 conversation_id 查看、置顶 pinned、静音 muted、折叠 folded 或同步手机已读。"
                              "mark_read 默认自动获取版本。"),
}
CAPABILITIES = {
    key: Capability(id=key, title=DESCRIPTIONS[key][0], description=DESCRIPTIONS[key][1],
                    input_schema=model.model_json_schema(), output_schema={"type": "object"},
                    effect="read" if model in (Search, ListMoments) else "write", gate="free", transport=Transport(type="http"))
    for key, model in MODELS.items()
}


def resolve_files(ctx, node, delivery, args, stage_local_file, make_id):
    with ExitStack() as cleanup, ctx.store.transaction():
        ids = args.file_ids or [stage_local_file(ctx, delivery.id, path, False, make_id, cleanup).file_id
                                for path in args.file_paths]
        paths = []
        for fid in ids:
            ref = ctx.store.files.get(fid)
            if not ref:
                raise AgentError("not_found", "找不到该朋友圈附件")
            visible = authorize_file_ref(ctx, node, delivery, ref)
            if any(ctx.gate.rule_for(label).never for label in visible.labels):
                raise AgentError("forbidden", "此附件禁止外发")
            paths.append(ref.path)
        cleanup.pop_all()
        return paths


async def run(ctx, node, delivery, key, arguments, effect_id, stage_local_file, make_id):
    try:
        args = MODELS[key].model_validate(arguments)
    except ValidationError as exc:
        error = exc.errors()[0]
        field = ".".join(map(str, error["loc"]))
        raise AgentError("invalid_request", f"{field} {error['msg']}".strip()) from None
    if isinstance(args, Moments) and args.reading and args.channel_id:
        channel = channel_for(ctx, args.channel_id)
    else:
        channel = wechat_channel(ctx, args.channel_id)
    if not args.reading and ctx.gate.dry_run(dlv_id=delivery.id):
        data = {"dry_run": True}
    else:
        payload = args.model_dump(exclude_unset=True)
        if isinstance(args, Post) and args.action == "publish" and args.kind in ("images", "video"):
            payload.pop("file_ids", None)
            payload["file_paths"] = resolve_files(ctx, node, delivery, args, stage_local_file, make_id)
        if not args.reading:
            ctx.log(delivery.trace_id, "X1", "capability", "提交微信社交操作",
                    refs={"node_id": node.id, "dlv_id": delivery.id},
                    detail={"capability_id": key, "channel_id": channel.id, "action": getattr(args, "action", "send"),
                            "moment_id": getattr(args, "moment_id", None)})
        data = await adapter_call(ctx, channel, "POST", "/v1/wechat/social", {
            "tool": key, "args": payload, "idempotency_key": effect_id})
        if getattr(args, "action", None) in ("avatar", "qr_code", "media") and "attachment" in data:
            part = RawContent.model_validate(data.pop("attachment"))
            content, = register_content(ctx, channel.id, delivery.id, [part])
            data["file"] = ctx.store.files.require(content.file_id).model_dump(mode="json")
    return CapabilityCallResult(status="ok", data={**data, "channel_id": channel.id})
