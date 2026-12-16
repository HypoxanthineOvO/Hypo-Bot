from datetime import timedelta

import pytest

from hypo_agent import followup
from hypo_agent.archive import habits
from hypo_agent.schema import Account, Guide, PersonProfile, RawContent, RawEvent, Place, Sender, new_id
from hypo_agent.schema.guide_parameters import GuideParameters
from .test_followup import later, say, suggest


@pytest.fixture(autouse=True)
def legacy_teacher_profile(ctx):
    teacher = next(person for person in ctx.store.persons.list()
                   if any(account.account == "teacher-wx" for account in person.accounts))
    teacher.profile = PersonProfile(is_teacher=True)
    ctx.store.persons.put(teacher)


def install(ctx, key, **parameters):
    guide_id = habits.PARAMETERS[key][0]
    guide = ctx.store.guides.get(guide_id) or Guide(id=guide_id, applies_to="all", body="测试",
        confirmed_at=ctx.now(), version=1)
    guide.parameters = GuideParameters.model_validate(parameters)
    ctx.store.guides.put(guide)


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [RawContent(type="text", text="👍"), RawContent(type="text", text="[表情]"),
    RawContent(type="image", path="sim_wechat_owner/receipt.png"), RawContent(type="text", text="[图片]")])
async def test_any_owner_reply_includes_media_and_can_be_overridden(ctx, response):
    install(ctx, "followup.reply_counts_any", followup={"reply_counts_any": False})
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    later(ctx, 3)
    if response.path:
        file = ctx.store.path / "files" / response.path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"fixture image")
    event, = await ctx.inbox.accept("sim_wechat_owner", [RawEvent(dedup_key="sim_wechat_owner:" + new_id("evt"),
        occurred_at=ctx.now(), seen_from="owner", from_self=True,
        place=Place(kind="direct", id="teacher-direct", title="私聊"),
        sender=Sender(account="owner-wx", display_name="本人"), content=[response])])
    assert followup.first_reply(ctx, item) is None
    install(ctx, "followup.reply_counts_any", followup={"reply_counts_any": True})
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).reply_evt_id == event.id


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_same_channel_group_direct_merge_uses_earliest_and_shortest_and_either_reply(ctx, reverse):
    install(ctx, "followup.cross_conversation_merge", followup={"cross_conversation_merge": True})
    base = ctx.now()
    cfg = ctx.config.current.routing.followup
    cfg.teacher_s = 600
    group_args = dict(account="teacher-wx", place="class-group", kind="group", mention=True, occurred=base)
    direct_args = dict(account="teacher-wx", occurred=base + timedelta(minutes=2))
    first = await say(ctx, **(direct_args if reverse else group_args))
    first_item = suggest(ctx, first, suggested=reverse)
    assert first_item
    cfg.teacher_s = 300
    second = await say(ctx, **(group_args if reverse else direct_args))
    result = suggest(ctx, second, suggested=False)
    assert result.bat_id == first.bat_id and result.started_at == base and result.timeout_s == 300
    group, direct = (second, first) if reverse else (first, second)
    assert result.question_evt_id == group.id and result.related_question_evt_ids == [direct.id]
    assert len(followup.all_items(ctx)) == 1
    later(ctx, 180)
    reply = await say(ctx, account="owner-wx", from_self=True, text="[表情]")
    await followup.run(ctx)
    assert followup.get(ctx, first.bat_id).reply_evt_id == reply.id


@pytest.mark.asyncio
async def test_merge_window_sources_and_platform_not_guessed(ctx):
    install(ctx, "followup.cross_conversation_merge", followup={"cross_conversation_merge": True,
        "merge_window_minutes": 1})
    install(ctx, "followup.cross_platform_merge", followup={"cross_platform_merge": True},
        deadline={"structured_update_policy": "record_once"})
    point = await say(ctx, account="teacher-wx", place="class-group", kind="group", mention=True)
    group = suggest(ctx, point, suggested=False)
    teacher = ctx.store.persons.require(group.person_id)
    teacher.accounts.append(Account(channel_id="sim_qq", account="same-person-qq"))
    ctx.store.persons.put(teacher)
    later(ctx, 30)
    qq = await say(ctx, account="same-person-qq", channel="sim_qq", seen_from="assistant", place="qq-direct", mention=True)
    assert suggest(ctx, qq).bat_id != group.bat_id
    later(ctx, 40)
    wx = await say(ctx, account="teacher-wx")
    assert suggest(ctx, wx).bat_id != group.bat_id
    assert len(followup.all_items(ctx)) == 3
    settings = {item.key: item for item in followup.response(ctx).settings}
    assert settings["followup.merge_window_minutes"].value == 1
    assert settings["followup.merge_window_minutes"].guide_id == "habits-a-teacher-merge"
    assert not settings["followup.cross_platform_merge"].active
    assert not settings["followup.max_extra_reminders"].active
    assert not ctx.store.sends.list(limit=None)


@pytest.mark.asyncio
async def test_extra_count_is_reserved_even_if_guide_changes(ctx):
    install(ctx, "followup.max_extra_reminders", followup={"max_extra_reminders": 4})
    question = await say(ctx, account="teacher-wx")
    suggest(ctx, question)
    later(ctx, 601)
    await followup.run(ctx)
    later(ctx, 300)
    await followup.run(ctx)
    send, = ctx.store.sends.list(status="sent", limit=None)
    assert send.id == followup.get(ctx, question.bat_id).snd_id
    setting = next(s for s in followup.response(ctx).settings if s.key == "followup.max_extra_reminders")
    assert (setting.value, setting.guide_id, setting.active) == (4, "habits-a-interrupt", False)
