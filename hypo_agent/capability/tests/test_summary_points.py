import pytest
from hypo_agent.capability.summaries import result_summary


@pytest.mark.parametrize("capability_id,value,expected", [
    ("booking.lessons.list", {"lessons": [{"id": "one"}, {"id": "two"}]}, "2 节课"),
    ("payments.records.query", {"payments": [{"amount": 500}, {"amount": 500}, {"amount": 500}]},
     "3 笔付款，合计 1500"),
    ("payments.records.query", {"payments": [{"amount": 0.1}, {"amount": 0.2}]},
     "2 笔付款，合计 0.3"),
    ("payments.records.query", {"payments": [{"amount": 500, "currency": "CNY"},
        {"amount": 500, "currency": "USD"}]}, "2 笔付款（涉及多种币种）"),
    ("project.sessions.recent", {"stage": "3090Ti 校准", "status": "等 A100",
        "at": "2026-11-17T18:00:00+08:00"}, "阶段：3090Ti 校准；状态：等 A100；更新于 11 月 17 日 18:00"),
    ("project.files.get", {"files": [{"name": "项目说明.txt"}]}, "1 个附件：项目说明.txt"),
    ("booking.lessons.create", {"created": True}, "已登记 1 节课"),
    ("booking.lessons.create", {"dry_run": True}, "演习：未实际执行"),
])
def test_summaries_show_the_returned_business_points(capability_id, value, expected):
    assert result_summary(capability_id, value) == expected


def test_missing_payment_amount_does_not_invent_total():
    assert result_summary("payments.records.query", {"payments": [{"title": "待核实"}]}) == "1 笔付款"
