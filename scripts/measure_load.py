"""How much time does coordination itself take with many agents and a large repository?

Every task adds a function to a different module of a real repository. The agents are real
HTTP requests to a local endpoint that answers after a fixed delay, so the agent phase
shows how well they overlap. The test command is a no-op: what is left is this tool.

Usage: python scripts/measure_load.py REPO [--tasks 8 16 32 64] [--out results/load.json]
"""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from environment import ROOT, describe, use_this_python

from merge_coordinator import gitutil
from merge_coordinator.agents import OpenAICompatibleAgent
from merge_coordinator.coordinator import coordinate
from merge_coordinator.scan import scan_source
from merge_coordinator.tasks import Task, TaskSet
from tests.chat import ChatStub

DELAY = 5.0


class SlowChat(ChatStub):
    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        time.sleep(DELAY)
        super().do_POST()


class Server(ThreadingHTTPServer):
    request_queue_size = 128


def edit_for(path: str, source: str) -> str:
    """Add a function after the last one in the file that starts at the left margin."""
    line = source.splitlines()[-1]
    if source.count(line + "\n") != 1 or not source.endswith("\n"):
        return ""
    block = f"{line}\n\n\ndef added_by_task():\n    return 1\n"
    return f"FILE: {path}\n<<<<<<< SEARCH\n{line}\n=======\n{block}>>>>>>> REPLACE\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo", type=Path)
    parser.add_argument("--tasks", type=int, nargs="+", default=[8, 16, 32, 64])
    parser.add_argument("--out", type=Path, default=ROOT / "results" / "load.json")
    args = parser.parse_args()
    use_this_python()
    source_repo = gitutil.toplevel(args.repo)
    files = gitutil.ls_files(source_repo, "HEAD")
    python_files = [f for f in files if f.endswith(".py")]
    sources = gitutil.show_files(source_repo, "HEAD", python_files)
    replies = {}
    for path, source in sources.items():
        if path.startswith("tests/") or not scan_source(source):
            continue
        reply = edit_for(path, source)
        if reply:
            replies[path] = reply
    paths = sorted(replies)
    server = Server(("127.0.0.1", 0), SlowChat)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/v1"

    rows = []
    for count in args.tasks:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            repo = Path(tmp) / "repo"
            shutil.copytree(source_repo, repo, symlinks=True)
            gitutil.git(repo, "config", "user.name", "measure")
            gitutil.git(repo, "config", "user.email", "measure@example.invalid")
            chosen = [paths[i * len(paths) // count] for i in range(count)]
            tasks = [Task(f"t{i}", f"Add a function to {p}", [p]) for i, p in enumerate(chosen)]
            ChatStub.by_task = {t.id: replies[p] for t, p in zip(tasks, chosen, strict=True)}
            base = gitutil.git(repo, "branch", "--show-current").strip() or "HEAD"
            taskset = TaskSet(tasks, base=base, test_command="git --version")
            agent = OpenAICompatibleAgent(url, "m")
            report = coordinate(repo, taskset, agent, jobs=count)
        agents = report.extra["agent_seconds"]
        rows.append(
            {
                "tasks": count,
                "merged": len(report.merged),
                "agent_errors": len(report.agent_errors),
                "total_seconds": round(report.seconds, 2),
                "agent_phase_seconds": round(agents, 2),
                "analysis_seconds": round(report.analysis_seconds, 2),
                "other_seconds": round(report.seconds - agents - report.analysis_seconds, 2),
                "test_runs": report.test_runs,
            }
        )
        print(json.dumps(rows[-1]), flush=True)
    server.shutdown()
    result = {
        "data": "one added function per task in a real repository, agents answered by a local "
        f"endpoint after {DELAY:g} s, no-op test command",
        "repository": gitutil.git(source_repo, "remote", "get-url", "origin").strip(),
        "repository_commit": gitutil.rev_parse(source_repo, "HEAD"),
        "files": len(files),
        "python_files": len(python_files),
        "python_lines": sum(s.count("\n") for s in sources.values()),
        **describe(),
        "runs": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
