"""控制台按批次当前含义筛选，不改存储中的判断标签。"""
from .names import UNJUDGED_CATEGORY_ID, UNJUDGED_CATEGORY_NAME

INTERNAL_CATEGORY_ID = 'internal'
INTERNAL_CATEGORY_NAME = '系统内部'
UNJUDGED_ROUTED_ID = 'unjudged'
UNJUDGED_ROUTED_NAME = '未经判断'


def category_of(ctx, batch, events):
    if events and all(event.kind != 'message' for event in events):
        return INTERNAL_CATEGORY_ID, INTERNAL_CATEGORY_NAME
    category = batch.tags.matter.category if batch.tags else UNJUDGED_CATEGORY_ID
    if (category == UNJUDGED_CATEGORY_ID and batch.tags and batch.status != 'waiting_judge'
            and batch.tags.route.action in {'direct', 'director'} and '未经判断' in batch.tags.route.reason):
        return UNJUDGED_ROUTED_ID, UNJUDGED_ROUTED_NAME
    name = (UNJUDGED_CATEGORY_NAME if category == UNJUDGED_CATEGORY_ID else
            ctx.config.current.judges.categories.get(category, UNJUDGED_CATEGORY_NAME))
    return category, name
