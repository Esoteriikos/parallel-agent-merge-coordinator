from pathlib import Path

import pytest

from merge_coordinator import gitutil
from merge_coordinator.splitter import SymbolIndex, assign, predict
from merge_coordinator.tasks import Task, TaskSet


def test_predict_from_description(fixture_repo: Path) -> None:
    index = SymbolIndex(fixture_repo, "main")
    task = Task("d", "Add a docstring to apply_discount in calc.py")
    files, symbols = predict(task, index)
    assert files == ["calc.py"]
    assert symbols == ["calc.py::apply_discount"]


def test_predict_uses_author_hints_and_methods(fixture_repo: Path) -> None:
    index = SymbolIndex(fixture_repo, "main")
    task = Task("c", "Make add_item reject negative prices", files=["calc.py"])
    files, symbols = predict(task, index)
    assert files == ["calc.py"]
    assert symbols == ["calc.py::Cart.add_item"]


def test_predict_ignores_prose_words(fixture_repo: Path) -> None:
    index = SymbolIndex(fixture_repo, "main")
    files, symbols = predict(Task("x", "Add a new test for the total"), index)
    # "add" and "test" are stopwords; "total" is a real function.
    assert symbols == ["calc.py::total"]
    assert files == ["calc.py"]


def test_assign_creates_one_worktree_per_task(fixture_repo: Path) -> None:
    taskset = TaskSet([Task("a", "touch calc.py"), Task("b", "touch report.py")])
    assignments = assign(fixture_repo, taskset)
    assert [a.task_id for a in assignments] == ["a", "b"]
    for a in assignments:
        assert a.worktree.is_dir()
        assert gitutil.git(a.worktree, "branch", "--show-current").strip() == a.branch
        assert gitutil.rev_parse(a.worktree, "HEAD") == gitutil.rev_parse(fixture_repo, "main")
    assert assignments[0].expected_files == ["calc.py"]
    assert assignments[1].expected_files == ["report.py"]
    # The state directory is excluded, so the target repo stays clean.
    assert gitutil.git(fixture_repo, "status", "--porcelain").strip() == ""


def test_existing_branches_are_kept_unless_reset(fixture_repo: Path) -> None:
    taskset = TaskSet([Task("a", "touch calc.py")])
    [first] = assign(fixture_repo, taskset)
    (first.worktree / "work.txt").write_text("done", encoding="utf-8")
    commit = gitutil.commit_all(first.worktree, "work")
    with pytest.raises(ValueError, match="task/a"):
        assign(fixture_repo, taskset)
    assert gitutil.rev_parse(fixture_repo, "task/a") == commit
    assign(fixture_repo, taskset, reset=True)
    assert gitutil.rev_parse(fixture_repo, "task/a") == gitutil.rev_parse(fixture_repo, "main")
    with pytest.raises(ValueError, match="must differ"):
        assign(fixture_repo, TaskSet(taskset.tasks, integration_branch="main"), reset=True)
