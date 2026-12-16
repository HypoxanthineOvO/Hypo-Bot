"""真实工具调度 → 微信适配器 → 按账号隔离的 HTTP 假服务。"""
import time

import pytest

from adapters.wechat.source import SourceError
from adapters.wechat.tests.fake_hypo_wechat import ACCOUNT_ID, PNG, SEND_TOKEN
from hypo_agent.schema import AgentError
from .test_contact_requests import invoke, new_delivery, wechat

PRIVACY = {"chatsOnly": False, "hideMyPosts": True, "hideTheirPosts": False}
GROUP = "123@chatroom"
CONTACT = "contacts.manage"
LABELS = "contact_labels"
GROUPS = "groups.manage"
THREADS = "threads.manage"


@pytest.fixture
async def social(ctx, wechat):
    adapter, upstream = wechat
    adapter.bindings["wechat"][0].send_poll_interval_s = 0.001
    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda _: [], expect="note", reply_place=None)
    sequence = 0

    async def call(tool, **args):
        nonlocal sequence
        sequence += 1
        if tool == "catalog":
            return (await invoke(ctx, node, delivery, "capability.list", "catalog", {"query": "wechat."}))["capabilities"]
        result = await invoke(ctx, node, delivery, "capability.call", f"social-{sequence}",
                              {"capability_id": "wechat." + tool, "args": args})
        assert result["status"] == "ok"
        return result["data"]
    return call


async def test_discovery_search_send_list_accept(social, wechat):
    _, upstream = wechat
    catalog = {row["id"]: row for row in await social("catalog")}
    for tool in ("contact_requests.list", "contact_requests.accept", "contacts.search", "contact_requests.send",
                 CONTACT, LABELS, GROUPS, THREADS):
        assert catalog["wechat." + tool]["gate"] == "free"
    for action, field in [("list", "search"), ("accept", "privacy")]:
        assert field in catalog["wechat.contact_requests." + action]["input_schema"]["properties"]
    found = await social("contacts.search", query="alice@openim", group_id=GROUP)
    assert found["recipientRef"] == "ref:1" and found["expiresAt"] > time.time()
    assert upstream.social_calls[-1] == ("POST", "contacts/search", {"query": "alice@openim", "groupId": GROUP})
    sent = await social("contact_requests.send", recipient_ref=found["recipientRef"], message="你好", privacy=PRIVACY)
    assert upstream.social_calls[-1] == ("POST", "contact-requests",
                                         {"recipientRef": "ref:1", "message": "你好", "privacy": PRIVACY})
    assert sent["accountId"] == ACCOUNT_ID and sent["state"] == "succeeded" and sent["final"]
    upstream.add_contact_request("wechat", "r1")
    upstream.add_contact_request("wechat", "r2", display_name="李四")
    listed = await social("contact_requests.list", search="李四")
    assert [r["id"] for r in listed["items"]] == ["r2"]
    accepted = await social("contact_requests.accept", request_id="r2", expected_version="1", privacy=PRIVACY)
    assert accepted["operation"]["accountId"] == ACCOUNT_ID and accepted["final"]
    assert upstream.contact_accepts[-1]["privacy"] == PRIVACY


async def test_contacts(social, wechat):
    _, upstream = wechat
    cid = "alice@openim"
    assert (await social(CONTACT, action="get", contact_id=cid))["privacyVersion"] == "p-7"
    live = await social(CONTACT, action="lookup", contact_ids=[cid, "bob"])
    assert [row["id"] for row in live["items"]] == [cid, "bob"]
    assert (await social(CONTACT, action="refresh", contact_id=cid))["final"]
    for action, field, value in [("remark", "remark", None), ("privacy", "privacy", PRIVACY),
                                  ("starred", "starred", True), ("blocked", "blocked", False),
                                  ("labels", "labelIds", [7]), ("labels", "labelIds", [])]:
        result = await social(CONTACT, action="set_" + action, contact_id=cid,
                              **{"label_ids" if action == "labels" else field: value})
        assert result["state"] == "succeeded"
        assert upstream.social_calls[-1] == ("PATCH", "contacts/" + cid, {"expectedVersion": "p-7", field: value})
        assert [r[0] for r in upstream.requests[-3:]] == ["GET", "PATCH", "GET"]
    with pytest.raises(AgentError):
        await social(CONTACT, action="set_remark", contact_id=cid)
    with pytest.raises(AgentError, match="version_conflict"):
        await social(CONTACT, action="set_remark", contact_id=cid, remark="张三", expected_version="old")
    assert upstream.social_calls[-1][2] == {"remark": "张三", "expectedVersion": "old"}
    assert (await social(CONTACT, action="delete", contact_id=cid))["final"]
    assert upstream.social_calls[-1] == ("DELETE", "contacts/" + cid, None)


async def test_shared_files(social, ctx, wechat):
    for tool, args in [(CONTACT, dict(action="avatar", contact_id="alice", refresh_avatar=True, group_id=GROUP)),
                       (GROUPS, dict(action="qr_code", group_id=GROUP))]:
        data = await social(tool, **args)
        ref = ctx.store.files.require(data["file"]["id"])
        assert ref.mime == "image/png" and (ctx.store.path / "files" / ref.path).read_bytes() == PNG
    assert wechat[1].social_calls[-1] == ("POST", "avatars/alice/refresh", {"roomId": GROUP})


