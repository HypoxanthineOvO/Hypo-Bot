import pytest

from hypo_agent.shared.secrets import detect_secrets, redact_secrets


@pytest.mark.parametrize("text", [
    "APIKey = NewClient(config)",
    "api_key = settings.api_key",
    "password = DB_PASSWORD",
    'password = os.getenv("DB_PASSWORD")',
    'pwd = os.environ["TEST_PWD"]',
    "token = process.env.INTERNAL_TOKEN",
    'token: "${NAME}"',
    "pwd: /path/to/config",
    'pwd: "/path/to/config"',
    'pwd: "./fixtures/example.txt"',
    "pwd: ../fixtures/example.txt",
    "pwd: ~/fixtures/example.txt",
    "cookie: ...",
    "jwt: ...",
    'api_key = "example-api-key"',
    "token = SAMPLE_NOT_A_SECRET",
    'secret = "dummy-secret-123"',
])
def test_assignment_examples_and_code_are_not_credentials(text):
    assert detect_secrets(text, include_shareable_keys=True) == []
    assert redact_secrets(text) == text


@pytest.mark.parametrize(("label", "secret", "rule"), [
    ("password=", "FixturePass713614!", "assigned_password_en"),
    ("api_key=", "private-example-912THf2", "assigned_api_key_en"),
    ("cookie=", "session.fixture14-984", "assigned_password_en"),
    ("jwt=", "eyJhbGciOiJIUzI1NiJ9.abc123456.fixture", "assigned_password_en"),
    ("", "sk-proj-" + "a4Bc6eD7f8G9Hi01", "api_token_prefix"),
    ("", "ghp_" + "a4Bc6eD7f8G9Hi01", "api_token_prefix"),
    ("", "AIza" + "a4Bc6eD7f8G9Hi01xQ2Z", "api_token_prefix"),
])
def test_credential_assignments_and_prefixes_are_detected_and_redacted(label, secret, rule):
    assert rule in detect_secrets(label + secret, include_shareable_keys=True)
    assert secret not in redact_secrets(label + secret)


@pytest.mark.parametrize(("label", "quote", "value"), [
    ("secret_key = ", '"', "wJalrXUtnFEMI/K7MDENG/bPxRfiCYSAMPLE2039"),
    ("aws_secret_access_key = ", '"', "wJalrXUtnFEMI/K7MDENG/bPxRfiCYSAMPLE2039"),
    ("api_key: ", "'", "Q2xpZW50/U2VjcmV0/MTIzNDU2Nzg5"),
    ("api_key: ", '"', "/qoRK7MDENG/bPxRfiCYEzbZR5uXZBW"),
    ("api_key: ", '"', "/zVnwshasIzdKzwXrFatZkbwxWbckRcZ"),
    ("api_key: ", '"', "Q2xpZW50/U2VjcmV0/MTIzNDU2Nw=="),
])
def test_quoted_slash_secrets_are_detected_and_fully_redacted(label, quote, value):
    text = f"{label}{quote}{value}{quote}"
    assert "assigned_api_key_en" in detect_secrets(text, include_shareable_keys=True)
    assert redact_secrets(text) == f"{label}{quote}[已隐藏密钥]{quote}"
