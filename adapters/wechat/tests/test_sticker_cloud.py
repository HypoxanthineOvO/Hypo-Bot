import httpx
import pytest

from hypo_agent.schema import AgentError
from ..config import ChannelBinding
from ..stickers import reference, wait_job
from ..source import HypoWechatSender, SourceError
from .fake_hypo_wechat import FakeState, make_app, SEND_TOKEN, TOKEN


async def test_collection_token_boundaries_and_compare_and_swap():
    state = FakeState()
    sid = "a" * 32
    state.saved = [{"id": sid, "original": None}]
    transport = httpx.ASGITransport(app=make_app(state))
    sender = HypoWechatSender("http://fake", SEND_TOKEN, transport=transport)
    reader = HypoWechatSender("http://fake", TOKEN, transport=transport)
    try:
        with pytest.raises(AgentError):
            await sender.sticker_sync("wechat-local", "blocked")
        with pytest.raises(AgentError):
            await sender.sticker_job("wechat-local", "sticker-1")
        with pytest.raises(SourceError) as denied:
            await reader.sticker_sync("wechat", "bad")
        assert denied.value.status == 404
        job = await sender.sticker_sync("wechat", "sync")
        with pytest.raises(SourceError) as denied:
            await reader.sticker_job("wechat", job["id"])
        assert denied.value.status == 404
        assert (await sender.sticker_job("wechat", job["id"]))["state"] == "succeeded"
        revision = state.revision
        state.collection_version += 1
        with pytest.raises(SourceError) as stale:
            await sender.sticker_saved_delete("wechat", sid, revision, "stale")
        assert stale.value.status == 412 and state.saved == [{"id": sid, "original": None}]
        state.permissions[SEND_TOKEN] = {"send"}
        with pytest.raises(SourceError) as denied:
            await sender.sticker_download("wechat", "download", {"stickerId": sid})
        assert denied.value.status == 404
    finally:
        await sender.aclose()
        await reader.aclose()


@pytest.mark.parametrize("reason", ["capacity_exceeded", {"code": "capacity_exceeded"}])
async def test_job_reason_precedes_legacy_error(reason, caplog):
    binding = ChannelBinding(channel_id="wechat", account="wechat")
    job = {"id": "sticker-1", "kind": "custom_sticker_add", "accountId": "account-15245317434815170847",
           "state": "failed", "reason": reason, "error": {"code": "legacy_failure"}}
    with pytest.raises(SourceError) as failed:
        await wait_job(None, binding, job)
    assert failed.value.code == "capacity_exceeded"
    assert failed.value.details == {"reason": reason, "error": job["error"]}
    assert "capacity_exceeded" in caplog.text


@pytest.mark.parametrize("pack", [None, "pack1"])
def test_md5_id_with_original_sha256(pack):
    item = {"id": "a" * 32, "original": {"id": "asset", "sha256": "b" * 64}}
    ref = reference(item, pack=pack)
    assert (ref.md5, ref.sha256, ref.pack_id) == (item["id"], item["original"]["sha256"], pack)
