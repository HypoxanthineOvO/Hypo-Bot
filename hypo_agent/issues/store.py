from contextlib import suppress
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import Field

from hypo_agent.schema import AgentError, IssueRecord, IssueResult, Model
from .render import filename, json_text, render_index, render_item


class IssueState(Model):
    next_seq: int = 1
    revision: int = 0
    records: list[IssueRecord] = Field(default_factory=list)
    effects: dict[str, IssueResult] = Field(default_factory=dict)
    regression_order: list[str] = Field(default_factory=list)

    def require(self, issue_id):
        for item in self.records:
            if item.id == issue_id:
                return item
        raise AgentError("not_found", "问题单不存在")


def atomic_write(path: Path, text: str):
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def refresh(path, text):
    with suppress(FileNotFoundError):
        if path.read_text(encoding="utf-8") == text:
            return
    atomic_write(path, text)


class IssueStore:
    """核心 Store 已持有数据目录的写锁。问题单读写走同一线程，无异步切换点。"""

    def __init__(self, data_dir):
        self.path = data_dir / "issues"
        self.state_path = self.path / "issues.json"
        self.rendered_path = self.path / ".rendered-revision"

    def load(self):
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return IssueState()
        state = IssueState.model_validate_json(raw)
        with suppress(FileNotFoundError):
            if self.rendered_path.read_text(encoding="utf-8") == str(state.revision):
                return state
        self.render(state)
        return state

    def save(self, state, item):
        self.path.mkdir(mode=0o700, exist_ok=True)
        ignore = self.path / ".gitignore"
        if not ignore.exists():
            # Protect generated content even when a custom data directory sits inside a checkout.
            atomic_write(ignore, "*\n")
        state.revision += 1
        atomic_write(self.state_path, state.model_dump_json(indent=2) + "\n")
        self.render(state, changed_item=item)

    def render(self, state, *, changed_item=None):
        items = self.path / "items"
        items.mkdir(mode=0o700, exist_ok=True)
        for item in state.records if changed_item is None else [changed_item]:
            refresh(items / filename(item), render_item(item))
        if state.regression_order:
            candidates = {item.id: item.regression_candidate for item in state.records if item.regression_candidate}
            # The JSONL derives from committed records so a retry cannot append a duplicate or partial line.
            refresh(self.path / "regression-candidates.jsonl",
                    "".join(json_text(candidates[issue_id]) + "\n" for issue_id in state.regression_order))
        refresh(self.path / "INDEX.md", render_index(state.records))
        atomic_write(self.rendered_path, str(state.revision))
