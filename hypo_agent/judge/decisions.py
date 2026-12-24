"""OpenAI 和 Gemini Decisions 的 HTTP 适配，不在初始化时读取密钥。"""
import asyncio
from email.utils import parsedate_to_datetime
import json
import logging
import math
import re
from time import perf_counter, time
import httpx
from hypo_agent.schema import AgentError
from . import media
from .protocol import parse_answers
from .request import (MAX_REQUEST_BYTES, node_wire_id, prepare_payload, resolve_judge_key,
                      bind_http_client, unmap_owner_node)


REQUEST_VERSION = 3
log = logging.getLogger(__name__)


def check_http_response(response):
    status = response.status_code
    if status < 400:
        return
    code = {401: "unauthorized", 403: "forbidden", 402: "unavailable", 429: "rate_limited",
            408: "timeout", 504: "timeout"}.get(status,
            "unavailable" if status >= 500 else "invalid_request")
    error = AgentError(code, "判断器拒绝了这次请求", status in (402, 408, 429) or status >= 500)
    if retry_after := response.headers.get("Retry-After"):
        try:
            seconds = float(retry_after)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(retry_after).timestamp() - time()
            except (ValueError, TypeError, OverflowError, OSError):
                seconds = math.nan
        if math.isfinite(seconds):
            error.error.retry_after_s = max(0, seconds)
    raise error


def build_request(question_ids, inputs, cfg, *, model=None, gemini=False):
    """返回题目定义和实际发送的 JSON 字节。Gemini 会在此读取本地附件。"""
    questions, content, _, _ = _prepare_request(question_ids, inputs, cfg, model=model, gemini=gemini)
    return questions, content


def _prepare_request(question_ids, inputs, cfg, *, model=None, gemini=False):
    questions, public = prepare_payload(question_ids, inputs, cfg, gemini=gemini)
    body = {"model": model or cfg.model,
            "input": json.dumps(public, ensure_ascii=False, allow_nan=False), "questions": questions}
    text_body, mimes = None, ()
    if gemini:
        body["model"] = "models/" + body["model"].removeprefix("models/")
        body["questions"] = {
            question["name"]: {
                "type": question["type"], "instructions": question["instructions"],
                **({"criteria": {choice["value"]: choice["description"] for choice in question["choices"]}}
                   if question["type"] == "choice" else {}),
            }
            for question in questions
        }
        if attachments := inputs.get("_media"):
            blocks = media.inline_content(body, attachments)
            if isinstance(blocks, list):
                mimes = tuple(block["mime_type"] for block in blocks if block["type"] != "text")
                text_body = body
                body = {**body, "input": blocks}
    content = media.json_bytes(body)
    limit = media.GEMINI_REQUEST_BYTES if gemini else MAX_REQUEST_BYTES
    if len(content) > limit:
        raise AgentError("invalid_request", "判断请求超出长度上限")
    return questions, content, text_body, mimes


# Never log arbitrary provider prose: it may contain the entire prompt, even without quotes.
_REJECTION_DETAIL = re.compile(
    r"(?:\b(?:unsupported|invalid|malformed|corrupt(?:ed)?|unknown|unrecognized|missing|bad) "
    r"(?:image(?: format| data| dimensions| size)?|mime[_ ]?type|media|file|json(?: payload)?|argument|input|request|value|format)"
    r"|\b(?:failed to|cannot|unable to|could not) (?:decode|parse|process|read) (?:the )?(?:image|media|input|file)"
    r"|\b(?:image is not valid|invalid image provided|quota exceeded|rate limit exceeded|resource exhausted|payload too large|request entity too large|"
    r"image too large|size limit exceeded|image size exceeds|not supported)"
    r"|\b(?:input|contents|parts|inline_data|mime_type)(?:\[\d{1,4}\]|\.(?:parts|inline_data|mime_type|data|image|text))*"
    r"|\b(?:image/)?(?:jpeg|jpg|png|gif|webp|heic|heif|tiff|bmp)"
    r"|\b\d{1,6} ?[x×] ?\d{1,6}|\b\d{1,9}(?:\.\d{1,2})? ?(?:bytes|[kmg]i?b|px|pixels)"
    r")(?!\w)", re.I | re.ASCII)
_REJECTION_PRIVATE = re.compile(
    r"""(?i)(?:[a-z][a-z0-9+.-]{0,15}://|www\.|data:)\S+|"""
    r"""\b(?:[a-z0-9_-]*(?:key|token|secret|password|passwd|auth|credential)|bearer|basic)"""
    r"""["']?(?:\s*[:=]\s*|\s+)(?:"[^"]*(?:"|$)|'[^']*(?:'|$)|\S+)""")


