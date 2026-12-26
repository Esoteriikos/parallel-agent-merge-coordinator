"""Which conflicting pairs does each method stop, and what does each check cost?

Three methods look at the same pairs of branches:

  git           textual merge only
  git + tests   textual merge, then the test suite on the merged tree
  coordinator   both of those plus the same-function check

Usage: python scripts/measure_detection.py [--repeats N] [--out results/detection.json]
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from merge_coordinator import gitutil  # noqa: E402
from merge_coordinator.conflicts import (  # noqa: E402
    SuiteRunner,
    changed_symbols,
    merge_commit,
    merge_tree,
    read_change,
    structural_overlap,
)
from tests.fixture import TEST_COMMAND, make_fixture_repo  # noqa: E402
from tests.pairs import FILES, PAIRS, Pair  # noqa: E402

METHODS = ("git", "git + tests", "coordinator")


def measure(repo: Path, runner: SuiteRunner, pair: Pair, repeats: int) -> dict:
    left, right = f"task/{pair.name}-left", f"task/{pair.name}-right"
    seconds: dict[str, list[float]] = {"textual": [], "structural": [], "behavioural": []}
    for _ in range(repeats):
        start = time.perf_counter()
        merged = merge_tree(repo, left, right)
        seconds["textual"].append(time.perf_counter() - start)

        start = time.perf_counter()
        shared = structural_overlap(
            changed_symbols(read_change(repo, "main", left)),
            changed_symbols(read_change(repo, "main", right)),
        )
        seconds["structural"].append(time.perf_counter() - start)

        tests_fail = None
        if merged.clean:
            start = time.perf_counter()
            commit = merge_commit(repo, merged.tree, [left, right], pair.name)
            runner.cache.clear()
            tests_fail = not runner.run(commit).passed
            seconds["behavioural"].append(time.perf_counter() - start)

    textual = not merged.clean
    truth = textual
    if merged.clean:
        # The answer comes from running what both tasks asked for on the merged tree.
        code = f"import shop, labels\n{pair.check}\n"
        check = subprocess.run(
            [sys.executable, "-c", code], cwd=runner.worktree, capture_output=True
        )
        truth = check.returncode != 0
    if truth != pair.conflict:
        raise SystemExit(f"{pair.name}: labelled conflict={pair.conflict}, measured {truth}")
    return {
        "pair": pair.name,
        "group": pair.group,
        "conflict": truth,
        "textual": textual,
        "structural": bool(shared),
        "behavioural": tests_fail,
        "stopped_by": {
            "git": textual,
            "git + tests": textual or bool(tests_fail),
            "coordinator": textual or bool(tests_fail) or bool(shared),
        },
        "seconds": {k: round(statistics.median(v), 4) if v else None for k, v in seconds.items()},
    }


def summarise(rows: list[dict]) -> dict:
    conflicts = [r for r in rows if r["conflict"]]
    compatible = [r for r in rows if not r["conflict"]]
    checks = {
        name: statistics.median(r["seconds"][name] for r in rows if r["seconds"][name] is not None)
        for name in ("textual", "structural", "behavioural")
    }
    cost = {
        "git": checks["textual"],
        "git + tests": checks["textual"] + checks["behavioural"],
        "coordinator": sum(checks.values()),
    }
    return {
        "conflicts": len(conflicts),
        "compatible": len(compatible),
        "check_seconds_median": {k: round(v, 4) for k, v in checks.items()},
        "methods": {
            m: {
                "missed": sum(not r["stopped_by"][m] for r in conflicts),
                "wrongly_stopped": sum(r["stopped_by"][m] for r in compatible),
                "seconds_per_pair": round(cost[m], 3),
            }
            for m in METHODS
        },
        "missed_by_group": {
            group: {m: sum(not r["stopped_by"][m] for r in members) for m in METHODS}
            | {"pairs": len(members)}
            for group in dict.fromkeys(r["group"] for r in conflicts)
            for members in [[r for r in conflicts if r["group"] == group]]
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeats", type=int, default=3, help="timing repeats per pair")
    parser.add_argument("--out", type=Path, default=ROOT / "results" / "detection.json")
    args = parser.parse_args()
    # "python" in the test command must be this interpreter.
    os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]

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
        "commit": gitutil.rev_parse(ROOT, "HEAD"),
        "platform": platform.platform(),
        "cpu": platform.processor() or platform.machine(),
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
        "git": gitutil.git(ROOT, "--version").strip(),
        "repeats": args.repeats,
        "summary": summarise(rows),
        "pairs": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
