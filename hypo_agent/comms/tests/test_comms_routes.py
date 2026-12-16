import asyncio

import httpx
import pytest

from hypo_agent.core import create_app

GROUP = "sim_qq:project-group"
PREFIX = "/v1/comms"


@pytest.fixture
async def api(demo_config, tmp_path, adapter_mock):
    app = create_app(demo_config, tmp_path / "api")
    ctx = app.state.ctx
    await ctx.http.aclose()
    ctx.http = adapter_mock.client()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://core.test",
            headers={"Authorization": "Bearer " + ctx.config.current.runtime.console_token}) as client:
        try:
            yield app, client
        finally:
            await ctx.comms.stop()
            await ctx.close_http()
            ctx.store.close()


def inquiry_request(**extras):
    return {"to": GROUP, "text": "是否确认？", "caller": {"harness": "agy", "session_id": "agy-123"}, **extras}


async def test_all_routes_require_auth(api):
    _, client = api
    client.headers.clear()
    item = PREFIX + "/inquiries/inq_missing"
    for method, path in [("POST", "/ask"), ("GET", "/inquiries"), ("GET", item.removeprefix(PREFIX)),
                         ("GET", "/inquiries/inq_missing/wait"), ("PATCH", "/inquiries/inq_missing"),
                         ("POST", "/inquiries/inq_missing/cancel"), ("POST", "/inquiries/inq_missing/answer"),
                         ("POST", "/direct_send_notice")]:
        response = await client.request(method, PREFIX + path, json={})
        assert response.status_code == 401 and response.json()["code"] == "unauthorized"


async def test_http_inquiry_lifecycle_and_direct_notice(api, adapter_mock):
    app, client = api
    payload = inquiry_request(idempotency_key="replay")
    first = await client.post(PREFIX + "/ask", json=payload)
    assert first.status_code == 200, first.text
    created = first.json()["inquiry"]
    assert app.state.comms.get(created["id"]).id == created["id"]
    again = await client.post(PREFIX + "/ask", json=payload)
    assert again.json()["duplicate"] and len(adapter_mock.sent) == 1
    item = PREFIX + "/inquiries/" + created["id"]
    assert (await client.get(item)).json()["status"] == "waiting_reply"
    assert (await client.patch(item, json={"context": "补充说明"})).json()["context"] == "补充说明"
    listing = await client.get(PREFIX + "/inquiries", params={
        "status": "waiting_reply", "session_id": "agy-123", "place_key": GROUP, "limit": 1,
    })
    assert listing.json()["total"] == 1 and listing.json()["inquiries"][0]["id"] == created["id"]

    waiter = asyncio.create_task(client.get(item + "/wait", params={"timeout_s": 1}))
    await asyncio.sleep(0)
    answer = await client.post(item + "/answer", json={"answer_text": "同意", "via": "console"})
    assert answer.json()["answer_text"] == "同意"
    claimed = (await waiter).json()
    assert claimed["status"] == "answered" and claimed["delivered_to_caller"]
    assert (await client.patch(item, json={"text": "追加"})).status_code == 409
    assert (await client.get(item + "/wait", params={"timeout_s": 301})).status_code == 400

    second = (await client.post(PREFIX + "/ask", json=inquiry_request())).json()["inquiry"]
    cancel = await client.post(PREFIX + f"/inquiries/{second['id']}/cancel", json={"reason": "已有结果"})
    assert cancel.json()["status"] == "cancelled"
    assert (await client.get(PREFIX + "/inquiries/inq_missing")).status_code == 404
    assert (await client.post(PREFIX + "/ask", json=inquiry_request(to="查无此人"))).status_code == 404
    assert (await client.post(PREFIX + "/ask", json=inquiry_request(mode="choose", options=[]))).status_code == 400

    outgoing = {**inquiry_request(), "reason": "应急通知", "message_id": "already-sent"}
    direct = await client.post(PREFIX + "/direct_send_notice", json=outgoing)
    assert direct.json()["resolved_place_key"] == GROUP and len(adapter_mock.sent) == 2


@pytest.mark.parametrize("url", ["https://example.com/callback", "http://169.254.169.254/meta",
                                 "http://127.0.0.1/?token=fixture", "http://user:pass@127.0.0.1/callback"])
async def test_webhook_rejects_external_and_credential_urls(api, url):
    _, client = api
    response = await client.post(PREFIX + "/ask", json=inquiry_request(
        return_to={"kind": "webhook", "webhook_url": url}))
    assert response.status_code == 400 and url not in response.text


