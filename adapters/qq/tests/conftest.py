import json
import httpx
import pytest
import yaml
from adapters.qq import create_app
from .fake_hypo_qq import TOKEN, FakeServer

OWNER = "qq_owner_stable_id_00001"
ASSISTANT = "qq_assistant_stable_0002"


class FakeCore:
    def __init__(self):
        self.events = []
        self.fail = False

    def handle(self, request):
        if self.fail:
            return httpx.Response(503, json={"code": "unavailable", "message": "x", "retryable": True})
        events = json.loads(request.content)["events"]
        self.events.extend(events)
        return httpx.Response(200, json={"accepted": [e["dedup_key"] for e in events]})


def write_config(tmp_path, url, **overrides):
    config_dir = tmp_path / "config"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "channels.yaml").write_text(yaml.safe_dump({"channels": [
        {"id": "qq_owner", "kind": "real", "endpoint": "http://127.0.0.1:18424/qq_owner",
         "token": "core-owner", "seen_from": "owner", "self_account": OWNER},
        {"id": "qq", "kind": "real", "endpoint": "http://127.0.0.1:18424/qq",
         "token": "core-assistant", "seen_from": "assistant", "self_account": ASSISTANT},
        {"id": "sim_wechat", "kind": "simulated", "endpoint": "http://x/sim_wechat", "token": "t",
         "seen_from": "assistant", "self_account": "w"}]}))
    token_file = tmp_path / "read-token"
    token_file.write_text(TOKEN + "\n")
    token_file.chmod(0o600)
    qq = {"url": url, "token_file": str(token_file), "poll_interval_s": .05,
          "channels": [
              {"channel_id": "qq_owner", "account": "qq-local",
               "owner_names": ["小林"], "assistant_accounts": [ASSISTANT]},
              {"channel_id": "qq", "account": "qq", "owner_accounts": [OWNER]}]}
    qq.update(overrides)
    path = config_dir / "qq.yaml"
    path.write_text(yaml.safe_dump(qq, allow_unicode=True))
    return config_dir, path


@pytest.fixture
def fake():
    server = FakeServer().start()
    yield server
    server.stop()


@pytest.fixture
def make_adapter(tmp_path):
    """建适配器应用；不起后台循环，测试里手动 step()。"""
    created = []

    def make(url, core=None, data_dir=None, env=None, **overrides):
        config_dir, path = write_config(tmp_path, url, **overrides)
        core = core or FakeCore()
        app = create_app(config_dir=config_dir, data_dir=data_dir or tmp_path / "data",
                         qq_config=path, core_url="http://core",
                         core_http=httpx.AsyncClient(transport=httpx.MockTransport(core.handle)),
                         run_loop=False, env=env if env is not None else {})
        created.append(app)
        return app, core
    yield make


def client(app, channel_token):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://adapter",
                             headers={"Authorization": f"Bearer {channel_token}"})
