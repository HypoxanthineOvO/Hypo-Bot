from hypo_agent.shared.text_budget import TextBudget, fit_for_model, fit_items, fit_text, listed, truncation_marker


def test_fit_text_keeps_short_text_untouched():
    assert fit_text("完整原文", 100) == "完整原文"


def test_fit_text_marks_original_length_and_keeps_key_paragraphs():
    filler = "\n".join("闲聊内容没有要点" * 4 for _ in range(30))
    key = "请在 12月20日 17:00 前提交报名表，费用 300 元。"
    text = "通知开头\n" + filler + "\n" + key + "\n" + filler
    out = fit_text(text, 200, how="context.messages")
    assert len(out) <= 200
    assert out.startswith("通知开头")
    assert key in out
    assert f"[已截断，原文 {len(text)} 字，可用 context.messages 查看全文]" in out


def test_fit_text_single_segment_gets_marker_not_silent_cut():
    text = "甲" * 500
    out = fit_text(text, 100)
    assert len(out) <= 100 and out.endswith(truncation_marker(500))


def test_fit_items_drops_whole_items_never_clips_each():
    items = [f"第{i}条：" + "内容" * 20 for i in range(10)]
    kept = fit_items(items, 200)
    assert kept and all(item in items for item in kept)
    assert kept[-1] == items[-1]


def test_fit_items_priority_and_oversized_single():
    items = ["普通", "明天 10:00 开会", "随便"]
    assert fit_items(items, 12, priority=lambda s: "10:00" in s) == ["明天 10:00 开会"]
    huge = ["乙" * 1000]
    out = fit_items(huge, 100)
    assert len(out) == 1 and "[已截断，原文 1000 字" in out[0]


def test_fit_for_model_reports_omitted_count():
    rows = [f"消息{i}" + "字" * 50 for i in range(20)]
    text = fit_for_model(rows, 400, how="context.messages")
    assert text.startswith("[共 20 条，已显示")
    assert rows[-1] in text and rows[0] not in text
    assert len(text) <= 400


def test_text_budget_take_and_fit():
    budget = TextBudget(50)
    assert budget.take("a" * 30)
    assert not budget.take("b" * 30)
    excerpt = budget.fit("c" * 200, minimum=10)
    assert excerpt is None or "[已截断" in excerpt
    assert budget.used <= 50


def test_listed_note():
    assert listed([1, 2, 3], 3) == ""
    assert listed([1, 2, 3, 4], 2) == "共 4 项，已显示 2 项"
