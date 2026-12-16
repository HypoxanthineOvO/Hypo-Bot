import pytest
from pydantic import ValidationError
from hypo_agent import schema as s
from hypo_agent.config.models import Channel


def test_scores_allow_legacy_but_validate_supplied_distribution():
    assert s.JudgeResult(choice="甲", confidence=.7, model="old").scores == []
    result = s.JudgeResult(choice="甲", confidence=.7, model="new", scores=[{"option":"甲","p":.7},{"option":"乙","p":.3}])
    assert result.scores[1].p == .3
    for scores in ([{"option":"甲","p":.7}], [{"option":"乙","p":1}],
                   [{"option":"甲","p":.5},{"option":"甲","p":.5}]):
        with pytest.raises(ValidationError):
            s.JudgeResult(choice="甲", confidence=.7, model="bad", scores=scores)


def test_all_ten_details_have_unique_discriminators_and_roundtrip():
    entity = {"id":"nd_demo","name":"演示节点"}
    cases = [
        s.JudgeDetail(question_id="matter",question="什么事",inputs={"text":"进展"},options=["项目","其他"],
            scores=[{"option":"项目","p":.8},{"option":"其他","p":.2}],choice="项目",confidence=.8,
            threshold=.7,model="fake",latency_ms=1,impl="fake"),
        s.RouteDetail(checks=[{"name":"归属","value":.8,"threshold":.7,"met":True}],rule_number=1,
            rule_text="场所绑定直达",action="direct",target=entity),
        s.LookupDetail(channel={"id":"qq","name":"QQ"},account_display="来信人",person=None,level=0,
            level_source="unknown",is_owner=False,confirmed_by_owner=False),
        s.BatchDetail(event_count=2,close_reason="window",rhythm={"window_s":1,"max_size":10,
            "max_wait_s":3,"cooldown_s":2,"cooldown_applied":False}),
        s.DeliverDetail(node=entity,dlv_id="dlv",expect="note",status="queued"),
        s.ToolCallDetail(tool_name="archive.read",arguments={"id":"obj"},result={"ok":True},latency_ms=2),
        s.CapabilityDetail(capability={"id":"cap","name":"查状态"},arguments={},result_summary="可用",
            labels=[],transport="fixture",status="ok"),
        s.GateDetail(labels=[],recipient={"kind":"owner"},checks=[],decision="allow",reason="本人"),
        s.SendDetail(channel={"id":"qq"},place={"id":"qq:owner","name":"私聊"},content=[{"type":"text","text":"你好"}],
            adapter_response={"channel_message_id":"remote1"},attempt=1,round=1,status="sent"),
        s.AskDetail(ask_id="ask",code=1,question="同意吗",context={"who":"本人","where":"对话","quote":"改一下","guess":"须确认"},
            options=["同意","拒绝"],urgency="now",expires_at=s.now(),status="open"),
    ]
    assert {detail.kind for detail in cases} == {"judge","route","lookup","batch","deliver","tool_call","capability","gate","send","ask"}
    for detail in cases:
        assert type(detail).model_validate_json(detail.model_dump_json()) == detail


def test_deliver_detail_serializes_backend_provenance():
    fields = dict(node={"id": "nd_demo"}, dlv_id="dlv", expect="note", status="queued")
    legacy = s.DeliverDetail(**fields).model_dump(mode="json")
    assert legacy["impl"] is None and legacy["backend"] is None

    recorded = s.DeliverDetail(**fields, impl="real", backend="live-model").model_dump(mode="json")
    assert recorded["impl"] == "real" and recorded["backend"] == "live-model"


def test_tool_call_detail_serializes_caller_backend_provenance():
    legacy = s.ToolCallDetail(tool_name="archive.read", arguments={}).model_dump(mode="json")
    assert legacy["caller_impl"] is None and legacy["caller_backend"] is None

    recorded = s.ToolCallDetail(
        tool_name="archive.read", arguments={}, caller_impl="fake", caller_backend="demo-script",
    ).model_dump(mode="json")
    assert recorded["caller_impl"] == "fake" and recorded["caller_backend"] == "demo-script"


def test_failures_do_not_need_fabricated_results():
    error = s.Error(code="unavailable", message="没有结果", retryable=True)
    judge = s.JudgeDetail(question_id="missing", error=error)
    assert judge.choice is None and judge.scores == [] and judge.question == ""
    assert s.ToolCallDetail(tool_name="unknown", arguments={}, error=error).result is None
    assert s.CapabilityDetail(capability={"id":"unknown"}, arguments={}, status="failed", error=error).result_summary is None
    assert s.SendDetail(attempt=0, round=1, status="failed", error=error).adapter_response is None
    check = s.CapabilityGateCheck(capability={"id":"restart"}, effect="action", gate="ask", allow_matched=False)
    gate = s.GateDetail(capability_check=check, decision="ask_owner")
    assert gate.recipient is None and gate.checks == []
    assert s.BatchDetail(error=error).rhythm is None


def test_channel_kind_and_module_facets_are_compatible():
    channel = Channel(id="qq",endpoint="http://adapter",token="test",seen_from="assistant",self_account="bot")
    assert channel.kind == "real"
    channel.kind = "simulated"
    assert s.FacetsResponse(categories=[],nodes=[],persons=[],outcomes=[]).modules == []
