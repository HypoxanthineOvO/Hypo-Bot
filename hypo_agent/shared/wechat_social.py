"""微信社交工具和适配器共用的参数。"""
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, StrictBool, model_validator
from pydantic.alias_generators import to_camel

from hypo_agent.schema import Model
from .wechat_moments import Interact, ListMoments, Post

Identifier = Annotated[str, Field(min_length=1)]
LabelId = Annotated[int, Field(strict=True, ge=0, le=4294967295)]


class Privacy(Model):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)
    chats_only: StrictBool
    hide_my_posts: StrictBool
    hide_their_posts: StrictBool


class SocialArgs(Model):
    channel_id: Identifier | None = None

    @property
    def reading(self):
        return getattr(self, "action", None) in {"list", "get", "member", "lookup", "avatar", "qr_code"}


class Search(SocialArgs):
    query: Identifier
    group_id: Identifier | None = None

    @property
    def reading(self):
        return True


class Send(SocialArgs):
    recipient_ref: Identifier
    message: str
    privacy: Privacy | None = None


class PrivacyPatch(Model):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)
    chats_only: StrictBool | None = None
    hide_my_posts: StrictBool | None = None
    hide_their_posts: StrictBool | None = None

    @model_validator(mode="after")
    def switches(self):
        if not self.model_fields_set:
            raise ValueError("privacy 至少需要一个开关")
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} 需要布尔值")
        return self


class Contacts(SocialArgs):
    action: Literal["get", "lookup", "refresh", "avatar", "set_remark", "set_privacy", "set_starred",
                    "set_blocked", "set_labels", "delete"]
    contact_id: Identifier | None = None
    contact_ids: list[Identifier] | None = Field(None, min_length=1, max_length=2)
    expected_version: Identifier | None = None
    remark: str | None = Field(None, description="set_remark 显式传 null 清空")
    privacy: PrivacyPatch | None = None
    starred: StrictBool | None = None
    blocked: StrictBool | None = None
    label_ids: list[LabelId] | None = Field(None, description="全部标签编号，[] 清空")
    refresh_avatar: StrictBool = False
    group_id: Identifier | None = Field(None, description="刷新群成员头像时的群 ID")

    @model_validator(mode="after")
    def fields_for_action(self):
        if self.action == "lookup":
            if not self.contact_ids:
                raise ValueError("lookup 需要 contact_ids")
        elif not self.contact_id:
            raise ValueError("需要 contact_id")
        if self.action.startswith("set_"):
            field = "label_ids" if self.action == "set_labels" else self.action[4:]
            if field not in self.model_fields_set or (field != "remark" and getattr(self, field) is None):
                raise ValueError(f"需要 {field}")
        return self

    @property
    def reading(self):
        return super().reading and not self.refresh_avatar


class Labels(SocialArgs):
    action: Literal["list", "create", "rename", "delete", "refresh"]
    label_id: LabelId | None = None
    name: Identifier | None = None

    @model_validator(mode="after")
    def fields_for_action(self):
        if self.action in ("rename", "delete") and self.label_id is None:
            raise ValueError("需要 label_id")
        if self.action in ("create", "rename") and not self.name:
            raise ValueError("需要 name")
        return self


class Groups(SocialArgs):
    action: Literal["list", "get", "member", "refresh", "qr_code", "create", "update", "add_members",
                    "remove_members", "set_my_name", "set_announcement", "clear_announcement", "leave"]
    group_id: Identifier | None = None
    username: Identifier | None = None
    members: list[Identifier] | None = Field(None, min_length=1, max_length=40)
    name: Identifier | None = None
    remark: str | None = None
    saved_to_contacts: StrictBool | None = None
    display_name: str | None = None
    text: str | None = Field(None, min_length=1, max_length=2000)
    refresh_members: StrictBool = False
    search: str | None = None
    limit: int | None = None
    cursor: str | None = None

    @model_validator(mode="after")
    def fields_for_action(self):
        if self.action not in ("list", "create") and not self.group_id:
            raise ValueError("需要 group_id")
        if self.action == "update" and sum(v is not None for v in (
                self.name, self.remark, self.saved_to_contacts)) != 1:
            raise ValueError("更新群信息每次只传 name、remark、saved_to_contacts 之一")
        if self.action == "create" and len(self.members or []) < 2:
            raise ValueError("建群需要至少两名成员")
        field = {"member": "username", "set_my_name": "display_name", "set_announcement": "text",
                 "add_members": "members", "remove_members": "members"}.get(self.action)
        if field and getattr(self, field) is None:
            raise ValueError(f"需要 {field}")
        return self


class Threads(SocialArgs):
    action: Literal["get", "pin", "mute", "fold", "mark_read"]
    conversation_id: Identifier
    pinned: StrictBool | None = None
    muted: StrictBool | None = None
    folded: StrictBool | None = None
    expected_version: Identifier | None = None

    @model_validator(mode="after")
    def fields_for_action(self):
        field = {"pin": "pinned", "mute": "muted", "fold": "folded"}.get(self.action)
        if field and getattr(self, field) is None:
            raise ValueError(f"需要 {field}")
        return self


MODELS = {
    "wechat.moments.list": ListMoments,
    "wechat.moments.interact": Interact,
    "wechat.moments.post": Post,
    "wechat.contacts.search": Search,
    "wechat.contact_requests.send": Send,
    "wechat.contacts.manage": Contacts,
    "wechat.contact_labels": Labels,
    "wechat.groups.manage": Groups,
    "wechat.threads.manage": Threads,
}
