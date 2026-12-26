from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from merge_coordinator import gitutil
from merge_coordinator.agents import (
    AgentError,
    OpenAICompatibleAgent,
    make_agent,
    write_edits,
)
from merge_coordinator.splitter import assign
from merge_coordinator.tasks import Task, TaskSet
from tests.prepared import PreparedAgent


def test_edits_are_written_and_committed_on_the_task_branch(fixture_repo: Path) -> None:
    task = Task("note", "Add NOTES.md and delete report.py")
    agent = PreparedAgent({"note": {"NOTES.md": "hello\n", "report.py": None}})
    [assignment] = assign(fixture_repo, TaskSet([task]))
    result = agent.run(task, assignment, fixture_repo)
    assert sorted(result.changed_files) == ["NOTES.md", "report.py"]
    assert gitutil.rev_parse(fixture_repo, task.branch) == result.commit
    assert gitutil.show_file(fixture_repo, task.branch, "NOTES.md") == "hello\n"
    assert gitutil.show_file(fixture_repo, task.branch, "report.py") is None
    # main is untouched
    assert gitutil.show_file(fixture_repo, "main", "report.py") is not None


@pytest.mark.parametrize("path", ["../outside.txt", ".", ".git", "pkg/../.git/config"])
def test_edits_cannot_leave_the_worktree_or_touch_git(tmp_path: Path, path: str) -> None:
    worktree = tmp_path / "tree"
    worktree.mkdir()
    with pytest.raises(AgentError):
        write_edits(worktree, {"ok.txt": "x", path: "x"})
    assert list(tmp_path.rglob("*")) == [worktree]  # nothing was written, not even ok.txt


def test_reply_without_edits_is_an_error(fixture_repo: Path, chat_server: str) -> None:
    ChatStub.reply = '{"files": {}, "notes": "nothing to do"}'
    task = Task("idle", "do something")
    [assignment] = assign(fixture_repo, TaskSet([task]))
    with pytest.raises(AgentError, match="nothing to do"):
        OpenAICompatibleAgent(chat_server, "m").run(task, assignment, fixture_repo)


class ChatStub(BaseHTTPRequestHandler):
    """Records the request and replies with a canned chat completion."""

    requests: list[dict] = []
    reply = ""

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        length = int(self.headers["Content-Length"])
        ChatStub.requests.append(json.loads(self.rfile.read(length)))
        assert self.path == "/v1/chat/completions"
        body = json.dumps({"choices": [{"message": {"content": ChatStub.reply}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def chat_server():
    ChatStub.requests = []
    server = HTTPServer(("127.0.0.1", 0), ChatStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()


def test_openai_agent_sends_context_and_applies_reply(fixture_repo: Path, chat_server: str) -> None:
    ChatStub.reply = (
        "Here you go:\n```json\n"
        + json.dumps({"files": {"calc.py": "def add(a, b):\n    return a + b\n"}, "notes": "ok"})
        + "\n```"
    )
    task = Task("trim", "Trim calc.py down to add")
    [assignment] = assign(fixture_repo, TaskSet([task]))
    agent = OpenAICompatibleAgent(chat_server, "test-model", api_key="k")
    result = agent.run(task, assignment, fixture_repo)
    assert result.changed_files == ["calc.py"]
    assert result.notes == "ok"
    new_calc = gitutil.show_file(fixture_repo, task.branch, "calc.py")
    assert new_calc == "def add(a, b):\n    return a + b\n"
    [request] = ChatStub.requests
    assert request["model"] == "test-model"
    user = request["messages"][1]["content"]
    assert "Trim calc.py down to add" in user
    assert "def apply_discount" in user  # current contents of the expected file were included


def test_parse_edits_handles_bare_json_and_rejects_junk() -> None:
    edits, notes = OpenAICompatibleAgent.parse_edits('{"files": {"a.py": "x"}, "delete": ["b.py"]}')
    assert edits == {"a.py": "x", "b.py": None}
    assert notes == ""
    with pytest.raises(AgentError):
        OpenAICompatibleAgent.parse_edits("I cannot do that.")
    with pytest.raises(AgentError):
        OpenAICompatibleAgent.parse_edits('{"files": {"a.py": 3}}')


def test_make_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    with pytest.raises(AgentError):
        make_agent()
    agent = make_agent(base_url="http://localhost:11434/v1/", model="qwen")
    assert agent.base_url == "http://localhost:11434/v1"
    monkeypatch.setenv("OPENAI_MODEL", "from-env")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:8000/v1")
    agent = make_agent()
    assert (agent.model, agent.base_url) == ("from-env", "http://localhost:8000/v1")
