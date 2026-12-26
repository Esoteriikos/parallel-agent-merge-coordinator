"""Give each task a worktree and predict which files and symbols it will touch."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from merge_coordinator import gitutil
from merge_coordinator.scan import is_python, scan_source
from merge_coordinator.tasks import Task, TaskSet

IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
PATHLIKE = re.compile(r"[\w./\\-]+\.[A-Za-z0-9]+")

# Identifiers that appear in prose and in code but carry no signal.
_STOPWORD_TEXT = (
    "a an the and or of to in on for with from by at as is are be it its this that "
    "add change rename remove delete update make new old function class method file "
    "test tests return returns so when if then into use using"
)
STOPWORDS = frozenset(_STOPWORD_TEXT.split())


@dataclass
class Assignment:
    """Where a task works and what it is expected to change."""

    task_id: str
    branch: str
    worktree: Path
    expected_files: list[str] = field(default_factory=list)
    expected_symbols: list[str] = field(default_factory=list)  # "path::qualname"

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "branch": self.branch,
            "worktree": str(self.worktree),
            "expected_files": self.expected_files,
            "expected_symbols": self.expected_symbols,
        }


def worktree_root(repo: Path) -> Path:
    return repo / ".mergecoord" / "worktrees"


def exclude_state_dir(repo: Path) -> None:
    """Keep ``.mergecoord/`` out of the target repository's status without editing its files."""
    location = gitutil.git(repo, "rev-parse", "--git-path", "info/exclude").strip()
    exclude = repo / location
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if ".mergecoord/" not in existing.splitlines():
        exclude.write_text(existing.rstrip("\n") + "\n.mergecoord/\n", encoding="utf-8")


class SymbolIndex:
    """Every function and class in the repository at a ref, by file and by bare name."""

    def __init__(self, repo: Path, ref: str) -> None:
        self.files = gitutil.ls_files(repo, ref)
        self.by_file: dict[str, list[str]] = {}
        self.by_name: dict[str, set[str]] = {}
        python_files = [p for p in self.files if is_python(p)]
        for path, source in gitutil.show_files(repo, ref, python_files).items():
            names = [s.qualname for s in scan_source(source)]
            self.by_file[path] = names
            for qualname in names:
                bare = qualname.rsplit(".", 1)[-1]
                self.by_name.setdefault(bare, set()).add(f"{path}::{qualname}")


def predict(task: Task, index: SymbolIndex) -> tuple[list[str], list[str]]:
    """Expected files and symbols for a task from its description and the author's hints."""
    files: set[str] = set(f for f in task.files if f in index.files)
    text = task.description
    # Path-like tokens: match whole paths or basenames of real files.
    by_basename: dict[str, list[str]] = {}
    for path in index.files:
        by_basename.setdefault(PurePosixPath(path).name, []).append(path)
    for token in PATHLIKE.findall(text):
        normalized = token.replace("\\", "/").strip("./")
        if normalized in index.files:
            files.add(normalized)
        else:
            files.update(by_basename.get(PurePosixPath(normalized).name, []))
    # Identifiers that name a known function or class.
    symbols: set[str] = set()
    for token in IDENTIFIER.findall(text):
        if token in STOPWORDS or len(token) < 3:
            continue
        for ref in index.by_name.get(token, ()):
            path = ref.split("::", 1)[0]
            if not files or path in files:
                symbols.add(ref)
    for ref in symbols:
        files.add(ref.split("::", 1)[0])
    return sorted(files), sorted(symbols)


def assign(repo: Path, taskset: TaskSet, *, reset: bool = False) -> list[Assignment]:
    """Create one worktree and branch per task from the base branch; predict their footprint.

    Branches left by an earlier run, or made by someone else, hold work: they are replaced
    only when ``reset`` is set.
    """
    repo = gitutil.toplevel(repo)
    exclude_state_dir(repo)
    base_commit = gitutil.rev_parse(repo, taskset.base)
    if not reset:
        branches = [*(t.branch for t in taskset.tasks), taskset.integration_branch]
        taken = [b for b in branches if gitutil.branch_exists(repo, b)]
        if taken:
            raise ValueError(f"branches already exist: {', '.join(taken)}; reset to replace them")
    elif taskset.integration_branch == taskset.base:
        raise ValueError("the integration branch must differ from the base branch")
    index = SymbolIndex(repo, base_commit)
    root = worktree_root(repo)
    root.mkdir(parents=True, exist_ok=True)
    assignments: list[Assignment] = []
    for task in taskset.tasks:
        worktree = root / task.id
        if reset:
            remove_worktree(repo, worktree, task.branch)
        gitutil.git(repo, "worktree", "add", "-q", "-b", task.branch, str(worktree), base_commit)
        files, symbols = predict(task, index)
        assignments.append(Assignment(task.id, task.branch, worktree, files, symbols))
    return assignments


def remove_worktree(repo: Path, worktree: Path, branch: str | None = None) -> None:
    """Remove a worktree and optionally its branch, ignoring what does not exist."""
    if worktree.exists():
        gitutil.git_rc(repo, "worktree", "remove", "--force", str(worktree))
        if worktree.exists():
            shutil.rmtree(worktree, ignore_errors=True)
    gitutil.git_rc(repo, "worktree", "prune")
    if branch:
        gitutil.git_rc(repo, "branch", "-D", branch)