def _gemini_rejection(response, key=None):
    # Provider messages may quote request data. Log the structured reason when present.
    reason = httpx.codes.get_reason_phrase(response.status_code)
    try:
        data = response.json()
    except ValueError:
        return reason
    error = data.get("error") if isinstance(data, dict) else None
    status = error.get("status") if isinstance(error, dict) else None
    if status in ("INVALID_ARGUMENT", "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION", "OUT_OF_RANGE",
                  "UNIMPLEMENTED", "INTERNAL", "UNKNOWN", "PERMISSION_DENIED", "UNAUTHENTICATED"):
        reason = status
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str) or not message.strip():
        return reason
    if key:
        message = message.replace(key, "[已隐藏]")
    message = message.replace(r'\"', '"').replace(r"\'", "'")
    message = _REJECTION_PRIVATE.sub(" ", message)
    # Drop the suffix at the first quoted value or JSON container, including truncated JSON.
    prefix = re.split(r"""[{"'“‘`]|\[(?!\d{1,4}\])""", message, maxsplit=1)[0]
    prefix = re.split(r"(?i)\b(?:input|prompt|text|history|message|payload)\s*[:=]", prefix, maxsplit=1)[0]
    detail = " ".join(match[0] for match in _REJECTION_DETAIL.finditer(prefix))[:160]
    return f"{reason}，详情={detail}" if detail else reason


def _gemini_response(data, model):
    if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
        raise AgentError("invalid_request", "Gemini Decisions 未返回有效答案")
    answers = []
    for name, answer in data["answers"].items():
        if not isinstance(answer, dict):
            raise AgentError("invalid_request", "Gemini Decisions 答案格式不符")
        item = {**answer, "name": name}
        if isinstance(item.get("probabilities"), dict):
            item["probabilities"] = [{"value": value, "probability": probability}
                                     for value, probability in item["probabilities"].items()]
        answers.append(item)
    usage = data.get("usage")
    return {"model": model, "answers": answers, "usage": {
        "input_tokens": usage.get("total_input_tokens"),
        "cached_tokens": usage.get("total_cached_tokens"),
    } if isinstance(usage, dict) else {}}


class Decisions:
    def __init__(self, http, http_for=None):
        self.http = http
        self.client_for = bind_http_client(http_for)

    async def judge(self, question_id, inputs, cfg, *, route=None):
        return (await self.judge_many([question_id], inputs, cfg, route=route))[question_id]

    async def judge_many(self, question_ids, inputs, cfg, *, route=None, gemini=False):
        target = route or cfg
        if gemini and inputs.get("_media"):
            questions, content, text_body, mimes = await asyncio.to_thread(
                _prepare_request, question_ids, inputs, cfg, model=target.model, gemini=True)
        else:
            questions, content, text_body, mimes = _prepare_request(
                question_ids, inputs, cfg, model=target.model, gemini=gemini)
        if not questions:
            return {}
        if (not getattr(target, "api_key_env", None) and not getattr(target, "api_key_file", None)) or not target.model:
            raise AgentError("invalid_request", "判断器的模型或密钥环境变量名尚未配置")
        if not target.endpoint:
            raise AgentError("invalid_request", "判断器接口地址尚未配置")
        key = resolve_judge_key(target)
        if not key:
            raise AgentError("unavailable", "判断器所需的环境变量尚未设置", True)
        started = perf_counter()
        try:
            http = self.client_for(target.endpoint, self.http, bool(getattr(target, "direct", False)))
            authorization = {"x-goog-api-key": key} if gemini else {"Authorization": f"Bearer {key}"}
            headers = {**authorization, "Content-Type": "application/json"}
            timeout = target.timeout_s
            if mimes and timeout is not None:
                timeout = max(timeout, min(120.0, 20.0 + len(content) / (512 * 1024)))
            response = await http.post(target.endpoint, content=content,
                headers=headers, timeout=timeout)
            if mimes and response.status_code in (400, 413, 422):
                log.warning("Gemini Decisions 拒绝含媒体的请求，重试纯文本（HTTP %d，附件数=%d，MIME=%s，原因=%s）",
                            response.status_code, len(mimes), ", ".join(sorted(set(mimes))), _gemini_rejection(response, key))
                response = await http.post(target.endpoint, content=media.json_bytes(text_body),
                    headers=headers, timeout=target.timeout_s)
        except httpx.PoolTimeout as exc:
            log.warning("判断器 HTTP 连接池耗尽（PoolTimeout），endpoint=%s", target.endpoint)
            raise AgentError("timeout", "判断器连接池超时", True) from exc
        except httpx.TimeoutException as exc:
            raise AgentError("timeout", "判断器响应超时", True) from exc
        except httpx.RequestError as exc:
            raise AgentError("unavailable", "无法连接判断器", True) from exc
        check_http_response(response)
        try:
            data = response.json()
        except ValueError as exc:
            raise AgentError("invalid_request", "判断器返回的答案格式不符") from exc
        if gemini:
            data = _gemini_response(data, target.model)
        request_id = response.headers.get("x-request-id") or None
        results = parse_answers(data, questions, (perf_counter() - started) * 1000, request_id=request_id)
        return unmap_owner_node(results, question_ids, inputs)
