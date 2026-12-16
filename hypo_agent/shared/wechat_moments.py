"""朋友圈工具和适配器共用的请求参数。"""
from typing import Annotated, Literal, get_args

from pydantic import ConfigDict, Field, StrictBool, model_validator

from hypo_agent.schema import Model

Id = Annotated[str, Field(min_length=1)]
Limit = Annotated[int, Field(strict=True, ge=1, le=100)]
ShareKind = Literal["link", "article", "channels_video", "channels_live", "lite_app", "note"]


class Moments(Model):
    action: str
    channel_id: Id | None = None
    moment_id: Id | None = None

    @property
    def reading(self):
        return self.action in {"feed", "detail", "media", "notices"}

    @model_validator(mode="after")
    def target(self):
        if self.action not in {"feed", "notices", "mark_notices_read", "publish"} and not self.moment_id:
            raise ValueError(f"{self.action} 需要 moment_id")
        return self


class ListMoments(Moments):
    action: Literal["feed", "detail", "media"]
    author: Id | None = None
    media_index: int = Field(0, strict=True, ge=0)
    variant: Literal["full", "thumb"] = "full"
    before: Id | None = None
    limit: Limit | None = None
    refresh: StrictBool | None = None


class Reply(Model):
    id: Id
    user: Id


class Interact(Moments):
    action: Literal["like", "unlike", "comment", "delete_comment", "notices", "mark_notices_read"]
    text: Id | None = None
    reply_to: Id | Reply | None = Field(None, description="所回复的评论 ID 或详情中的 replyTo 对象")
    comment_id: Id | None = None
    unread: StrictBool | None = None
    before: Id | None = None
    limit: Limit | None = None

    @model_validator(mode="after")
    def fields_for_action(self):
        if self.action == "comment" and not (self.text or "").strip():
            raise ValueError("comment 需要 text")
        if self.action == "delete_comment" and not self.comment_id:
            raise ValueError("delete_comment 需要 comment_id")
        return self


class Visibility(Model):
    model_config = ConfigDict(populate_by_name=True)
    kind: Literal["everyone", "only_me", "visible_to", "hidden_from"]
    users: list[Id] | None = None
    label_ids: list[Annotated[int, Field(strict=True, ge=0, le=4294967295)]] | None = Field(
        None, alias="labelIds")


class Post(Moments):
    action: Literal["publish", "delete"]
    kind: Literal["text", "images", "video", "share"] | ShareKind = "text"
    text: str = ""
    file_paths: list[Id] | None = Field(None, min_length=1)
    file_ids: list[Id] | None = Field(None, min_length=1)
    share: dict | None = Field(None, description="分享卡片。link/article 传 title、url，channels_video 传 "
                              "objectId、objectNonceId，channels_live 传 liveId、username、objectId、nonceId。")
    mentions: list[Id] | None = Field(None, max_length=10)
    visibility: Visibility | None = None

    @model_validator(mode="after")
    def fields_for_action(self):
        if self.action == "delete":
            return self
        if self.visibility:
            if self.visibility.kind == "only_me" and self.mentions:
                raise ValueError("仅自己可见时不能传 mentions")
            if self.visibility.kind in ("everyone", "only_me") and (
                    self.visibility.users is not None or self.visibility.label_ids is not None):
                raise ValueError("visibility.users 和 labelIds 仅用于 visible_to 或 hidden_from")
        if self.kind in ("images", "video"):
            if bool(self.file_ids) == bool(self.file_paths):
                raise ValueError("请提供 file_paths 或 file_ids 之一")
            if len(self.file_ids or self.file_paths) > (9 if self.kind == "images" else 1):
                raise ValueError("最多 9 张图片或 1 个视频")
        elif self.file_ids or self.file_paths:
            raise ValueError("file_paths 和 file_ids 仅用于 images 或 video")
        if self.kind == "text" and not self.text.strip():
            raise ValueError("纯文字动态需要 text")
        if self.kind in ("text", "images", "video"):
            if self.share is not None:
                raise ValueError("分享卡片请使用 kind=share")
        else:
            card = self.share or {}
            kind = card.get("kind", self.kind)
            if kind not in get_args(ShareKind) or self.kind not in ("share", kind):
                raise ValueError("需要匹配的 share.kind")
            required = {
                "link": ("title", "url"), "article": ("title", "url"),
                "channels_video": ("objectId", "objectNonceId"),
                "channels_live": ("liveId", "username", "objectId", "nonceId"),
                "lite_app": ("title", "liteAppId"), "note": ("title", "favoriteId", "items"),
            }
            for field in required[kind]:
                if field not in card or card[field] in (None, ""):
                    raise ValueError(f"{kind} 需要 share.{field}")
            if "paths" in card or "sources" in card or "source" in card:
                raise ValueError("分享卡片不能指定媒体上传路径")
        return self
