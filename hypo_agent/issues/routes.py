from typing import Annotated

from fastapi import APIRouter, Depends, Query

from hypo_agent.core.auth import console_auth
from hypo_agent.schema import (
    IssueBoardResult, IssueCloseArgs, IssueCloseFields, IssueCreateArgs, IssueListArgs, IssueListResult,
    IssueRecord, IssueUpdateArgs, IssueUpdateFields,
)
from .service import IssueService


def register_issues(app, ctx):
    router = APIRouter(prefix="/v1/issues", dependencies=[Depends(console_auth(ctx))])
    service = IssueService(ctx)

    @router.get("", response_model=IssueListResult)
    async def list_issues(args: Annotated[IssueListArgs, Query()]):
        return service.list(args)

    @router.get("/board", response_model=IssueBoardResult)
    async def issue_board():
        return service.board()

    @router.get("/{issue_id}", response_model=IssueRecord)
    async def get_issue(issue_id: str):
        return service.get(issue_id)

    @router.post("", response_model=IssueRecord)
    async def create_issue(body: IssueCreateArgs):
        return service.create(body)

    @router.patch("/{issue_id}", response_model=IssueRecord)
    async def update_issue(issue_id: str, body: IssueUpdateFields):
        return service.update(IssueUpdateArgs(issue_id=issue_id, **body.model_dump()))

    @router.post("/{issue_id}/close", response_model=IssueRecord)
    async def close_issue(issue_id: str, body: IssueCloseFields):
        return service.close(IssueCloseArgs(issue_id=issue_id, **body.model_dump()))

    app.include_router(router)
