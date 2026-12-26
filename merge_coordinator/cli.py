"""Command line entry point: ``mergecoord``."""

from __future__ import annotations

import argparse
import sys

from merge_coordinator import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mergecoord",
        description="Run coding agents in parallel worktrees and merge them through a test gate.",
    )
    parser.add_argument("--version", action="version", version=f"mergecoord {__version__}")
    parser.add_subparsers(dest="command")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
