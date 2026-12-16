"""OpenAI Chat Completions and Responses structured judging."""
from __future__ import annotations

import json
import re
from time import perf_counter

import httpx
from pydantic import ValidationError

from hypo_agent.schema import AgentError, JudgeResult
from .decisions import check_http_response
from .protocol import question_options
from .request import (
    MAX_REQUEST_BYTES,
    prepare_payload,
    resolve_judge_key,
    bind_http_client,
    unmap_owner_node,
)

_THINK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_FENCE_RE = re.compile(r"^```(?:json)?\s*([\s\S]*?)\s*```$", re.IGNORECASE)

_SYSTEM_PROMPT = (
    "你是一个结构化分类判断器。请严格根据输入消息与上下文，逐一回答 questions 中的每个问题。\n"
    "要求：\n"
    "1. 只能从对应问题的 choices[*].value 中原样选择完全一致的选项字符串作为 choice。\n"
    "2. 对 type 为 noul 的是非题，用 yes 或 no 作答。\n"
    "3. confidence 为 0.0 到 1.0 之间的小数，代表把握程度。\n"
    "4. 仅输出一个合法 JSON 对象，不要附加任何解释或 Markdown：\n"
    '{"answers":[{"name":"问题name","choice":"完全一致的选项value","confidence":0.9}]}'
)


def _strip_think_and_fences(raw_text: str) -> str:
    cleaned = _THINK_RE.sub("", raw_text or "").strip()
    if match := _FENCE_RE.match(cleaned):
        cleaned = match.group(1).strip()
    return cleaned


