from pathlib import Path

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
    # Running again resets the worktrees instead of failing.
    assign(fixture_repo, taskset)
