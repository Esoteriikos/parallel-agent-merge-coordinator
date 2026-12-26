"""Agents: something that edits a worktree to carry out a task, then commits."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from merge_coordinator import gitutil
from merge_coordinator.splitter import Assignment
from merge_coordinator.tasks import Task


class AgentError(RuntimeError):
    """The agent could not complete the task."""


@dataclass
class AgentResult:
    task_id: str
    commit: str
    changed_files: list[str] = field(default_factory=list)
    notes: str = ""

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "commit": self.commit,
            "changed_files": self.changed_files,
            "notes": self.notes,
        }


class Agent(Protocol):
    name: str

    def run(self, task: Task, assignment: Assignment, repo: Path) -> AgentResult: ...


def _write_edits(worktree: Path, edits: dict[str, str | None]) -> None:
    for rel, content in edits.items():
        target = (worktree / rel).resolve()
        if worktree.resolve() not in target.parents and target != worktree.resolve():
            raise AgentError(f"edit escapes the worktree: {rel}")
        if content is None:
            if target.exists():
                target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")


def _finish(task: Task, assignment: Assignment, repo: Path, notes: str) -> AgentResult:
    base = gitutil.rev_parse(assignment.worktree, "HEAD")
    commit = gitutil.commit_all(assignment.worktree, f"{task.id}: {task.description}"[:200])
    changed = gitutil.changed_files(repo, base, commit)
    return AgentResult(task.id, commit, changed, notes)


class ScriptedAgent:
    """Applies the edits and patch prepared in the task itself. Deterministic, for tests."""

    name = "scripted"

    def run(self, task: Task, assignment: Assignment, repo: Path) -> AgentResult:
        _write_edits(assignment.worktree, task.edits)
        if task.patch:
            patch_path = Path(task.patch)
            if not patch_path.is_absolute():
                patch_path = repo / patch_path
            gitutil.git(assignment.worktree, "apply", "--index", str(patch_path))
        return _finish(task, assignment, repo, "scripted")


SYSTEM_PROMPT = """You are a coding agent working in a git checkout. You will get a task and the
current contents of the files most likely involved. Carry out the task by returning the complete
new contents of every file you change or create. Do not return diffs. Keep changes minimal and
do not touch files the task does not need.

Reply with one JSON object and nothing else:
{"files": {"relative/path.py": "full new content", ...},
 "delete": ["relative/path"], "notes": "one line"}
"""

FENCE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL)


class OpenAICompatibleAgent:
    """Asks a chat-completions endpoint for full-file edits and applies them.

    Works with any server speaking the OpenAI chat API: OpenAI itself, vLLM, Ollama,
    llama.cpp, LM Studio. The API key comes from ``api_key`` or ``OPENAI_API_KEY``;
    local servers usually ignore it.
    """

    name = "openai"

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None = None,
        timeout: float = 300.0,
        max_file_chars: int = 40_000,
        temperature: float = 0.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY") or "none"
        self.timeout = timeout
        self.max_file_chars = max_file_chars
        self.temperature = temperature

    def build_messages(self, task: Task, assignment: Assignment, repo: Path) -> list[dict]:
        files = list(assignment.expected_files)
        tree = gitutil.ls_files(assignment.worktree, "HEAD")
        parts = [f"Task `{task.id}`: {task.description}", "", "Repository files:"]
        parts += [f"- {p}" for p in tree[:200]]
        if files:
            parts.append("")
            parts.append("Current contents of files likely involved:")
            for rel in files:
                path = assignment.worktree / rel
                if not path.is_file():
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
                if len(content) > self.max_file_chars:
                    content = content[: self.max_file_chars] + "\n... (truncated)\n"
                parts.append(f"\n### {rel}\n```\n{content}\n```")
        return [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "\n".join(parts)},
        ]

    def complete(self, messages: list[dict]) -> str:
        body = json.dumps(
            {"model": self.model, "messages": messages, "temperature": self.temperature}
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise AgentError(f"{self.base_url} returned {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise AgentError(f"could not reach {self.base_url}: {exc}") from exc
        try:
            return payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AgentError(f"unexpected response shape: {json.dumps(payload)[:300]}") from exc

    @staticmethod
    def parse_edits(text: str) -> tuple[dict[str, str | None], str]:
        """Turn the model's reply into (path -> content or None) and a notes line."""
        candidate = text.strip()
        fenced = FENCE.search(candidate)
        if fenced:
            candidate = fenced.group(1)
        elif not candidate.startswith("{"):
            start, end = candidate.find("{"), candidate.rfind("}")
            if start == -1 or end == -1:
                raise AgentError(f"reply is not JSON: {text[:200]!r}")
            candidate = candidate[start : end + 1]
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError as exc:
            raise AgentError(f"reply is not valid JSON: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("files", {}), dict):
            raise AgentError("reply must be an object with a 'files' object")
        edits: dict[str, str | None] = {}
        for rel, content in data.get("files", {}).items():
            if not isinstance(content, str):
                raise AgentError(f"content of {rel} is not a string")
            edits[str(rel)] = content
        for rel in data.get("delete", []) or []:
            edits[str(rel)] = None
        return edits, str(data.get("notes", ""))

    def run(self, task: Task, assignment: Assignment, repo: Path) -> AgentResult:
        reply = self.complete(self.build_messages(task, assignment, repo))
        edits, notes = self.parse_edits(reply)
        _write_edits(assignment.worktree, edits)
        return _finish(task, assignment, repo, notes or f"{self.name}:{self.model}")


def make_agent(name: str, **options: str) -> Agent:
    if name == "scripted":
        return ScriptedAgent()
    if name == "openai":
        base_url = options.get("base_url") or os.environ.get(
            "OPENAI_BASE_URL", "https://api.openai.com/v1"
        )
        model = options.get("model") or os.environ.get("OPENAI_MODEL")
        if not model:
            raise AgentError("the openai agent needs --model or OPENAI_MODEL")
        return OpenAICompatibleAgent(base_url, model, api_key=options.get("api_key"))
    raise AgentError(f"unknown agent {name!r}; choose scripted or openai")
