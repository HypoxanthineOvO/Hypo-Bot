from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from hypo_agent.config.capability_profile import check_capabilities
from hypo_agent.config.runtime import ExecutorsConfig
from hypo_agent.schema import Capability, Transport


def snapshot(**declaration):
    cap = Capability.model_validate({
        "id": "example.capability", "title": "Example", "description": "",
        "effect": "read", "input_schema": {}, "output_schema": {},
        "transport": {"type": "http", "endpoint": "https://adapter.example.test"},
        **declaration,
    })
    return SimpleNamespace(capabilities=SimpleNamespace(capabilities=[cap]), executors=ExecutorsConfig())


def test_live_validates_real_transport():
    assert check_capabilities(snapshot()) == []
    assert check_capabilities(snapshot(transport={"type": "fixture"}), profile="fixture") == []
    assert check_capabilities(snapshot(), profile="fixture") == [
        "能力 example.capability 的传输是 http，观察期只允许 fixture 假实现",
    ]


@pytest.mark.parametrize("effect,gate", [("write", "ask"), ("write", "free"), ("act", "ask")])
def test_live_does_not_require_redlines(effect, gate):
    snap = snapshot(effect=effect, gate=gate)
    snap.executors.redline_actions = []
    assert check_capabilities(snap) == []


def test_legacy_read_only_profile_respects_declarations():
    snap = snapshot(labels=[{"info_class": "readonly_private"}], supports_status_query=True,
                    transport={"type": "http", "endpoint": "http://adapter.example.test",
                               "unix_socket": "/tmp/example.sock"})
    assert check_capabilities(snap, profile="readonly_real") == []
    cap = snap.capabilities.capabilities[0]
    cap.labels = []
    cap.supports_status_query = False
    problems = check_capabilities(snap, profile="readonly_real")
    assert len(problems) == 2
    assert all("example.capability" in problem for problem in problems)


@pytest.mark.parametrize("kind,path", [("http", "./x.sock"), ("http", "/p/../x.sock"), ("mcp", "/p/x.sock")])
def test_http_private_transport_requires_an_absolute_socket(kind, path):
    with pytest.raises(ValidationError):
        Transport(type=kind, endpoint="http://adapter.example.test", unix_socket=path)
