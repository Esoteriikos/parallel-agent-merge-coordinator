"""Run the whole pipeline: split, run agents side by side, check and merge."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Concatenate

from merge_coordinator import gitutil
from merge_coordinator.agents import Agent, AgentError, AgentResult
from merge_coordinator.conflicts import SuiteRunner
from merge_coordinator.events import EventLog, record, runs_dir
from merge_coordinator.planner import Candidate, Policy, compare, gather
from merge_coordinator.queue import MergeQueue
from merge_coordinator.report import RunReport
from merge_coordinator.splitter import (
    Assignment,
    assign,
    exclude_state_dir,
    remove_worktree,
    worktree_root,
)
from merge_coordinator.tasks import Task, TaskSet


def describe_error(exc: Exception) -> str:
    known = isinstance(exc, AgentError | gitutil.GitError)
    return str(exc) if known else f"{type(exc).__name__}: {exc}"


def run_agents(
    repo: Path,
    taskset: TaskSet,
    agent: Agent,
    assignments: list[Assignment],
    jobs: int = 4,
    events: EventLog | None = None,
) -> tuple[list[AgentResult], dict[str, str]]:
    """Run up to ``jobs`` agents at once; return results and the errors of tasks that failed.

    Each agent writes only to its own worktree and branch, so they need no locking.
    """
    by_id = {a.task_id: a for a in assignments}
    events = events or EventLog()

    def one(task: Task) -> AgentResult:
        events.emit("agent_started", task=task.id)
        try:
            result = agent.run(task, by_id[task.id], repo)
        except Exception as exc:
            events.emit("agent_failed", task=task.id, error=describe_error(exc))
            raise
        events.emit("agent_finished", task=task.id, commit=result.commit, notes=result.notes)
        return result

    results: list[AgentResult] = []
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {t.id: pool.submit(one, t) for t in taskset.tasks}
        for task_id, future in futures.items():
            try:
                results.append(future.result())
            except Exception as exc:  # one broken agent must not lose the work of the others
                errors[task_id] = describe_error(exc)
    return results, errors


@contextmanager
def only_one(repo: Path) -> Iterator[None]:
    """Hold the repository for this run. The system drops the lock if the process dies."""
    exclude_state_dir(repo)
    path = repo / ".mergecoord" / "lock"
    path.parent.mkdir(exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError(f"another run is using {repo}") from None
        yield


def _recorded(command: str):
    """Hold the repository and record events while a function runs. It gets both."""

    def decorate[**P](function: Callable[Concatenate[Path, EventLog, P], RunReport]):
        @wraps(function)
        def wrapper(repo: Path, *args: P.args, **kwargs: P.kwargs) -> RunReport:
            repo = gitutil.toplevel(repo)
            with only_one(repo), record(repo, command) as events:
                report = function(repo, events, *args, **kwargs)
                events.emit("run_finished", **report.to_dict())
                return report

        return wrapper

    return decorate


def _tested_runner(
    repo: Path, events: EventLog, base: str, command: str, timeout: float, reruns: int
) -> SuiteRunner:
    """A runner whose test command is known to pass on the base.

    A suite that is already red cannot tell a good merge from a bad one.
    """
    worktree = worktree_root(repo) / "_integration"
    remove_worktree(repo, worktree)  # a run that was killed may have left it half written
    runner = SuiteRunner(repo, worktree, command, timeout, reruns)
    runner.events = events
    baseline = runner.run(gitutil.rev_parse(repo, base), "base")
    if not baseline.passed and not runner.confirm(baseline).passed:
        raise ValueError(f"tests fail on {base} already:\n{baseline.output_tail}")
    return runner


def _setting(
    repo: Path, command: str, base: str, integration: str, policy: Policy, note: str
) -> dict:
    return {
        "command": command,
        "repo": str(repo),
        "base": base,
        "base_commit": gitutil.rev_parse(repo, base),
        "integration_branch": integration,
        "on_structural": "hold" if policy.structural else "merge",
        "started_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "note": note,
    }


def _subject(repo: Path, branch: str) -> str:
    return gitutil.git(repo, "log", "-1", "--format=%s", branch).strip()


@_recorded("run")
def coordinate(
    repo: Path,
    events: EventLog,
    taskset: TaskSet,
    agent: Agent,
    *,
    policy: Policy | None = None,
    jobs: int = 4,
    reset: bool = False,
    keep_worktrees: bool = True,
    test_timeout: float = 600.0,
    reruns: int = 2,
    note: str = "",
) -> RunReport:
    """Split, run agents in their worktrees, then merge through the test gate."""
    started = time.perf_counter()
    policy = policy or Policy()
    events.emit(
        "run_started",
        **_setting(repo, "run", taskset.base, taskset.integration_branch, policy, note),
        test_command=taskset.test_command,
        agent=getattr(agent, "model", agent.name),
        jobs=jobs,
        tasks=[
            {"id": t.id, "description": t.description, "branch": t.branch} for t in taskset.tasks
        ],
    )
    # Before the agents: their calls cost money.
    runner = _tested_runner(repo, events, taskset.base, taskset.test_command, test_timeout, reruns)
    assignments = assign(repo, taskset, reset=reset)
    agents_started = time.perf_counter()
    if hasattr(agent, "on_problem"):
        agent.on_problem = lambda task, attempt, problem: events.emit(
            "agent_retry", task=task, attempt=attempt, problem=problem
        )
    results, errors = run_agents(repo, taskset, agent, assignments, jobs, events)
    agent_seconds = time.perf_counter() - agents_started
    by_id = {a.task_id: a for a in assignments}
    candidates = [
        Candidate(
            r.task_id, r.commit, by_id[r.task_id].expected_files, by_id[r.task_id].expected_symbols
        )
        for r in results
    ]
    branch = taskset.integration_branch
    report = MergeQueue(repo, taskset.base, branch, candidates, runner, policy).run()
    report.agent = agent.name
    report.agent_errors = errors
    report.test_runs = runner.runs
    report.extra["agent_seconds"] = round(agent_seconds, 3)
    report.extra["notes"] = {r.task_id: r.notes for r in results}
    report.seconds = time.perf_counter() - started
    if not keep_worktrees:
        for a in assignments:
            remove_worktree(repo, a.worktree)
        remove_worktree(repo, runner.worktree)
    return report


@_recorded("merge")
def merge_branches(
    repo: Path,
    events: EventLog,
    branches: list[str],
    *,
    base: str = "main",
    test_command: str = "python -m pytest -q",
    integration_branch: str = "integration",
    policy: Policy | None = None,
    reset: bool = False,
    keep_worktrees: bool = True,
    test_timeout: float = 600.0,
    reruns: int = 2,
    note: str = "",
) -> RunReport:
    """Merge branches that already exist, whoever wrote them, through the same gate."""
    started = time.perf_counter()
    if len(set(branches)) != len(branches):
        raise ValueError("a branch is listed twice")
    if integration_branch in (base, *branches):
        raise ValueError("the integration branch must differ from the base and merged branches")
    if gitutil.branch_exists(repo, integration_branch) and not reset:
        raise ValueError(f"branch {integration_branch} already exists; reset to replace it")
    candidates = [Candidate(b, gitutil.rev_parse(repo, b)) for b in branches]
    policy = policy or Policy()
    events.emit(
        "run_started",
        **_setting(repo, "merge", base, integration_branch, policy, note),
        test_command=test_command,
        tasks=[{"id": b, "description": _subject(repo, b), "branch": b} for b in branches],
    )
    runner = _tested_runner(repo, events, base, test_command, test_timeout, reruns)
    report = MergeQueue(repo, base, integration_branch, candidates, runner, policy).run()
    report.test_runs = runner.runs
    report.seconds = time.perf_counter() - started
    if not keep_worktrees:
        remove_worktree(repo, runner.worktree)
    return report


def find_run(repo: Path, name: str) -> tuple[dict, dict]:
    """The latest run that had a task, by id or branch: its first event, and the task."""
    for path in sorted(runs_dir(repo).glob("*.jsonl"), reverse=True):
        with path.open(encoding="utf-8") as handle:
            line = handle.readline()
        started = json.loads(line) if line.endswith("\n") else {}
        if started.get("command") not in ("run", "merge"):
            continue
        for task in started["tasks"]:
            if name in (task["id"], task["branch"]):
                return started, task
    raise ValueError(f"no recorded run in {repo} has a task {name}")


def _refuse_unsaved(repo: Path, task: dict) -> Path:
    """The task's worktree. Raises if it has changes that were never committed."""
    worktree = worktree_root(repo) / task["id"]
    if worktree.is_dir() and gitutil.git(worktree, "status", "--porcelain").strip():
        raise ValueError(f"{worktree} has uncommitted changes; commit or discard them first")
    return worktree


