from pydantic import model_validator
from hypo_agent.schema import Model, Place


class MemberJoinedRequest(Model):
    place: Place

    @model_validator(mode="after")
    def require_group(self):
        if self.place.kind != "group":
            raise ValueError("新成员事件只能报告群聊")
        return self
