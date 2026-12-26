from __future__ import annotations

import time
from pathlib import Path

from merge_coordinator import conflicts, gitutil
from merge_coordinator.conflicts import (
    ChangedSymbols,
    SuiteRunner,
    changed_symbols,
    merge_commit,
    merge_tree,
    parse_hunks,
    read_change,
    run_shell,
    structural_overlap,
)
from tests.fixture import TEST_COMMAND, make_fixture_repo


def test_parse_hunks_reads_u0_diff() -> None:
    diff = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
        "@@ -3 +3,2 @@ def f\n-old\n+new\n+more\n"
        "@@ -10,0 +12 @@\n+inserted\n"
        "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n"
    )
    hunks = parse_hunks(diff)
    assert hunks["x.py"] == [(3, 1, 3, 2), (10, 0, 12, 1)]
    assert hunks["gone.py"] == [(1, 2, 0, 0)]


def test_parse_hunks_is_not_misled_by_changed_lines_that_look_like_headers() -> None:
    diff = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
        "@@ -3 +3 @@\n--- a/old.py\n+++ b/new.py\n"
        "@@ -9 +9 @@\n-old\n+new\n"
    )
    assert parse_hunks(diff) == {"x.py": [(3, 1, 3, 1), (9, 1, 9, 1)]}


def test_changed_symbols_survives_odd_paths_and_diff_settings(tmp_path: Path) -> None:
    before, after = "def f():\n    return 1\n", "def f():\n    return 2\n"
    paths = ["naïve.py", "with space.py", "gone.py"]
    edits: dict[str, str | None] = {paths[0]: after, paths[1]: after, paths[2]: None}
    repo = make_fixture_repo(tmp_path / "repo", {"edit": edits}, dict.fromkeys(paths, before))
    gitutil.git(repo, "config", "diff.noprefix", "true")
    changed = changed_symbols(read_change(repo, "main", "task/edit"))
    assert changed.by_file == {path: {"f"} for path in paths}


def test_textual_conflict_is_found_without_checkout(planted_repo: Path) -> None:
    result = merge_tree(planted_repo, "task/subtract-comment", "task/subtract-abs")
    assert not result.clean
    assert result.conflicted_files == ["calc.py"]
    # The working copy of the repository was never touched.
    assert gitutil.git(planted_repo, "status", "--porcelain").strip() == ""


def test_clean_merge_tree_and_commit(planted_repo: Path) -> None:
    result = merge_tree(planted_repo, "task/multiply", "task/subtract-abs")
    assert result.clean
    pair = ["task/multiply", "task/subtract-abs"]
    merge = merge_commit(planted_repo, result.tree, pair, "pair")
    parents = gitutil.git(planted_repo, "rev-list", "--parents", "-n1", merge).split()[1:]
    assert parents == [gitutil.rev_parse(planted_repo, ref) for ref in pair]
    calc = gitutil.show_file(planted_repo, merge, "calc.py")
    assert calc and "def multiply" in calc and "abs(a - b)" in calc


def test_structural_conflict_same_function_different_lines(planted_repo: Path) -> None:
    a = changed_symbols(read_change(planted_repo, "main", "task/discount-validate"))
    b = changed_symbols(read_change(planted_repo, "main", "task/discount-round"))
    assert a.by_file == {"calc.py": {"apply_discount"}}
    assert b.by_file == {"calc.py": {"apply_discount"}}
    assert structural_overlap(a, b) == ["calc.py::apply_discount"]
    # git itself sees no problem with this pair.
    assert merge_tree(planted_repo, "task/discount-validate", "task/discount-round").clean


def test_changed_symbols_tracks_methods_and_tests(planted_repo: Path) -> None:
    rename = changed_symbols(read_change(planted_repo, "main", "task/rename-total"))
    report = changed_symbols(read_change(planted_repo, "main", "task/report-total"))
    assert rename.by_file["calc.py"] == {"total", "grand_total", "Cart.sum"}
    assert rename.by_file["tests/test_calc.py"] == {"CalcTest.test_total"}
    assert report.by_file["report.py"] == {"describe"}
    assert report.by_file["tests/test_calc.py"] == {"CalcTest.test_cart"}
    assert structural_overlap(rename, report) == []


def test_structural_overlap_folds_nested_symbols() -> None:
    a = ChangedSymbols({"m.py": {"Cls.method"}})
    b = ChangedSymbols({"m.py": {"Cls"}})
    assert structural_overlap(a, b) == ["m.py::Cls"]
    assert structural_overlap(a, ChangedSymbols({"other.py": {"Cls.method"}})) == []


def test_behavioural_conflict_only_on_merged_tree(planted_repo: Path) -> None:
    worktree = planted_repo / ".mergecoord" / "worktrees" / "_integration"
    runner = SuiteRunner(planted_repo, worktree, TEST_COMMAND)
    assert runner.run("task/rename-total").passed
    assert runner.run("task/report-total").passed
    pair = ["task/rename-total", "task/report-total"]
    merged = merge_tree(planted_repo, *pair)
    assert merged.clean  # git merges it happily
    merge = merge_commit(planted_repo, merged.tree, pair, "pair")
    run = runner.run(merge)
    assert not run.passed
    assert "ImportError" in run.output_tail or "cannot import name" in run.output_tail
    assert runner.runs == 3
    assert runner.run(merge) is run  # cached


def test_timeout_kills_the_command_and_its_children(tmp_path: Path) -> None:
    child = tmp_path / "child.py"
    child.write_text(
        "import pathlib, time\nprint('started', flush=True)\ntime.sleep(6)\n"
        "pathlib.Path('survived').write_text('x')\n",
        encoding="utf-8",
    )
    # "echo" first keeps a shell in between, so the sleeping process is a grandchild.
    rc, output = run_shell("echo go && python child.py", tmp_path, timeout=3)
    assert rc == -1
    assert "timed out after 3s" in output and "go" in output
    time.sleep(4)
    assert not (tmp_path / "survived").exists()


def test_failure_lines_name_the_error() -> None:
    def lines(output: str) -> list[str]:
        return conflicts.TestRun("c", False, 1, 0.0, output).failure_lines()

    unittest_output = (
        "Traceback\n  File x\nImportError: no name 'total'\n\nRan 1 test\n\nFAILED (errors=1)"
    )
    assert lines(unittest_output) == ["ImportError: no name 'total'"]
    pytest_output = "E       AssertionError: 1 != 2\nFAILED tests/test_a.py::test_a - Ass..."
    assert len(lines(pytest_output)) == 2
    assert lines("make: *** [test] Broken") == ["make: *** [test] Broken"]


def test_output_names_files_in_the_spellings_test_runners_use() -> None:
    def names(output: str, path: str) -> bool:
        return conflicts.TestRun("c", False, 1, 0.0, output).names_any([path])

    assert names("FAILED tests/test_net.py::test_a - Assert", "tests/test_net.py")
    assert names("ERROR: test_a (tests.test_net.NetTest.test_a)", "tests/test_net.py")
    assert names('File "C:\\tmp\\work\\pkg\\core.py", line 3', "pkg/core.py")
    assert names("FAIL: test_checks (path='t5.txt')", "checks/t5.txt")
    assert not names("FAILED tests/test_network.py::test_a", "tests/test_net.py")
    assert not names("FAILED tests/my_core.py::test_a", "pkg/core.py")
    assert not names('File "x/other/__init__.py"', "pkg/__init__.py")
