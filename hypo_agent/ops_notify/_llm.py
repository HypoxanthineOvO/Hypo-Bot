"""JSON completions for operations runners using a configured OpenAI-compatible route."""

import json
import logging
import os
from pathlib import Path
from time import monotonic

import httpx

CHAT_BASE_ENV = "HYPO_OPS_LLM_BASE_URL"
CHAT_MODEL_ENV = "HYPO_OPS_LLM_MODEL"
CHAT_KEY_ENV = "HYPO_OPS_LLM_API_KEY"
CHAT_KEY_FILE_ENV = "HYPO_OPS_LLM_API_KEY_FILE"
CHAT_KEY_NAME_ENV = "HYPO_OPS_LLM_API_KEY_ENV"


class ModelCallError(ValueError):
    pass


class ModelConfigurationError(ModelCallError):
    pass


def _resolve_api_key():
    key = os.environ.get(CHAT_KEY_ENV, "").strip()
    if key:
        return key
    if filename := os.environ.get(CHAT_KEY_FILE_ENV, "").strip():
        try:
            key = Path(filename).expanduser().read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise ModelConfigurationError("model_api_key_unavailable") from None
        if not key or len(key.splitlines()) != 1:
            raise ModelConfigurationError("model_api_key_unavailable")
        return key
    key_env = os.environ.get(CHAT_KEY_NAME_ENV, "").strip()
    return os.environ.get(key_env, "").strip() if key_env else ""


def _parse_json_object(text):
    raw = text.strip()
    if raw.startswith("```"):
        lines = raw.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        raw = "\n".join(lines).strip()
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("模型未返回 JSON 对象")
    return result


def model_route():
    try:
        return httpx.URL(os.environ.get(CHAT_BASE_ENV, "")).host or "unset"
    except httpx.InvalidURL:
        return "invalid"


def chat_json(client, prompt, data):
    from hypo_agent.gate.secrets import redact_secrets

    started = monotonic()
    model = os.environ.get(CHAT_MODEL_ENV, "").strip()
    base = os.environ.get(CHAT_BASE_ENV, "").strip()
    route = f"stage=chat_json route={model_route()} model={redact_secrets(model) or 'unset'}"
    response = None
    try:
        if not base or not model:
            raise ModelConfigurationError(f"缺少 {CHAT_BASE_ENV} 或 {CHAT_MODEL_ENV}")
        key = _resolve_api_key()
        response = client.post(base.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {key}"} if key else {}, json={
                "model": model,
                "messages": [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
                ],
                "response_format": {"type": "json_object"},
            })
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("模型未返回 JSON 对象")
        result = _parse_json_object(content)
    except (OSError, ValueError, KeyError, IndexError, TypeError, httpx.HTTPError, httpx.InvalidURL) as exc:
        error = ModelConfigurationError if isinstance(exc, ModelConfigurationError) else ModelCallError
        status = response.status_code if response is not None else None
        reason = str(exc) if isinstance(exc, ModelConfigurationError) else type(exc).__name__
        raise error(f"{route} elapsed_ms={(monotonic() - started) * 1000:.0f} "
                    f"http_status={status} error={reason}") from None
    logging.getLogger(__name__).info("%s result=ok http_status=%s elapsed_ms=%.0f",
                                    route, response.status_code, (monotonic() - started) * 1000)
    return result


def model_failure(exc):
    if isinstance(exc, ModelCallError):
        return str(exc)
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    return f"error={type(exc).__name__}" + (f" http_status={status}" if status else "")
