import pytest
from pydantic import ValidationError
from hypo_agent.config.runtime import RuntimeConfig


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "10.1.2.3", "public.example", ""])
def test_runtime_rejects_non_loopback_bindings(host):
    with pytest.raises(ValidationError):
        RuntimeConfig(console_token="demo", host=host)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_runtime_accepts_explicit_loopback_bindings(host):
    assert RuntimeConfig(console_token="demo", host=host).host == host
