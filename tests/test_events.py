from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from merge_coordinator import events
from merge_coordinator.agents import OpenAICompatibleAgent
from merge_coordinator.coordinator import coordinate, merge_branches
from merge_coordinator.events import EventLog, read_events, record, runs_dir
from merge_coordinator.tasks import Task, TaskSet
from tests.chat import ChatStub, as_blocks
from tests.fixture import BASE_FILES, PLANTED_EDITS, TEST_COMMAND, make_fixture_repo


def only_run(repo: Path) -> list[dict]:
    [path] = runs_dir(repo).glob("*.jsonl")
    return read_events(path)[0]


def test_a_reader_never_sees_half_an_event(tmp_path: Path) -> None:
    path = tmp_path / "run.jsonl"
    path.write_bytes(b'{"type": "a"}\n{"type": "b", "te')
    first, position = read_events(path)
    assert [e["type"] for e in first] == ["a"]
    with path.open("ab") as handle:
        handle.write(b'xt": 1}\n')
    second, position = read_events(path, position)
    assert second == [{"type": "b", "text": 1}]
    assert read_events(path, position) == ([], position)


def test_events_from_many_threads_stay_whole(tmp_path: Path) -> None:
    log = EventLog(tmp_path / "run.jsonl")
    threads = [
        threading.Thread(target=lambda i=i: [log.emit("x", i=i, pad="é" * 500) for _ in range(50)])
        for i in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    log.close()
    log.emit("late")  # ignored
    assert len(read_events(tmp_path / "run.jsonl")[0]) == 400


def test_a_run_shows_signs_of_life_and_how_it_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(events, "BEAT", 0.05)
    with pytest.raises(ValueError), record(tmp_path, "run") as log:
        os.utime(log.path, (0, 0))
        time.sleep(0.5)
        assert log.path.stat().st_mtime > 0
        raise ValueError("the suite is red")
    [event] = only_run(tmp_path)
    assert (event["type"], event["error"]) == ("run_failed", "the suite is red")


def test_merge_records_changes_conflicts_tests_and_outcomes(tmp_path: Path) -> None:
    ids = ["rename-total", "report-total", "multiply"]
    repo = make_fixture_repo(tmp_path / "repo", {i: PLANTED_EDITS[i] for i in ids})
    names = [f"task/{i}" for i in ids]
    merge_branches(repo, names, test_command=TEST_COMMAND, note="a replay")
    log = only_run(repo)
    kinds = [e["type"] for e in log]
    assert kinds[0] == "run_started" and kinds[-1] == "run_finished"
    assert log[0]["note"] == "a replay"
    assert [t["id"] for t in log[0]["tasks"]] == names
    changes = {e["task"]: e for e in log if e["type"] == "change"}
    [report] = [d for d in changes["task/report-total"]["diff"] if d["path"] == "report.py"]
    assert "+from calc import Cart, total" in report["diff"] and not report["cut"]
    [conflict] = [e for e in log if e["type"] == "conflict"]
    assert (conflict["kind"], conflict["holds"]) == ("reference", True)
    tests = [(e["purpose"], e["tasks"]) for e in log if e["type"] == "test_started"]
    assert tests == [("base", []), ("together", [names[0], names[2]])]
    assert all(e["passed"] for e in log if e["type"] == "test_finished")
    assert [e["tasks"] for e in log if e["type"] == "merged"] == [[names[0], names[2]]]
    assert [e["task"] for e in log if e["type"] == "waiting"] == [names[1]]
    assert [e["task"] for e in log if e["type"] == "held"] == [names[1]]
    times = [e["t"] for e in log]
    assert times == sorted(times)


def test_run_records_the_agents(fixture_repo: Path, chat_server: str) -> None:
    good = as_blocks(PLANTED_EDITS["multiply"], BASE_FILES)
    ChatStub.by_task = {"multiply": ["no edits here", good], "lost": "I cannot."}
    tasks = TaskSet([Task("multiply", "x"), Task("lost", "y")], test_command=TEST_COMMAND)
    agent = OpenAICompatibleAgent(chat_server, "some-model", attempts=2)
    coordinate(fixture_repo, tasks, agent)
    log = only_run(fixture_repo)
    assert log[0]["agent"] == "some-model"

    def of(kind: str) -> dict[str, dict]:
        return {e["task"]: e for e in log if e["type"] == kind}

    assert of("agent_started").keys() == {"multiply", "lost"}
    assert "no edit blocks" in of("agent_retry")["multiply"]["problem"]
    assert of("agent_finished").keys() == {"multiply"}
    assert "after 2 tries" in of("agent_failed")["lost"]["error"]
    json.dumps(log)
