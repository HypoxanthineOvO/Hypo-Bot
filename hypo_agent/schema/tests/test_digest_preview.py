from hypo_agent.schema import DigestItem, DigestPreviewItem, DigestResponse, now


def test_digest_preview_accepts_existing_items_and_optional_trace():
    item = DigestItem(snd_id="snd_test", topic="想法", text="保存了一条想法",
                      from_node="nd_test", created_at=now())
    response = DigestResponse(items=[item], text=item.text)
    assert isinstance(response.items[0], DigestPreviewItem)
    assert response.items[0].trace_id is None
    linked = DigestPreviewItem(**item.model_dump(), trace_id="bat_test")
    assert DigestResponse(items=[linked], text=item.text).model_dump()["items"][0]["trace_id"] == "bat_test"
    assert "trace_id" not in DigestItem.model_fields
    assert "trace_id" not in item.model_dump()