@_recorded("land")
def _land(repo: Path, events: EventLog, started: dict, task: dict, reruns: int) -> RunReport:
    branch, command = started["integration_branch"], started["test_command"]
    commit = gitutil.rev_parse(repo, task["branch"])
    events.emit(
        "run_started",
        **_setting(repo, "land", branch, branch, Policy(), ""),
        test_command=command,
        tasks=[task],
    )
    # The tests may not cover a call that is known to break.
    sides = [Candidate(branch, gitutil.rev_parse(repo, branch)), Candidate(task["id"], commit)]
    known = compare(repo, gather(repo, started["base_commit"], sides))
    broken = [c for c in known.between(branch, task["id"]) if c.kind == "reference"]
    if broken:
        raise ValueError(
            f"{task['branch']} still needs a change before it can land: "
            f"{'; '.join(broken[0].details)}. Edit it, commit, and try again."
        )
    runner = _tested_runner(repo, events, branch, command, 600.0, reruns)
    return MergeQueue(repo, branch, branch, [Candidate(task["id"], commit)], runner).run()


def land_task(repo: Path, name: str, *, reruns: int = 2) -> RunReport:
    """Land a held task on the integration branch if the tests pass there.

    For a task a person has looked at: one that only shares a function with a landed task,
    or one that was repaired on its branch.
    """
    repo = gitutil.toplevel(repo)
    started, task = find_run(repo, name)
    _refuse_unsaved(repo, task)
    return _land(repo, started, task, reruns)


def drop_task(repo: Path, name: str) -> str:
    """Delete a task's worktree and branch. Returns the command that brings the branch back."""
    repo = gitutil.toplevel(repo)
    started, task = find_run(repo, name)
    branch = task["branch"]
    if branch in (started["base"], started["integration_branch"]):
        raise ValueError(f"{branch} is not a task branch")
    worktree = _refuse_unsaved(repo, task)
    commit = gitutil.rev_parse(repo, branch)
    with only_one(repo):
        remove_worktree(repo, worktree)
        gitutil.git(repo, "branch", "-q", "-D", branch)
    return f'git -C "{repo}" branch {branch} {commit}'
