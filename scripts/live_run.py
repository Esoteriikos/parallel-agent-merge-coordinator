"""Run the command line tool end to end with a real model on the small test repository.

Builds the repository, writes a task file, and runs ``mergecoord run`` exactly as a user
would. The model decides every edit, so which tasks land depends on what it writes.

Usage: python scripts/live_run.py --base-url URL --model NAME [--out results/live-run.json]
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from merge_coordinator import gitutil  # noqa: E402
from tests.fixture import PLANTED, TEST_COMMAND, make_fixture_repo  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--jobs", default="2")
    parser.add_argument("--out", type=Path, default=ROOT / "results" / "live-run.json")
    args = parser.parse_args()
    os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        repo = make_fixture_repo(Path(tmp) / "shop")
        tasks = [{"id": t["id"], "description": t["description"]} for t in PLANTED]
        tasks_file = Path(tmp) / "tasks.json"
        tasks_file.write_text(json.dumps({"test_command": TEST_COMMAND, "tasks": tasks}))
        report_file = Path(tmp) / "report.json"
        command = [sys.executable, "-m", "merge_coordinator.cli", "run", str(repo)]
        command += ["--tasks", str(tasks_file), "--json", str(report_file), "--jobs", args.jobs]
        command += ["--base-url", args.base_url, "--model", args.model]
        code = subprocess.run(command, cwd=ROOT).returncode
        if not report_file.exists():
            return code or 1
        report = json.loads(report_file.read_text(encoding="utf-8"))
        diffs = {
            o["task_id"]: gitutil.git(repo, "diff", "main", o["commit"]) for o in report["outcomes"]
        }
        # The promise of the tool: whatever the model wrote, integration passes the tests.
        gitutil.git(repo, "checkout", "-q", report["integration_branch"])
        final = subprocess.run(TEST_COMMAND, shell=True, cwd=repo, capture_output=True)

    result = {
        "model": args.model,
        "commit": gitutil.rev_parse(ROOT, "HEAD"),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "python": platform.python_version(),
        "exit_code": code,
        "integration_passes_tests": final.returncode == 0,
        "report": report,
        "diffs": diffs,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"integration passes the tests: {result['integration_passes_tests']}")
    return 0 if result["integration_passes_tests"] else 1


if __name__ == "__main__":
    sys.exit(main())
