"""批量问题的配置校验与完整结果校验。"""
from pydantic import ValidationError
from hypo_agent.schema import AgentError, JudgeResult
from .display import render_question


def questions_for(ids, inputs, cfg):
    overrides = inputs.get("_option_descriptions", {})
    if not isinstance(overrides, dict) or any(not isinstance(v, str) for v in overrides.values()):
        raise AgentError("invalid_request", "判断问题的选项说明格式不符")
    questions = []
    for id in ids:
        question = cfg.questions.get(id)
        if question is None:
            raise AgentError("invalid_request", "判断问题尚未配置")
        if id in inputs.get("_noul_questions", ()):
            questions.append({"type": "noul", "name": id, "instructions": render_question(question.text, inputs)})
            continue
        options = inputs.get("_options", question.options)
        if isinstance(options, dict):
            options = options.get(id, question.options)
        if not options or any(not isinstance(o, str) for o in options):
            raise AgentError("invalid_request", "判断问题没有有效可选项")
        choices = [{"value": option, "description": overrides.get(option, "").strip()
                    or question.option_descriptions.get(option, "").strip() or option} for option in options]
        questions.append({"type": "choice", "name": id, "instructions": render_question(question.text, inputs),
                          "choices": choices})
    return questions


def question_options(question):
    return ["yes", "no"] if question["type"] == "noul" else [c["value"] for c in question["choices"]]


def validate_distribution(result, options):
    scores = {score.option: score.p for score in result.scores}
    if set(scores) != set(options) or len(result.scores) != len(options):
        raise AgentError("invalid_request", "判断器未返回全部选项的概率")
    selected = scores[result.choice]
    if selected != max(scores.values()) or abs(selected - result.confidence) > 1e-6:
        raise AgentError("invalid_request", "选中项和把握与概率分布不一致")


def validate_results(ids, results, inputs, cfg):
    if set(results) != set(ids):
        raise AgentError("invalid_request", "判断器没有完整返回各问的答案")
    questions = questions_for(ids, inputs, cfg)
    for question in questions:
        result = results[question["name"]]
        options = question_options(question)
        if result.choice not in options:
            raise AgentError("invalid_request", "判断器的答案不在可选项里")
        validate_distribution(result, options)
    return results


def _non_negative_int(value):
    return value if type(value) is int and value >= 0 else None


def _usage_tokens(data):
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None, None
    details = usage.get("input_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if cached is None:
        cached = usage.get("cached_tokens")
    return _non_negative_int(usage.get("input_tokens")), _non_negative_int(cached)


def parse_answers(data, questions, latency_ms, *, request_id=None):
    try:
        if not isinstance(data["model"], str) or not data["model"]:
            raise ValueError("模型名不符")
        input_tokens, cached_tokens = _usage_tokens(data)
        results = {}
        for question in questions:
            answers = [a for a in data["answers"] if a["name"] == question["name"]]
            if len(answers) != 1 or answers[0]["type"] != question["type"]:
                raise ValueError("答案类型或数量不符")
            answer = answers[0]
            if question["type"] == "noul":
                probability = answer["noul"]
                if type(probability) not in (int, float) or not 0 <= probability <= 1:
                    raise ValueError("是非题概率不符")
                results[question["name"]] = JudgeResult(
                    choice="yes" if probability >= .5 else "no", confidence=max(probability, 1 - probability),
                    scores=[{"option": "yes", "p": probability}, {"option": "no", "p": 1 - probability}],
                    model=data["model"], latency_ms=latency_ms,
                    input_tokens=input_tokens, cached_tokens=cached_tokens, request_id=request_id)
                continue
            if answer["choice"] not in [c["value"] for c in question["choices"]]:
                raise ValueError("答案不在可选项里")
            provider_confidence = answer["confidence"]
            if isinstance(provider_confidence, bool) or not isinstance(provider_confidence, (int, float)):
                raise ValueError("服务把握不是数字")
            probabilities = answer["probabilities"]
            if not isinstance(probabilities, list) or any(isinstance(s["probability"], bool)
                    or not isinstance(s["probability"], (int, float)) for s in probabilities):
                raise ValueError("概率格式不符")
            scores = [{"option": s["value"], "p": s["probability"]} for s in probabilities]
            confidence = next((s["p"] for s in scores if s["option"] == answer["choice"]), None)
            result = JudgeResult(choice=answer["choice"], confidence=confidence, scores=scores,
                provider_confidence=provider_confidence, model=data["model"], latency_ms=latency_ms,
                input_tokens=input_tokens, cached_tokens=cached_tokens, request_id=request_id)
            validate_distribution(result, [c["value"] for c in question["choices"]])
            results[question["name"]] = result
        return results
    except (KeyError, TypeError, ValueError, ValidationError) as exc:
        raise AgentError("invalid_request", "判断器返回的答案格式不符") from exc
