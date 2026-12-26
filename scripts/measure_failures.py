"""What flaky tests do to a merge queue, with and without rerunning failures.

Sixteen tasks that are all fine, and a suite in which one test fails at random. A task that
is held anyway was held for nothing.

Usage: python scripts/measure_failures.py [--seeds N] [--out results/flaky.json]
"""

from __future__ import annotations

import argparse
import json
import statistics
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from environment import ROOT, describe, use_this_python

from merge_coordinator import gitutil
from merge_coordinator.conflicts import SuiteRunner
from merge_coordinator.planner import Candidate
from merge_coordinator.queue import MergeQueue
from tests.fixture import TEST_COMMAND, make_fixture_repo

TASKS = 16
RATES = (0.05, 0.1, 0.2)
RERUNS = (0, 1, 2)


def run_one(job: tuple[int, float, int]) -> dict:
    seed, rate, reruns = job
    use_this_python()
    files = {f"m{i}.py": f"def f{i}():\n    return {i}\n" for i in range(TASKS)}
    files["tests/__init__.py"] = ""
    # The test counts its runs in a file outside the worktree, so a seed repeats exactly.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        counter = Path(tmp) / "count"
        files["tests/test_random.py"] = (
            "import pathlib\nimport random\nimport unittest\n\n\n"
            "class Random(unittest.TestCase):\n    def test_random(self):\n"
            f"        counter = pathlib.Path({str(counter)!r})\n"
            "        n = len(counter.read_text()) if counter.exists() else 0\n"
            "        counter.write_text('x' * (n + 1))\n"
            f"        roll = random.Random(f'{seed}-{{n}}').random()\n"
            f"        self.assertGreaterEqual(roll, {rate})\n"
        )
        branches = {
            f"t{i}": {f"m{i}.py": f"def f{i}():\n    return {i} + 0\n"} for i in range(TASKS)
        }
        repo = make_fixture_repo(Path(tmp) / "repo", branches, files)
        candidates = [Candidate(t, gitutil.rev_parse(repo, f"task/{t}")) for t in branches]
        runner = SuiteRunner(repo, Path(tmp) / "work", TEST_COMMAND, reruns=reruns)
        report = MergeQueue(repo, "main", "integration", candidates, runner).run()
    return {
        "seed": seed,
        "failure_rate": rate,
        "reruns": reruns,
        "held_for_nothing": len(report.held),
        "test_runs": report.test_runs,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seeds", type=int, default=40)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--out", type=Path, default=ROOT / "results" / "flaky.json")
    args = parser.parse_args()
    jobs = [(s, rate, reruns) for rate in RATES for reruns in RERUNS for s in range(args.seeds)]
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        rows = list(pool.map(run_one, jobs, chunksize=4))
    summary = []
    for rate in RATES:
        for reruns in RERUNS:
            mine = [r for r in rows if (r["failure_rate"], r["reruns"]) == (rate, reruns)]
            summary.append(
                {
                    "failure_rate": rate,
                    "reruns": reruns,
                    "tasks": TASKS * len(mine),
                    "held_for_nothing": sum(r["held_for_nothing"] for r in mine),
                    "test_runs_mean": round(statistics.mean(r["test_runs"] for r in mine), 2),
                }
            )
    result = {
        "data": f"{args.seeds} generated queues of {TASKS} good tasks per row, one random test",
        **describe(),
        "summary": summary,
        "runs": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    for row in summary:
        print(json.dumps(row))


if __name__ == "__main__":
    main()
