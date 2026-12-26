"""Run the whole pipeline: split, run agents side by side, check and merge."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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
            except (AgentError, gitutil.GitError, OSError) as exc:
                errors[task_id] = str(exc)
    return results, errors


def _tested_runner(repo: Path, base: str, command: str, timeout: float) -> SuiteRunner:
    """A runner whose test command is known to pass on the base.

    A suite that is already red cannot tell a good merge from a bad one.
    """
    exclude_state_dir(repo)
    runner = SuiteRunner(repo, worktree_root(repo) / "_integration", command, timeout)
    baseline = runner.run(gitutil.rev_parse(repo, base))
    if not baseline.passed:
        raise ValueError(f"tests fail on {base} already:\n{baseline.output_tail}")
    return runner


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
) -> RunReport:
    """Split, run agents in their worktrees, then merge through the test gate."""
    repo = gitutil.toplevel(repo)
    started = time.perf_counter()
    # Before the agents: their calls cost money.
    runner = _tested_runner(repo, taskset.base, taskset.test_command, test_timeout)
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
) -> RunReport:
    """Merge branches that already exist, whoever wrote them, through the same gate."""
    repo = gitutil.toplevel(repo)
    started = time.perf_counter()
    if len(set(branches)) != len(branches):
        raise ValueError("a branch is listed twice")
    if integration_branch in (base, *branches):
        raise ValueError("the integration branch must differ from the base and merged branches")
    if gitutil.branch_exists(repo, integration_branch) and not reset:
        raise ValueError(f"branch {integration_branch} already exists; reset to replace it")
    candidates = [Candidate(b, gitutil.rev_parse(repo, b)) for b in branches]
    runner = _tested_runner(repo, base, test_command, test_timeout)
    report = MergeQueue(repo, base, integration_branch, candidates, runner, policy).run()
    report.test_runs = runner.runs
    report.seconds = time.perf_counter() - started
    if not keep_worktrees:
        remove_worktree(repo, runner.worktree)
    return report