async def test_disconnected_http_waiter_does_not_claim(api):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    app, client = api
    service = app.state.comms
    service.wait_claim_grace_s = .01
    notify = app.state.ctx.gate.notify_owner = AsyncMock(return_value=SimpleNamespace(status="sent"))
    inquiry = (await client.post(PREFIX + "/ask", json=inquiry_request())).json()["inquiry"]
    inquiry_id = inquiry["id"]
    path = f"{PREFIX}/inquiries/{inquiry_id}/wait"
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"timeout_s=5",
        "headers": [(b"authorization", client.headers["Authorization"].encode())],
    }
    incoming = asyncio.Queue()
    incoming.put_nowait({"type": "http.request", "body": b"", "more_body": False})

    async def send(_message):
        pass

    connection = asyncio.create_task(app(scope, incoming.get, send))
    async with asyncio.timeout(1):
        while inquiry_id not in service.waiters:
            await asyncio.sleep(0)
    incoming.put_nowait({"type": "http.disconnect"})
    await asyncio.wait_for(connection, 1)
    assert inquiry_id not in service.waiters
    await service.settle_answer(inquiry_id, answer_text="答复仍需交付", via="sim_qq")
    await asyncio.wait_for(service.tasks[inquiry_id, "return"], 1)
    assert service.get(inquiry_id).fallback_notified
    assert not service.get(inquiry_id).delivered_to_caller
    notify.assert_awaited_once()


async def test_memory_search_and_read_enforce_privacy_and_return_all_allowed_kinds(api):
    from datetime import timedelta
    from hypo_agent.issues.service import IssueService
    from hypo_agent.knowledge import put as put_knowledge
    from hypo_agent.core.owner_state import OWNER_STATE_KEY
    from hypo_agent.schema import (
        Guide, IssueCreateArgs, KnowledgeEntry, Label, ObjectCard, Quote,
    )

    app, client = api
    ctx = app.state.ctx
    now = ctx.now()

    ctx.store.objects.put(ObjectCard(
        id="obj_public", type="project", title="COURSE102 课程", body="公开课程资料",
        labels=[Label(info_class="project_file")], source_refs=["evt_1"], version=1, updated_at=now,
    ))
    ctx.store.objects.put(ObjectCard(
        id="obj_money", type="note", title="银行流水", body="余额与转账明细",
        labels=[Label(info_class="money")], source_refs=["evt_2"], version=1, updated_at=now,
    ))
    ctx.store.objects.put(ObjectCard(
        id="obj_private", type="note", title="私密记录", body="内部备忘",
        labels=[Label(info_class="private")], source_refs=["evt_3"], version=1, updated_at=now,
    ))
    ctx.store.guides.put(Guide(
        id="gd_public", title="汇报偏好", applies_to="director", body="结论先行 sk-secret-token-1234567890123456",
        confirmed_at=now, version=1,
    ))
    ctx.store.quotes.put(Quote(
        id="qt_old", speaker="主人", text="旧规则：发消息前都要问", event_id="evt_q1", at=now - timedelta(hours=2),
    ))
    ctx.store.quotes.put(Quote(
        id="qt_new", speaker="主人", text="新规则：常用联系人直接回", event_id="evt_q2", at=now - timedelta(hours=1),
    ))
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("archive_correction:next:qt_old", "qt_new"))
    ctx.store.quotes.put(Quote(
        id="qt_money", speaker="主人", text="私密账单口令", event_id="evt_q3", at=now,
    ))
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (
        "archive_quote_labels:qt_money", '[{"info_class": "money"}]',
    ))
    put_knowledge(ctx, KnowledgeEntry(
        id="kn_ok", place_key="sim_qq:group", place_title="科研群", category="progress",
        key="h_ok", title="4090 已恢复上线", status="confirmed", created_at=now, updated_at=now,
    ))
    put_knowledge(ctx, KnowledgeEntry(
        id="kn_bad", place_key="sim_qq:group", place_title="科研群", category="progress",
        key="h_bad", title="已驳回旧消息", status="rejected", created_at=now, updated_at=now,
    ))
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (
        OWNER_STATE_KEY, f'{{"mode": "coding", "focus": "打通多 Agent 总机", "updated_at": "{now.isoformat()}"}}',
    ))
    issue = IssueService(ctx).create(IssueCreateArgs(title="测试问题单", description="验证检索"))

    # Search all kinds -> money, private, superseded quote, rejected knowledge excluded
    resp = await client.get(PREFIX + "/memory/search", params={"limit": 100})
    assert resp.status_code == 200
    items = resp.json()["items"]
    ids_by_kind = {(item["kind"], item["id"]) for item in items}
    assert ("object", "obj_public") in ids_by_kind
    assert ("guide", "gd_public") in ids_by_kind
    assert ("quote", "qt_new") in ids_by_kind
    assert ("knowledge", "kn_ok") in ids_by_kind
    assert ("owner_state", "current") in ids_by_kind
    assert ("issue", issue.id) in ids_by_kind
    assert ("object", "obj_money") not in ids_by_kind
    assert ("object", "obj_private") not in ids_by_kind
    assert ("quote", "qt_old") not in ids_by_kind
    assert ("quote", "qt_money") not in ids_by_kind
    assert ("knowledge", "kn_bad") not in ids_by_kind

    # Direct read on blocked items -> 403
    assert (await client.get(PREFIX + "/memory/object/obj_money")).status_code == 403
    assert (await client.get(PREFIX + "/memory/object/obj_private")).status_code == 403
    assert (await client.get(PREFIX + "/memory/quote/qt_money")).status_code == 403

    # Direct read on allowed guide redacts secret-like strings
    gd = await client.get(PREFIX + "/memory/guide/gd_public")
    assert gd.status_code == 200
    assert "sk-secret-token" not in gd.json()["data"]["body"]

    # Invalid kind -> 400
    assert (await client.get(PREFIX + "/memory/search", params={"kinds": "invalid_kind"})).status_code == 400
    assert (await client.get(PREFIX + "/memory/unknown/id1")).status_code == 400


