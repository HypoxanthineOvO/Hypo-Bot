from hypo_agent.config.models import NotifyConfig, NotifyRoute


def test_notify_topics_are_optional_and_not_shared():
    first = NotifyRoute(channel_id="sim_tg", place_id="owner-direct")
    second = NotifyRoute(channel_id="sim_tg", place_id="backup")
    assert first.topics == second.topics == {}
    first.topics["想法记录"] = "ideas"
    assert second.topics == {}
    config = NotifyConfig(important=first, nightly=second,
                          info={"channel_id": "sim_tg", "place_id": "owner-direct", "topics": {"项目进展": "projects"}})
    assert NotifyConfig.model_validate_json(config.model_dump_json()).info.topics == {"项目进展": "projects"}
