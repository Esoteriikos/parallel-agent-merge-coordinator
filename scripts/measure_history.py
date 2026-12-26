"""How often does the tool hold changes that real projects landed one after the other?

Takes commits from a project's history and replays nearby ones as if two agents had made
them at the same time from the same base. The project kept both, so any hold is one a
person would have had to wave through. A merged pull request counts as one change. Pairs
where the second does not apply to the base are left out: it was built on what came between.

Usage: python scripts/measure_history.py REPO... [--commits N] [--out results/history.json]
"""

from __future__ import annotations

import argparse
import json
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from environment import ROOT, describe

from merge_coordinator import gitutil
from merge_coordinator.conflicts import merge_commit
from merge_coordinator.planner import Candidate, compare, gather


def apply_to(repo: Path, commit: str, base: str) -> str | None:
    """The change of ``commit`` as a commit on ``base``, or None if it does not apply."""
    if gitutil.rev_parse(repo, f"{commit}^") == base:
        return commit
    code, out, error = gitutil.git_rc(
        repo, "merge-tree", "--write-tree", "--name-only", f"--merge-base={commit}^", base, commit
    )
    if code not in (0, 1):
        raise gitutil.GitError(error)
    if code == 1:
        return None
    return merge_commit(repo, out.splitlines()[0], [base], commit)


def replay(job: tuple[Path, int, int]) -> dict:
    repo, limit, distance = job
    log = gitutil.git(
        repo,
        "log",
        "--first-parent",
        f"-{limit}",
        "--format=%H",
        "HEAD",
        "--",
        "*.py",
    )
    commits = log.split()[::-1]
    pairs, skipped, rows = 0, 0, []
    same_file = suspected = 0
    for i, first in enumerate(commits):
        base = gitutil.rev_parse(repo, f"{first}^")
        [one] = gather(repo, base, [Candidate("first", first)])
        for second in commits[i + 1 : i + 1 + distance]:
            moved = apply_to(repo, second, base)
            if moved is None:
                skipped += 1
                continue
            pairs += 1
            [two] = gather(repo, base, [Candidate("second", moved)])
            found = compare(repo, [one, two])
            same_file += bool(one.change.hunks.keys() & two.change.hunks.keys())
            suspected += bool(found.suspicions)
            holds = found.between("first", "second")
            if holds:
                rows.append(
                    {
                        "first": first,
                        "second": second,
                        "kinds": [c.kind for c in holds],
                        "details": [d for c in holds for d in c.details],
                    }
                )
    kinds = {
        kind: sum(kind in r["kinds"] for r in rows)
        for kind in ("textual", "structural", "reference")
    }
    return {
        "repository": gitutil.git(repo, "remote", "get-url", "origin").strip(),
        "head": gitutil.rev_parse(repo, "HEAD"),
        "commits": len(commits),
        "pairs": pairs,
        "pairs_left_out": skipped,
        "pairs_sharing_a_file": same_file,
        "held": len(rows),
        "held_by": kinds,
        "suspected": suspected,
        "holds": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repos", type=Path, nargs="+")
    parser.add_argument("--commits", type=int, default=200, help="latest commits per project")
    parser.add_argument("--distance", type=int, default=3, help="how many later commits to pair")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--out", type=Path, default=ROOT / "results" / "history.json")
    args = parser.parse_args()
    jobs = [(gitutil.toplevel(repo), args.commits, args.distance) for repo in args.repos]
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        projects = list(pool.map(replay, jobs))
    for project in projects:
        print(json.dumps({k: v for k, v in project.items() if k != "holds"}))
    totals = {k: sum(p[k] for p in projects) for k in ("pairs", "pairs_sharing_a_file", "held")}
    totals["held_by"] = {k: sum(p["held_by"][k] for p in projects) for k in projects[0]["held_by"]}
    result = {
        "data": "commit history of public projects, nearby commits replayed on one base",
        **describe(),
        "totals": totals,
        "projects": projects,
    }
    print(json.dumps(totals))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
