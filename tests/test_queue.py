from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from merge_coordinator import gitutil
from merge_coordinator.agents import AgentError, AgentResult
from merge_coordinator.cli import main
from merge_coordinator.coordinator import coordinate, run_agents
from merge_coordinator.planner import Policy
from merge_coordinator.splitter import Assignment
from merge_coordinator.tasks import Task, TaskSet
from tests.chat import ChatStub, as_blocks
from tests.fixture import BASE_FILES, PLANTED, PLANTED_EDITS, TEST_COMMAND, planted_taskset
from tests.prepared import PreparedAgent


def test_queue_catches_every_planted_conflict(fixture_repo: Path) -> None:
    report = coordinate(fixture_repo, planted_taskset(), PreparedAgent(PLANTED_EDITS))
    status = {o.task_id: o.status for o in report.outcomes}
    assert status == {
        "discount-validate": "merged",
        "discount-round": "held",
        "rename-total": "merged",
        "report-total": "held",
        "subtract-comment": "merged",
        "subtract-abs": "held",
        "multiply": "merged",
    }
    by_id = {o.task_id: o for o in report.outcomes}

    structural = by_id["discount-round"].conflicts
    assert [(c.kind, c.partner) for c in structural] == [("structural", "discount-validate")]
    assert structural[0].details == ["calc.py::apply_discount"]

    reference = by_id["report-total"].conflicts
    assert [(c.kind, c.partner) for c in reference] == [("reference", "rename-total")]
    assert "calc::total" in reference[0].details[0]

    textual = by_id["subtract-abs"].conflicts
    assert [(c.kind, c.partner) for c in textual] == [("textual", "subtract-comment")]
    assert textual[0].details == ["calc.py"]

    for task_id in ("discount-validate", "rename-total", "subtract-comment", "multiply"):
        assert by_id[task_id].conflicts == []

    # Every conflict was predicted, so one run on the base and one on the batch were enough.
    assert report.test_runs == 2

    # The integration branch holds exactly the merged tasks and passes the tests.
    integration = gitutil.rev_parse(fixture_repo, report.integration_branch)
    assert integration == report.integration_commit
    calc = gitutil.show_file(fixture_repo, integration, "calc.py")
    assert calc is not None
    assert "def grand_total" in calc and "def multiply" in calc and "may be negative" in calc
    assert "round(" not in calc and "abs(" not in calc
    assert gitutil.show_file(fixture_repo, integration, "report.py") == gitutil.show_file(
        fixture_repo, "main", "report.py"
    )
    # main itself never moved and the working copy is clean.
    assert gitutil.rev_parse(fixture_repo, "main") == report.base_commit
    assert gitutil.git(fixture_repo, "status", "--porcelain").strip() == ""
    # Files a task changed beyond what its description names are listed in the report.
    assert by_id["discount-round"].expected_symbols == ["calc.py::apply_discount"]
    assert {o.task_id: o.outside_expected for o in report.outcomes if o.outside_expected} == {
        "rename-total": ["tests/test_calc.py"],
        "report-total": ["tests/test_calc.py"],
        "multiply": ["tests/test_multiply.py"],
    }


def test_structural_policy_merge_reports_but_lands(fixture_repo: Path) -> None:
    tasks = planted_taskset("discount-validate", "discount-round")
    agent = PreparedAgent(PLANTED_EDITS)
    report = coordinate(fixture_repo, tasks, agent, policy=Policy(structural=False))
    assert [o.status for o in report.outcomes] == ["merged", "merged"]
    assert report.outcomes[1].conflicts[0].kind == "structural"
    calc = gitutil.show_file(fixture_repo, report.integration_commit, "calc.py")
    assert calc and "round(" in calc and '"""Return price' in calc


def test_failures_that_are_not_conflicts(fixture_repo: Path) -> None:
    """A task that breaks the tests alone is held; one whose agent fails is reported."""

    class Agent(PreparedAgent):
        def run(self, task: Task, assignment: Assignment, repo: Path) -> AgentResult:
            if task.id == "crash":
                raise AgentError("model unavailable")
            return super().run(task, assignment, repo)

    broken = {"calc.py": "def add(a, b):\n    return a\n"}
    tasks = TaskSet([Task("crash", "x"), Task("broken", "x")], test_command=TEST_COMMAND)
    report = coordinate(fixture_repo, tasks, Agent({"broken": broken}))
    [outcome] = report.outcomes
    assert (outcome.status, outcome.conflicts[0].kind) == ("held", "self")
    assert report.integration_commit == report.base_commit
    assert report.agent_errors == {"crash": "model unavailable"}
    assert "FAILED  crash" in report.render()
    assert "merged 0 of 2 tasks" in report.render()


def test_red_base_stops_before_any_agent_runs(fixture_repo: Path) -> None:
    tasks = TaskSet([Task("a", "x")], test_command="python -c \"raise SystemExit('red suite')\"")
    with pytest.raises(ValueError, match="red suite"):
        coordinate(fixture_repo, tasks, PreparedAgent({}))  # would KeyError if it ran
    assert not gitutil.branch_exists(fixture_repo, "task/a")


def test_agents_run_at_the_same_time(tmp_path: Path) -> None:
    barrier = threading.Barrier(3, timeout=20)

    class Waits:
        name = "waits"

        def run(self, task: Task, assignment: Assignment, repo: Path) -> AgentResult:
            barrier.wait()  # passes only if all three agents are running
            return AgentResult(task.id, "")

    tasks = TaskSet([Task(i, "x") for i in ("a", "b", "c")])
    assignments = [Assignment(t.id, t.branch, tmp_path) for t in tasks.tasks]
    results, errors = run_agents(tmp_path, tasks, Waits(), assignments, jobs=3)
    assert [r.task_id for r in results] == ["a", "b", "c"]
    assert errors == {}


def test_cli_run_through_a_chat_endpoint(
    fixture_repo: Path, tmp_path: Path, chat_server: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = ("subtract-comment", "subtract-abs")
    ChatStub.by_task = {i: as_blocks(PLANTED_EDITS[i], BASE_FILES) for i in ids}
    tasks = [{"id": t["id"], "description": t["description"]} for t in PLANTED if t["id"] in ids]
    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(json.dumps({"test_command": TEST_COMMAND, "tasks": tasks}))
    out = tmp_path / "report.json"
    argv = ["run", str(fixture_repo), "--tasks", str(tasks_file), "--json", str(out)]
    argv += ["--base-url", chat_server, "--model", "m", "--remove-worktrees"]
    assert main(argv) == 0
    text = capsys.readouterr().out
    assert "HELD    subtract-abs" in text
    assert "textual conflict with subtract-comment" in text
    report = json.loads(out.read_text(encoding="utf-8"))
    assert [o["status"] for o in report["outcomes"]] == ["merged", "held"]
    assert not (fixture_repo / ".mergecoord" / "worktrees" / "subtract-abs").exists()
    # A second run refuses to replace the branches the first one made.
    assert main(argv) == 2
    assert "task/subtract-comment" in capsys.readouterr().err
