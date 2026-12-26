"""Task specifications: what each agent is asked to do."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


@dataclass
class Task:
    """One unit of work for one agent.

    ``edits`` (path -> full content, None to delete) and ``patch`` (path to a unified
    diff) are consumed by the scripted agent. ``files`` are hints from the author about
    which files the task is expected to touch; the splitter adds its own guesses.
    """

    id: str
    description: str
    files: list[str] = field(default_factory=list)
    edits: dict[str, str | None] = field(default_factory=dict)
    patch: str | None = None

    def __post_init__(self) -> None:
        if not SAFE_ID.match(self.id):
            raise ValueError(f"task id {self.id!r} must match {SAFE_ID.pattern}")

    @property
    def branch(self) -> str:
        return f"task/{self.id}"


@dataclass
class TaskSet:
    """A list of tasks plus how to test the repository they apply to."""

    tasks: list[Task]
    base: str = "main"
    test_command: str = "python -m pytest -q"
    integration_branch: str = "integration"

    def __post_init__(self) -> None:
        ids = [t.id for t in self.tasks]
        if len(ids) != len(set(ids)):
            raise ValueError("task ids must be unique")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskSet:
        tasks = [
            Task(
                id=str(t["id"]),
                description=str(t.get("description", "")),
                files=list(t.get("files", [])),
                edits=dict(t.get("edits", {})),
                patch=t.get("patch"),
            )
            for t in data["tasks"]
        ]
        return cls(
            tasks=tasks,
            base=data.get("base", "main"),
            test_command=data.get("test_command", "python -m pytest -q"),
            integration_branch=data.get("integration_branch", "integration"),
        )

    @classmethod
    def load(cls, path: Path) -> TaskSet:
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def by_id(self, task_id: str) -> Task:
        for task in self.tasks:
            if task.id == task_id:
                return task
        raise KeyError(task_id)
