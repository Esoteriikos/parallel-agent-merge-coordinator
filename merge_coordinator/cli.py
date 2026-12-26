"""Command line entry point: ``mergecoord``."""

from __future__ import annotations

import argparse
import sys
import webbrowser
from pathlib import Path

from merge_coordinator import __version__
from merge_coordinator.agents import AgentError, make_agent
from merge_coordinator.board import make_server
from merge_coordinator.coordinator import coordinate, drop_task, land_task, merge_branches
from merge_coordinator.gitutil import GitError
from merge_coordinator.planner import Policy
from merge_coordinator.report import RunReport
from merge_coordinator.tasks import TaskSet


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mergecoord",
        description="Run coding agents in parallel worktrees and merge them through a test gate.",
    )
    parser.add_argument("--version", action="version", version=f"mergecoord {__version__}")
    sub = parser.add_subparsers(dest="command")

    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("repo", type=Path, help="path inside the target git repository")
    shared.add_argument("--test-timeout", type=float, default=600, help="seconds per test run")
    shared.add_argument(
        "--reruns",
        type=int,
        default=2,
        help="times to repeat a failing test run before holding a task for it (default 2)",
    )
    shared.add_argument(
        "--on-structural",
        choices=["hold", "merge"],
        default="hold",
        help="hold a task that changed a function another merged task changed (default), "
        "or report it and merge if the tests pass",
    )
    shared.add_argument("--note", default="", help="a line about this run, shown on the board")
    shared.add_argument("--json", type=Path, help="also write the full report as JSON here")
    shared.add_argument(
        "--remove-worktrees", action="store_true", help="delete worktrees after the run"
    )

    run = sub.add_parser(
        "run", parents=[shared], help="split tasks, run agents, check conflicts, merge"
    )
    run.add_argument(
        "--tasks", type=Path, required=True, help="JSON file with base, test_command, tasks"
    )
    run.add_argument("--base-url", help="OpenAI-compatible endpoint; default $OPENAI_BASE_URL")
    run.add_argument("--model", help="model name; default $OPENAI_MODEL")
    run.add_argument(
        "--agent-timeout", type=float, default=300, help="seconds per model request (default 300)"
    )
    run.add_argument(
        "--attempts",
        type=int,
        default=3,
        help="tries per task; edits that do not apply and failing tests go back to the model",
    )
    run.add_argument("--jobs", type=int, default=4, help="agents running at once (default 4)")
    run.add_argument(
        "--reset",
        action="store_true",
        help="delete and recreate the task and integration branches if they exist",
    )

    merge = sub.add_parser(
        "merge", parents=[shared], help="check and merge branches that already exist"
    )
    merge.add_argument("branches", nargs="+", help="branches to merge, whoever wrote them")
    merge.add_argument("--base", default="main", help="branch to start from (default main)")
    merge.add_argument("--test", default="python -m pytest -q", help="test command")
    merge.add_argument("--integration-branch", default="integration")
    merge.add_argument(
        "--reset", action="store_true", help="replace the integration branch if it exists"
    )

    for name, text in (
        ("land", "land a held task on the integration branch if the tests pass there"),
        ("drop", "delete the worktree and branch of a task"),
    ):
        one = sub.add_parser(name, help=text, description=text)
        one.add_argument("repo", type=Path, help="path inside the target git repository")
        one.add_argument("task", help="task id or branch, as the report names it")

    board = sub.add_parser("board", help="follow a run, or open a finished one, in the browser")
    board.add_argument("source", type=Path, help="the target repository, or a recorded run file")
    board.add_argument("--port", type=int, default=8765, help="port on 127.0.0.1 (default 8765)")
    board.add_argument("--open", action="store_true", help="open the page in the browser")
    return parser


def _execute(args: argparse.Namespace) -> RunReport:
    options = {
        "policy": Policy(structural=args.on_structural == "hold"),
        "reset": args.reset,
        "keep_worktrees": not args.remove_worktrees,
        "test_timeout": args.test_timeout,
        "reruns": args.reruns,
        "note": args.note,
    }
    if args.command == "merge":
        return merge_branches(
            args.repo,
            args.branches,
            base=args.base,
            test_command=args.test,
            integration_branch=args.integration_branch,
            **options,
        )
    tasks = TaskSet.load(args.tasks)
    agent = make_agent(
        args.base_url,
        args.model,
        attempts=args.attempts,
        timeout=args.agent_timeout,
        test_command=tasks.test_command,
        test_timeout=args.test_timeout,
    )
    return coordinate(args.repo, tasks, agent, jobs=args.jobs, **options)


def _board(args: argparse.Namespace) -> int:
    server = make_server(args.source, args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"board: {url}  (Ctrl+C to stop)", flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 1
    try:
        if args.command == "board":
            return _board(args)
        if args.command == "drop":
            restore = drop_task(args.repo, args.task)
            print(f"dropped {args.task}\nto bring it back: {restore}")
            return 0
        if args.command == "land":
            report = land_task(args.repo, args.task)
            print(report.render())
            return 0 if report.merged else 1
        report = _execute(args)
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
