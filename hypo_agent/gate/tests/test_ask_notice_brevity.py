"""请示卡片完整可读：问题和选项不按字数截断，结尾一句「回 N … 就行」。"""
import pytest
from hypo_agent.gate.asks import _short_question
from hypo_agent.schema import AskOwnerArgs, AskContext


def test_question_keeps_every_sub_question_and_its_background():
    long = ("查清了：首轮问答没绑定待写字段，后面调群设置和人员档案写入时门禁又各自拦出三次独立请示"
            "（第三条因微信瞬时不可用回退到了 TG）。怎么修？")
    assert _short_question(long) == long
    longer = ("刚拉我进「既不产业也不实践讨论群」，群里朱昊骋和杨超的账号我直接并入档案行吗？"
              "这个群允许我发言吗，按什么用途和语气？另外尹一帆的身份关系方便补进档案吗？")
    assert _short_question(longer) == longer
    assert _short_question("今晚要交的大纲，\n  按现有骨架定稿可以吗？") == "今晚要交的大纲， 按现有骨架定稿可以吗？"


@pytest.mark.asyncio
async def test_notice_shows_full_options(sent):
    options = ["新群合并为单次批复（方案1）", "新群合并+本人明确指令直通", "先不改核心，留到后续处理"]
    ask = await sent.gate.ask("system", "core", AskOwnerArgs(question="怎么修？", options=options,
        context=AskContext(who="", where="", quote="", guess="")))
    lines = sent.store.sends.require("snd_notice_" + ask.id).content[0].text.splitlines()
    assert lines[0] == f"[#{ask.code}] 怎么修？"
    assert [line.split(". ", 1)[1] for line in lines[1:4]] == options
    assert lines[-1] == f"回「{ask.code} 选1/2…」就行"
    assert sent.store.asks.require(ask.id).options == options
