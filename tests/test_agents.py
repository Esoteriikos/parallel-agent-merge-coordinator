from __future__ import annotations

from pathlib import Path

import pytest

from merge_coordinator import gitutil
from merge_coordinator.agents import (
    AgentError,
    Block,
    OpenAICompatibleAgent,
    make_agent,
    parse_reply,
    resolve_blocks,
    write_edits,
)
from merge_coordinator.splitter import assign
from merge_coordinator.tasks import Task, TaskSet
from tests.chat import ChatStub
from tests.fixture import CALC, TEST_COMMAND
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


def block(old: str, new: str, path: str = "calc.py") -> str:
    return f"FILE: {path}\n<<<<<<< SEARCH\n{old}=======\n{new}>>>>>>> REPLACE\n"


OLD, NEW = "    return a - b\n", "    return abs(a - b)\n"


def test_agent_sends_context_and_changes_only_what_it_was_told(
    fixture_repo: Path, chat_server: str
) -> None:
    ChatStub.reply = f"Sure, here it is:\n```python\n{block(OLD, NEW)}```\nDone."
    task = Task("abs", "Make subtract in calc.py return the absolute difference")
    [assignment] = assign(fixture_repo, TaskSet([task]))
    agent = OpenAICompatibleAgent(chat_server, "test-model", api_key="k")
    result = agent.run(task, assignment, fixture_repo)
    assert result.changed_files == ["calc.py"]
    assert gitutil.show_file(fixture_repo, task.branch, "calc.py") == CALC.replace(OLD, NEW)
    [request] = ChatStub.requests
    assert request["model"] == "test-model"
    assert task.description in request["messages"][1]["content"]
    assert "def apply_discount" in request["messages"][1]["content"]


def test_model_is_told_what_went_wrong_and_tries_again(
    fixture_repo: Path, chat_server: str
) -> None:
    ChatStub.reply = "unused"
    ChatStub.by_task = {
        "abs": [
            "I cannot do that.",
            block("    return a + b  # wrong\n", NEW) + block("", "x", "junk.py"),
            block(OLD, "    return 0\n") + block("", "x = 1\n", "junk.py"),
            block(OLD, NEW),
        ]
    }
    task = Task("abs", "Make subtract return the absolute difference")
    [assignment] = assign(fixture_repo, TaskSet([task]))
    agent = OpenAICompatibleAgent(chat_server, "m", attempts=4, test_command=TEST_COMMAND)
    result = agent.run(task, assignment, fixture_repo)
    feedback = [m["content"] for m in ChatStub.requests[-1]["messages"][3::2]]
    assert "no edit blocks" in feedback[0]
    assert "not in the file" in feedback[1]
    assert "tests fail" in feedback[2] and "AssertionError" in feedback[2]
    assert result.changed_files == ["calc.py"]  # junk.py from an earlier try is gone
    assert "4 of 4" in result.notes


def test_giving_up(fixture_repo: Path, chat_server: str) -> None:
    ChatStub.reply = "I cannot do that."
    task = Task("idle", "do something")
    [assignment] = assign(fixture_repo, TaskSet([task]))
    with pytest.raises(AgentError, match="after 2 tries"):
        OpenAICompatibleAgent(chat_server, "m", attempts=2).run(task, assignment, fixture_repo)
    assert len(ChatStub.requests) == 2


def test_parse_reply_reads_the_shapes_models_write() -> None:
    reply = (
        "### FILE: `a.py`\n<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE\n"
        "<<<<<<< SEARCH\np\n=======\nDELETE: not-a-command\n>>>>>>> REPLACE\n"
        "**DELETE: old.py**\n"
    )
    blocks, deleted = parse_reply(reply)
    assert blocks == [Block("a.py", "x\n", "y\n"), Block("a.py", "p\n", "DELETE: not-a-command\n")]
    assert deleted == ["old.py"]
    with pytest.raises(AgentError, match="no FILE line"):
        parse_reply("<<<<<<< SEARCH\nx\n=======\ny\n>>>>>>> REPLACE\n")


def test_resolve_blocks(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("one\ntwo  \none\nthree\n", encoding="utf-8", newline="\n")
    changed = resolve_blocks(
        tmp_path, [Block("a.py", "two\n", "2\n"), Block("a.py", "three\n", "3\n")], []
    )
    assert changed == {"a.py": "one\n2\none\n3\n"}  # trailing spaces forgiven, edits add up
    assert resolve_blocks(tmp_path, [Block("n.py", "", "x\n")], ["a.py"]) == {
        "a.py": None,
        "n.py": "x\n",
    }
    for bad, message in [
        (Block("a.py", "one\n", ""), "more than once"),
        (Block("a.py", "four\n", ""), "not in the file"),
        (Block("a.py", "", "x"), "exists"),
        (Block("b.py", "x\n", ""), "does not exist"),
        (Block("../b.py", "x\n", ""), "escapes"),
    ]:
        with pytest.raises(AgentError, match=message):
            resolve_blocks(tmp_path, [bad], [])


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
