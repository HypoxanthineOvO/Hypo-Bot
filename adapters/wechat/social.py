"""将社交工具动作映射到渠道绑定账号下的 Hypo-WeChat 接口。"""
import asyncio

from pydantic import ValidationError

from adapters.kit.media import media_name, save_media
from hypo_agent.inbox.media import image_mime
from hypo_agent.schema import AgentError
from hypo_agent.shared.wechat_moments import Moments
from hypo_agent.shared.wechat_social import Contacts, Groups, Labels, Privacy, Search, Send, Threads
from . import moments
from .source import SourceError, path_id


async def run(adapter, channel_id, args, key, receipt):
    if args.channel_id and args.channel_id != channel_id:
        raise AgentError("forbidden", "微信渠道不匹配")
    if isinstance(args, Moments) and args.reading:
        return await moments.read(adapter, channel_id, args)
    binding = adapter.friend_requests.require_channel(channel_id)
    account = binding.account
    sender = adapter.senders.get(channel_id)
    if not sender or not sender.has_token:
        raise AgentError("unavailable", "微信发送令牌不可用")
    if isinstance(args, Moments):
        return await moments.write(adapter, sender, account, args, key, receipt)

    async def request(method, resource, body=None, *, params=None, mutation=False):
        thread = resource.startswith("conversations/")
        read_state = thread and resource.endswith("/read-state")
        keyed = mutation and not (read_state or thread and resource.endswith("/fold"))
        result = await sender.social(account, method, resource, body=body, params=params,
                                     key=key if keyed else None)
        if resource == "contacts/lookup" and isinstance(result, list):
            return {"items": result}
        if not isinstance(result, dict):
            raise SourceError("invalid_response", "微信社交操作返回无效")
        # 刷新和同步已读没有固定响应模型。只在返回操作时轮询。
        if method != "GET" and (result.get("operationId") or result.get("id") and "state" in result):
            return await receipt(sender, result)
        if mutation and not read_state:
            raise SourceError("invalid_response", "微信未返回操作编号")
        return result

    async def version(resource, field, current=None):
        if args.expected_version is not None:
            return args.expected_version
        value = (current if current is not None else await request("GET", resource)).get(field)
        if not isinstance(value, str) or not value:
            raise AgentError("unavailable", f"微信未返回 {field}，未提交修改")
        return value

    async def image(resource, name):
        content, mime, url = await sender.social_image(account, resource, adapter.config.attachment_max_bytes)
        mime = image_mime(content[:16]) or mime
        if not content or not (mime or "").startswith("image/"):
            raise AgentError("unavailable", "微信未返回有效图片")
        try:
            part = await asyncio.to_thread(save_media, adapter.files_root, channel_id, media_name(name, mime),
                                           mime, content, kind="image")
        except OSError:
            raise AgentError("unavailable", "微信图片保存失败") from None
        return {"attachment": part, **({"url": url} if name == "qr_code" else {})}

    if isinstance(args, Search):
        body = {"query": args.query}
        if args.group_id:
            body["groupId"] = args.group_id
        return await request("POST", "contacts/search", body)
    if isinstance(args, Send):
        body = {"recipientRef": args.recipient_ref, "message": args.message}
        if args.privacy:
            body["privacy"] = args.privacy.model_dump(by_alias=True)
        return await request("POST", "contact-requests", body, mutation=True)

    action = args.action
    if isinstance(args, Contacts):
        if action == "lookup":
            return await request("POST", "contacts/lookup", {"ids": args.contact_ids})
        cid = path_id(args.contact_id)
        resource = f"contacts/{cid}"
        if action == "get":
            return await request("GET", resource)
        if action == "refresh":
            return await request("POST", resource + "/refresh")
        if action == "avatar":
            extra = {}
            if args.refresh_avatar:
                body = {"roomId": args.group_id} if args.group_id else {}
                status = await request("POST", f"avatars/{cid}/refresh", body)
                if "state" in status and status["state"] not in ("succeeded", "completed", "done"):
                    return status
                extra["refresh"] = status
            return {**extra, **await image(f"avatars/{cid}", "avatar")}
        if action == "delete":
            return await request("DELETE", resource, mutation=True)
        settings = {"set_remark": ("remark", args.remark), "set_starred": ("starred", args.starred),
                    "set_blocked": ("blocked", args.blocked), "set_labels": ("labelIds", args.label_ids),
                    "set_privacy": ("privacy", args.privacy.model_dump(by_alias=True, exclude_none=True) if args.privacy else None)}
        field, value = settings[action]
        current = None
        if action == "set_privacy" and len(value) < len(Privacy.model_fields):
            current = await request("GET", resource)
            privacy = current.get("privacy")
            if not isinstance(privacy, dict):
                raise AgentError("unavailable", "微信未返回 privacy，未提交修改")
            try:
                value = Privacy.model_validate({**privacy, **value}).model_dump(by_alias=True)
            except ValidationError as exc:
                raise AgentError("unavailable", f"微信返回的 privacy.{exc.errors()[0]['loc'][0]} 无效") from None
        body = {"expectedVersion": await version(resource, "privacyVersion", current), field: value}
        return await request("PATCH", resource, body, mutation=True)

    if isinstance(args, Labels):
        resource = "contact-labels"
        if action == "list":
            return await request("GET", resource)
        if action == "refresh":
            return await request("POST", resource + "/refresh")
        if action == "create":
            return await request("POST", resource, {"name": args.name}, mutation=True)
        resource += f"/{args.label_id}"
        if action == "delete":
            return await request("DELETE", resource, mutation=True)
        return await request("PATCH", resource, {"name": args.name}, mutation=True)

    if isinstance(args, Groups):
        if action == "list":
            params = args.model_dump(include={"search", "cursor", "limit"}, exclude_none=True)
            return await request("GET", "groups", params=params)
        if action == "create":
            body = args.model_dump(include={"members", "name"}, exclude_none=True)
            return await request("POST", "groups", body, mutation=True)
        resource = f"groups/{path_id(args.group_id)}"
        if action == "get":
            return await request("GET", resource)
        if action == "member":
            return await request("GET", resource + "/members/" + path_id(args.username))
        if action == "refresh":
            return await request("POST", resource + ("/members/refresh" if args.refresh_members else "/refresh"))
        if action == "qr_code":
            return await image(resource + "/qr-code", "qr_code")
        changes = {"name": args.name, "remark": args.remark, "savedToContacts": args.saved_to_contacts}
        method, suffix, body = {
            "update": ("PATCH", "", {k: v for k, v in changes.items() if v is not None}),
            "add_members": ("POST", "/members", {"members": args.members}),
            "remove_members": ("DELETE", "/members", {"members": args.members}),
            "set_my_name": ("PUT", "/my-name", {"displayName": args.display_name}),
            "set_announcement": ("PUT", "/announcement", {"text": args.text}),
            "clear_announcement": ("DELETE", "/announcement", None),
            "leave": ("POST", "/leave", None),
        }[action]
        return await request(method, resource + suffix, body, mutation=True)

    if isinstance(args, Threads):
        resource = f"conversations/{path_id(args.conversation_id)}"
        if action == "get":
            return await request("GET", resource)
        if action == "mark_read":
            body = {"expectedVersion": await version(resource, "readStateVersion")}
            return await request("POST", resource + "/read-state", body, mutation=True)
        suffix, body = {"pin": ("pin", {"pinned": args.pinned}), "mute": ("notifications", {"muted": args.muted}),
                        "fold": ("fold", {"folded": args.folded})}[action]
        return await request("PUT", resource + "/" + suffix, body, mutation=True)
    raise AgentError("invalid_request", "未知微信操作")
