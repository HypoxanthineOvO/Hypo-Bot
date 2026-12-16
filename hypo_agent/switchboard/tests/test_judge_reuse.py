from unittest.mock import Mock

from hypo_agent.switchboard import tagging
from .helpers import accept, mock_effects, pump


async def test_pipeline_reads_history_once_for_both_decisions(ctx, monkeypatch):
    mock_effects(ctx)
    read = Mock(wraps=tagging.read_judge_context)
    monkeypatch.setattr(tagging, "read_judge_context", read)
    item = await pump(ctx, await accept(ctx, place="new-group"))
    assert item.stage == "B4"
    read.assert_called_once()
