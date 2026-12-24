"""QQ 收藏表情编号由 Hypo-QQ 分配。"""
import re


def is_qq_saved_sticker(source):
    return source.kind == "saved" and re.fullmatch(r"cf_[A-Za-z0-9_-]+", source.stickerId) is not None
