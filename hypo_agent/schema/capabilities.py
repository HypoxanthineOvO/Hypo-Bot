from typing import Literal
from pydantic import Field, model_validator
from .base import Model, Error, Label
from .work import Transport


class Capability(Model):
    id: str
    title: str
    description: str
    input_schema: dict
    output_schema: dict
    effect: Literal["read", "write", "act"]
    labels: list[Label] = Field(default_factory=list)
    gate: Literal["free", "ask"] = "free"
    allow: dict | None = None
    supports_status_query: bool = False
    transport: Transport
    value_names: dict[str, dict[str, str]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def gate_policy(cls, data):
        if isinstance(data, dict):
            effect = data.get("effect")
            if effect == "write" and "gate" not in data:
                raise ValueError("write 能力必须明确指定 gate")
        return data


class CapCall(Model):
    id: str
    trace_id: str
    dlv_id: str
    from_node: str
    capability_id: str
    args: dict
    status: Literal["received", "waiting_ask", "running", "ok", "failed", "denied", "unknown"]
    result: dict | None = None
    labels: list[Label] = Field(default_factory=list)
    last_error: Error | None = None
