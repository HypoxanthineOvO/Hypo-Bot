import httpx

from .conftest import ACCESS, SECRET, TOKEN, send_body, text_part


async def test_http_auth_health_detail_capabilities_and_error_redaction(application, group_message, caplog):
    def handler(request):
        return httpx.Response(403, json={"message": f"user={SECRET}, header={ACCESS}"})

    async with application(handler) as (api, adapter, _):
        for path in ("/health", "/health/detail", "/capabilities", "/send/snd-1"):
            response = await api.get("/qq/v1" + path, headers={"Authorization": "Bearer wrong"})
            assert response.status_code == 401
            assert TOKEN not in response.text
        assert (await api.post("/qq/v1/send", json=send_body(text_part("hi")),
                              headers={"Authorization": ""})).status_code == 401
        assert (await api.get("/qq/v1/send/unseen")).json() == {"state": "not_seen", "channel_message_id": None}
        assert (await api.get("/qq/v1/capabilities")).json() == {
            "can_send": True, "can_send_file": True, "can_send_voice": True, "read_only": False,
            "max_text_len": 10000, "supports_topics": False, "reports_members": False,
            "render_markdown_plain": False, "adapter_kind": "qqbot", "supports_refetch": False,
        }
        assert (await api.get("/qq/v1/health")).json() == {
            "ok": False, "last_received_at": None, "last_sent_at": None,
        }
        adapter.gateway.ready = True
        await adapter.dispatch("GROUP_AT_MESSAGE_CREATE", group_message)
        failure = await api.post("/qq/v1/send", json=send_body(text_part("hi")))
        assert failure.status_code == 403
        assert failure.json()["retryable"] is False
        detail = await api.get("/qq/v1/health/detail")
        assert detail.json()["ok"] and detail.json()["pending_events"] == 1
        assert detail.json()["last_received_at"] is not None
        assert detail.json()["last_sent_at"] is None
        for value in (ACCESS, SECRET, TOKEN):
            assert value not in detail.text + failure.text + caplog.text


async def test_disabled_channel_requires_no_credentials_and_exposes_disabled_health(application, monkeypatch):
    monkeypatch.delenv("QQ_APP_ID")
    monkeypatch.delenv("QQ_CLIENT_SECRET")
    async with application(enabled=False) as (api, adapter, _):
        assert adapter.client is None
        assert (await api.get("/qq/v1/health")).json()["ok"] is False
        assert (await api.get("/qq/v1/capabilities")).json()["can_send"] is False
        assert (await api.post("/qq/v1/send", json=send_body(text_part("hi")))).status_code == 403


async def test_account_group_user_status_and_local_removal(application):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        data = {
            "/users/@me": {"id": "bot", "username": "helper"},
            "/v2/groups/group-a/bot_state": {"allow_push": False, "receive_mode": "only_mention"},
            "/v2/groups/group-a/info": {"group_name": "group"},
            "/v2/users/user-a/info": {"nickname": "Alice"},
        }[request.url.path]
        return httpx.Response(200, json={**data, "access_token": ACCESS})

    async with application(handler) as (api, adapter, _):
        for path in ("status", "groups/group-a/status", "users/user-a/info", "send/x/detail"):
            assert (await api.get("/qq/v1/" + path, headers={"Authorization": ""})).status_code == 401
        assert (await api.delete("/qq/v1/send/x", headers={"Authorization": ""})).status_code == 401
        assert (await api.delete("/qq/v1/send/x")).status_code == 404
        assert (await api.get("/qq/v1/groups/group-b/status")).status_code == 403
        assert (await api.get("/qq/v1/users/user-b/info")).status_code == 403
        assert not calls
        adapter.gateway.ready = True
        account = await api.get("/qq/v1/status")
        group = await api.get("/qq/v1/groups/group-a/status")
        user = await api.get("/qq/v1/users/user-a/info")
        assert account.json()["account"]["id"] == "bot"
        assert group.json()["receive_mode"] == "only_mention" and group.json()["gateway_ready"]
        assert group.json()["allow_push"] is False and group.json()["group_name"] == "group"
        assert user.json() == {"nickname": "Alice"}
        assert ACCESS not in account.text + group.text + user.text
        await adapter.dispatch("GROUP_DEL_ROBOT", {"group_openid": "group-a"})
        assert (await api.get("/qq/v1/groups/group-a/status")).json()["joined"] is False
        assert len(calls) == 4


async def test_recall_own_parts_individually_within_two_minutes_across_restart(application):
    deletes = []
    sent = []

    def handler(request):
        if request.method == "DELETE":
            deletes.append(request.url.path)
            return httpx.Response(403 if request.url.path.endswith("/2") else 204)
        sent.append(request.url.path)
        return httpx.Response(200, json={"id": str(len(sent)), "ext_info": {"ref_idx": f"ref-{len(sent)}"}})

    async with application(handler) as (api, adapter, _):
        adapter.clock = lambda: 1000
        assert (await api.post("/qq/v1/send", json=send_body(text_part("a"), text_part("b")))).is_success
        adapter.clock = lambda: 1010
        direct = send_body(text_part("c"), place="user-a", snd_id="d")
        assert (await api.post("/qq/v1/send", json=direct)).is_success
    async with application(handler) as (api, adapter, _):
        adapter.clock = lambda: 1119
        parts = (await api.delete("/qq/v1/send/snd-1")).json()["parts"]
        assert [p["result"] for p in parts] == ["recalled", "forbidden"]
        detail = (await api.get("/qq/v1/send/snd-1/detail")).json()
        assert detail["confirmed_parts"] == detail["total_parts"] == 2
        assert [p["ref_idx"] for p in detail["parts"]] == ["ref-1", "ref-2"]
        adapter.clock = lambda: 1120
        parts = (await api.delete("/qq/v1/send/snd-1")).json()["parts"]
        assert [p["result"] for p in parts] == ["recalled", "expired"]
        assert (await api.delete("/qq/v1/send/d")).json()["parts"][0]["result"] == "recalled"
    assert deletes == ["/v2/groups/group-a/messages/1", "/v2/groups/group-a/messages/2",
                       "/v2/users/user-a/messages/3"]
