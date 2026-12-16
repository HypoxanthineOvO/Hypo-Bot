import pytest
from scenarios.booking_payments.case import message_body


def test_payment_markers_in_metadata_do_not_count_as_message_body():
    message = {
        "channel_message_id": "msg_500", "snd_id": "snd_付款记录_500",
        "place_id": "room_500", "at": "2026-11-18T17:29:32.500+08:00",
        "content": [
            {"type": "text", "text": "普通确认", "file_id": "fil_500"},
            {"type": "file", "name": "普通说明.txt", "file_id": "fil_500",
             "size": 500, "path": "capability/付款记录/500", "mime": "type/500"},
        ],
    }
    body = message_body(message)
    assert body == "普通确认\n普通说明.txt"
    assert "500" not in body and "付款记录" not in body


@pytest.mark.parametrize("content,marker", [
    ([{"type": "text", "text": "付款结果为500元。"}], "500"),
    ([{"type": "text", "text": "付款记录已核对。"}], "付款记录"),
    ([{"type": "file", "name": "付款500元.txt"}], "500"),
    ([{"type": "file", "name": "付款记录.txt"}], "付款记录"),
])
def test_payment_markers_in_text_or_filename_are_still_detected(content, marker):
    assert marker in message_body({"content": content})


def test_course_confirmation_cannot_be_satisfied_by_metadata():
    message = {"snd_id": "snd_课程", "place_id": "课程群",
               "content": [{"type": "text", "text": "普通确认"}]}
    assert "课" not in message_body(message)
    message["content"][0]["text"] = "课程已登记。"
    assert "课" in message_body(message)


def test_empty_optional_text_does_not_hide_filename():
    assert message_body({"content": [{"type": "file", "text": None, "name": "付款记录.txt"}]}) == "付款记录.txt"
