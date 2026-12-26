"""The test-gated merge queue."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from merge_coordinator import gitutil
from merge_coordinator.agents import AgentResult
from merge_coordinator.conflicts import (
    ChangedSymbols,
    MergeTreeResult,
    SuiteRunner,
    changed_symbols,
    merge_commit,
    merge_tree,
    structural_overlap,
)
from merge_coordinator.report import Conflict, RunReport, TaskOutcome
from merge_coordinator.splitter import Assignment, worktree_root
from merge_coordinator.tasks import TaskSet


@dataclass
class Merged:
    task_id: str
    commit: str
    symbols: ChangedSymbols


class MergeQueue:
    """Lands tasks one at a time on the integration branch, only when the merged tree passes.

    ``on_structural`` is ``hold`` (a task that changed a function another merged task also
    changed is held even when tests pass) or ``merge`` (report it and merge anyway).
    """

    def __init__(
        self,
        repo: Path,
        taskset: TaskSet,
        assignments: list[Assignment],
        results: list[AgentResult],
        agent_name: str,
        on_structural: str = "hold",
        runner: SuiteRunner | None = None,
    ) -> None:
        if on_structural not in ("hold", "merge"):
            raise ValueError("on_structural must be 'hold' or 'merge'")
        self.repo = gitutil.toplevel(repo)
        self.taskset = taskset
        self.assignments = {a.task_id: a for a in assignments}
        self.results = {r.task_id: r for r in results}
        self.agent_name = agent_name
        self.on_structural = on_structural
        self.base_commit = gitutil.rev_parse(self.repo, taskset.base)
        self.runner = runner or SuiteRunner(
            self.repo, worktree_root(self.repo) / "_integration", taskset.test_command
        )

    # -- helpers --

    def _set_integration(self, commit: str) -> None:
        ref = f"refs/heads/{self.taskset.integration_branch}"
        gitutil.git(self.repo, "update-ref", ref, commit)

    def _textual_conflicts(
        self, task_id: str, candidate: MergeTreeResult, commit: str, merged: list[Merged]
    ) -> list[Conflict]:
        """If the candidate did not merge cleanly, name each merged task that causes it."""
        if candidate.clean:
            return []
        why = "git cannot merge these files without conflict markers"
        conflicts = []
        for other in merged:
            pair = merge_tree(self.repo, other.commit, commit)
            if not pair.clean:
                files = pair.conflicted_files
                conflicts.append(Conflict("textual", task_id, other.task_id, files, why))
        return conflicts or [Conflict("textual", task_id, None, candidate.conflicted_files, why)]

    def _pair_commit(self, a: str, b: str) -> str | None:
        """Merge commit of two task commits, or None if they conflict textually."""
        result = merge_tree(self.repo, a, b)
        if not result.clean:
            return None
        return merge_commit(self.repo, result.tree, [a, b], "mergecoord pair check")

    def _diagnose_failure(self, task_id: str, commit: str, merged: list[Merged]) -> list[Conflict]:
        """Name the partner responsible for a failing candidate, by testing smaller merges."""
        solo = self.runner.run(commit)
        if not solo.passed:
            return [
                Conflict(
                    "self",
                    task_id,
                    None,
                    solo.failure_lines(),
                    "the task's own branch fails the tests on top of the base",
                )
            ]
        conflicts: list[Conflict] = []
        for other in merged:
            pair = self._pair_commit(other.commit, commit)
            if pair is None:
                continue
            run = self.runner.run(pair)
            if not run.passed:
                conflicts.append(
                    Conflict(
                        "behavioural",
                        task_id,
                        other.task_id,
                        run.failure_lines(),
                        "each task passes the tests alone; the merged tree of the two fails them",
                    )
                )
        if not conflicts:
            conflicts.append(
                Conflict(
                    "behavioural",
                    task_id,
                    None,
                    [],
                    "passes alone and with each merged task, fails only with all of them",
                )
            )
        return conflicts

    # -- the queue --

    def run(self) -> RunReport:
        started = time.perf_counter()
        self._set_integration(self.base_commit)
        integration = self.base_commit
        merged: list[Merged] = []
        report = RunReport(
            repo=str(self.repo),
            base=self.taskset.base,
            base_commit=self.base_commit,
            integration_branch=self.taskset.integration_branch,
            integration_commit=integration,
            agent=self.agent_name,
            test_command=self.taskset.test_command,
            extra={"on_structural": self.on_structural},
        )
        for task in self.taskset.tasks:
            task_started = time.perf_counter()
            result = self.results[task.id]
            assignment = self.assignments[task.id]
            candidate = merge_tree(self.repo, integration, result.commit)
            textual = self._textual_conflicts(task.id, candidate, result.commit, merged)
            symbols = changed_symbols(self.repo, self.base_commit, result.commit)
            outcome = TaskOutcome(
                task_id=task.id,
                status="held",
                commit=result.commit,
                changed_files=result.changed_files,
                changed_symbols=sorted(symbols.refs()),
                expected_files=assignment.expected_files,
                expected_symbols=assignment.expected_symbols,
            )
            # Structural: against every task already merged. A pair that already conflicts
            # textually says so once; the shared function adds nothing.
            textual_partners = {c.partner for c in textual}
            for other in merged:
                if other.task_id in textual_partners:
                    continue
                overlap = structural_overlap(other.symbols, symbols)
                if overlap:
                    outcome.conflicts.append(
                        Conflict(
                            "structural",
                            task.id,
                            other.task_id,
                            overlap,
                            "both tasks changed the same function or class",
                        )
                    )
            if textual:
                outcome.conflicts.extend(textual)
            else:
                # Behavioural: the merged tree must pass the tests.
                merge = merge_commit(
                    self.repo,
                    candidate.tree,
                    [integration, result.commit],
                    f"Merge task/{task.id} into {self.taskset.integration_branch}",
                )
                run = self.runner.run(merge)
                if not run.passed:
                    outcome.conflicts.extend(self._diagnose_failure(task.id, result.commit, merged))
                blocking = {c.kind for c in outcome.conflicts}
                if self.on_structural == "merge":
                    blocking.discard("structural")
                if not blocking:
                    integration = merge
                    self._set_integration(integration)
                    merged.append(Merged(task.id, result.commit, symbols))
                    outcome.status = "merged"
                    outcome.integration_commit = integration
            outcome.seconds = time.perf_counter() - task_started
            report.outcomes.append(outcome)
        report.integration_commit = integration
        report.test_runs = self.runner.runs
        report.seconds = time.perf_counter() - started
        return report
