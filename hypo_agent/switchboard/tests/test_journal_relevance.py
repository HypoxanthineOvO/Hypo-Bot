from unittest.mock import AsyncMock
import pytest
from .helpers import accept, mock_effects, pump


@pytest.mark.asyncio
async def test_text_message_has_one_short_audio_note_and_four_matter_answers(ctx):
    mock_effects(ctx)
    batch = await pump(ctx, await accept(ctx))
    rows = ctx.store.journal.list(trace_id=batch.id)
    audio = [j for j in rows if j.module == "A2"]
    assert len(audio) == 1 and audio[0].summary == "无语音"
    matter = [j for j in rows if j.module == "B2"]
    assert len(matter) == 4 and all("question_id" in j.detail for j in matter)
    assert batch.stage == "B4" and batch.tags.matter.category == "question"


@pytest.mark.asyncio
async def test_owner_instruction_has_no_unnecessary_ownership_record(ctx):
    mock_effects(ctx)
    batch = await pump(ctx, await accept(ctx, text="帮我处理任务", channel="sim_wechat",
        account="owner-wx", place="owner-direct", kind="direct"))
    assert batch.tags.route.action == "director"
    assert not any(j.module == "B3" for j in ctx.store.journal.list(trace_id=batch.id))


@pytest.mark.asyncio
async def test_empty_text_does_not_claim_a_voice_was_untranscribed(ctx):
    mock_effects(ctx)
    ctx.judge.judge = AsyncMock(side_effect=AssertionError("没有文字无需判断"))
    batch = await pump(ctx, await accept(ctx, text=""))
    rows = ctx.store.journal.list(trace_id=batch.id)
    assert batch.status == "done" and not ctx.judge.judge.called
    assert [j.summary for j in rows if j.module == "B2"] == ["无文字可判断"]
    assert not any(j.module == "B3" for j in rows)
