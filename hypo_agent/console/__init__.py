from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from hypo_agent.schema import *
from hypo_agent.core.auth import console_auth
from .queries import traces, trace, facets
from .health import overview
from .architecture import architecture_response
from .presentation import asks as query_asks
from .actions import say as submit_say, answer as submit_answer, digest as query_digest
from .readonly import read_console
from .ops_events import ingest_ops_event
from .stream import journal_stream, open_stream_page
from hypo_agent import followup, knowledge, reports


class Console:
    def __init__(self, ctx):
        self.ctx = ctx

    async def read(self, query, *args, **kwargs):
        return await read_console(self.ctx, query, *args, **kwargs)

    def register(self, app):
        ctx = self.ctx
        router = APIRouter(prefix="/v1/console", dependencies=[Depends(console_auth(ctx))])

        @router.get("/traces", response_model=TracesResponse)
        async def list_traces(request: Request, before: str | None = None,
                              limit: int = Query(20, ge=1, le=100), category: str | None = None,
                              node: str | None = None, person: str | None = None,
                              outcome: str | None = None):
            # 结果和模块的 OpenAPI 声明由核心补入，这里不重复声明。
            return await read_console(ctx, traces, before, limit, category, node, person, outcome,
                                      result=request.query_params.get('result'), module=request.query_params.get('module'))

        @router.get("/traces/{bat_id}", response_model=TraceResponse)
        async def get_trace(bat_id: str):
            return await read_console(ctx, trace, bat_id)

        @router.get("/facets", response_model=FacetsResponse)
        async def get_facets():
            return await read_console(ctx, facets)

        @router.get("/overview", response_model=OverviewResponse)
        async def get_overview():
            return await overview(ctx)

        @router.get("/architecture", response_model=ArchitectureResponse)
        async def get_architecture():
            return await architecture_response(ctx)

        @router.get("/asks", response_model=AsksResponse)
        async def asks(status: str | None = None):
            return AsksResponse(items=await read_console(ctx, query_asks, status))

        @router.get("/digest", response_model=DigestResponse)
        async def digest():
            return await read_console(ctx, query_digest)

        @router.get("/followups", response_model=FollowUpsResponse)
        async def followups(limit: int = Query(200, ge=1, le=1000)):
            return followup.response(ctx, limit)

        @router.get("/knowledge", response_model=KnowledgeResponse)
        async def list_knowledge(status: str | None = None, place: str | None = None,
                                 limit: int = Query(300, ge=1, le=1000)):
            if status not in (None, "unconfirmed", "confirmed", "rejected"):
                raise AgentError("invalid_request", "状态不正确")
            return knowledge.response(ctx, status, place, limit)

        @router.post("/knowledge/{entry_id}/confirm", response_model=KnowledgeDecision)
        async def confirm_knowledge(entry_id: str):
            return KnowledgeDecision(item=knowledge.decide(ctx, entry_id, "confirmed"))

        @router.post("/knowledge/{entry_id}/reject", response_model=KnowledgeDecision)
        async def reject_knowledge(entry_id: str):
            return KnowledgeDecision(item=knowledge.decide(ctx, entry_id, "rejected"))

        @router.get("/reports", response_model=ReportsResponse)
        async def list_reports(date: str | None = None, limit: int = Query(100, ge=1, le=500)):
            return ReportsResponse(items=reports.list_reports(ctx.store.path, date=date, limit=limit))

        @router.get("/reports/{report_path:path}", response_model=ReportDetail)
        async def get_report(report_path: str):
            return reports.read_report(ctx.store.path, report_path)

        @router.post("/say", response_model=SayResponse)
        async def say(body: SayRequest):
            return await submit_say(ctx, body.text)

        @router.post("/ops-events", response_model=OpsEventResponse)
        async def ops_event(body: OpsEventRequest):
            return await ingest_ops_event(ctx, body)

        @router.post("/asks/{ask_id}/answer", response_model=AnswerResponse)
        async def answer(ask_id: str, body: AnswerRequest):
            return await submit_answer(ctx, ask_id, body.choice, body.note)

        @router.post("/persons/{person_id}/accounts/verify", response_model=AccountVerifyResponse)
        async def verify_account(person_id: str, body: AccountVerifyRequest):
            from hypo_agent.store.account_verification import verify_pending_account
            person, journal_id = verify_pending_account(ctx, person_id, body.channel_id, body.account)
            ref = next(a.confirmed_ref for a in person.accounts
                       if (a.channel_id, a.account) == (body.channel_id, body.account))
            return AccountVerifyResponse(person_id=person.id, journal_id=journal_id, confirmed_ref=ref,
                                         pending_count=len(person.pending_accounts))

        @router.get("/stream", response_class=StreamingResponse, responses={200: {
            "content": {"text/event-stream": {"schema": {"$ref": "#/components/schemas/JournalEntry"}}},
            "description": "每条 event: journal 的 data 是 JournalEntry；id 支持续读"}})
        async def stream(request: Request, after: str | None = None):
            cursor = request.headers.get("last-event-id") or after
            rowid, page = await read_console(ctx, open_stream_page, cursor or "latest")
            return StreamingResponse(journal_stream(ctx, request, rowid, page), media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

        app.include_router(router)


def build(ctx):
    return Console(ctx)
