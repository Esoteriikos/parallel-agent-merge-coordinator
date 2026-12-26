from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from merge_coordinator import gitutil
from merge_coordinator.cli import main
from merge_coordinator.coordinator import coordinate, merge_branches
from tests.fixture import PLANTED_EDITS, TEST_COMMAND, make_fixture_repo, planted_taskset
from tests.prepared import PreparedAgent


def merged_repo(path: Path, *ids: str) -> Path:
    repo = make_fixture_repo(path / "repo", {i: PLANTED_EDITS[i] for i in ids})
    merge_branches(repo, [f"task/{i}" for i in ids], test_command=TEST_COMMAND)
    return repo


def file_on_integration(repo: Path, path: str) -> str:
    return gitutil.show_file(repo, "integration", path) or ""


def test_land_a_task_held_only_for_a_shared_function(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Two changes to one function that the tests accept together.
    base = PLANTED_EDITS["discount-round"]["calc.py"]
    assert base is not None
    first = base.replace("return round(price - discount, 2)", "return price - discount")
    first = first.replace("percent < 0 or percent > 100", "not 0 <= percent <= 100")
    repo = make_fixture_repo(
        tmp_path / "repo", {"a": {"calc.py": first}, "b": PLANTED_EDITS["discount-round"]}
    )
    report = merge_branches(repo, ["task/a", "task/b"], test_command=TEST_COMMAND)
    assert [o.status for o in report.outcomes] == ["merged", "held"]
    assert main(["land", str(repo), "task/b"]) == 0
    assert "merged 1 of 1 tasks" in capsys.readouterr().out
    calc = file_on_integration(repo, "calc.py")
    assert "round(" in calc and "not 0 <= percent" in calc


def test_a_known_broken_call_must_be_repaired_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = merged_repo(tmp_path, "rename-total", "report-total")
    before = gitutil.rev_parse(repo, "integration")
    assert main(["land", str(repo), "task/report-total"]) == 2
    assert "calc::total" in capsys.readouterr().err
    assert gitutil.rev_parse(repo, "integration") == before
    # Repair it on its branch, the way the message says.
    gitutil.git(repo, "checkout", "-q", "task/report-total")
    gitutil.git(repo, "merge", "-q", "integration", "-m", "take the rename")
    report = repo / "report.py"
    report.write_text(
        report.read_text(encoding="utf-8")
        .replace("total(", "grand_total(")
        .replace("Cart, total", "Cart, grand_total"),
        encoding="utf-8",
        newline="\n",
    )
    gitutil.commit_all(repo, "call the new name")
    gitutil.git(repo, "checkout", "-q", "main")
    assert main(["land", str(repo), "task/report-total"]) == 0
    assert "grand_total(cart.items)" in file_on_integration(repo, "report.py")


def test_drop_can_be_undone_and_never_loses_unsaved_work(
    fixture_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks = planted_taskset("subtract-comment", "subtract-abs")
    coordinate(fixture_repo, tasks, PreparedAgent(PLANTED_EDITS))
    worktree = fixture_repo / ".mergecoord" / "worktrees" / "subtract-abs"
    commit = gitutil.rev_parse(fixture_repo, "task/subtract-abs")
    (worktree / "notes.txt").write_text("unsaved", encoding="utf-8")
    assert main(["drop", str(fixture_repo), "subtract-abs"]) == 2
    assert "uncommitted" in capsys.readouterr().err
    (worktree / "notes.txt").unlink()
    assert main(["drop", str(fixture_repo), "subtract-abs"]) == 0
    assert not worktree.exists()
    assert not gitutil.branch_exists(fixture_repo, "task/subtract-abs")
    restore = capsys.readouterr().out.split("bring it back: ")[1].strip()
    subprocess.run(restore, shell=True, check=True)
    assert gitutil.rev_parse(fixture_repo, "task/subtract-abs") == commit
    assert main(["drop", str(fixture_repo), "unknown"]) == 2
