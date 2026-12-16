import json

import httpx
import pytest

from hypo_agent.judge.actions import ACTION_IDS
from hypo_agent.judge.tests.probabilities import answer
from hypo_agent.schema import Batch
from hypo_agent.switchboard.tests.helpers import accept, mock_effects, pump


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,infer", [(False, False), (True, False), (True, True)])
async def test_actions_only_record_unless_routing_input_is_opted_in(ctx, monkeypatch, enabled, infer):
    mock_effects(ctx)
    cfg = ctx.config.current.judges
    cfg.implementation, cfg.model, cfg.api_key_env = "decisions", "test-model", "TEST_ACTION_RECORD_KEY"
    cfg.endpoint, cfg.action_judging = "https://decisions.invalid/v1/decisions", enabled
    cfg.action_infers_needs_action = infer
    cfg.action_thresholds = {"record_idea": .85, "notify_now": .99}
    monkeypatch.setenv(cfg.api_key_env, "fixture-only")
    payloads = []

    def respond(request):
        body = json.loads(request.content)
        payloads.append(body)
        choices = {"matter": "chat", "about_owner": "是", "urgent": "否", "needs_action": "否"}
        scores = []
        for q in body["questions"]:
            key = q["name"]
            selected = choices.get(key, "是" if key in ("record_idea", "just_read", "notify_now") else "否")
            scores.append(answer(key, [c["value"] for c in q["choices"]], selected, .9))
        return httpx.Response(200, json={"model": "test-model", "answers": scores})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        ctx.judge.decisions.http = http
        batch = await pump(ctx, await accept(ctx))
    payload, = payloads
    ids = [q["name"] for q in payload["questions"]]
    assert ids == ["matter", "about_owner", "needs_action", "urgent"] + (list(ACTION_IDS) if enabled else [])
    assert batch.tags.matter.needs_action == pytest.approx(1 if infer else .1)
    assert batch.tags.route.action == ("direct" if infer else "record_only")
    logs = [j for j in ctx.store.journal.list(trace_id=batch.id) if j.detail.get("kind") == "action_suggestions"]
    if enabled:
        row, = logs
        values = batch.tags.actions
        assert values["record_idea"].suggested and values["record_idea"].threshold == .85
        assert values["just_read"].met and not values["just_read"].suggested
        assert values["notify_now"].probability == .9 and not values["notify_now"].met
        assert row.detail["actions"] == {k: v.model_dump(mode="json") for k, v in values.items()}
        assert ("参与分流" if infer else "只记录，未执行") in row.summary
        assert {"last_message_at", "evaluated_at"} <= json.loads(payload["input"]).keys()
        assert 'speaker_identities' in payload['input'] and 'owner_context' not in payload['input']
    else:
        assert not logs and not batch.tags.actions
    # Old stored batches without the optional field still load with empty actions.
    old = batch.model_dump()
    old['tags'].pop('actions')
    assert Batch.model_validate(old).tags.actions == {}


@pytest.mark.asyncio
async def test_speaker_guards_suppress_cross_speaker_actions_and_restore_just_read(ctx, monkeypatch):
    mock_effects(ctx)
    cfg = ctx.config.current.judges
    cfg.implementation, cfg.model, cfg.api_key_env = "decisions", "test-model", "TEST_ACTION_GUARD_KEY"
    cfg.endpoint = "https://decisions.invalid/v1/decisions"
    cfg.action_judging = True
    cfg.action_speaker_guards = True
    cfg.action_thresholds = {k: .75 for k in ACTION_IDS}
    monkeypatch.setenv(cfg.api_key_env, "fixture-only")

    positive = set()

    def respond(request):
        body = json.loads(request.content)
        choices = {"matter": "chat", "about_owner": "否", "urgent": "否", "needs_action": "否"}
        scores = []
        for q in body["questions"]:
            key = q["name"]
            selected = choices.get(key, "是" if key in positive else "否")
            scores.append(answer(key, [c["value"] for c in q["choices"]], selected, .9))
        return httpx.Response(200, json={"model": "test-model", "answers": scores})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        ctx.judge.decisions.http = http

        # 只有他人发言：屏蔽本人动作（record_idea/save/delegate），保住原始 met 并恢复 just_read。
        positive.update({"record_idea", "save", "delegate", "just_read"})
        other_only = await pump(ctx, await accept(ctx, account="junior-qq", channel="sim_qq"))
        for action in ("record_idea", "save", "delegate"):
            assert other_only.tags.actions[action].met is True
            assert other_only.tags.actions[action].suggested is False
        assert other_only.tags.actions["just_read"].met is True
        assert other_only.tags.actions["just_read"].suggested is True

        # 只有本人发言：屏蔽他人动作（follow_up/notify_now），保住原始 met 并恢复 just_read。
        positive.clear()
        positive.update({"follow_up", "notify_now", "just_read"})
        owner_only = await pump(ctx, await accept(ctx, account="owner-wx", channel="sim_wechat", place="owner-direct", kind="direct"))
        for action in ("follow_up", "notify_now"):
            assert owner_only.tags.actions[action].met is True
            assert owner_only.tags.actions[action].suggested is False
        assert owner_only.tags.actions["just_read"].met is True
        assert owner_only.tags.actions["just_read"].suggested is True
