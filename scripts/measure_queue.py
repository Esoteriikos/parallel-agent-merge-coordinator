"""How many test runs does it take to land sixteen tasks, and does anything broken get in?

Each scenario is a generated repository with sixteen task branches and a number of planted
troubles. Every strategy lands the same branches. Baselines are one task at a time, and
one batch halved on failure, the way bors and GitHub's merge queue work.

Usage: python scripts/measure_queue.py [--seeds N] [--troubles 0 1 2 4] [--out FILE]
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import tempfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from environment import ROOT, describe, use_this_python

from merge_coordinator import gitutil
from merge_coordinator.conflicts import SuiteRunner
from merge_coordinator.planner import Candidate, Policy
from merge_coordinator.queue import MergeQueue
from tests.fixture import TEST_COMMAND, make_fixture_repo

TASKS = 16
NOTHING = dict.fromkeys(
    ("structural", "reference", "choose", "batch", "output", "suspects", "search", "explain"), False
)
STRATEGIES = {
    "one at a time": Policy(**NOTHING),
    "batch, halved on failure": Policy(**{**NOTHING, "batch": True}),
    "coordinator": Policy(),
    "without prediction": Policy(structural=False, reference=False),
    "without choosing": Policy(choose=False),
    "without failure output": Policy(output=False),
    "without suspects": Policy(suspects=False),
    "without naming partners": Policy(explain=False),
    # With no hint to go by, what is left is how the batch is split.
    "no hints, search": Policy(output=False, suspects=False, explain=False),
    "no hints, halving": Policy(output=False, suspects=False, explain=False, search=False),
}
RUN_CHECKS = """import pathlib
import unittest


class Checks(unittest.TestCase):
    def test_checks(self):
        for path in sorted(pathlib.Path("checks").glob("*.txt")):
            with self.subTest(path.name):
                exec(path.read_text(), {})