async def test_labels(social, wechat):
    assert (await social(LABELS, action="list"))["items"][0]["id"] == 7
    for action, args, method, suffix, body in [
        ("create", {"name": "同事"}, "POST", "", {"name": "同事"}),
        ("rename", {"label_id": 7, "name": "朋友"}, "PATCH", "/7", {"name": "朋友"}),
        ("delete", {"label_id": 7}, "DELETE", "/7", None),
        ("refresh", {}, "POST", "/refresh", None),
    ]:
        assert (await social(LABELS, action=action, **args))["final"]
        assert wechat[1].social_calls[-1] == (method, "contact-labels" + suffix, body)


async def test_groups(social, wechat):
    _, upstream = wechat
    assert (await social(GROUPS, action="list", limit=1))["items"][0]["id"] == GROUP
    assert (await social(GROUPS, action="get", group_id=GROUP))["roomId"] == GROUP
    member = await social(GROUPS, action="member", group_id=GROUP, username="alice")
    assert member["member"]["username"] == "alice"
    people = {"members": ["alice", "bob"]}
    assert (await social(GROUPS, action="create", name="项目组", **people))["final"]
    assert upstream.social_calls[-1] == ("POST", "groups", {**people, "name": "项目组"})
    for action, args, method, suffix, body in [
        ("refresh", {}, "POST", "/refresh", None),
        ("refresh", {"refresh_members": True}, "POST", "/members/refresh", None),
        ("update", {"name": "新群"}, "PATCH", "", {"name": "新群"}),
        ("update", {"remark": ""}, "PATCH", "", {"remark": ""}),
        ("update", {"saved_to_contacts": False}, "PATCH", "", {"savedToContacts": False}),
        ("add_members", people, "POST", "/members", people),
        ("remove_members", people, "DELETE", "/members", people),
        ("set_my_name", {"display_name": "小张"}, "PUT", "/my-name", {"displayName": "小张"}),
        ("set_announcement", {"text": "开会"}, "PUT", "/announcement", {"text": "开会"}),
        ("clear_announcement", {}, "DELETE", "/announcement", None),
        ("leave", {}, "POST", "/leave", None),
    ]:
        result = await social(GROUPS, action=action, group_id=GROUP, **args)
        assert upstream.social_calls[-1] == (method, "groups/" + GROUP + suffix, body)
        assert result["final"] and result["state"] == "succeeded"
        assert upstream.requests[-1][1].endswith("/operations/" + result["operationId"])
        if suffix == "/members":
            assert result["result"] == {"partial": True, "members": [
                {"username": "alice", "state": "succeeded"}, {"username": "bob", "state": "failed"}]}


async def test_threads(social, wechat):
    _, upstream = wechat
    assert (await social(THREADS, action="get", conversation_id=GROUP))["readStateVersion"] == "read-9"
    for action, field, suffix in [("pin", "pinned", "pin"), ("mute", "muted", "notifications"), ("fold", "folded", "fold")]:
        data = await social(THREADS, action=action, conversation_id=GROUP, **{field: False})
        assert data["final"] and data["accountId"] == ACCOUNT_ID
        assert upstream.social_calls[-1] == ("PUT", f"conversations/{GROUP}/{suffix}", {field: False})
    marked = await social(THREADS, action="mark_read", conversation_id=GROUP)
    assert marked["unreadCount"] == 0 and upstream.requests[-2][0] == "GET"
    assert upstream.social_calls[-1] == ("POST", f"conversations/{GROUP}/read-state", {"expectedVersion": "read-9"})
    with pytest.raises(AgentError, match="version_conflict"):
        await social(THREADS, action="mark_read", conversation_id=GROUP, expected_version="old")
    assert upstream.requests[-2][0] == "POST"


async def test_owner_and_permissions(ctx, wechat, social):
    adapter, upstream = wechat
    args = {"action": "leave", "group_id": GROUP}
    with pytest.raises(AgentError):
        await social(GROUPS, channel_id="wechat_owner", **args)
    response = await ctx.http.post("http://adapter/wechat_owner/v1/wechat/social",
        headers={"Authorization": "Bearer core-owner"},
        json={"tool": "wechat.groups.manage", "args": args, "idempotency_key": "key"})
    assert response.status_code == 403
    sender = adapter.senders["wechat"]
    for method, resource in [("POST", "contact-requests"), ("PATCH", "contacts/x"), ("DELETE", "groups/x/members"),
                             ("PUT", "conversations/x/pin"), ("GET", "operations/op_1")]:
        with pytest.raises(AgentError, match="助手号"):
            await sender.social("wechat-local", method, resource)
    assert not upstream.social_calls
    result = await social(GROUPS, **args)
    with pytest.raises(SourceError, match="操作不存在") as exc:
        await adapter.source.operation_status("wechat", result["operationId"])
    assert exc.value.status == 404
    upstream.permissions[SEND_TOKEN].remove("send")
    with pytest.raises(AgentError, match="not_found"):
        await social(GROUPS, **args)
    assert len(upstream.social_calls) == 1


async def test_failed_operation_keeps_details_and_can_be_queried(social, wechat):
    _, upstream = wechat
    upstream.social_outcome = {"state": "failed", "result": {"failureCode": "not_group_owner"}}
    result = await social(GROUPS, action="clear_announcement", group_id=GROUP)
    assert result["final"] and result["state"] == "failed"
    assert result["result"] == upstream.social_outcome["result"]
    status = await social("contact_requests.list", operation_id=result["operationId"])
    assert status["failure_code"] == "not_group_owner" and len(upstream.social_calls) == 1
