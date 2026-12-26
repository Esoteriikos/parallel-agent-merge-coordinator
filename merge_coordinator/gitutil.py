"""Thin wrappers around the git command line."""

from __future__ import annotations

import subprocess
from pathlib import Path


class GitError(RuntimeError):
    """A git command exited non-zero."""


def git(repo: Path, *args: str, check: bool = True, input_text: str | None = None) -> str:
    """Run ``git -C repo args`` and return stdout. Raise GitError on failure when check."""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        input=input_text,
    )
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def git_rc(repo: Path, *args: str) -> tuple[int, str, str]:
    """Run git and return (returncode, stdout, stderr) without raising."""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=off", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout, proc.stderr


def rev_parse(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def branch_exists(repo: Path, branch: str) -> bool:
    return git_rc(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")[0] == 0


def toplevel(path: Path) -> Path:
    return Path(git(path, "rev-parse", "--show-toplevel").strip())


def ls_files(repo: Path, ref: str) -> list[str]:
    out = git(repo, "ls-tree", "-r", "--name-only", ref)
    return [line for line in out.splitlines() if line]


def show_file(repo: Path, ref: str, path: str) -> str | None:
    """Content of ``path`` at ``ref``, or None if it does not exist there."""
    rc, out, _ = git_rc(repo, "show", f"{ref}:{path}")
    return out if rc == 0 else None


def show_files(repo: Path, ref: str, paths: list[str]) -> dict[str, str]:
    """Contents of many files at ``ref`` in one git call. Missing files are left out."""
    if not paths:
        return {}
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        input="".join(f"{ref}:{path}\n" for path in paths).encode("utf-8"),
        capture_output=True,
    )
    if proc.returncode != 0:
        raise GitError(f"git cat-file --batch failed: {proc.stderr.decode(errors='replace')}")
    out = proc.stdout
    result: dict[str, str] = {}
    pos = 0
    for path in paths:
        nl = out.index(b"\n", pos)
        header = out[pos:nl].decode("utf-8", errors="replace").split()
        pos = nl + 1
        if header[-1] == "missing":
            continue
        size = int(header[2])
        result[path] = out[pos : pos + size].decode("utf-8", errors="replace")
        pos += size + 1  # trailing newline after the object
    return result


def changed_files(repo: Path, base: str, ref: str) -> list[str]:
    out = git(repo, "diff", "--name-only", f"{base}...{ref}")
    return [line for line in out.splitlines() if line]


def merge_base(repo: Path, a: str, b: str) -> str:
    return git(repo, "merge-base", a, b).strip()


def commit_all(repo_or_worktree: Path, message: str) -> str:
    """Stage everything and commit; return the new commit id. Empty commits are allowed."""
    git(repo_or_worktree, "add", "-A")
    git(repo_or_worktree, "commit", "-q", "--allow-empty", "-m", message)
    return rev_parse(repo_or_worktree, "HEAD")


def init_repo(path: Path, branch: str = "main") -> None:
    """Create an empty repository with a deterministic identity, for fixtures and tests."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", branch)
    config = path / ".git" / "config"
    with config.open("a", encoding="utf-8") as fh:
        fh.write(
            "[user]\n\tname = fixture\n\temail = fixture@example.invalid\n"
            "[commit]\n\tgpgsign = false\n[core]\n\tautocrlf = false\n"
        )
