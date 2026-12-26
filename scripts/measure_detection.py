"""Which conflicting pairs does each method stop, and what does each part of it add?

Baselines are git's own merge, and git's merge followed by the test suite. The other rows
are this project whole, and with one part removed at a time.

Usage: python scripts/measure_detection.py [--repeats N] [--out results/detection.json]
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from environment import ROOT, describe, use_this_python

from merge_coordinator.conflicts import SuiteRunner, merge_commit, merge_tree, structural_overlap
from merge_coordinator.planner import Candidate, compare, gather
from tests.fixture import TEST_COMMAND, make_fixture_repo
from tests.pairs import FILES, PAIRS, Pair

# Each method is a rule over what the checks found for a pair.
METHODS: dict[str, Callable[[dict], bool]] = {
    "git": lambda f: f["textual"],
    "git + tests": lambda f: f["textual"] or f["tests"],
    "coordinator": lambda f: f["textual"] or f["structural"] or f["reference"] or f["tests"],
    "without same-function check": lambda f: f["textual"] or f["reference"] or f["tests"],
    "without call-graph check": lambda f: f["textual"] or f["structural"] or f["tests"],
    "without tests": lambda f: f["textual"] or f["structural"] or f["reference"],
    "comparing by line, not by name": lambda f: (
        f["textual"] or f["any_edit_to_same_function"] or f["reference"] or f["tests"]
    ),
}


def measure(repo: Path, runner: SuiteRunner, pair: Pair, repeats: int) -> dict:
    sides = [f"task/{pair.name}-left", f"task/{pair.name}-right"]
    seconds: dict[str, list[float]] = {"textual": [], "prediction": [], "tests": []}
    for _ in range(repeats):
        start = time.perf_counter()
        merged = merge_tree(repo, *sides)
        seconds["textual"].append(time.perf_counter() - start)

        start = time.perf_counter()
        facts = gather(repo, "main", [Candidate(side, side) for side in sides])
        found = compare(repo, facts)
        # compare() repeats the textual merge; count it once.
        elapsed = time.perf_counter() - start - seconds["textual"][-1]
        seconds["prediction"].append(max(elapsed, 0.0))

        tests_fail = False
        if merged.clean:
            start = time.perf_counter()
            commit = merge_commit(repo, merged.tree, sides, pair.name)
            runner.cache.clear()
            tests_fail = not runner.run(commit).passed
            seconds["tests"].append(time.perf_counter() - start)

    truth = not merged.clean
    if merged.clean:
        # The answer comes from running what both tasks asked for on the merged tree.
        code = f"import shop, labels\n{pair.check}\n"
        command = [sys.executable, "-B", "-c", code]
        truth = subprocess.run(command, cwd=runner.worktree, capture_output=True).returncode != 0
    if truth != pair.conflict:
        raise SystemExit(f"{pair.name}: labelled conflict={pair.conflict}, measured {truth}")
    kinds = {c.kind for c in found.between(*sides)}
    findings = {
        "textual": not merged.clean,
        "structural": "structural" in kinds,
        "reference": "reference" in kinds,
        "tests": tests_fail,
        "any_edit_to_same_function": bool(structural_overlap(facts[0].symbols, facts[1].symbols)),
        "suspected_only": bool(found.suspicions) and not kinds,
    }
    return {
        "pair": pair.name,
        "group": pair.group,
        "conflict": truth,
        "findings": findings,
        "stopped_by": {name: bool(rule(findings)) for name, rule in METHODS.items()},
        "seconds": {k: round(statistics.median(v), 4) if v else None for k, v in seconds.items()},
    }


def summarise(rows: list[dict]) -> dict:
    conflicts = [r for r in rows if r["conflict"]]
    compatible = [r for r in rows if not r["conflict"]]
    groups = {
        group: [r for r in conflicts if r["group"] == group]
        for group in dict.fromkeys(r["group"] for r in conflicts)
    }

    def median(check: str) -> float:
        times = [r["seconds"][check] for r in rows if r["seconds"][check] is not None]
        return round(statistics.median(times), 4)

    return {
        "conflicts": len(conflicts),
        "compatible": len(compatible),
        "check_seconds_median": {c: median(c) for c in ("textual", "prediction", "tests")},
        "methods": {
            m: {
                "stopped": sum(r["stopped_by"][m] for r in conflicts),
                "missed": sum(not r["stopped_by"][m] for r in conflicts),
                "wrongly_stopped": sum(r["stopped_by"][m] for r in compatible),
            }
            for m in METHODS
        },
        "missed_by_group": {
            group: {"pairs": len(members)}
            | {m: sum(not r["stopped_by"][m] for r in members) for m in METHODS}
            for group, members in groups.items()
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeats", type=int, default=3, help="timing repeats per pair")
    parser.add_argument("--out", type=Path, default=ROOT / "results" / "detection.json")
    args = parser.parse_args()
    use_this_python()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        branches = {}
        for pair in PAIRS:
            branches[f"{pair.name}-left"] = pair.left
            branches[f"{pair.name}-right"] = pair.right
        repo = make_fixture_repo(Path(tmp) / "repo", branches, FILES)
        runner = SuiteRunner(repo, Path(tmp) / "merged", TEST_COMMAND)
        if not runner.run("main").passed:
            raise SystemExit("the suite fails on main")
        rows = [measure(repo, runner, pair, args.repeats) for pair in PAIRS]

    result = {
        "data": f"{len(PAIRS)} hand-written pairs of changes in tests/pairs.py",
        **describe(),
        "repeats": args.repeats,
        "summary": summarise(rows),
        "pairs": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
