from pathlib import Path
from time import perf_counter
import yaml
from hypo_agent.schema import AgentError, JudgeResult


def pick(data, question, text, category=None):
    answer = data.get("defaults", {}).get(question)
    if question == "matter" and answer is None:
        answer = data.get("default")
    for row in data.get("rules", []):
        if row.get("question", "matter") != question:
            continue
        if (any(k in text for k in row.get("keywords", []))
                or category is not None and category in row.get("categories", [])):
            return row
    return answer


def distribution(options, choice, confidence):
    if not options or len(options) != len(set(options)) or choice not in options:
        raise ValueError("假判断缺少完整选项")
    if isinstance(confidence, bool) or not 0 <= confidence <= 1:
        raise ValueError("假判断把握不符")
    remaining = (1 - confidence) / (len(options) - 1) if len(options) > 1 else 0
    if (len(options) == 1 and confidence != 1) or remaining > confidence + 1e-6:
        raise ValueError("夹具的选中项不是最大概率")
    return [{"option": option, "p": confidence if option == choice else remaining} for option in options]


class FakeJudge:
    def __init__(self, fixture):
        self.fixture = Path(fixture) if fixture is not None else None
        self._available = True

    @property
    def available(self):
        return self._available

    def set_available(self, available: bool):
        self._available = available

    async def judge(self, question_id: str, inputs: dict):
        return (await self.judge_many([question_id], inputs))[question_id]

    async def judge_many(self, question_ids: list[str], inputs: dict):
        ids = list(dict.fromkeys(question_ids))
        if not ids:
            return {}
        if not self.available:
            raise AgentError("unavailable", "判断器暂时不可用", True)
        started = perf_counter()
        try:
            data = (yaml.safe_load(self.fixture.read_text()) or {}) if self.fixture is not None else {}
            defaults = yaml.safe_load(Path(__file__).with_name("judge_defaults.yaml").read_text())
            text = str(inputs.get("text", ""))
            matter = pick(data, "matter", text) or pick(defaults, "matter", text)
            category = matter["choice"] if matter else None
            results = {}
            for id in ids:
                answer = pick(data, id, text, category) or pick(defaults, id, text, category)
                if answer is None:
                    raise ValueError("问题没有假答案")
                options = inputs.get("_options", data.get("options", defaults["options"]))
                if isinstance(options, dict):
                    options = options.get(id, defaults["options"].get(id, []))
                if self.fixture is None and id == "owner_node":
                    answer = {"choice": "none", "confidence": 1 if len(options) == 1 else .5}
                scores = distribution(options, answer["choice"], answer["confidence"])
                results[id] = JudgeResult(choice=answer["choice"], confidence=answer["confidence"],
                    scores=scores, model="fake-fixture-keywords", latency_ms=(perf_counter() - started) * 1000)
            return results
        except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError) as exc:
            raise AgentError("invalid_request", "判断器假答案文件格式不符") from exc
