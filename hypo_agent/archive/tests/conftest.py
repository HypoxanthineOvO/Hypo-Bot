import hashlib
import json
from unittest.mock import AsyncMock
import pytest
from hypo_agent.archive.guide_proposals import meta_put
from hypo_agent.schema import ArchiveWriteArgs, ArchiveWriteResult, AskOwnerArgs, Guide, Quote, new_id


@pytest.fixture
def guide_case(ctx, monkeypatch):
    source = Quote(id=new_id("qt"), speaker=ctx.owner().id, text="以后按新方式处理。",
                   event_id="evt_source", at=ctx.now())
    ctx.store.quotes.put(source)
    director = ctx.nodes.director()
    old = ctx.store.guides.list()[0]
    args = ArchiveWriteArgs(kind="guide", data={"id": old.id, "title": "判断方式测试",
        "applies_to": "all", "body": "批准后使用的新全文"}, source_refs=[source.id])
    def enqueue(note):
        assert not ctx.store.db.in_transaction
        return note
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock(side_effect=enqueue))
    return director, old, args


@pytest.fixture
def legacy_guide(ctx):
    async def seed(node, old, args):
        ask_id = new_id("ask")
        fingerprint = hashlib.sha256(json.dumps([node.id, "system", args.model_dump()],
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        draft = Guide.model_validate({**old.model_dump(), **args.data, "source_refs": args.source_refs,
            "version": old.version + 1})
        result = ArchiveWriteResult(id=old.id, version=draft.version, status="waiting_ask", ask_id=ask_id)
        meta_put(ctx, "guide_request:" + ask_id, {"fingerprint": fingerprint, "result": result.model_dump()})
        meta_put(ctx, "guide_proposal:" + ask_id,
                 {"guide": draft.model_dump(mode="json"), "base": old.model_dump(mode="json")})
        await ctx.gate.ask("system", node.id, AskOwnerArgs(question="旧判断方式提议是否同意？",
            options=["同意", "拒绝"], context={"who": "", "where": "", "quote": "", "guess": ""}),
            ask_id=ask_id, notify=False, bound_kind="guide_proposal")
        return result
    return seed
