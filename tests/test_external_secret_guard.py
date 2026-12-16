"""测试对外硬凭据拦截、可分享 API Key 请示与本人专属群豁免。"""
import pytest

from hypo_agent.gate.secrets import detect_secrets, redact_secrets
from hypo_agent.schema import FileRef, PlaceTarget, SendContent, SendRequest


def test_secret_detector_catches_passwords_and_private_keys_but_allows_shareable_api_keys():
    assert detect_secrets("请排查一下 CPA 密钥配置有没有过期，日志显示 429 限流") == []
    assert detect_secrets("登录失败，可能是密码错了，建议检查一下") == []

    # 给他人开通/分配的 API Key 默认不作一刀切拦截；传 include_shareable_keys=True 时仍可检测
    assert detect_secrets("临时测试 sk-proj-abcdef1234567890") == []
    assert "api_token_prefix" in detect_secrets("临时测试 sk-proj-abcdef1234567890", include_shareable_keys=True)
    assert "bearer_header" in detect_secrets("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdef", include_shareable_keys=True)

    # 本人密码、私钥、数据库连接串始终命中硬凭据拦截
    assert "assigned_password_zh" in detect_secrets("账单解压密码：MyZipPass2026!")
    assert "assigned_password_en" in detect_secrets("password=SuperSecretPass999")
    assert "db_uri_credentials" in detect_secrets("postgres://admin:secretpass@127.0.0.1:5432/app")
    pem = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmU=\n-----END OPENSSH PRIVATE KEY-----"
    assert "pem_private_key" in detect_secrets(pem)
    cleaned_pem = redact_secrets(pem)
    assert "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU=" not in cleaned_pem
    assert "[已隐藏密钥]" in cleaned_pem

    cleaned = redact_secrets("解压密码：MyZipPass2026! 以及 sk-proj-abcdef1234567890")
    assert "MyZipPass2026!" not in cleaned
    assert "sk-proj-abcdef1234567890" not in cleaned
    assert "[已隐藏密钥]" in cleaned


@pytest.mark.asyncio
async def test_gate_blocks_external_passwords_asks_to_share_keys_and_exempts_owner_group(ctx, tmp_path):
    director = ctx.nodes.director()
    ctx.config.current.gate.enforce_label_levels = False
    ctx.config.current.gate.block_external_secrets = True
    ctx.config.current.gate.owner_private_places = ["wechat:owner_private_group"]
    ctx.config.current.gate.dry_run = True

    # 1. 发到本人专属小号群，带解压密码允许直接通过
    owner_req = SendRequest(
        id="snd_owner_grp_1",
        trace_id="bat_sec_1",
        dlv_id="dlv_sec_1",
        from_node=director.id,
        kind="say",
        target=PlaceTarget(place="wechat:owner_private_group"),
        content=[SendContent(type="text", text="账单已收到，解压密码：MyZipPass2026!")],
        content_hash="h1",
    )
    saved_owner = await ctx.gate.submit(owner_req)
    assert saved_owner.verdict is not None
    assert saved_owner.verdict.decision == "allow"

    # 2. 外发新开通的共享 API Key 要先请示。
    share_key_req = SendRequest(
        id="snd_ext_share_key_1",
        trace_id="bat_sec_share",
        dlv_id="dlv_sec_share",
        from_node=director.id,
        kind="say",
        target=PlaceTarget(place="wechat:wxid_junior_001"),
        content=[SendContent(type="text", text="新给你建的共享 key：sk-proj-1234567890abcdef")],
        content_hash="h_share",
    )
    saved_share = await ctx.gate.submit(share_key_req)
    assert saved_share.verdict is not None
    assert saved_share.verdict.decision == "ask_owner" and saved_share.status == "waiting_ask"
    await ctx.gate.answer(saved_share.verdict.ask_id, "同意", None, "console")
    assert ctx.store.sends.require(share_key_req.id).status == "dry_run"

    # 3. 发给外部联系人携带本人密码，触发硬凭据拦截
    ext_req = SendRequest(
        id="snd_ext_secret_1",
        trace_id="bat_sec_2",
        dlv_id="dlv_sec_2",
        from_node=director.id,
        kind="say",
        target=PlaceTarget(place="wechat:wxid_junior_001"),
        content=[SendContent(type="text", text="登录密码：MyMasterPass2026!")],
        content_hash="h2",
    )
    saved_ext = await ctx.gate.submit(ext_req)
    assert saved_ext.verdict is not None
    assert saved_ext.verdict.decision == "block"
    assert "疑似密码或私密凭据" in saved_ext.verdict.reason
    assert saved_ext.status == "blocked"

    # 4. 附件中包含本人密码同样触发硬凭据拦截
    rel_dir = ctx.store.path / "files" / "reports"
    rel_dir.mkdir(parents=True, exist_ok=True)
    md = rel_dir / "leak.md"
    md_text = "# CPA Report\n\npassword=SuperSecretPassword999\n"
    md.write_text(md_text, encoding="utf-8")
    ctx.store.files.put(
        FileRef(id="fil_leak", name="leak.md", mime="text/markdown", path="reports/leak.md", size=len(md_text), origin="report")
    )
    ext_file_req = SendRequest(
        id="snd_ext_file_1",
        trace_id="bat_sec_3",
        dlv_id="dlv_sec_3",
        from_node=director.id,
        kind="file",
        target=PlaceTarget(place="wechat:wxid_junior_001"),
        content=[SendContent(type="file", file_id="fil_leak")],
        content_hash="h3",
    )
    saved_file = await ctx.gate.submit(ext_file_req)
    assert saved_file.verdict is not None
    assert saved_file.verdict.decision == "block"


async def test_finish_ask_rechecks_hard_credentials_before_dispatch(ctx):
    from hypo_agent.schema import Answer, GateVerdict

    ctx.config.current.gate.block_external_secrets = True
    ctx.config.current.gate.dry_run = True
    request = SendRequest(
        id="snd_secret_ask_fixture", trace_id="system", from_node="core", kind="say",
        target=PlaceTarget(place="sim_wechat:test-peer"), content_hash="secret-ask-fixture",
        content=[SendContent(type="text", text="password=" + "FixturePassword864123!")],
        verdict=GateVerdict(decision="ask_owner", reason="等待本人确认发送"),
    )
    ctx.store.sends.put(request)
    ask = await ctx.gate.ask_for_send(request)
    ask.answer = Answer(choice="同意", via="console")
    await ctx.gate.finish_ask(ask)
    result = ctx.store.sends.require(request.id)
    assert result.status == "blocked" and result.verdict.decision == "block"
    assert "assigned_password_en" in result.verdict.reason
