"""联系方式脱敏的共享口径：判断请求和群知识库共用；判断请求只做最小投影，不修改入库原文。

只遮盖真实的联系方式、账号与凭据片段，其余内容原样保留；长度控制交给统一的 TextBudget。
"""
from hypo_agent.shared.text_budget import fit_text

from .brief import BRIEF_MAX_CHARS, redact_text, safe_brief

__all__ = ["redact_text", "redact_bounded", "system_brief", "safe_brief", "fit_text"]


def redact_bounded(text, accounts=(), limit=None, *, how=""):
    # 先打码再按预算取舍，不能把账号截成未识别的碎片。
    masked = redact_text(text, accounts)
    return masked if limit is None else fit_text(masked, limit, how=how)


def system_brief(text, accounts=(), limit=BRIEF_MAX_CHARS):
    return safe_brief(text, accounts, limit)
