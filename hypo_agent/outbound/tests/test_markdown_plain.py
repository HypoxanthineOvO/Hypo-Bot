"""Tests for Markdown-to-plain-text outbound pretty rendering."""
from hypo_agent.outbound.markdown_plain import render_markdown_plain


def test_renders_headings_lists_bold_and_links():
    raw = """### 表格现状
**消息进展**
- 应填 **16 人**：已填 9 人，未填 7 人
  - 今天 11/23：`同学甲`
    - 已确认无冲突
- [预约表](https://example.test/sheet/demo)
- [x] 已通知
- [ ] 待补填
> 陈老师：先按表格通知下去
---"""
    got = render_markdown_plain(raw)
    assert got == (
        "【表格现状】\n"
        "【消息进展】\n"
        "• 应填 16 人：已填 9 人，未填 7 人\n"
        "  ◦ 今天 11/23：同学甲\n"
        "    ▪ 已确认无冲突\n"
        "• 预约表（https://example.test/sheet/demo）\n"
        "☑ 已通知\n"
        "☐ 待补填\n"
        "▎陈老师：先按表格通知下去\n"
        "————"
    )


def test_preserves_urls_and_code_blocks():
    raw = """查看 `foo_bar` 链接 https://example.com/a_b_c?x=1&y=2

```bash
ls -la --all
- not a bullet
```"""
    got = render_markdown_plain(raw)
    assert "https://example.com/a_b_c?x=1&y=2" in got
    assert "foo_bar" in got
    assert "`" not in got
    assert "  ls -la --all" in got
    assert "  - not a bullet" in got
    assert "• not a bullet" not in got


def test_plain_text_without_markdown_passes_through_cleanly():
    raw = "收到，明天 14:30 同学乙、15:00 同学丙，地点示例楼 E204。"
    assert render_markdown_plain(raw) == raw
