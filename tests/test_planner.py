from __future__ import annotations

from itertools import combinations
from pathlib import Path

import pytest

from merge_coordinator import gitutil, queue
from merge_coordinator.cli import main
from merge_coordinator.coordinator import merge_branches
from merge_coordinator.planner import Comparison, Policy, fewest_to_drop
from merge_coordinator.report import Conflict
from tests.fixture import TEST_COMMAND, make_fixture_repo

# Ten independent modules, so tasks touch different files unless a test says otherwise.
FILES = {f"m{i}.py": f"def f{i}():\n    return {i}\n" for i in range(10)}
FILES["tests/__init__.py"] = ""
FILES["tests/test_all.py"] = (
    "import importlib\nimport pathlib\nimport unittest\n\n\nclass All(unittest.TestCase):\n"
    "    def test_checks(self):\n"
    "        for path in sorted(pathlib.Path('checks').glob('*.txt')):\n"
    "            exec(path.read_text())\n"
)


def change(i: int, value: str) -> dict[str, str | None]:
    return {f"m{i}.py": f"def f{i}():\n    return {value}\n"}


def check(name: str, code: str) -> dict[str, str | None]:
    return {f"checks/{name}.txt": code}


def land(tmp_path: Path, branches: dict, policy: Policy | None = None):
    repo = make_fixture_repo(tmp_path / "repo", branches, FILES)
    names = [f"task/{b}" for b in branches]
    report = merge_branches(repo, names, test_command=TEST_COMMAND, policy=policy)
    status = {o.task_id.removeprefix("task/"): o for o in report.outcomes}
    return repo, report, status


def edges(*pairs: str) -> list[frozenset[str]]:
    return [frozenset(p) for p in pairs]


@pytest.mark.parametrize(
    ("pairs", "dropped"),
    [
        ([], []),
        (["ab"], ["b"]),  # a tie goes to the earlier task
        (["ab", "ac", "ad"], ["a"]),  # one task in the way of three
        (["ab", "bc", "cd"], ["b", "c"]),
        (["ab", "bc", "ca"], ["b", "c"]),
    ],
)
def test_fewest_to_drop(pairs: list[str], dropped: list[str]) -> None:
    chosen = fewest_to_drop(list("abcd"), edges(*pairs))
    left = [i for i in "abcd" if i not in chosen]
    assert not any(frozenset(p) in edges(*pairs) for p in combinations(left, 2))
    assert len(chosen) == len(dropped)
    if len(pairs) != 3:
        assert chosen == dropped


def test_independent_tasks_land_in_one_run(tmp_path: Path) -> None:
    repo, report, status = land(tmp_path, {f"t{i}": change(i, f"{i} + 0") for i in range(6)})
    assert all(o.status == "merged" for o in status.values())
    assert report.test_runs == 2  # the base, then all six together
    assert gitutil.rev_parse(repo, "integration") == report.integration_commit


@pytest.mark.parametrize(
    ("policy", "most_runs"),
    [
        # base, batch, the rest without t5, two reruns of the batch, t5 alone, t5 with t0
        (Policy(), 7),
        (Policy(output=False), 7),
        (Policy(output=False, suspects=False), 12),
        (Policy(output=False, suspects=False, search=False), 14),
    ],
    ids=["output", "suspects", "search", "halves"],
)
def test_every_way_of_splitting_finds_the_pair(
    tmp_path: Path, policy: Policy, most_runs: int
) -> None:
    """t5 calls f0, which t0 changed: the only two tasks of six that disagree."""
    branches: dict = {f"t{i}": change(i, f"{i} + 0") for i in range(5)}
    branches["t0"] = change(0, "-1")
    branches["t5"] = {
        "m9.py": "import m0\n\n\ndef f9():\n    return m0.f0()\n",
        **check("t5", "import m9; assert m9.f9() == 0"),
    }
    _, report, status = land(tmp_path, branches, policy)
    assert [name for name, o in status.items() if o.status == "held"] == ["t5"]
    [conflict] = status["t5"].conflicts
    assert (conflict.kind, conflict.partner) == ("behavioural", "task/t0")
    assert any("AssertionError" in line for line in conflict.details)
    assert report.test_runs <= most_runs


def test_a_conflict_nothing_predicts_is_found_by_search(tmp_path: Path) -> None:
    """The check reads a file and its output names nobody: no hint links the two tasks."""
    branches: dict = {f"t{i}": change(i, f"{i} + 0") for i in range(5)}
    branches["t2"] = {"data.txt": "changed"}
    branches["t4"] = check("t4", "import os; assert not os.path.exists('data' + '.txt')")
    _, report, status = land(tmp_path, branches)
    assert {k for k, o in status.items() if o.status == "held"} == {"t4"}
    assert status["t4"].conflicts[0].partner == "task/t2"
    # Everything after the task that broke the batch still lands.
    assert len(report.merged) == 4


def test_task_waiting_for_a_partner_that_fails_gets_its_turn(tmp_path: Path) -> None:
    """a and b edit one line, so b waits for a. a fails its own tests, so b lands."""
    branches = {"a": {**change(1, "2"), **check("a", "raise ValueError")}, "b": change(1, "3")}
    _, _, status = land(tmp_path, branches)
    assert status["a"].conflicts[0].kind == "self"
    assert status["b"].status == "merged"


def test_merge_command_with_branches_from_an_older_base(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = make_fixture_repo(
        tmp_path / "repo", {"a": change(1, "1 + 0"), "b": change(2, "2 + 0")}, FILES
    )
    (repo / "m3.py").write_text("def f3():\n    return 33\n", encoding="utf-8", newline="\n")
    gitutil.commit_all(repo, "main moves on")
    argv = ["merge", str(repo), "task/a", "task/b", "--test", TEST_COMMAND, "--remove-worktrees"]
    assert main(argv) == 0
    assert "merged 2 of 2 tasks" in capsys.readouterr().out
    assert "33" in (gitutil.show_file(repo, "integration", "m3.py") or "")
    assert gitutil.show_file(repo, "integration", "m1.py") == change(1, "1 + 0")["m1.py"]
    assert main(argv) == 2  # integration exists now
    assert "already exists" in capsys.readouterr().err
    assert main([*argv, "--reset"]) == 0


def test_textual_conflict_must_also_exist_on_the_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git can reject two branches as a pair and still accept them after a third.

    Seen with real branches, and hard to rebuild in a few lines, so the pair's conflict is
    put in by hand: the queue has to ask git again before it holds a task for it.
    """

    def with_stale_conflict(repo: Path, facts: list) -> Comparison:
        pair = frozenset(("task/a", "task/b"))
        return Comparison({pair: [Conflict("textual", "task/b", "task/a", ["m1.py"], "stale")]})

    monkeypatch.setattr(queue, "compare", with_stale_conflict)
    _, _, status = land(tmp_path, {"a": change(1, "1 + 0"), "b": change(2, "2 + 0")})
    assert [o.status for o in status.values()] == ["merged", "merged"]