async def test_memory_filters_temporal_records_and_redacts_lifecycle_links_before_matching(api):
    from datetime import timedelta

    from hypo_agent.knowledge import put as put_knowledge
    from hypo_agent.schema import KnowledgeEntry, Label, ObjectCard, Quote

    app, client = api
    ctx = app.state.ctx
    now = ctx.now()
    old = now - timedelta(days=40)
    fresh = now - timedelta(hours=1)

    def object_card(identifier, label="chitchat", **lifecycle):
        ctx.store.objects.put(ObjectCard(id=identifier, type="project", title="时效资料", body="主机状态",
            version=1, updated_at=now, source_refs=["evt_source"], labels=[Label(info_class=label)], **lifecycle))

    object_card("obj_hidden_successor", "private")
    object_card("obj_superseded", as_of=fresh, superseded_by="obj_hidden_successor")
    object_card("obj_expired", temporal_kind="ephemeral_state", as_of=fresh, expires_at=now)
    object_card("obj_aged", temporal_kind="status_snapshot", as_of=old)
    object_card("obj_current", temporal_kind="ephemeral_state", as_of=fresh)

    ctx.store.quotes.put(Quote(id="qt_private_predecessor", speaker="主人", text="时效资料", at=old,
                              event_id="evt_private"))
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (
        "archive_quote_labels:qt_private_predecessor", '[{"info_class": "private"}]'))
    ctx.store.quotes.put(Quote(id="qt_current", speaker="主人", text="时效资料", at=fresh, event_id="evt_current"))
    ctx.store.db.executemany("INSERT INTO meta VALUES(?,?)", [
        ("archive_correction:next:qt_private_predecessor", "qt_current"),
        ("archive_correction:previous:qt_current", "qt_private_predecessor"),
    ])
    ctx.store.quotes.put(Quote(id="qt_aged", speaker="主人", text="时效资料", at=old,
                              event_id="evt_aged", temporal_kind="ephemeral_state"))
    put_knowledge(ctx, KnowledgeEntry(id="kn_aged", title="时效资料", place_key=GROUP, category="incident",
        key="aged", created_at=now, updated_at=now, as_of=old))
    put_knowledge(ctx, KnowledgeEntry(id="kn_current", title="时效资料", place_key=GROUP, category="incident",
        key="current", created_at=now, updated_at=now, as_of=fresh))

    async def search(text):
        response = await client.get(PREFIX + "/memory/search", params={
            "q": text, "kinds": "object,quote,knowledge"})
        assert response.status_code == 200
        return {item["id"] for item in response.json()["items"]}

    assert await search("时效资料") == {"obj_current", "qt_current", "kn_current"}
    assert not await search("obj_hidden_successor")
    assert not await search("qt_private_predecessor")
    for kind, identifier, reason in (("object", "obj_superseded", "superseded"), ("object", "obj_expired", "expired"),
                                      ("object", "obj_aged", "aged"), ("quote", "qt_aged", "aged"),
                                      ("knowledge", "kn_aged", "aged")):
        response = await client.get(f"{PREFIX}/memory/{kind}/{identifier}")
        assert response.status_code == 200 and response.json()["data"]["freshness"]["reason"] == reason
        assert "obj_hidden_successor" not in response.text
    current_quote = await client.get(f"{PREFIX}/memory/quote/qt_current")
    assert current_quote.status_code == 200 and "qt_private_predecessor" not in current_quote.text
