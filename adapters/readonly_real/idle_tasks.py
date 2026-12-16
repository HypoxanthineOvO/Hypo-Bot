"""Chat-facing access to the configured idle task document."""

from pathlib import Path
from typing import Literal

from pydantic import Field

from hypo_agent.config.models import IdleTaskSpec
from hypo_agent.gate.secrets import redact_secrets
from hypo_agent.shared.text_budget import fit_text
from hypo_agent.proactive.idle_tasks_doc import (
    IdleTasksFileError, generate_task_id, load_idle_tasks_file, mutate_idle_tasks_file,
)
from hypo_agent.proactive.state import State

from . import ReadError
from .config import Settings, StableId, Strict

PREVIEW_CHARS = 400


class IdleTasksListArgs(Strict):
    task_id: str | None = None
    include_disabled: bool = True
    include_prompt: bool = False


class IdleTaskUpsertArgs(Strict):
    id: StableId | None = None
    title: str | None = Field(default=None, min_length=1, max_length=120)
    prompt: str | None = Field(default=None, min_length=1, max_length=4000)
    kind: Literal["research", "deep_dive", "repo_cleanup", "prototype"] | None = None
    approval: Literal["auto", "propose"] | None = None
    cooldown_hours: int | None = Field(default=None, ge=1, le=720)
    required_pools: list[str] | None = None
    preferred_providers: list[str] | None = None
    pool_strategy: Literal["any", "all"] | None = None
    enabled: bool | None = None


class IdleTaskRemoveArgs(Strict):
    id: StableId


def _redact_warnings(warnings: list[dict]) -> list[dict]:
    return [{**warning, "heading": redact_secrets(warning["heading"])} for warning in warnings]


def _serialize(task: IdleTaskSpec, runs: dict[str, dict], *, include_prompt: bool = False) -> dict:
    prompt = redact_secrets(task.prompt)
    last_run = runs.get(task.id)
    if last_run is not None:
        last_run = {**last_run, "summary": redact_secrets(last_run["summary"])}
    item = {
        **task.model_dump(exclude={"prompt"}),
        "title": redact_secrets(task.title),
        "last_run": last_run,
        "prompt_preview": fit_text(" ".join(prompt.split()), PREVIEW_CHARS, how="include_prompt"),
    }
    if include_prompt:
        item["prompt"] = prompt
    return item


class IdleTasksService:
    def __init__(self, settings: Settings):
        if not settings.idle_tasks_file:
            raise ReadError("idle_tasks_unconfigured", 500)
        self.settings = settings
        self.tasks_path = Path(settings.idle_tasks_file).expanduser()
        self.state = State(settings.proactive_state_db_path)

    def list(self, args: IdleTasksListArgs) -> dict:
        parsed = load_idle_tasks_file(self.tasks_path)
        runs = self.state.list_idle_task_runs()
        metadata = {"warnings": _redact_warnings(parsed.warnings), "tasks_file": str(self.tasks_path)}
        if args.task_id is not None:
            task = next((task for task in parsed.tasks if task.id == args.task_id), None)
            return {
                "task": _serialize(task, runs, include_prompt=True) if task is not None else None,
                **metadata,
            }
        return {
            "tasks": [_serialize(task, runs, include_prompt=args.include_prompt)
                      for task in parsed.tasks if args.include_disabled or task.enabled],
            "total": len(parsed.tasks),
            "enabled_count": sum(task.enabled for task in parsed.tasks),
            **metadata,
        }

    def _mutate(self, mutator):
        try:
            _, result = mutate_idle_tasks_file(self.tasks_path, mutator)
        except IdleTasksFileError as exc:
            raise ReadError("invalid_tasks_file", 409, details={"warnings": _redact_warnings(exc.warnings)}) from exc
        return result

    def upsert(self, args: IdleTaskUpsertArgs) -> dict:
        updates = args.model_dump(exclude={"id"}, exclude_none=True)
        for field in ("title", "prompt"):
            if field in updates:
                updates[field] = redact_secrets(updates[field]).replace("\r\n", "\n").replace("\r", "\n").strip()
                if not updates[field]:
                    raise ReadError("invalid_arguments", 422)
        runs = self.state.list_idle_task_runs()

        def mutate(tasks):
            for index, original in enumerate(tasks):
                if original.id == args.id:
                    task = IdleTaskSpec.model_validate({**original.model_dump(), **updates})
                    tasks[index] = task
                    return tasks, ("updated", task)

            if not {"title", "prompt"} <= updates.keys():
                raise ReadError("invalid_arguments", 422)
            kind = args.kind or "research"
            approval = args.approval or ("propose" if kind == "prototype" else "auto")
            values = {**updates, "kind": kind, "approval": approval}
            if args.required_pools is None and args.preferred_providers is None and approval == "auto":
                values["required_pools"] = list(self.settings.idle_task_default_pools)
            task_id = args.id or generate_task_id(updates["title"], {task.id for task in tasks})
            task = IdleTaskSpec(id=task_id, **values)
            tasks.append(task)
            return tasks, ("created", task)

        action, task = self._mutate(mutate)
        return {"action": action, "task": _serialize(task, runs, include_prompt=True),
                "tasks_file": str(self.tasks_path)}

    def remove(self, args: IdleTaskRemoveArgs) -> dict:
        def mutate(tasks):
            for index, task in enumerate(tasks):
                if task.id == args.id:
                    return tasks[:index] + tasks[index + 1:], redact_secrets(task.title)
            return tasks, None

        title = self._mutate(mutate)
        return {"id": args.id, "removed": title is not None, "title": title, "tasks_file": str(self.tasks_path)}
