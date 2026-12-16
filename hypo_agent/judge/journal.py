"""判断的标题和可校验明细，输入仅保留实际发送给模型的部分。"""
from hypo_agent.schema import AgentError, JudgeDetail
from .display import render_question
from .protocol import question_options, questions_for


TITLES = {"matter": "事项判断", "about_owner": "与本人关系", "needs_action": "是否需要处理",
          "urgent": "紧急程度", "mention_intent": "点名助手的意图", "chime_in": "群聊主动插话判断",
          "owner_node": "归属判断", "gate_review": "发出前复查"}


def journal_inputs(inputs, *, shared):
    return {k: v for k, v in inputs.items()
            if not k.startswith("_") and (not shared or k not in ("history", "place_context"))}


def success_detail(id, result, cfg, inputs, *, shared=False):
    question = questions_for([id], inputs, cfg)[0]
    return JudgeDetail(question_id=id, question=render_question(cfg.questions[id].text, inputs),
        inputs=journal_inputs(inputs, shared=shared),
        options=question_options(question), scores=result.scores,
        choice=result.choice, confidence=result.confidence, provider_confidence=result.provider_confidence,
        threshold=cfg.questions[id].threshold, model=result.model, latency_ms=result.latency_ms,
        input_tokens=result.input_tokens, cached_tokens=result.cached_tokens, request_id=result.request_id,
        impl="fake" if cfg.implementation == "fake" else "real")


def failure_detail(id, cfg, inputs, error, latency_ms, attempted, *, shared=False):
    question = cfg.questions.get(id)
    text, options = "", []
    if question:
        text = question.text
        options = inputs.get("_options", question.options)
        if isinstance(options, dict):
            options = options.get(id, question.options)
        try:
            text = render_question(text, inputs)
        except AgentError:
            pass
    return JudgeDetail(question_id=id, question=text, options=options,
        inputs=journal_inputs(inputs, shared=shared),
        threshold=question.threshold if question else None, error=error,
        latency_ms=latency_ms if attempted else None,
        impl=("fake" if cfg.implementation == "fake" else "real") if attempted else "none")
