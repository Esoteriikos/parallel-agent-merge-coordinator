"""Command line entry point: ``mergecoord``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from merge_coordinator import __version__
from merge_coordinator.agents import AgentError, make_agent
from merge_coordinator.coordinator import coordinate
from merge_coordinator.gitutil import GitError
from merge_coordinator.tasks import TaskSet


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mergecoord",
        description="Run coding agents in parallel worktrees and merge them through a test gate.",
    )
    parser.add_argument("--version", action="version", version=f"mergecoord {__version__}")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="split tasks, run agents, check conflicts, merge")
    run.add_argument("repo", type=Path, help="path inside the target git repository")
    run.add_argument(
        "--tasks", type=Path, required=True, help="JSON file with base, test_command, tasks"
    )
    run.add_argument("--base-url", help="OpenAI-compatible endpoint; default $OPENAI_BASE_URL")
    run.add_argument("--model", help="model name; default $OPENAI_MODEL")
    run.add_argument("--test-timeout", type=float, default=600, help="seconds per test run")
    run.add_argument("--jobs", type=int, default=4, help="agents running at once (default 4)")
    run.add_argument(
        "--on-structural",
        choices=["hold", "merge"],
        default="hold",
        help="hold a task that changed a function another merged task changed (default), "
        "or report it and merge if the tests pass",
    )
    run.add_argument(
        "--reset",
        action="store_true",
        help="delete and recreate the task and integration branches if they exist",
    )
    run.add_argument("--json", type=Path, help="also write the full report as JSON here")
    run.add_argument(
        "--remove-worktrees", action="store_true", help="delete worktrees after the run"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 1
    try:
        report = coordinate(
            args.repo,
            TaskSet.load(args.tasks),
            make_agent(args.base_url, args.model),
            on_structural=args.on_structural,
            jobs=args.jobs,
            reset=args.reset,
            test_timeout=args.test_timeout,
            keep_worktrees=not args.remove_worktrees,
        )
    except (AgentError, GitError, OSError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(report.render())
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(report.to_json(), encoding="utf-8")
    return 2 if report.agent_errors else 0


if __name__ == "__main__":
    sys.exit(main())
