"""An agent for tests that writes edits prepared in advance instead of asking a model."""

from __future__ import annotations

from pathlib import Path

from merge_coordinator.agents import AgentResult, commit_result, write_edits
from merge_coordinator.splitter import Assignment
from merge_coordinator.tasks import Task


class PreparedAgent:
    """``edits`` maps task id to {path: full new content, or None to delete the file}."""

    name = "prepared"

    def __init__(self, edits: dict[str, dict[str, str | None]]) -> None:
        self.edits = edits

    def run(self, task: Task, assignment: Assignment, repo: Path) -> AgentResult:
        write_edits(assignment.worktree, self.edits[task.id])
        return commit_result(task, assignment, repo, self.name)
