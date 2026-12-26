"""The test-gated merge queue."""

from __future__ import annotations

import time
from pathlib import Path

from merge_coordinator import gitutil
from merge_coordinator.conflicts import SuiteRunner, TestRun, merge_commit, merge_tree, shown_diff
from merge_coordinator.planner import (
    TEXTUAL_REASON,
    Candidate,
    Comparison,
    Facts,
    Policy,
    compare,
    fewest_to_drop,
    gather,
)
from merge_coordinator.report import Conflict, RunReport, TaskOutcome


class MergeQueue:
    """Lands tasks on the integration branch.

    The branch only ever moves to a commit whose full test run passed. Conflicts predicted
    from code are settled first, without tests. What is left is tested as one batch, and a
    failing batch is split until the tasks responsible are found.
    """

    def __init__(
        self,
        repo: Path,
        base: str,
        integration_branch: str,
        candidates: list[Candidate],
        runner: SuiteRunner,
        policy: Policy | None = None,
    ) -> None:
        self.repo = gitutil.toplevel(repo)
        self.base = base
        self.base_commit = gitutil.rev_parse(self.repo, base)
        self.branch = integration_branch
        self.candidates = candidates
        self.runner = runner
        self.policy = policy or Policy()
        self.tip = self.base_commit
        self.landed: list[tuple[Facts, str]] = []  # with the commit that added each
        self.reasons: dict[str, list[Conflict]] = {}
        self.known = Comparison()
        self.events = runner.events

    # -- building commits --

    def _set_branch(self, commit: str) -> None:
        gitutil.git(self.repo, "update-ref", f"refs/heads/{self.branch}", commit)

    def _merge(self, onto: str, task: Facts) -> str | None:
        """Commit ``task`` merged onto a commit, or None if git reports a conflict."""
        merged = merge_tree(self.repo, onto, task.commit)
        if not merged.clean:
            return None
        message = f"Merge {task.task_id} into {self.branch}"
        return merge_commit(self.repo, merged.tree, [onto, task.commit], message)

    def _stack(self, group: list[Facts]) -> list[tuple[Facts, str]]:
        """Merge tasks one after another onto the tip. Those git cannot merge are held."""
        placed: list[tuple[Facts, str]] = []
        tip = self.tip
        for task in group:
            commit = self._merge(tip, task)
            if commit is None:
                self._hold_textual(task, [t for t, _ in [*self.landed, *placed]], tip)
                continue
            placed.append((task, commit))
            tip = commit
        return placed

    def _hold_textual(self, task: Facts, others: list[Facts], onto: str) -> None:
        found = []
        for other in others:
            pair = merge_tree(self.repo, other.commit, task.commit)
            if not pair.clean:
                files = pair.conflicted_files
                reason = Conflict("textual", task.task_id, other.task_id, files, TEXTUAL_REASON)
                found.append(reason)
        if not found:
            files = merge_tree(self.repo, onto, task.commit).conflicted_files
            found = [Conflict("textual", task.task_id, None, files, TEXTUAL_REASON)]
        self._hold(task, found)

    def _hold(self, task: Facts, reasons: list[Conflict]) -> None:
        self.reasons[task.task_id] = reasons
        conflicts = [c.to_dict() for c in reasons]
        self.events.emit("held", task=task.task_id, conflicts=conflicts)

    # -- landing --

    def _land(self, group: list[Facts]) -> None:
        """Land every task in the group that the tests allow."""
        placed = self._stack(group)
        if not placed:
            return
        run = self.runner.run(placed[-1][1], "together", self._on_branch(placed))
        if run.passed:
            self._advance(placed)
            return
        if len(placed) == 1:
            run = self.runner.confirm(run)
            if run.passed:
                self._advance(placed)
            else:
                self._hold(placed[0][0], self._diagnose(placed[0][0], run))
            return
        tasks = [task for task, _ in placed]
        apart = self._set_apart(tasks, run)
        if apart:
            self._land([t for t in tasks if t.task_id not in apart])
            self._land([t for t in tasks if t.task_id in apart])
        elif self.policy.search:
            self._search(placed, run)
        else:
            middle = len(tasks) // 2
            self._land(tasks[:middle])
            self._land(tasks[middle:])

    @staticmethod
    def _on_branch(placed: list[tuple[Facts, str]]) -> list[str]:
        return [task.task_id for task, _ in placed]

    def _advance(self, placed: list[tuple[Facts, str]]) -> None:
        """Move the branch to the last of these commits, which must have passed the tests."""
        self.tip = placed[-1][1]
        self.landed += placed
        self._set_branch(self.tip)
        self.events.emit("merged", tasks=self._on_branch(placed), commit=self.tip)

    def _set_apart(self, group: list[Facts], failed: TestRun) -> set[str]:
        """Some but not all of a failed group: the ones most likely to be responsible."""
        ids = [t.task_id for t in group]
        if self.policy.output:
            named = {t.task_id for t in group if failed.names_any(t.change.files)}
            if 0 < len(named) < len(ids):
                return named
        if self.policy.suspects:
            return set(fewest_to_drop(ids, self.known.suspicions))
        return set()

    def _search(self, placed: list[tuple[Facts, str]], failed: TestRun) -> None:
        """Find the first task that turns the tests red, land those before it, go on after."""
        passes, fails, evidence = 0, len(placed), failed
        while fails - passes > 1:
            middle = (passes + fails) // 2
            part = placed[:middle]
            run = self.runner.run(part[-1][1], "search", self._on_branch(part))
            if run.passed:
                passes = middle
            else:
                fails, evidence = middle, run
        if self.runner.confirm(evidence).passed:  # flaky, so the search was misled
            self._advance(placed[:fails])
            self._land([task for task, _ in placed[fails:]])
            return
        if passes:
            self._advance(placed[:passes])
        culprit = placed[passes][0]
        self._hold(culprit, self._diagnose(culprit, evidence))
        self._land([task for task, _ in placed[fails:]])

    def _diagnose(self, task: Facts, failed: TestRun) -> list[Conflict]:
        """Say why a task that merges cleanly fails the tests on top of the landed ones."""
        if not self.policy.explain:
            why = "the merged tree fails the tests"
            return [Conflict("behavioural", task.task_id, None, failed.failure_lines(), why)]
        alone = self._merge(self.base_commit, task)
        solo = self.runner.run(alone or task.commit, "alone", [task.task_id])
        if not solo.passed:
            solo = self.runner.confirm(solo)
        if not solo.passed:
            why = "the task's own branch fails the tests on top of the base"
            return [Conflict("self", task.task_id, None, solo.failure_lines(), why)]
        if self.policy.suspects:
            for other, _ in self.landed:
                if not self.known.suspected(task.task_id, other.task_id):
                    continue
                partner = self._merge(self.base_commit, other)
                pair = self._merge(partner, task) if partner else None
                if pair is None:
                    continue
                run = self.runner.run(pair, "pair", [other.task_id, task.task_id])
                if not run.passed:
                    return [self._behavioural(task, other, run)]
        # Passes on the base, fails on all landed tasks: find where in between it turns.
        passes, fails, evidence = 0, len(self.landed), failed
        while fails - passes > 1:
            middle = (passes + fails) // 2
            commit = self._merge(self.landed[middle - 1][1], task)
            part = [*self._on_branch(self.landed[:middle]), task.task_id]
            run = self.runner.run(commit, "partner", part) if commit else failed
            if run.passed:
                passes = middle
            else:
                fails, evidence = middle, run
        return [self._behavioural(task, self.landed[fails - 1][0], evidence)]

    @staticmethod
    def _behavioural(task: Facts, other: Facts, run: TestRun) -> Conflict:
        why = "each task passes the tests alone; merged together they fail"
        return Conflict("behavioural", task.task_id, other.task_id, run.failure_lines(), why)

    # -- the queue --

    def _blocking(self, a: str, b: str) -> list[Conflict]:
        """Predicted conflicts between two tasks that are reason enough to hold one."""
        active = {"textual"}
        active |= {"structural"} if self.policy.structural else set()
        active |= {"reference"} if self.policy.reference else set()
        return [c for c in self.known.between(a, b) if c.kind in active]

    def _held_by_prediction(self, task: Facts) -> list[Conflict]:
        """Predicted conflicts with tasks that have landed.

        Whether git can merge depends on what was merged before, so a textual conflict
        between two tasks only counts if the integration branch has it too.
        """
        found = [
            Conflict(c.kind, task.task_id, other.task_id, c.details, c.explanation)
            for other, _ in self.landed
            for c in self._blocking(task.task_id, other.task_id)
        ]
        textual = any(c.kind == "textual" for c in found)
        if textual and merge_tree(self.repo, self.tip, task.commit).clean:
            return [c for c in found if c.kind != "textual"]
        return found

    def _process(self, tasks: list[Facts]) -> None:
        if self.policy.choose:
            edges = [pair for pair in self.known.conflicts if self._blocking(*pair)]
            dropped = set(fewest_to_drop([t.task_id for t in tasks], edges))
            for task in tasks:
                if task.task_id in dropped:
                    partners = [p for e in edges if task.task_id in e for p in e - {task.task_id}]
                    self.events.emit("waiting", task=task.task_id, partners=sorted(partners))
            tasks = [t for t in tasks if t.task_id not in dropped]
        elif self.policy.batch:
            kept: list[Facts] = []
            for task in tasks:
                if not any(self._blocking(task.task_id, k.task_id) for k in kept):
                    kept.append(task)
            tasks = kept
        if self.policy.batch:
            self._land(tasks)
            return
        for task in tasks:
            if not self._held_by_prediction(task):
                self._land([task])

    def run(self) -> RunReport:
        started = time.perf_counter()
        runs_before = self.runner.runs
        self._set_branch(self.base_commit)
        facts = gather(self.repo, self.base_commit, self.candidates)
        self.known = compare(self.repo, facts)
        analysed = time.perf_counter()
        self._describe(facts)
        self._process(facts)
        # A task held for a partner that never landed gets its turn.
        while True:
            done = {t.task_id for t, _ in self.landed} | self.reasons.keys()
            waiting = [t for t in facts if t.task_id not in done]
            free = [t for t in waiting if not self._held_by_prediction(t)]
            if not free:
                break
            self._process(free)
        for task in waiting:
            self._hold(task, self._held_by_prediction(task))
        return RunReport(
            repo=str(self.repo),
            base=self.base,
            base_commit=self.base_commit,
            integration_branch=self.branch,
            integration_commit=self.tip,
            test_command=self.runner.command,
            outcomes=[self._outcome(task) for task in facts],
            test_runs=self.runner.runs - runs_before,
            flaky=[run.failure_lines() for run in self.runner.flaky],
            analysis_seconds=analysed - started,
            seconds=time.perf_counter() - started,
        )

    def _describe(self, facts: list[Facts]) -> None:
        """Record what each task changed and what the comparison found."""
        if not self.events.enabled:
            return
        for task in facts:
            fork = gitutil.merge_base(self.repo, self.base_commit, task.commit)
            self.events.emit(
                "change",
                task=task.task_id,
                commit=task.commit,
                files=task.change.files,
                symbols=sorted(task.symbols.refs()),
                diff=shown_diff(self.repo, fork, task.commit),
            )
        for pair in self.known.conflicts:
            for conflict in self.known.conflicts[pair]:
                holds = conflict in self._blocking(*pair)
                self.events.emit("conflict", holds=holds, **conflict.to_dict())
        for pair, reasons in self.known.suspicions.items():
            self.events.emit("suspicion", pair=sorted(pair), details=reasons)

    def _outcome(self, task: Facts) -> TaskOutcome:
        commits = {t.task_id: commit for t, commit in self.landed}
        merged = task.task_id in commits
        # A merged task still lists what was found but did not hold it.
        notes = [
            Conflict(c.kind, task.task_id, other.task_id, c.details, c.explanation)
            for other, _ in self.landed
            for c in self.known.between(task.task_id, other.task_id)
        ]
        return TaskOutcome(
            task_id=task.task_id,
            status="merged" if merged else "held",
            commit=task.commit,
            changed_files=task.change.files,
            changed_symbols=sorted(task.symbols.refs()),
            expected_files=task.candidate.expected_files,
            expected_symbols=task.candidate.expected_symbols,
            conflicts=notes if merged else self.reasons[task.task_id],
            integration_commit=commits.get(task.task_id),
        )
