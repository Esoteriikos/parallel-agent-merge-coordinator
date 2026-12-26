"""Run the whole pipeline: split, run agents side by side, check and merge."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Concatenate

from merge_coordinator import gitutil
from merge_coordinator.agents import Agent, AgentError, AgentResult
from merge_coordinator.conflicts import SuiteRunner
from merge_coordinator.planner import Candidate, Policy
from merge_coordinator.queue import MergeQueue
from merge_coordinator.report import RunReport
from merge_coordinator.splitter import (
    Assignment,
    assign,
    exclude_state_dir,
    remove_worktree,
    worktree_root,
)
from merge_coordinator.tasks import TaskSet


def run_agents(
    repo: Path, taskset: TaskSet, agent: Agent, assignments: list[Assignment], jobs: int = 4
) -> tuple[list[AgentResult], dict[str, str]]:
    """Run up to ``jobs`` agents at once; return results and the errors of tasks that failed.

    Each agent writes only to its own worktree and branch, so they need no locking.
    """
    by_id = {a.task_id: a for a in assignments}
    results: list[AgentResult] = []
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        futures = {t.id: pool.submit(agent.run, t, by_id[t.id], repo) for t in taskset.tasks}
        for task_id, future in futures.items():
            try:
                results.append(future.result())
            except (AgentError, gitutil.GitError) as exc:
                errors[task_id] = str(exc)
            except Exception as exc:  # one broken agent must not lose the work of the others
                errors[task_id] = f"{type(exc).__name__}: {exc}"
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


def _locked[**P](function: Callable[Concatenate[Path, P], RunReport]):
    """Run a function that takes a repository while holding the lock on it."""

    @wraps(function)
    def wrapper(repo: Path, *args: P.args, **kwargs: P.kwargs) -> RunReport:
        repo = gitutil.toplevel(repo)
        with only_one(repo):
            return function(repo, *args, **kwargs)

    return wrapper


def _tested_runner(repo: Path, base: str, command: str, timeout: float, reruns: int) -> SuiteRunner:
    """A runner whose test command is known to pass on the base.

    A suite that is already red cannot tell a good merge from a bad one.
    """
    worktree = worktree_root(repo) / "_integration"
    remove_worktree(repo, worktree)  # a run that was killed may have left it half written
    runner = SuiteRunner(repo, worktree, command, timeout, reruns)
    baseline = runner.run(gitutil.rev_parse(repo, base))
    if not baseline.passed and not runner.confirm(baseline).passed:
        raise ValueError(f"tests fail on {base} already:\n{baseline.output_tail}")
    return runner


@_locked
def coordinate(
    repo: Path,
    taskset: TaskSet,
    agent: Agent,
    *,
    policy: Policy | None = None,
    jobs: int = 4,
    reset: bool = False,
    keep_worktrees: bool = True,
    test_timeout: float = 600.0,
    reruns: int = 2,
) -> RunReport:
    """Split, run agents in their worktrees, then merge through the test gate."""
    started = time.perf_counter()
    # Before the agents: their calls cost money.
    runner = _tested_runner(repo, taskset.base, taskset.test_command, test_timeout, reruns)
    assignments = assign(repo, taskset, reset=reset)
    agents_started = time.perf_counter()
    results, errors = run_agents(repo, taskset, agent, assignments, jobs)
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


@_locked
def merge_branches(
    repo: Path,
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
    runner = _tested_runner(repo, base, test_command, test_timeout, reruns)
    report = MergeQueue(repo, base, integration_branch, candidates, runner, policy).run()
    report.test_runs = runner.runs
    report.seconds = time.perf_counter() - started
    if not keep_worktrees:
        remove_worktree(repo, runner.worktree)
    return report
