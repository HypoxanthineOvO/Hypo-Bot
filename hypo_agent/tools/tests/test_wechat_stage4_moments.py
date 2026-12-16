"""工具调度、共享附件、微信适配器与本地 HTTP 服务联测。"""
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from adapters.wechat.source import SourceError
from adapters.wechat.tests.fake_hypo_wechat import ACCOUNT_ID, PNG, SEND_TOKEN
from hypo_agent.schema import AgentError
from .test_contact_requests import wechat
from .test_wechat_stage3 import CONTACT, GROUP, GROUPS, THREADS, social

LIST = "moments.list"
INTERACT = "moments.interact"
POST = "moments.post"


async def test_catalog_feed_detail_article_and_media(ctx, wechat, social):
    _, upstream = wechat
    catalog = {c["id"]: c for c in await social("catalog")}
    assert {k for k in catalog if k.startswith("wechat.moments.")} == {"wechat." + k for k in (LIST, INTERACT, POST)}
    for tool in (LIST, INTERACT, POST, "article"):
        cap = catalog["wechat." + tool]
        assert cap["gate"] == "free"
        assert {"moment_id", "channel_id"} <= cap["input_schema"]["properties"].keys()
    feed = await social(LIST, action="feed", author="alice", before="102", limit=1, refresh=False)
    assert parse_qs(upstream.requests[-1][2]) == {"author": ["alice"], "before": ["102"], "limit": ["1"], "refresh": ["false"]}
    mid = feed["items"][0]["id"]
    assert feed["next"] is feed["notice"] is None
    detail = await social(LIST, action="detail", moment_id=mid, refresh=True)
    assert detail["kind"] == "article" and upstream.requests[-1][2] == "refresh=true"
    article = await social("article", moment_id=mid, channel_id="wechat")
    assert article["markdown"] == "# 正文" and article["account_name"] == "公众号"
    with pytest.raises(AgentError, match="moment_media_full_not_offered"):
        await social(LIST, action="media", moment_id=mid)
    media = await social(LIST, action="media", moment_id=mid, media_index=0, variant="thumb")
    ref = ctx.store.files.require(media["file"]["id"])
    assert ref.mime == "image/png" and (ctx.store.path / "files" / ref.path).read_bytes() == PNG
    assert upstream.requests[-1][2] == "variant=thumb"


async def test_interactions_and_notices(social, wechat):
    adapter, upstream = wechat
    mid = "101"
    assert (await social(INTERACT, action="like", moment_id=mid))["likedByMe"]
    assert not (await social(INTERACT, action="unlike", moment_id=mid))["likes"]
    for target in ("1", {"id": "1", "user": "alice"}, None):
        data = await social(INTERACT, action="comment", moment_id=mid, reply_to=target, text="收到")
        assert data["accountId"] == ACCOUNT_ID and data["kind"] == "moment_comment"
        assert data["state"] == "succeeded" and data["final"]
        assert upstream.requests[-1][1].endswith("/operations/" + data["id"])
        assert upstream.moment_comments[-1] == ({"text": "收到", "replyTo": "1"} if target else {"text": "收到"})
        with pytest.raises(SourceError, match="操作不存在"):
            await adapter.source.operation_status("wechat", data["id"])
        result = await social(INTERACT, action="delete_comment", moment_id=mid, comment_id=data["result"]["commentId"])
        assert [c["user"] for c in result["comments"]] == ["alice"]
    notices = await social(INTERACT, action="notices", before="10", limit=1, unread=True)
    assert notices["items"][0]["unread"] and notices["next"] is None
    assert parse_qs(upstream.requests[-1][2]) == {"before": ["10"], "limit": ["1"], "unread": ["true"]}
    marked = await social(INTERACT, action="mark_notices_read")
    assert marked["updated"] == 1 and marked["remoteSync"] == "accepted"
    assert not (await social(INTERACT, action="notices", unread=True))["items"]


async def test_publish_and_delete(social, wechat):
    _, upstream = wechat
    visibility = {"kind": "visible_to", "users": ["alice"], "labelIds": [7]}
    data = await social(POST, action="publish", text="你好", visibility=visibility, mentions=["alice"])
    assert upstream.moment_posts[-1] == {"content": {"kind": "text", "text": "你好"},
                                         "mentions": ["alice"], "visibility": visibility}
    assert data["accountId"] == ACCOUNT_ID and data["kind"] == "moment_post"
    assert data["final"] and data["result"]["phase"] == "done"
    assert upstream.requests[-1][1].endswith("/operations/" + data["id"])
    mid = data["result"]["momentId"]
    assert (await social(POST, action="delete", moment_id=mid))["id"] == mid
    assert (await social(LIST, action="detail", moment_id=mid))["deleted"]
    with pytest.raises(AgentError, match="forbidden"):
        await social(POST, action="delete", moment_id="101")


@pytest.mark.parametrize("share", [
    {"kind": "link", "title": "网页", "url": "https://example.org"},
    {"kind": "article", "title": "文章", "url": "https://mp.weixin.qq.com/s/test", "accountName": "公众号"},
    {"kind": "channels_video", "objectId": "1", "objectNonceId": "2", "media": [{"mediaType": 4}]},
    {"kind": "channels_live", "liveId": "1", "username": "a@finder", "objectId": "2", "nonceId": "3"},
])
async def test_share(social, wechat, share):
    data = await social(POST, action="publish", kind="share", share=share, text="分享")
    assert data["state"] == "succeeded"
    assert wechat[1].moment_posts[-1]["content"] == {**share, "text": "分享"}


