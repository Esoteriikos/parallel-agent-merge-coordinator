"""The board's server: what it serves, to whom, and how it reads the state of a run."""

from __future__ import annotations

import http.client
import json
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from merge_coordinator.board import make_server, state_of
from tests.fixture import make_fixture_repo

STARTED = {"t": 0, "type": "run_started", "command": "merge", "started_at": "", "tasks": []}


def write_run(directory: Path, name: str, *events: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return path


@contextmanager
def serving(source: Path) -> Iterator[Callable]:
    server = make_server(source)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def request(path: str, method: str = "GET", host: str = "") -> tuple[int, dict, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request(method, path, headers={"Host": host or f"127.0.0.1:{port}"})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()

    try:
        yield request
    finally:
        server.shutdown()
        server.server_close()


def test_serves_only_this_machine_and_only_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("UV_RUN_RECURSION_DEPTH", raising=False)
    repo = make_fixture_repo(tmp_path / "repo")
    assert make_server(repo).server_address[0] == "127.0.0.1"
    with serving(repo) as request:
        status, headers, body = request("/")
        assert status == 200 and b"Merge board" in body
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert request("/", host="evil.example")[0] == 403
        assert request("/", method="POST")[0] == 501
        assert request("/../pyproject.toml")[0] == 404
        assert request("/api/run?id=../../config")[0] == 404
        assert json.loads(request("/api/runs")[2]) == {
            "runs": [],
            "command": "mergecoord",
            "repo": str(repo),
        }


def test_commands_start_the_way_the_board_was_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", "1")  # set by uv run
    with serving(write_run(tmp_path, "r", STARTED)) as request:
        assert json.loads(request("/api/runs")[2])["command"] == "uv run mergecoord"


def test_reading_goes_on_where_it_stopped(tmp_path: Path) -> None:
    path = write_run(tmp_path, "r", STARTED)
    with serving(path) as request:
        first = json.loads(request("/api/run?id=r&from=0")[2])
        assert [e["type"] for e in first["events"]] == ["run_started"]
        assert first["state"] == "live"
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"t": 1, "type": "run_finished"}\n')
        second = json.loads(request(f"/api/run?id=r&from={first['next']}")[2])
        assert [e["type"] for e in second["events"]] == ["run_finished"]
        assert second["state"] == "finished"


def test_state_of_a_run(tmp_path: Path) -> None:
    assert state_of(write_run(tmp_path, "a", STARTED)) == "live"
    long = {"t": 1, "type": "run_finished", "text": "x" * 200_000}
    assert state_of(write_run(tmp_path, "b", STARTED, long)) == "finished"
    assert state_of(write_run(tmp_path, "c", STARTED, {"type": "run_failed"})) == "failed"
    killed = write_run(tmp_path, "d", STARTED)
    os.utime(killed, (0, 0))
    assert state_of(killed) == "stopped"
