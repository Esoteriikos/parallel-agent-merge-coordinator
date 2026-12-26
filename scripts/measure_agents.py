"""Merge what seven coding agents wrote at the same time, with git alone and with this tool.

The agents were Claude Sonnet subagents. Each had one task on this repository and its own
worktree, and none knew about the others. Their changes are the patches in
``results/agent-branches``, on top of the commit given as BASE.

With --record, the same branches are merged once more with the default settings and the
events of that run are kept, to be opened with ``mergecoord board``.

Usage: python scripts/measure_agents.py BASE [--out results/agents.json] [--record FILE]
"""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
from dataclasses import fields
from pathlib import Path

from environment import ROOT, describe, use_this_python

from merge_coordinator import gitutil
from merge_coordinator.conflicts import SuiteRunner, merge_commit, merge_tree
from merge_coordinator.coordinator import merge_branches
from merge_coordinator.events import runs_dir
from merge_coordinator.planner import Candidate, Policy
from merge_coordinator.queue import MergeQueue

PATCHES = ROOT / "results" / "agent-branches"
# The tests that start git for every case are left out: no patch touches what they cover.
SLOW = ("agents", "queue", "planner", "failures", "conflicts", "splitter", "pairs", "cli")
TESTS = "python -m pytest -q " + " ".join(f"--ignore=tests/test_{name}.py" for name in SLOW)
STRATEGIES = {
    "git + tests, one at a time": Policy(**{f.name: False for f in fields(Policy)}),
    "coordinator": Policy(),
    "coordinator, tests decide on shared functions": Policy(structural=False),
}


WORK = {
    "report-markdown": "Add a markdown rendering of the run report",
    "next-steps": "Print advice for each conflict of a held task",
    "readable-times": "Show run and analysis time in readable form",
    "rename-owner-of": "Rename owner_of to innermost_symbol",
    "symbols-in-range": "Describe which function or class owns a line",
    "typed-variables": "Resolve method calls on variables of a known class",
    "dataclass-arguments": "Notice changed dataclass arguments",
}
NOTE = (
    "Replay: seven Claude agents worked on this repository at the same time. Their branches "
    "are merged here once more. The time the agents worked is not shown."
)


def record(repo: Path, names: list[str], target: Path) -> None:
    """Merge the branches as a user would, and keep the log of the run."""
    gitutil.git(repo, "branch", "-q", "-D", "integration")
    merge_branches(repo, names, base="start", test_command=TESTS, note=NOTE)
    [log] = runs_dir(repo).glob("*.jsonl")
    shutil.copyfile(log, target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base", help="commit of this repository the agents started from")
    parser.add_argument("--out", type=Path, default=ROOT / "results" / "agents.json")
    parser.add_argument("--record", type=Path, help="keep the events of one merge here")
    args = parser.parse_args()
    use_this_python()
    rows = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        repo = Path(tmp) / "parallel-agent-merge-coordinator"
        gitutil.git(ROOT, "clone", "-q", "--no-checkout", str(ROOT), str(repo))
        gitutil.git(repo, "config", "user.name", "measure")
        gitutil.git(repo, "config", "user.email", "measure@example.invalid")
        gitutil.git(repo, "checkout", "-q", "-B", "start", args.base)
        candidates = []
        for patch in sorted(PATCHES.glob("*.patch")):
            name = patch.stem.split("-", 1)[1]
            gitutil.git(repo, "checkout", "-q", "-B", name, "start")
            gitutil.git(repo, "apply", "--index", str(patch))
            candidates.append(Candidate(name, gitutil.commit_all(repo, WORK[name])))
        gitutil.git(repo, "checkout", "-q", "start")

        runner = SuiteRunner(repo, Path(tmp) / "work", TESTS, reruns=0)
        base = gitutil.rev_parse(repo, "start")
        tip, conflicts = base, []
        for task in candidates:
            merged = merge_tree(repo, tip, task.commit)
            if merged.clean:
                tip = merge_commit(repo, merged.tree, [tip, task.commit], task.task_id)
            else:
                conflicts.append(task.task_id)
        rows.append(
            {
                "method": "git",
                "landed": len(candidates) - len(conflicts),
                "held": {name: "textual" for name in conflicts},
                "result_passes_tests": runner.run(tip).passed,
                "test_runs": 0,
            }
        )
        for name, policy in STRATEGIES.items():
            runner = SuiteRunner(repo, Path(tmp) / "work", TESTS, reruns=0)
            report = MergeQueue(repo, "start", "integration", candidates, runner, policy).run()
            rows.append(
                {
                    "method": name,
                    "landed": len(report.merged),
                    "held": {
                        o.task_id: [
                            {"kind": c.kind, "partner": c.partner, "details": c.details}
                            for c in o.conflicts
                        ]
                        for o in report.held
                    },
                    "result_passes_tests": runner.run(report.integration_commit).passed,
                    "test_runs": report.test_runs,
                    "seconds": round(report.seconds, 2),
                }
            )
        if args.record:
            gitutil.git(repo, "worktree", "remove", "--force", str(Path(tmp) / "work"))
            record(repo, [c.task_id for c in candidates], args.record)
    result = {
        "data": "seven changes to this repository by Claude Sonnet subagents working at the "
        "same time, results/agent-branches",
        "base": args.base,
        "tests": TESTS,
        **describe(),
        "methods": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    for row in rows:
        print(json.dumps(row))


if __name__ == "__main__":
    main()
