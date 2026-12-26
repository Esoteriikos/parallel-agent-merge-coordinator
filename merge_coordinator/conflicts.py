"""The three conflict checks: textual, structural, behavioural."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from merge_coordinator import gitutil
from merge_coordinator.events import EventLog
from merge_coordinator.scan import is_python, owners_of_range, scan_source

ERROR_LINE = re.compile(r"^(E\s+)?[\w.]*(Error|Exception|Failure)\b|^(FAILED|ERROR|FAIL)\b.*::?")
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


# --- textual -----------------------------------------------------------------


@dataclass
class MergeTreeResult:
    """Outcome of ``git merge-tree --write-tree a b``."""

    tree: str
    conflicted_files: list[str]
    messages: str = ""

    @property
    def clean(self) -> bool:
        return not self.conflicted_files


def merge_tree(repo: Path, a: str, b: str) -> MergeTreeResult:
    """Merge two commits in memory. Exit 0 is clean, 1 has conflicts, anything else is an error."""
    rc, out, err = gitutil.git_rc(repo, "merge-tree", "--write-tree", "--name-only", a, b)
    if rc not in (0, 1):
        raise gitutil.GitError(f"merge-tree {a} {b} failed ({rc}): {err.strip()}")
    lines = out.splitlines()
    tree = lines[0].strip() if lines else ""
    files: list[str] = []
    messages: list[str] = []
    in_messages = False
    for line in lines[1:]:
        if not in_messages and line == "":
            in_messages = True
            continue
        (messages if in_messages else files).append(line)
    return MergeTreeResult(tree, files, "\n".join(messages))


def merge_commit(repo: Path, tree: str, parents: list[str], message: str) -> str:
    """Write a merge commit for an already computed tree without touching any working copy."""
    args = ["commit-tree", tree, "-m", message]
    for parent in parents:
        args += ["-p", parent]
    env_identity = {
        "GIT_AUTHOR_NAME": "mergecoord",
        "GIT_AUTHOR_EMAIL": "mergecoord@localhost",
        "GIT_COMMITTER_NAME": "mergecoord",
        "GIT_COMMITTER_EMAIL": "mergecoord@localhost",
    }
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, **env_identity},
    )
    if proc.returncode != 0:
        raise gitutil.GitError(f"commit-tree failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


# --- structural --------------------------------------------------------------


@dataclass
class ChangedSymbols:
    """Functions and classes a commit changed relative to a base, per file."""

    by_file: dict[str, set[str]] = field(default_factory=dict)
    non_python_files: list[str] = field(default_factory=list)

    def refs(self) -> set[str]:
        return {f"{path}::{name}" for path, names in self.by_file.items() for name in names}


def parse_hunks(diff_text: str) -> dict[str, list[tuple[int, int, int, int]]]:
    """Map each file in a ``-U0`` diff to its hunks as (old_start, old_len, new_start, new_len)."""
    hunks: dict[str, list[tuple[int, int, int, int]]] = {}
    current: str | None = None
    old_name: str | None = None
    body = 0  # changed lines left in the current hunk; they may look like headers
    for line in diff_text.split("\n"):
        if body and line[:1] in "+-":
            body -= 1
        elif line.startswith("diff --git "):
            current = old_name = None
        elif line.startswith("--- "):
            name = line[4:].rstrip("\t")  # git ends names containing spaces with a tab
            old_name = None if name == "/dev/null" else name.removeprefix("a/")
        elif line.startswith("+++ "):
            name = line[4:].rstrip("\t")
            # A deleted file keeps its old name so its symbols count as changed.
            current = old_name if name == "/dev/null" else name.removeprefix("b/")
            if current is not None:
                hunks.setdefault(current, [])
        elif line.startswith("@@") and current is not None:
            match = HUNK.match(line)
            if match:
                old_start, old_len, new_start, new_len = (
                    int(match.group(1)),
                    int(match.group(2) or 1),
                    int(match.group(3)),
                    int(match.group(4) or 1),
                )
                hunks[current].append((old_start, old_len, new_start, new_len))
                body = old_len + new_len
    return hunks


@dataclass
class Change:
    """The diff of one task and the sources of the Python files in it, read from git once."""

    hunks: dict[str, list[tuple[int, int, int, int]]]
    old: dict[str, str]
    new: dict[str, str]

    @property
    def files(self) -> list[str]:
        return sorted(self.hunks)


def read_change(repo: Path, base: str, ref: str) -> Change:
    options = ["-U0", "--no-color", "--no-ext-diff", "--no-renames"]
    options += ["--src-prefix=a/", "--dst-prefix=b/"]  # the user's config may change these
    diff = gitutil.git(repo, "diff", *options, base, ref)
    hunks = parse_hunks(diff)
    # Binary, empty and mode-only changes have no hunks; they still take part in a merge.
    for path in gitutil.git(repo, "diff", "--name-only", "--no-renames", base, ref).splitlines():
        hunks.setdefault(path, [])
    python_files = [p for p in hunks if is_python(p)]
    return Change(
        hunks,
        gitutil.show_files(repo, base, python_files),
        gitutil.show_files(repo, ref, python_files),
    )


MOST_PER_FILE = 20_000  # characters of a diff kept for showing
MOST_PER_TASK = 200_000


def shown_diff(repo: Path, base: str, ref: str) -> list[dict]:
    """The diff of a task for people to read: one entry per file, very long ones cut."""
    options = ["-U3", "--no-color", "--no-ext-diff", "--no-renames"]
    text = gitutil.git(repo, "diff", *options, "--src-prefix=a/", "--dst-prefix=b/", base, ref)
    names = gitutil.git(repo, "diff", "--name-only", "--no-renames", base, ref).splitlines()
    parts = re.split(r"^diff --git .*\n", text, flags=re.MULTILINE)[1:]
    shown, left = [], MOST_PER_TASK
    for path, part in zip(names, parts, strict=False):
        start = part.find("@@")
        body = part[start:] if start != -1 else part
        kept = body[: min(MOST_PER_FILE, left)]
        left -= len(kept)
        shown.append({"path": path, "diff": kept, "cut": len(kept) < len(body)})
    return shown


def changed_symbols(change: Change) -> ChangedSymbols:
    """Which functions and classes a task changed, looking at old and new line numbers."""
    hunks = change.hunks
    result = ChangedSymbols()
    python_files = [p for p in hunks if is_python(p)]
    result.non_python_files = sorted(p for p in hunks if not is_python(p))
    old_sources, new_sources = change.old, change.new
    for path in python_files:
        old_symbols = scan_source(old_sources.get(path, ""))
        new_symbols = scan_source(new_sources.get(path, ""))
        names: set[str] = set()
        for old_start, old_len, new_start, new_len in hunks[path]:
            if old_len:
                names |= owners_of_range(old_symbols, old_start, old_start + old_len - 1)
            if new_len:
                names |= owners_of_range(new_symbols, new_start, new_start + new_len - 1)
        if names:
            result.by_file[path] = names
    return result


def structural_overlap(a: ChangedSymbols, b: ChangedSymbols) -> list[str]:
    """``path::qualname`` entries both tasks changed, with nested symbols folded into parents."""
    overlap: set[str] = set()
    for path, names_a in a.by_file.items():
        names_b = b.by_file.get(path)
        if not names_b:
            continue
        for name_a in names_a:
            for name_b in names_b:
                nested = name_a.startswith(name_b + ".") or name_b.startswith(name_a + ".")
                if name_a == name_b or nested:
                    overlap.add(f"{path}::{min(name_a, name_b, key=len)}")
    return sorted(overlap)


# --- behavioural -------------------------------------------------------------


@dataclass
class TestRun:
    """One run of the repository's test command on one commit."""

    commit: str
    passed: bool
    returncode: int
    seconds: float
    output_tail: str

    def names_any(self, paths: list[str]) -> bool:
        """Whether the output mentions one of these files, as a path, file or test module."""
        for path in paths:
            file = PurePosixPath(path)
            module = ".".join(file.with_suffix("").parts)
            spellings = {path, path.replace("/", os.sep), module}
            if file.name not in ("__init__.py", "conftest.py"):
                spellings.add(file.name)
            pattern = "|".join(re.escape(s) for s in spellings)
            if re.search(rf"(?<![\w.])(?:[\w.\\/:-]*[\\/])?(?:{pattern})(?!\w)", self.output_tail):
                return True
        return False

    def failure_lines(self, limit: int = 5) -> list[str]:
        """The lines that name an error, or the end of the output if none do."""
        lines = self.output_tail.splitlines()
        errors = list(dict.fromkeys(x.strip() for x in lines if ERROR_LINE.match(x)))
        return (errors or lines)[-limit:]

    def to_dict(self) -> dict:
        return {
            "commit": self.commit,
            "passed": self.passed,
            "returncode": self.returncode,
            "seconds": round(self.seconds, 3),
            "output_tail": self.output_tail,
        }


