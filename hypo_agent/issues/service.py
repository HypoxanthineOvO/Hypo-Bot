from functools import partial
from hashlib import sha256

from hypo_agent.schema import AgentError, IssueListArgs, IssueListResult, IssueRecord, IssueResult
from .evidence import capture_evidence
from .privacy import sanitize
from .render import render_board
from .store import IssueStore


def summary(item):
    return IssueResult(id=item.id, seq=item.seq, level=item.level, status=item.status, title=item.title)


def evidence_trace(item):
    if item.evidence:
        return item.evidence.bat_id or item.evidence.trace_id
    return None


class IssueService:
    def __init__(self, ctx):
        self.ctx = ctx
        self.store = IssueStore(ctx.store.path)

    def get(self, issue_id):
        return self.store.load().require(issue_id)

    def list(self, args: IssueListArgs | None = None) -> IssueListResult:
        args = args or IssueListArgs()
        matching = [item for item in reversed(self.store.load().records)
                    if (args.status is None or item.status == args.status)
                    and (args.level is None or item.level == args.level)]
        return IssueListResult(items=[summary(item) for item in matching[:args.limit]], total_count=len(matching))

    def _create(self, state, args, *, delivery):
        refs = args.model_dump(include={"trace_id", "bat_id", "dlv_id", "place_key", "query"})
        if delivery and not any(refs.values()):
            refs["dlv_id"] = delivery.id
        elif delivery and not any(refs[key] for key in ("trace_id", "bat_id", "dlv_id")):
            # The batch containing the report would otherwise mask the preceding message.
            refs["exclude_bat_id"] = delivery.trace_id
        evidence = capture_evidence(self.ctx, **refs)
        fields = sanitize(self.ctx, {
            "title": args.title, "description": args.description, "expected_behavior": args.expected_behavior,
            "source_channel": args.source_channel or evidence.channel_id, "tags": args.tags,
        }, evidence.bat_id or evidence.trace_id)
        now = self.ctx.now()
        seq = state.next_seq
        state.next_seq += 1
        item = IssueRecord(id=f"iss_{seq:04d}", seq=seq, level=args.level, evidence=evidence,
                           created_at=now, updated_at=now, **fields)
        state.records.append(item)
        return item

    def _update(self, state, args):
        item = state.require(args.issue_id)
        if item.status == "closed":
            raise AgentError("invalid_request", "已关闭的问题单不能更新")
        changes = args.model_dump(exclude={"issue_id"}, exclude_none=True)
        if not changes:
            raise AgentError("invalid_request", "请填写要更新的字段或备注")
        changes = sanitize(self.ctx, changes, evidence_trace(item))
        note = changes.pop("note", None)
        item.updated_at = self.ctx.now()
        for key, value in changes.items():
            setattr(item, key, value)
        if note is not None:
            item.notes.append({"at": item.updated_at.isoformat(), "text": note})
        return item

    def _close(self, state, args):
        item = state.require(args.issue_id)
        resolution = sanitize(self.ctx, {"resolution": args.resolution}, evidence_trace(item))["resolution"]
        if item.status == "closed":
            if item.resolution == resolution and bool(item.regression_candidate) == args.save_regression:
                return item
            raise AgentError("invalid_request", "问题单已经关闭")
        item.status = "closed"
        item.resolution = resolution
        item.closed_at = item.updated_at = self.ctx.now()
        if args.save_regression:
            item.regression_candidate = {
                "issue_id": item.id,
                "input_scenario": item.evidence.raw_messages if item.evidence else [],
                "original_behavior": item.description,
                "expected_behavior": item.expected_behavior,
                "closed_at": item.closed_at.isoformat(),
            }
            state.regression_order.append(item.id)
        return item

    def _mutate(self, action, args, *, tool_key=None):
        state = self.store.load()
        key = sha256(tool_key.encode()).hexdigest() if tool_key is not None else None
        if key is not None and key in state.effects:
            return state.effects[key]
        item = action(state, args)
        if key is not None:
            result = summary(item)
            state.effects[key] = result
            self.store.save(state, item)
            return result
        self.store.save(state, item)
        return item

    def create(self, args, *, delivery=None, tool_key=None):
        return self._mutate(partial(self._create, delivery=delivery), args, tool_key=tool_key)

    def update(self, args, *, tool_key=None):
        return self._mutate(self._update, args, tool_key=tool_key)

    def close(self, args, *, tool_key=None):
        return self._mutate(self._close, args, tool_key=tool_key)

    def board(self):
        return render_board(self.store.load().records, self.ctx.now())

    def render_tg_board(self) -> str:
        return self.board().text
