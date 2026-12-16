"""朋友圈读请求使用渠道绑定账号，写请求及操作回执使用发送客户端。"""
import asyncio

from adapters.kit.media import content_type, media_name, media_type, save_media
from hypo_agent.inbox.media import image_mime
from hypo_agent.schema import AgentError
from hypo_agent.shared.wechat_moments import Reply
from .source import SourceError, path_id


async def read(adapter, channel_id, args):
    account = adapter.bindings[channel_id][0].account
    base = f"/v1/accounts/{path_id(account)}"
    if args.action in ("feed", "notices"):
        feed = args.action == "feed"
        fields = {"author", "refresh"} if feed else {"unread"}
        params = args.model_dump(include=fields | {"limit", "before"}, exclude_none=True)
        return await adapter.source.get(base + ("/moments" if feed else "/moment-notices"), **params)
    if args.action == "detail":
        return await adapter.source.get(f"{base}/moments/{path_id(args.moment_id)}", refresh=args.refresh)
    content, header, _ = await adapter.source.moment_media(
        account, args.moment_id, args.media_index, args.variant, adapter.config.attachment_max_bytes)
    mime = image_mime(content[:16]) or media_type(header)
    if not content or not (mime or "").startswith(("image/", "video/")):
        raise AgentError("unavailable", "微信未返回有效的朋友圈媒体")
    name = media_name(f"moment-{args.media_index}-{args.variant}", mime)
    try:
        part = await asyncio.to_thread(save_media, adapter.files_root, channel_id, name, mime,
                                       content, kind=content_type(None, mime))
    except OSError:
        raise AgentError("unavailable", "朋友圈媒体保存失败") from None
    return {"attachment": part}


def publish_body(adapter, args):
    content = {"kind": args.kind, **(args.share or {})}
    if args.text or args.kind == "text":
        content["text"] = args.text
    if args.kind in ("images", "video"):
        if not args.file_paths:
            raise AgentError("invalid_request", "朋友圈附件尚未解析")
        paths = [adapter._resolve_send_file(path) for path in args.file_paths]
        if any(not path.is_relative_to(adapter.files_root.resolve()) for path in paths):
            raise AgentError("forbidden", "朋友圈附件必须来自共享文件目录")
        if args.kind == "video":
            video, = paths
            content["path"] = str(video)
        else:
            content["paths"] = [str(path) for path in paths]
    return {"content": content, **args.model_dump(include={"mentions", "visibility"}, by_alias=True, exclude_none=True)}


async def write(adapter, sender, account, args, key, receipt):
    action = args.action
    body = None
    if action == "publish":
        method, resource = "POST", "moments"
        body = publish_body(adapter, args)
    elif action == "mark_notices_read":
        method, resource = "POST", "moment-notices/read"
    else:
        resource = f"moments/{path_id(args.moment_id)}"
        method = "DELETE"
        if action in ("like", "unlike"):
            method = "PUT" if action == "like" else "DELETE"
            resource += "/like"
        elif action == "comment":
            method = "POST"
            resource += "/comments"
            body = {"text": args.text}
            if args.reply_to:
                body["replyTo"] = args.reply_to.id if isinstance(args.reply_to, Reply) else args.reply_to
        elif action == "delete_comment":
            resource += "/comments/" + path_id(args.comment_id)
        elif action != "delete":
            raise AgentError("invalid_request", "未知朋友圈操作")
    data = await sender.social(account, method, resource, body=body, key=key)
    if not isinstance(data, dict):
        raise SourceError("invalid_response", "朋友圈返回无效")
    if action in ("publish", "comment"):
        kind = "moment_post" if action == "publish" else "moment_comment"
        if data.get("kind") != kind or not data.get("id"):
            raise SourceError("invalid_response", "朋友圈未返回对应操作")
        data = await receipt(sender, data)
        if data.get("kind") != kind or not isinstance(data.get("result"), dict):
            raise SourceError("invalid_response", "朋友圈操作回执无效")
        if not data["final"]:
            data["message"] = "操作尚未结束，可用 wechat.contact_requests.list 的 operation_id 查询进度"
        elif data["state"] != "succeeded":
            data["failure_code"] = data["result"].get("code")
            data["message"] = "操作结果待核实" if data["state"] == "needs_review" else f"操作未成功（{data['state']}）"
    return data