def run_shell(command: str, cwd: Path, timeout: float) -> tuple[int, str]:
    """Run a shell command; return (exit code, output). A timeout kills it and its children.

    Output goes to a file, not a pipe: a child that outlives the shell would keep a pipe
    open and block the read long after the timeout.
    """
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    with tempfile.TemporaryFile() as sink:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        note = ""
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
            else:
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            rc, note = -1, f"\ntimed out after {timeout:g}s"
        sink.seek(0)
        return rc, sink.read().decode("utf-8", errors="replace") + note


class SuiteRunner:
    """Checks commits out into one dedicated worktree and runs the test command there."""

    def __init__(
        self, repo: Path, worktree: Path, command: str, timeout: float = 600.0, reruns: int = 2
    ) -> None:
        self.repo = repo
        self.worktree = worktree
        self.command = command
        self.timeout = timeout
        self.reruns = reruns
        self.cache: dict[str, TestRun] = {}
        self.runs = 0
        self.settled: set[str] = set()  # trees known to fail every time
        self.events = EventLog()
        self.about: dict[str, dict] = {}  # commit -> why it is tested, and which tasks are in it
        self.flaky: list[TestRun] = []  # failures that passed when run again

    def ensure_worktree(self, commit: str) -> None:
        if not (self.worktree / ".git").exists():
            self.worktree.parent.mkdir(parents=True, exist_ok=True)
            gitutil.git(self.repo, "worktree", "prune")  # forget one deleted by hand
            gitutil.git(self.repo, "worktree", "add", "-q", "--detach", str(self.worktree), commit)
        else:
            gitutil.git(self.worktree, "checkout", "-q", "--detach", commit)
            gitutil.git(self.worktree, "clean", "-qfdx")

    def run(self, commit: str, purpose: str = "", tasks: Sequence[str] = ()) -> TestRun:
        """The result for a commit. The same tree is never tested twice."""
        self.about.setdefault(commit, {"purpose": purpose, "tasks": list(tasks)})
        tree = gitutil.git(self.repo, "rev-parse", f"{commit}^{{tree}}").strip()
        if tree not in self.cache:
            self.cache[tree] = self._execute(commit)
        return self.cache[tree]

    def confirm(self, failed: TestRun) -> TestRun:
        """Run a failing commit again before anyone is blamed for it.

        One pass is enough to call the failure flaky: the code did not change in between.
        """
        tree = gitutil.git(self.repo, "rev-parse", f"{failed.commit}^{{tree}}").strip()
        if tree in self.settled:
            return failed
        for _ in range(self.reruns):
            again = self._execute(failed.commit, again=True)
            if again.passed:
                self.flaky.append(failed)
                self.cache[tree] = again
                return again
        self.settled.add(tree)
        return failed

    def _execute(self, commit: str, again: bool = False) -> TestRun:
        number = self.runs + 1
        about = self.about.get(commit, {})
        self.events.emit("test_started", n=number, commit=commit, again=again, **about)
        self.ensure_worktree(commit)
        start = time.perf_counter()
        rc, output = run_shell(self.command, self.worktree, self.timeout)
        seconds = time.perf_counter() - start
        tail = "\n".join(output.strip().splitlines()[-25:])
        self.runs += 1
        result = TestRun(commit, rc == 0, rc, seconds, tail)
        self.events.emit(
            "test_finished",
            n=number,
            passed=result.passed,
            seconds=round(seconds, 3),
            failures=[] if result.passed else result.failure_lines(),
            output="" if result.passed else tail,
        )
        return result
