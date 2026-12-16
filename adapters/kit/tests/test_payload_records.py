from adapters.kit import AdapterStore
from hypo_agent.schema import AdapterContent, AdapterSend


def test_expanded_attachment_and_topic_survive_adapter_restart(tmp_path):
    request = AdapterSend(snd_id="snd_payload", place_id="owner", topic="projects", content=[
        AdapterContent(type="file", file_id="fil_file", path="project/report.txt",
                       name="项目进展.txt", mime="text/plain", size=12)])
    store = AdapterStore(tmp_path)
    first = store.send("sim_tg", request)
    store.close()
    store = AdapterStore(tmp_path)
    try:
        assert store.send("sim_tg", request) == first
        message = store.outbox("sim_tg")[0]
        assert message.topic == "projects" and message.content[0].name == "项目进展.txt"
        assert message.content[0].path == "project/report.txt"
        assert len(store.outbox("sim_tg")) == 1
    finally:
        store.close()
