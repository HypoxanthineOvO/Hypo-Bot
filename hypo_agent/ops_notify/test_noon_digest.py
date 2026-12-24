from datetime import datetime

import pytest

from .cards import render_noon_digest


COLUMNS = {key: {"status": "success"} for key in ("ai", "ic", "robotics")}
AT = datetime(2026, 12, 17, 12)


@pytest.mark.parametrize("bundle", [None, {}])
def test_empty_bundle_preserves_digest(bundle):
    assert render_noon_digest("2026-12-17", COLUMNS, at=AT, bundle=bundle) == render_noon_digest(
        "2026-12-17", COLUMNS, at=AT
    )


def test_verified_bundle():
    bundle = dict(status="verified", verified=True, order=["robotics", "ai", "ic"],
                  reason="机器人有新品发布", missing=[], media_id="internal-id")
    for text in render_noon_digest("2026-12-17", COLUMNS, bundle=bundle):
        assert "机器人 → AI → IC" in text and "机器人有新品发布" in text
        assert text.index("机器人：") < text.index("AI：") < text.index("IC：")
        assert "缺失栏目" not in text and "internal-id" not in text


def test_partial_bundle():
    bundle = dict(verified=True, order=["robotics", "ai"], missing=["ic"])
    columns = {**COLUMNS, "ic": {"status": "failed", "reason": "资料不足"}}
    for text in render_noon_digest("2026-12-17", columns, bundle=bundle):
        assert "机器人 → AI" in text and "缺失栏目：IC" in text
        assert "资料不足" in text and "排序理由" not in text


@pytest.mark.parametrize("status,error", [
    ("pending", "上次合稿结果不明，请人工核查微信草稿箱"),
    ("conflict", "当天已有草稿，内容变化，请人工核查"),
    ("failed", "无可交付栏目"),
])
def test_bundle_requires_review(status, error):
    bundle = dict(status=status, verified=False, order=list(COLUMNS), error=error)
    columns = {key: {"status": "failed", "reason": error} for key in COLUMNS}
    for text in render_noon_digest("2026-12-17", columns, bundle=bundle):
        assert text.count(error) == text.count("人工核查") == 1
        assert "合稿顺序" not in text and "补发" not in text
