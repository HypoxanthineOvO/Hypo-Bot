import pytest
from pydantic import ValidationError
from hypo_agent import schema as s


def raw_fields():
    return dict(dedup_key="sim_qq:v15", occurred_at=s.now(), seen_from="assistant", from_self=False,
                place=s.Place(id="group", kind="group", title="项目群"),
                sender=s.Sender(account="member", display_name="群友"), content=[])


def test_raw_event_defaults_keep_legacy_dump_and_members_can_have_no_content():
    legacy = s.RawEvent(**raw_fields())
    assert legacy.kind == "message" and not legacy.mentions_owner
    assert "kind" not in legacy.model_dump() and "mentions_owner" not in legacy.model_dump()
    joined = s.RawEvent(**raw_fields(), kind="member_joined", mentions_owner=True)
    restored = s.RawEvent.model_validate_json(joined.model_dump_json())
    assert restored.kind == "member_joined" and restored.content == [] and restored.mentions_owner
    event = s.Event(id="evt_join", received_at=s.now(), channel_id="sim_qq", bat_id="bat_join",
                    **joined.model_dump())
    assert event.kind == "member_joined" and event.mentions_owner


def test_adapter_content_is_separate_and_accepts_legacy_send_content():
    legacy = s.SendContent(type="text", text="原来的文字")
    request = s.AdapterSend(snd_id="snd_old", place_id="group", content=[legacy])
    assert request.content[0].model_dump() == legacy.model_dump()
    assert request.topic is None and not s.AdapterCapabilities().reports_members
    expanded = s.AdapterSend(snd_id="snd_file", place_id="group", topic="ideas", content=[
        dict(type="file", file_id="fil_v15", path="sim_qq/report.txt", name="报告.txt", mime="text/plain", size=8)])
    item = s.AdapterSend.model_validate_json(expanded.model_dump_json()).content[0]
    assert type(item) is s.AdapterContent and item.path == "sim_qq/report.txt" and item.name == "报告.txt"
    assert item.mime == "text/plain" and item.size == 8
    with pytest.raises(ValidationError):
        s.SendRequest(id="snd_internal", trace_id="system", from_node="core", kind="file",
            target=s.PlaceTarget(place="console:owner"), content=[item.model_dump()], content_hash="hash")


@pytest.mark.parametrize("path", ["/outside.txt", "../outside.txt", "folder\\outside.txt"])
def test_adapter_attachment_paths_must_stay_relative(path):
    model = getattr(s, "AdapterContent", None)
    assert model is not None
    with pytest.raises(ValidationError):
        model(type="file", file_id="fil_v15", path=path)


def test_origin_delivery_and_protected_drafts_keep_patch_values():
    delivery = s.Delivery(id="dlv_new", trace_id="bat", node_id="nd", events=[], expect="note")
    assert delivery.origin_dlv_id is None
    delivery.origin_dlv_id = "dlv_original"
    assert s.Delivery.model_validate_json(delivery.model_dump_json()).origin_dlv_id == "dlv_original"
    person = s.PersonDraft(is_owner=False, accounts=[])
    assert person.model_dump(exclude_unset=True) == {"is_owner": False, "accounts": []}
    assert s.NodeDraft(kind="manager", base_labels=[]).model_dump(exclude_unset=True) == {
        "kind": "manager", "base_labels": []}
    assert s.PlaceDraft(place_key="sim_qq:direct", peer_person_id=None).model_dump(exclude_unset=True) == {
        "place_key": "sim_qq:direct", "peer_person_id": None}


def test_group_chime_in_defaults_and_explicit_disable_round_trip():
    fields = {"place_key": "sim_qq:project-group", "title": "项目群", "kind": "group"}
    assert s.PlaceCard.model_validate(fields).chime_in is False
    assert s.PlaceDraft(place_key=fields["place_key"]).chime_in is None
    assert s.PlaceDraft(place_key=fields["place_key"], chime_in=False).model_dump(exclude_unset=True) == {
        "place_key": fields["place_key"], "chime_in": False}
