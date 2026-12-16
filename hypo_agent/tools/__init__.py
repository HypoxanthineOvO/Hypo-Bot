import asyncio
from weakref import WeakValueDictionary
from hypo_agent.schema import *
from hypo_agent.nodes.tool_notes import CHAT_TOOLS, DIRECTOR_TOOLS, MANAGER_TOOLS
from .dispatch import dispatch
from . import wechat
from .service import register, start, stop, node_token, identify, identify_mcp, revoke_node_token
from .invocation import invoke, _invoke_locked, effect_id
from .audit import description

DIRECTOR_ONLY = set(DIRECTOR_TOOLS) - set(MANAGER_TOOLS)


class Tools:
    wechat = wechat
    dispatch, register, start, stop = dispatch, register, start, stop
    node_token, identify, identify_mcp, revoke_node_token = node_token, identify, identify_mcp, revoke_node_token
    invoke, _invoke_locked = invoke, _invoke_locked
    effect_id = staticmethod(effect_id)
    description = staticmethod(description)

    def __init__(self, ctx):
        self.ctx = ctx
        self.mcp = None
        self.mcp_lifespan = None
        self.locks = WeakValueDictionary()
        self.outbox_locks = WeakValueDictionary()
        self.cross_pending = {}


def build(ctx):
    from .proposal_hook import build_hook
    ctx.ask_hooks.append(build_hook(ctx))
    return Tools(ctx)