def _extract_json_object(raw_text: str) -> dict:
    cleaned = _strip_think_and_fences(raw_text)
    if not cleaned:
        raise ValueError("空响应")
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    fallback_dict = None
    for idx, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(cleaned[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            if "answers" in obj:
                return obj
            if fallback_dict is None:
                fallback_dict = obj
    if fallback_dict is not None:
        return fallback_dict
    raise ValueError("未找到合法 JSON 对象")


def _extract_responses_text(data: dict) -> str:
    if not isinstance(data, dict):
        raise ValueError("响应不是 JSON 对象")
    direct = data.get("output_text")
    if isinstance(direct, str) and direct.strip():
        return direct
    parts: list[str] = []
    for item in data.get("output") or ():
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        content = item.get("content")
        if isinstance(content, str):
            parts.append(content)
            continue
        for part in content or ():
            if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
    return "\n".join(parts)


def _extract_chat_text(data: dict) -> str:
    if not isinstance(data, dict):
        raise ValueError("响应不是 JSON 对象")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("缺少 choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise ValueError("choices[0] 格式不符")
    msg = first.get("message")
    if not isinstance(msg, dict):
        raise ValueError("缺少 message")
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part["text"]
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )
    raise ValueError("缺少文本内容")


def _usage_tokens(data: dict) -> tuple[int | None, int | None]:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None, None
    raw_input = usage.get("input_tokens")
    if type(raw_input) is not int or raw_input < 0:
        raw_input = usage.get("prompt_tokens")
    input_tokens = raw_input if type(raw_input) is int and raw_input >= 0 else None
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    raw_cached = details.get("cached_tokens") if isinstance(details, dict) else usage.get("cached_tokens")
    cached_tokens = raw_cached if type(raw_cached) is int and raw_cached >= 0 else None
    return input_tokens, cached_tokens


def _resolve_choice(raw_choice: object, options: list[str]) -> str:
    if not isinstance(raw_choice, str):
        raise ValueError("choice 不是字符串")
    if raw_choice in options:
        return raw_choice
    stripped = raw_choice.strip()
    for option in options:
        if option.strip() == stripped:
            return option
    raise ValueError("choice 不在可选项中")


def _normalized_explicit_scores(answer: dict, options: list[str], chosen: str) -> tuple[list[dict], float] | None:
    raw = answer.get("probabilities") or answer.get("scores")
    weights: dict[str, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(k, str) and not isinstance(v, bool) and isinstance(v, (int, float)) and v >= 0:
                weights[k] = float(v)
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            opt = item.get("value") if "value" in item else item.get("option")
            prob = item.get("probability") if "probability" in item else item.get("p")
            if isinstance(opt, str) and not isinstance(prob, bool) and isinstance(prob, (int, float)) and prob >= 0:
                weights[opt] = float(prob)
    if set(weights) != set(options):
        return None
    total = sum(weights.values())
    if total <= 0:
        return None
    normalized = {opt: weights[opt] / total for opt in options}
    if normalized[chosen] != max(normalized.values()):
        return None
    return [{"option": opt, "p": normalized[opt]} for opt in options], normalized[chosen]


def _build_distribution(options: list[str], answer: dict, raw_choice: str) -> tuple[list[dict], float, float]:
    raw_conf = answer.get("confidence", 0.8)
    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
        raise ValueError("confidence 不是数字")
    provider_conf = min(1.0, max(0.0, float(raw_conf)))
    explicit = _normalized_explicit_scores(answer, options, raw_choice)
    if explicit is not None:
        scores, confidence = explicit
        return scores, confidence, provider_conf
    k = len(options)
    if k == 1:
        return [{"option": options[0], "p": 1.0}], 1.0, provider_conf
    min_winner = min(1.0, (1.0 / k) + 1e-4)
    p_choice = max(provider_conf, min_winner)
    p_other = (1.0 - p_choice) / (k - 1)
    scores = [{"option": opt, "p": p_choice if opt == raw_choice else p_other} for opt in options]
    return scores, p_choice, provider_conf


class ChatFallbackJudge:
    def __init__(self, http, http_for=None, direct_http=None):
        self.http = http
        if http_for is not None:
            self.client_for = bind_http_client(http_for)
        else:
            self.client_for = lambda endpoint, http, direct: direct_http if direct and direct_http is not None else http

    async def judge_many(self, question_ids, inputs, cfg, *, route):
        questions, public = prepare_payload(question_ids, inputs, cfg)
        if not questions:
            return {}
        user_content = json.dumps(
            {"input": public, "questions": questions},
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        if len(user_content.encode("utf-8")) > MAX_REQUEST_BYTES:
            raise AgentError("invalid_request", "判断请求超出长度上限")
        if not route.endpoint or not route.model:
            raise AgentError("invalid_request", "判断器的接口地址或模型尚未配置")
        key = resolve_judge_key(route)
        if not key:
            raise AgentError("unavailable", "判断器密钥尚未配置", True)
        if route.implementation == "openai_responses":
            payload = {
                "model": route.model,
                "instructions": _SYSTEM_PROMPT,
                "input": user_content,
                "max_output_tokens": 1536,
            }
        elif route.implementation == "openai_chat":
            payload = {
                "model": route.model,
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": user_content},
                ],
                "max_tokens": 1536,
            }
        else:
            raise AgentError("invalid_request", "不支持的判断器协议")
        temperature = getattr(route, "temperature", 0.0)
        if temperature is not None:
            payload["temperature"] = temperature
        if format_spec := getattr(route, "response_format", None):
            if route.implementation == "openai_chat":
                payload["response_format"] = format_spec
            else:
                if "json_schema" in format_spec:
                    format_spec = {"type": "json_schema", **format_spec["json_schema"]}
                payload["text"] = {"format": format_spec}
        started = perf_counter()
        try:
            http = self.client_for(route.endpoint, self.http, bool(getattr(route, "direct", False)))
            response = await http.post(
                route.endpoint,
                json=payload,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                timeout=route.timeout_s,
            )
        except httpx.TimeoutException as exc:
            raise AgentError("timeout", "判断器响应超时", True) from exc
        except httpx.RequestError as exc:
            raise AgentError("unavailable", "无法连接判断器", True) from exc

        check_http_response(response)
        try:
            data = response.json()
            text = (
                _extract_responses_text(data)
                if route.implementation == "openai_responses"
                else _extract_chat_text(data)
            )
            parsed = _extract_json_object(text)
            raw_answers = parsed["answers"]
            if not isinstance(raw_answers, list):
                raise ValueError("answers 不是列表")
            names = [item.get("name") if isinstance(item, dict) else None for item in raw_answers]
            expected = {question["name"] for question in questions}
            if (len(names) != len(expected) or any(not isinstance(name, str) for name in names)
                    or set(names) != expected):
                raise ValueError("每题必须有且只有一个答案")
            by_name = dict(zip(names, raw_answers))
            input_tokens, cached_tokens = _usage_tokens(data)
            request_id = response.headers.get("x-request-id") or None
            elapsed = (perf_counter() - started) * 1000
            model_label = f"{route.name}:{route.model}" if getattr(route, "name", "") else f"{route.implementation}:{route.model}"
            results = {}
            for question in questions:
                answer = by_name[question["name"]]
                options = question_options(question)
                choice = _resolve_choice(answer.get("choice"), options)
                scores, confidence, provider_conf = _build_distribution(options, answer, choice)
                results[question["name"]] = JudgeResult(
                    choice=choice,
                    confidence=confidence,
                    scores=scores,
                    provider_confidence=provider_conf,
                    model=model_label,
                    latency_ms=elapsed,
                    input_tokens=input_tokens,
                    cached_tokens=cached_tokens,
                    request_id=request_id,
                )
        except (KeyError, TypeError, ValueError, ValidationError) as exc:
            raise AgentError("invalid_request", "判断器返回的答案格式不符", True) from exc
        return unmap_owner_node(results, question_ids, inputs)
