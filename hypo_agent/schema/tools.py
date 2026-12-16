from .tool_args import *
from .tool_more import *
from .tool_results import *
from .issues import IssueCloseArgs, IssueCreateArgs, IssueListArgs, IssueListResult, IssueResult, IssueUpdateArgs
from .commentary import CommentarySayArgs, CommentarySayResult

# 工具名映射是 MCP、假会话和导出共同使用的入口。
TOOL_MODELS = {
    "archive.search": (ArchiveSearchArgs, ArchiveSearchResult),
    "archive.read": (ArchiveReadArgs, ArchiveReadResult),
    "archive.write": (ArchiveWriteArgs, ArchiveWriteResult),
    "context.messages": (ContextMessagesArgs, ContextMessagesResult),
    "context.notices": (ContextNoticesArgs, ContextNoticesResult),
    "capability.list": (CapabilityListArgs, CapabilityListResult),
    "capability.call": (CapabilityCallArgs, CapabilityCallResult),
    "outbox.send": (OutboxSendArgs, OutboxSendResult),
    "commentary.say": (CommentarySayArgs, CommentarySayResult),
    "ask.owner": (AskOwnerArgs, AskOwnerResult),
    "task.open": (TaskOpenArgs, TaskResult),
    "task.update": (TaskUpdateArgs, TaskResult),
    "task.close": (TaskCloseArgs, TaskResult),
    "task.list": (TaskListArgs, TaskListResult),
    "route.handoff": (HandoffArgs, HandoffResult),
    "worker.spawn": (WorkerSpawnArgs, WorkerSpawnResult),
    "worker.inject": (WorkerInjectArgs, WorkerInjectResult),
    "node.propose": (NodeProposeArgs, ProposeResult),
    "people.propose": (PeopleProposeArgs, ProposeResult),
    "ask.answer": (AskAnswerArgs, AskAnswerResult),
    "owner.delegation": (OwnerDelegationArgs, OwnerDelegationResult),
    "grant.standing": (StandingGrantArgs, StandingGrantResult),
    "issue.create": (IssueCreateArgs, IssueResult),
    "issue.update": (IssueUpdateArgs, IssueResult),
    "issue.close": (IssueCloseArgs, IssueResult),
    "issue.list": (IssueListArgs, IssueListResult),
}
