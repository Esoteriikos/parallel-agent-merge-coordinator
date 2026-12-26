"""Agents that crash or hang, flaky tests, a killed coordinator, two at once."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from merge_coordinator import gitutil
from merge_coordinator.agents import AgentError, OpenAICompatibleAgent
from merge_coordinator.coordinator import coordinate, merge_branches, only_one
from merge_coordinator.planner import Policy
from merge_coordinator.tasks import Task, TaskSet
from tests.fixture import TEST_COMMAND, make_fixture_repo
from tests.prepared import PreparedAgent
from tests.test_planner import FILES, change, check

MESSAGES = [{"role": "user", "content": "x"}]


@contextmanager
def server(handle: Callable[[socket.socket], None]) -> Iterator[str]:
    """A TCP server that answers each connection with ``handle``, for servers that misbehave."""
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            with connection:
                try:
                    connection.recv(65536)
                    handle(connection)
                    # Closing with unread input would reset the connection.
                    connection.shutdown(socket.SHUT_WR)
                    while connection.recv(65536):
                        pass
                except OSError:
                    pass

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        listener.close()


def trickle(connection: socket.socket) -> None:
    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
    for _ in range(100):
        connection.sendall(b" ")
        time.sleep(0.1)


def silence(connection: socket.socket) -> None:
    time.sleep(4)


@pytest.mark.parametrize("behaviour", [trickle, silence])
def test_a_server_that_never_finishes_is_given_up_on(behaviour: Callable) -> None:
    with server(behaviour) as url:
        started = time.monotonic()
        with pytest.raises(AgentError, match="no answer"):
            OpenAICompatibleAgent(url, "m", timeout=1).complete(MESSAGES)
        assert time.monotonic() - started < 3.5


def cut_off(connection: socket.socket) -> None:
    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n{")


def not_json(connection: socket.socket) -> None:
    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n<html>")


@pytest.mark.parametrize("behaviour", [cut_off, not_json])
def test_a_broken_answer_is_an_agent_error(behaviour: Callable) -> None:
    with server(behaviour) as url, pytest.raises(AgentError):
        OpenAICompatibleAgent(url, "m", timeout=5).complete(MESSAGES)


def test_a_busy_server_is_asked_again() -> None:
    calls = []

    def busy_twice(connection: socket.socket) -> None:
        calls.append(1)
        if len(calls) < 3:
            connection.sendall(b"HTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n")
            return
        body = b'{"choices": [{"message": {"content": "hello"}}]}'
        head = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n"
        connection.sendall(head.encode() + body)

    with server(busy_twice) as url:
        assert OpenAICompatibleAgent(url, "m", timeout=20).complete(MESSAGES) == "hello"
    assert len(calls) == 3


def test_one_crashing_agent_does_not_lose_the_others(tmp_path: Path) -> None:
    repo = make_fixture_repo(tmp_path / "repo", None, FILES)
    tasks = TaskSet([Task("good", "x"), Task("crash", "x")], test_command=TEST_COMMAND)
    # PreparedAgent has no edits for "crash", so it raises KeyError, a plain bug.
    report = coordinate(repo, tasks, PreparedAgent({"good": change(1, "1 + 0")}))
    assert [(o.task_id, o.status) for o in report.outcomes] == [("good", "merged")]
    assert report.agent_errors == {"crash": "KeyError: 'crash'"}


def flaky(name: str, failures: int, counter: Path) -> dict[str, str | None]:
    """A check that fails the first ``failures`` times it runs, counted outside the worktree."""
    return check(
        name,
        f"import pathlib\np = pathlib.Path({str(counter)!r})\n"
        "n = len(p.read_text()) if p.exists() else 0\np.write_text('x' * (n + 1))\n"
        f"assert n >= {failures}, 'flaky'\n",
    )


@pytest.mark.parametrize(
    "policy", [Policy(), Policy(output=False, suspects=False)], ids=["default", "search"]
)
def test_a_flaky_test_holds_nobody(tmp_path: Path, policy: Policy) -> None:
    branches: dict = {f"t{i}": change(i, f"{i} + 0") for i in range(4)}
    branches["t2"] |= flaky("t2", 2, tmp_path / "count")
    repo = make_fixture_repo(tmp_path / "repo", branches, FILES)
    names = [f"task/{b}" for b in branches]
    report = merge_branches(repo, names, test_command=TEST_COMMAND, policy=policy)
    assert [o.status for o in report.outcomes] == ["merged"] * 4
    assert len(report.flaky) == 1
    assert "flaky   failed, then passed" in report.render()


def test_a_real_failure_is_still_held_after_reruns(tmp_path: Path) -> None:
    branches = {"bad": check("bad", "raise ValueError"), "good": change(1, "1 + 0")}
    repo = make_fixture_repo(tmp_path / "repo", branches, FILES)
    report = merge_branches(repo, ["task/bad", "task/good"], test_command=TEST_COMMAND)
    assert [o.status for o in report.outcomes] == ["held", "merged"]
    assert report.flaky == []


def test_two_runs_cannot_share_a_repository(fixture_repo: Path) -> None:
    with only_one(fixture_repo), pytest.raises(ValueError, match="another run"):
        merge_branches(fixture_repo, ["main"], integration_branch="x")
    with only_one(fixture_repo):  # free again
        pass


def test_a_killed_run_leaves_a_tested_branch_and_can_be_repeated(tmp_path: Path) -> None:
    """t0 lands once the search finds t1 at fault. The kill comes while t1 is tested alone."""
    ready = tmp_path / "ready"
    code = (
        "import pathlib, time\n"
        f"ready = pathlib.Path({str(ready)!r})\n"
        "if ready.exists(): time.sleep(30)\n"
        "ready.write_text('x')\n"
        "raise ValueError\n"
    )
    branches = {"t0": change(0, "0 + 0"), "t1": check("t1", code)}
    repo = make_fixture_repo(tmp_path / "repo", branches, FILES)
    base = gitutil.rev_parse(repo, "main")
    command = [sys.executable, "-m", "merge_coordinator.cli", "merge", str(repo)]
    command += ["task/t0", "task/t1", "--test", TEST_COMMAND, "--reruns", "0"]
    quiet = subprocess.DEVNULL
    process = subprocess.Popen(command, stdout=quiet, stderr=quiet)
    tip = base
    while tip == base:
        assert process.poll() is None, "finished before it could be killed"
        time.sleep(0.05)
        if gitutil.branch_exists(repo, "integration"):
            tip = gitutil.rev_parse(repo, "integration")
    if os.name == "nt":  # the test process it started must go too, or it keeps files open
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
    else:
        process.send_signal(signal.SIGKILL)
    process.wait()

    # The branch holds what had passed, and nothing of the task under test.
    assert gitutil.rev_parse(repo, "integration") == tip
    assert gitutil.show_file(repo, tip, "m0.py") == change(0, "0 + 0")["m0.py"]
    assert gitutil.show_file(repo, tip, "checks/t1.txt") is None
    # The lock went with the process, so the same command can be given again.
    ready.unlink()
    again = [*command, "--reset", "--test-timeout", "10"]
    result = subprocess.run(again, capture_output=True, text=True)
    assert "merged 1 of 2 tasks" in result.stdout, result.stderr
