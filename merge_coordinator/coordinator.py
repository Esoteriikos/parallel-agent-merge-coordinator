"""Run the whole pipeline: split, run agents side by side, check and merge."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from merge_coordinator import gitutil
from merge_coordinator.agents import Agent, AgentError, AgentResult
from merge_coordinator.conflicts import SuiteRunner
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


def coordinate(
    repo: Path,
    taskset: TaskSet,
    agent: Agent,
    *,
    on_structural: str = "hold",
    jobs: int = 4,
    reset: bool = False,
    keep_worktrees: bool = True,
    test_timeout: float = 600.0,
) -> RunReport:
    """Split, run agents in their worktrees, then merge through the test gate.

    The test command must pass on the base first: a suite that is already red cannot tell
    a good merge from a bad one, and agent calls cost money.
    """
    repo = gitutil.toplevel(repo)
    started = time.perf_counter()
    exclude_state_dir(repo)
    integration_worktree = worktree_root(repo) / "_integration"
    runner = SuiteRunner(repo, integration_worktree, taskset.test_command, test_timeout)
    baseline = runner.run(gitutil.rev_parse(repo, taskset.base))
    if not baseline.passed:
        raise ValueError(f"tests fail on {taskset.base} already:\n{baseline.output_tail}")
    assignments = assign(repo, taskset, reset=reset)
    agents_started = time.perf_counter()
    results, errors = run_agents(repo, taskset, agent, assignments, jobs)
    agent_seconds = time.perf_counter() - agents_started
    finished = TaskSet(
        [t for t in taskset.tasks if t.id not in errors],
        base=taskset.base,
        test_command=taskset.test_command,
        integration_branch=taskset.integration_branch,
    )
    queue = MergeQueue(repo, finished, assignments, results, agent.name, on_structural, runner)
    report = queue.run()
    report.agent_errors = errors
    report.extra["agent_seconds"] = round(agent_seconds, 3)
    report.extra["assignments"] = [a.to_dict() for a in assignments]
    report.seconds = time.perf_counter() - started
    if not keep_worktrees:
        for a in assignments:
            remove_worktree(repo, a.worktree)
        remove_worktree(repo, integration_worktree)
    return report