"""


def module(i: int, function: str = "", body: str = "", extra: str = "") -> str:
    name = function or f"load{i}"
    return (
        f"import m{(i + 1) % TASKS}\n\n\ndef {name}():\n    return {body or i}\n\n\n"
        f"def use{i}():\n    return {name}() + 0\n{extra}"
    )


@dataclass
class Scenario:
    branches: dict[str, dict[str, str | None]] = field(default_factory=dict)
    clashes: list[tuple[str, str]] = field(default_factory=list)  # cannot both land
    broken: list[str] = field(default_factory=list)  # cannot land at all
    kinds: list[str] = field(default_factory=list)


def generate(seed: int, troubles: int) -> Scenario:
    """Independent tasks, then ``troubles`` groups of them replaced by tasks that interact."""
    rng = random.Random(f"{seed}-{troubles}")
    result = Scenario()
    order = rng.sample(range(TASKS), TASKS)
    edits: dict[int, dict[str, str | None]] = {
        i: {f"m{i}.py": module(i, body=f"{i} + 0")} for i in range(TASKS)
    }

    def caller(i: int, target: int, expects: int | None) -> dict[str, str | None]:
        """Task i adds a function that calls load<target>, with or without a check of it."""
        extra = (
            f"\n\ndef total{i}():\n    import m{target}\n\n    return m{target}.load{target}()\n"
        )
        files: dict[str, str | None] = {f"m{i}.py": module(i, extra=extra)}
        if expects is not None:
            files[f"checks/t{i}.txt"] = f"import m{i}\nassert m{i}.total{i}() == {expects}\n"
        return files

    for _ in range(troubles):
        kind = rng.choice(["rename", "behaviour", "harmless", "unlinked", "broken"])
        result.kinds.append(kind)
        a, b = order.pop(), order.pop()
        if kind == "rename":  # one task renames what two others start to call
            c = order.pop()
            edits[a] = {f"m{a}.py": module(a, function=f"fetch{a}")}
            edits[b] = caller(b, a, a)
            edits[c] = caller(c, a, None)
            result.clashes += [(f"t{a}", f"t{b}"), (f"t{a}", f"t{c}")]
        elif kind == "behaviour":
            edits[a] = {f"m{a}.py": module(a, body=f"{a} + 100")}
            edits[b] = caller(b, a, a)
            result.clashes.append((f"t{a}", f"t{b}"))
        elif kind == "harmless":
            edits[b] = caller(b, a, a)
        elif kind == "unlinked":  # connected through a file, which no reading of names shows
            edits[a] = {f"data{a}.txt": "new"}
            edits[b] = {
                f"checks/t{b}.txt": f"import os\nassert not os.path.exists('data{a}.txt')\n"
            }
            result.clashes.append((f"t{a}", f"t{b}"))
        else:
            edits[a] = {f"checks/t{a}.txt": "raise ValueError('never passes')\n"}
            result.broken.append(f"t{a}")
    for i in rng.sample(range(TASKS), TASKS):  # the order they are submitted in
        result.branches[f"t{i}"] = edits[i]
    return result


def most_that_can_land(scenario: Scenario) -> int:
    """Troubles never share tasks, so each clashing group is settled on its own."""
    groups: dict[str, list[tuple[str, str]]] = {}
    for a, b in scenario.clashes:
        groups.setdefault(a, []).append((a, b))
    return TASKS - len(scenario.broken) - len(groups)


def run_scenario(job: tuple[int, int]) -> list[dict]:
    seed, troubles = job
    use_this_python()
    scenario = generate(seed, troubles)
    files = {f"m{i}.py": module(i) for i in range(TASKS)}
    files |= {"tests/__init__.py": "", "tests/test_checks.py": RUN_CHECKS}
    rows = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        repo = make_fixture_repo(Path(tmp) / "repo", scenario.branches, files)
        candidates = [Candidate(t, gitutil.rev_parse(repo, f"task/{t}")) for t in scenario.branches]
        for name, policy in STRATEGIES.items():
            runner = SuiteRunner(repo, Path(tmp) / "work", TEST_COMMAND, reruns=0)
            queue = MergeQueue(repo, "main", "integration", candidates, runner, policy)
            report = queue.run()
            landed = {o.task_id for o in report.merged}
            bad = [pair for pair in scenario.clashes if landed.issuperset(pair)]
            rows.append(
                {
                    "seed": seed,
                    "troubles": troubles,
                    "kinds": scenario.kinds,
                    "strategy": name,
                    "test_runs": report.test_runs,
                    "landed": len(landed),
                    "could_land": most_that_can_land(scenario),
                    "broken_landed": len(bad) + len(landed.intersection(scenario.broken)),
                    "seconds": round(report.seconds, 3),
                    "analysis_seconds": round(report.analysis_seconds, 3),
                }
            )
    return rows


def summarise(rows: list[dict]) -> list[dict]:
    summary = []
    for troubles in sorted({r["troubles"] for r in rows}):
        for name in STRATEGIES:
            mine = [r for r in rows if r["troubles"] == troubles and r["strategy"] == name]
            summary.append(
                {
                    "troubles": troubles,
                    "strategy": name,
                    "scenarios": len(mine),
                    "test_runs_mean": round(statistics.mean(r["test_runs"] for r in mine), 2),
                    "landed": sum(r["landed"] for r in mine),
                    "could_land": sum(r["could_land"] for r in mine),
                    "broken_landed": sum(r["broken_landed"] for r in mine),
                }
            )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seeds", type=int, default=10, help="scenarios per number of troubles")
    parser.add_argument("--troubles", type=int, nargs="+", default=[0, 1, 2, 4])
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--out", type=Path, default=ROOT / "results" / "queue.json")
    args = parser.parse_args()
    jobs = [(seed, troubles) for troubles in args.troubles for seed in range(args.seeds)]
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        rows = [row for result in pool.map(run_scenario, jobs) for row in result]
    summary = summarise(rows)
    result = {
        "data": f"generated repositories with {TASKS} task branches, see scripts/measure_queue.py",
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
