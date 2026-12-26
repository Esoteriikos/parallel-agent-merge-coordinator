"""Report structures shared by the queue and the CLI."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Conflict:
    """Why one task cannot land on top of another."""

    kind: str  # textual | structural | reference | behavioural | self
    task: str
    partner: str | None
    details: list[str] = field(default_factory=list)
    explanation: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "task": self.task,
            "partner": self.partner,
            "details": self.details,
            "explanation": self.explanation,
        }


@dataclass
class TaskOutcome:
    task_id: str
    status: str  # merged | held
    commit: str
    changed_files: list[str]
    changed_symbols: list[str]
    expected_files: list[str]
    expected_symbols: list[str]
    conflicts: list[Conflict] = field(default_factory=list)
    integration_commit: str | None = None

    @property
    def outside_expected(self) -> list[str]:
        if not self.expected_files:
            return []
        return [f for f in self.changed_files if f not in self.expected_files]

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "commit": self.commit,
            "changed_files": self.changed_files,
            "changed_symbols": self.changed_symbols,
            "expected_files": self.expected_files,
            "expected_symbols": self.expected_symbols,
            "outside_expected": self.outside_expected,
            "conflicts": [c.to_dict() for c in self.conflicts],
            "integration_commit": self.integration_commit,
        }


@dataclass
class RunReport:
    repo: str
    base: str
    base_commit: str
    integration_branch: str
    integration_commit: str
    test_command: str
    agent: str = "none, branches already exist"
    outcomes: list[TaskOutcome] = field(default_factory=list)
    test_runs: int = 0
    flaky: list[list[str]] = field(default_factory=list)  # failures that passed when rerun
    analysis_seconds: float = 0.0
    seconds: float = 0.0
    agent_errors: dict[str, str] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def merged(self) -> list[TaskOutcome]:
        return [o for o in self.outcomes if o.status == "merged"]

    @property
    def held(self) -> list[TaskOutcome]:
        return [o for o in self.outcomes if o.status == "held"]

    def to_dict(self) -> dict:
        return {
            "repo": self.repo,
            "base": self.base,
            "base_commit": self.base_commit,
            "integration_branch": self.integration_branch,
            "integration_commit": self.integration_commit,
            "agent": self.agent,
            "test_command": self.test_command,
            "outcomes": [o.to_dict() for o in self.outcomes],
            "agent_errors": self.agent_errors,
            "test_runs": self.test_runs,
            "flaky": self.flaky,
            "analysis_seconds": round(self.analysis_seconds, 3),
            "seconds": round(self.seconds, 3),
            **self.extra,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    def render(self) -> str:
        lines = [
            f"repo: {self.repo}",
            f"base: {self.base} ({self.base_commit[:10]})  agent: {self.agent}",
            f"tests: {self.test_command}",
            "",
        ]
        for o in self.outcomes:
            mark = "merged" if o.status == "merged" else "HELD  "
            files = ", ".join(o.changed_files) or "(no files)"
            lines.append(f"{mark}  {o.task_id:<22} {files}")
            if o.changed_symbols:
                lines.append(f"        symbols: {', '.join(o.changed_symbols)}")
            if o.outside_expected:
                lines.append(f"        outside expected files: {', '.join(o.outside_expected)}")
            for c in o.conflicts:
                with_whom = f" with {c.partner}" if c.partner else ""
                lines.append(f"        {c.kind} conflict{with_whom}: {c.explanation}")
                for d in c.details[:6]:
                    lines.append(f"          - {d}")
        for task_id, error in self.agent_errors.items():
            lines.append(f"FAILED  {task_id:<22} {error}")
        for lines_seen in self.flaky:
            lines.append(f"flaky   failed, then passed when run again: {lines_seen[-1]}")
        total = len(self.outcomes) + len(self.agent_errors)
        lines.append("")
        lines.append(
            f"merged {len(self.merged)} of {total} tasks into "
            f"{self.integration_branch} ({self.integration_commit[:10]}); "
            f"{len(self.held)} held; {self.test_runs} test runs; {self.seconds:.1f}s"
        )
        return "\n".join(lines)