async def test_media_publish(social, wechat, tmp_path):
    _, upstream = wechat
    media = await social(LIST, action="media", moment_id="101", variant="thumb")
    image = await social(POST, action="publish", kind="images", file_ids=[media["file"]["id"]])
    assert image["result"]["uploaded"] == 1
    assert Path(upstream.moment_posts[-1]["content"]["paths"][0]).read_bytes() == PNG
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"ftypmp42")
    video = await social(POST, action="publish", kind="video", file_paths=[str(path)], text="视频")
    content = upstream.moment_posts[-1]["content"]
    assert "paths" not in content and Path(content["path"]).read_bytes() == path.read_bytes()
    full = await social(LIST, action="media", moment_id=video["result"]["momentId"])
    assert full["file"]["mime"] == "video/mp4"
    with pytest.raises(AgentError, match="file_paths"):
        await social(POST, action="publish", kind="video", file_paths=[str(path)], file_ids=["f"])
    with pytest.raises(AgentError, match="1 个视频"):
        await social(POST, action="publish", kind="video", file_paths=[str(path)] * 2)


async def test_video_rejects_plural_paths(wechat, tmp_path):
    adapter, upstream = wechat
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"ftypmp42")
    with pytest.raises(SourceError) as exc:
        await adapter.senders["wechat"].social("wechat", "POST", "moments", key="invalid-video",
                                               body={"content": {"kind": "video", "paths": [str(path)]}})
    assert exc.value.status == 422 and not upstream.operations


async def test_owner_and_sender_permissions(ctx, social, wechat):
    adapter, upstream = wechat
    for method, resource in [("POST", "moments"), ("DELETE", "moments/101"), ("PUT", "moments/101/like"),
                             ("DELETE", "moments/101/like"), ("POST", "moments/101/comments"),
                             ("DELETE", "moments/101/comments/1"), ("POST", "moment-notices/read")]:
        with pytest.raises(AgentError, match="助手号"):
            await adapter.senders["wechat"].social("wechat-local", method, resource)
    for tool, args in [(POST, {"action": "publish", "text": "测试"}), (INTERACT, {"action": "mark_notices_read"})]:
        with pytest.raises(AgentError):
            await social(tool, channel_id="wechat_owner", **args)
        response = await ctx.http.post("http://adapter/wechat_owner/v1/wechat/social",
            headers={"Authorization": "Bearer core-owner"},
            json={"tool": "wechat." + tool, "args": args, "idempotency_key": "test"})
        assert response.status_code == 403
    upstream.permissions[SEND_TOKEN].remove("send")
    with pytest.raises(AgentError, match="not_found"):
        await social(POST, action="publish", text="测试")
    assert not upstream.moment_posts


@pytest.mark.parametrize("state", ["needs_review", "needs_login"])
async def test_terminal_states_and_real_kind(social, wechat, state):
    _, upstream = wechat
    upstream.social_outcome = {"state": state}
    result = await social(THREADS, action="pin", conversation_id=GROUP, pinned=True)
    assert result["kind"] == "group_mutation" and result["final"] and result["state"] == state
    assert sum("/operations/" in path for _, path, _ in upstream.requests) == 1


async def test_privacy_qr_and_audit(social, wechat, ctx):
    _, upstream = wechat
    await social(CONTACT, action="set_privacy", contact_id="alice", privacy={"hide_their_posts": True})
    assert [r[0] for r in upstream.requests[-3:]] == ["GET", "PATCH", "GET"]
    assert upstream.social_calls[-1][2] == {"expectedVersion": "p-7", "privacy": {
        "chatsOnly": False, "hideMyPosts": True, "hideTheirPosts": True}}
    with pytest.raises(AgentError, match="hide_my_posts"):
        await social(CONTACT, action="set_privacy", contact_id="alice", privacy={"hide_my_posts": 1})
    qr = await social(GROUPS, action="qr_code", group_id=GROUP)
    assert qr["url"] == "https://example.org/group" and qr["file"]["mime"] == "image/png"
    await social(INTERACT, action="like", moment_id="101")
    await social(INTERACT, action="notices")
    await social(POST, action="publish", text="仅测试")
    logs = [e.detail for e in ctx.store.journal.list() if e.summary == "提交微信社交操作"]
    assert sorted(e["action"] for e in logs) == ["like", "publish", "set_privacy"]


async def test_unknown_post_outcome_keeps_receipt_without_resubmission(social, wechat):
    _, upstream = wechat
    upstream.moment_outcome = {"state": "needs_review", "result": {
        "phase": "needs_review", "media": 0, "uploaded": 0, "remoteOutcome": "unknown", "code": "unknown_outcome"}}
    result = await social(POST, action="publish", text="测试")
    assert result["final"] and result["state"] == "needs_review" and result["failure_code"] == "unknown_outcome"
    assert result["result"] == upstream.moment_outcome["result"] and len(upstream.moment_posts) == 1
    status = await social("contact_requests.list", operation_id=result["id"])
    assert status["failure_code"] == "unknown_outcome"


async def test_invalid_fields(social, wechat):
    for tool, args, field in [
        (POST, dict(action="publish", kind="share", share={"kind": "channels_video", "objectId": "1"}), "objectNonceId"),
        (POST, dict(action="publish", text="测试", visibility={"kind": "only_me"}, mentions=["a"]), "mentions"),
        (POST, dict(action="delete"), "moment_id"),
        (INTERACT, dict(action="delete_comment", moment_id="101"), "comment_id"),
        (LIST, dict(action="media", moment_id="101", media_index=-1), "media_index"),
    ]:
        with pytest.raises(AgentError, match=field):
            await social(tool, **args)
    assert not wechat[1].moment_posts
