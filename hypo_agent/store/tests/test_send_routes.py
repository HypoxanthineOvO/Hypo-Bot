import pytest
from hypo_agent.store import Store


def test_send_route_persists_and_rolls_back_with_sending(tmp_path):
    store = Store(tmp_path)
    assert store.get_send_route("snd_one") is None
    store.set_send_route("snd_one", "sim_qq:project-group")
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.set_send_route("snd_one", "sim_tg:owner-direct")
            raise RuntimeError("模拟意图事务失败")
    assert store.get_send_route("snd_one") == "sim_qq:project-group"
    store.close()
    store = Store(tmp_path)
    assert store.get_send_route("snd_one") == "sim_qq:project-group"
    store.set_send_route("snd_one", "sim_tg:owner-direct")
    assert store.get_send_route("snd_one") == "sim_tg:owner-direct"
    assert store.get_send_route("snd_two") is None
    store.close()
