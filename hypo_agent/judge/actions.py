"""生产和离线评测共用的动作题与互斥规则。"""
from dataclasses import dataclass

from hypo_agent.config.models import Question
from hypo_agent.schema import ActionScore


@dataclass(frozen=True)
class Action:
    id: str
    name: str
    text: str
    yes: str
    no: str
    thresholds: tuple[float, ...]

    def question(self):
        return Question(text=self.text, options=["是", "否"], option_descriptions={"是": self.yes, "否": self.no})


ACTIONS = (
    Action("notify_now", "马上提醒", "看到本批消息，助手是否应现在提醒本人？",
        "只看本批当前消息：他人发来、几小时内不处理就会误事的急事（如对方正在等候或事项马上截止），且有具体当下窗口。",
        "无当下窗口、还可等、不是本人要处理的事、本人自己随口说‘等会/马上’的口头承诺、情绪感叹，或已由本人当场处理完；勿被前文带偏。", (.2,.3,.4,.5,.6,.7,.8,.9)),
    Action("follow_up", "等回复，没回就催", "对方是否在等待本人答复，助手应先等、没回再提醒？",
        "只看本批当前消息：他人向本人提出了仍待答复的问题或明确请求，需要本人回应但无需立刻打断，且本批本人尚未回答。",
        "本人自己发的消息一律选否；没有问本人、已经回复或处理、纯寒暄关心、群友互相闲聊、表情或语音占位，勿把任意问句当成待回复。", (.5,.65,.8)),
    Action("update_records", "更新资料", "本批是否明确改变了助手已记录的一项事实，需要更新资料？",
        "已经确定的时间、地址、约定或记录被明确改动；要更新原有记录，而非另建重复事项。",
        "只提出可能改动、只核对旧记录、没有说明旧事实变了，或是新任务/新日程。", (.5,.7,.85)),
    Action("record_todo", "记待办或日程", "本批是否有一件新的待办或约定，要帮本人记下来？",
        "新的可执行事项，已明确要做或约定了时间，例如安排日程、去办事、整理东西。",
        "只是等待答复、随口建议或想法、拟议但未落实、已办完、别人自己的事务或只需改旧记录。", (.5,.65,.8)),
    Action("record_idea", "记想法", "本批是否有本人说出的想法值得记下来？",
        "只看本批当前消息：本批必须有本人亲口说出的具体点子、方案、打算或‘感觉应该怎样’的新思路，值得留下待以后整理。",
        "本批没有本人发言一律选否；他人的话、单纯附和（是的/确实/感觉）、表情、情绪表达、日常闲聊或已有具体排期任务均选否。", (.4,.55,.7)),
    Action("save", "存起来", "本批是否有本人发出的重要资料，助手应保存以便以后查找？",
        "只看本批当前消息：本批本人发出具有后续参考价值的重要资料、文件、链接或明确存档素材。",
        "本批没有本人发言一律选否；他人发的文件链接、随手转发分享、表情、普通闲聊或已办完的口头确认。", (.4,.6,.8)),
    Action("delegate", "交给助手办", "本人是否在本批明确交代助手去做一件事？",
        "只看本批当前消息：本批本人明确指向助手（点名、@ 助手或在与助手私聊内），并交代具体动作。",
        "本批没有本人发言一律选否；本人给别人布置任务、仅提到助手、他人发话或只说自己的想法和待办。", (.5,.7,.85)),
    Action("just_read", "看过就行", "本批是否只用看过，不必执行任何其它动作？",
        "不需提醒、等回复、更新资料、记待办、记想法、存档或交办；例如闲聊、广告、别人之间的事。",
        "至少有一种应执行的动作；只要其中一项需要做，就不能只看过。", (.5,.65,.8)),
)
LOOK = ACTIONS[-1].id
DISPLAY = ("matter", "about_owner")
ACTION_IDS = tuple(a.id for a in ACTIONS)
OWNER_ONLY_ACTIONS = ("record_idea", "save", "delegate")
OTHER_ONLY_ACTIONS = ("follow_up", "notify_now")


def apply_speaker_guards(choices, *, has_owner=None, has_other=None):
    """按本批实际发言主体屏蔽跨主体误报；保留原始概率和 met 供审计。"""
    guarded = choices.copy()
    if has_owner is False:
        for q in OWNER_ONLY_ACTIONS:
            if q in guarded:
                guarded[q] = False
    if has_other is False:
        for q in OTHER_ONLY_ACTIONS:
            if q in guarded:
                guarded[q] = False
    return guarded


def exclusive(choices):
    """原始选择单独留存；其它任一为是时只覆盖看过就行。"""
    if any(choices.get(q) is True for q in ACTION_IDS if q != LOOK) and LOOK in choices:
        return choices | {LOOK: False}
    return choices.copy()


def configured_questions(cfg):
    if not cfg.action_judging:
        return cfg
    return cfg.model_copy(update={"questions": {**{a.id: a.question() for a in ACTIONS}, **cfg.questions}})


def action_scores(results, thresholds, *, questions=None, has_owner=None, has_other=None, speaker_guards=False):
    """只消费通过完整分布校验的答案；成员四舍五入不改变门槛。"""
    questions = questions or {}
    probabilities = {}
    for q in ACTION_IDS:
        question = questions.get(q)
        scores = {item["option"]: item["p"] for item in results[q]["scores"]}
        positive = question.positive_option if question else None
        if positive is None:
            positive = next((option for option in scores if option.casefold() in ("是", "yes", "true")),
                            question.options[0] if question and question.options else "是")
        probabilities[q] = scores.get(positive, 0.0)
    limits = {q: thresholds.get(q, questions[q].threshold if q in questions else .8) for q in ACTION_IDS}
    raw = {q: probabilities[q] >= limits[q] for q in ACTION_IDS}
    filtered = apply_speaker_guards(raw, has_owner=has_owner, has_other=has_other) if speaker_guards else raw
    chosen = exclusive(filtered)
    return {q: ActionScore(probability=probabilities[q], threshold=limits[q], met=raw[q], suggested=chosen[q])
            for q in ACTION_IDS}
