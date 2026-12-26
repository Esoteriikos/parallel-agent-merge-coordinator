"""Agents: something that edits a worktree to carry out a task, then commits."""

from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from merge_coordinator import gitutil
from merge_coordinator.conflicts import run_shell
from merge_coordinator.splitter import Assignment
from merge_coordinator.tasks import Task

BUSY = frozenset({429, 502, 503, 529})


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


Edits = dict[str, str | None]  # path -> full new content, None to delete


def checked_path(worktree: Path, rel: str) -> Path:
    """The absolute path of a file in the worktree; refuse anything outside it or in .git."""
    root = worktree.resolve()
    target = (root / rel).resolve()
    if root not in target.parents:
        raise AgentError(f"edit escapes the worktree: {rel}")
    if target.relative_to(root).parts[0].lower() == ".git":
        raise AgentError(f"edit touches git metadata: {rel}")
    return target


def write_edits(worktree: Path, edits: Edits) -> None:
    """Write full file contents, or raise before writing any."""
    for target, content in [(checked_path(worktree, r), c) for r, c in edits.items()]:
        if content is None:
            target.unlink(missing_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")


def commit_result(task: Task, assignment: Assignment, repo: Path, notes: str) -> AgentResult:
    base = gitutil.rev_parse(assignment.worktree, "HEAD")
    commit = gitutil.commit_all(assignment.worktree, f"{task.id}: {task.description}"[:200])
    changed = gitutil.changed_files(repo, base, commit)
    return AgentResult(task.id, commit, changed, notes)


SYSTEM_PROMPT = """You are a coding agent working in a git checkout. You get one task and the
current contents of the files most likely involved. Do only what the task asks. Keep every other
line of the files as it is. If you rename something, change every place that uses it.

Answer only with edit blocks. Each block names a file, copies the lines to replace exactly as
they are now, and gives the new lines. Copy enough lines that they occur only once in the file.
For example, to change a greeting and its caller:

FILE: app/greet.py
<<<<<<< SEARCH
def greet(name):
    return "Hi " + name
=======
def greet(name):
    return f"Hello, {name}!"
>>>>>>> REPLACE

FILE: app/main.py
<<<<<<< SEARCH
print(greet("you"))
=======
print(greet("world"))
>>>>>>> REPLACE

Never send a whole file. To create a new file, leave the SEARCH part empty. To delete one, write
a line `DELETE: path/to/file.py`.
"""

BLOCK = re.compile(
    r"^<{5,9} ?SEARCH[^\n]*\n(?P<old>.*?)^={5,9}[ \t]*\n(?P<new>.*?)^>{5,9} ?REPLACE",
    re.DOTALL | re.MULTILINE,
)
FILE_LINE = re.compile(r"^[#*` ]*FILE:[*` ]*(?P<path>[^\n*`]+?)[*` ]*$", re.MULTILINE)
DELETE_LINE = re.compile(r"^[#*` ]*DELETE:[*` ]*(?P<path>[^\n*`]+?)[*` ]*$", re.MULTILINE)


@dataclass(frozen=True)
class Block:
    """Replace ``old`` with ``new`` in a file. An empty ``old`` creates the file."""

    path: str
    old: str
    new: str


def parse_reply(text: str) -> tuple[list[Block], list[str]]:
    """The edit blocks and the paths to delete in a model's reply."""
    text = text.replace("\r\n", "\n")
    blocks: list[Block] = []
    outside: list[str] = []  # DELETE lines inside a block are file content
    end = 0
    path = None
    for match in BLOCK.finditer(text):
        before = text[end : match.start()]
        outside.append(before)
        named = FILE_LINE.findall(before)
        path = named[-1].strip() if named else path
        if path is None:
            raise AgentError("an edit block has no FILE line before it")
        blocks.append(Block(path, match["old"], match["new"]))
        end = match.end()
    outside.append(text[end:])
    deleted = [m.strip() for part in outside for m in DELETE_LINE.findall(part)]
    if not blocks and not deleted:
        raise AgentError(
            "the reply has no edit blocks. Use FILE, <<<<<<< SEARCH, =======, >>>>>>> REPLACE "
            f"as in the example. It began: {text.strip()[:100]!r}"
        )
    return blocks, deleted


def _locate(content: str, old: str, path: str) -> tuple[int, int]:
    """Where ``old`` is in ``content``. Differences in trailing spaces are forgiven."""
    start = content.find(old)
    if start != -1:
        if content.find(old, start + 1) != -1:
            raise AgentError(
                f"the SEARCH text for {path} occurs more than once; include more lines"
            )
        return start, start + len(old)
    lines = content.splitlines(keepends=True)
    wanted = [line.rstrip() for line in old.splitlines()]
    have = [line.rstrip() for line in lines]
    hits = [i for i in range(len(have) - len(wanted) + 1) if have[i : i + len(wanted)] == wanted]
    if len(hits) != 1:
        problem = "is not in the file" if not hits else "occurs more than once"
        raise AgentError(f"the SEARCH text for {path} {problem}; copy the lines exactly")
    begin = sum(map(len, lines[: hits[0]]))
    return begin, begin + sum(map(len, lines[hits[0] : hits[0] + len(wanted)]))


def resolve_blocks(worktree: Path, blocks: list[Block], deleted: list[str]) -> Edits:
    """Turn blocks into full file contents. Raises, naming the block, if one does not fit."""
    edits: Edits = dict.fromkeys(deleted)
    for block in blocks:
        content = edits.get(block.path)
        if content is None:
            target = checked_path(worktree, block.path)
            content = target.read_text(encoding="utf-8") if target.is_file() else None
        if not block.old.strip():
            if content and content.strip():
                raise AgentError(f"{block.path} exists; put the lines to replace in SEARCH")
            edits[block.path] = block.new
            continue
        if content is None:
            raise AgentError(f"{block.path} does not exist; check the path")
        start, end = _locate(content, block.old, block.path)
        edits[block.path] = content[:start] + block.new + content[end:]
    return edits


class OpenAICompatibleAgent:
    """Asks a chat-completions endpoint for edits, applies them and checks the result.

    Works with any server speaking the OpenAI chat API. The API key comes from ``api_key``
    or ``OPENAI_API_KEY``; local servers usually ignore it. When an edit does not apply or
    the tests fail, the model is told what went wrong, up to ``attempts`` tries in all.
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
        attempts: int = 3,
        test_command: str | None = None,
        test_timeout: float = 600.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key or os.environ.get("OPENAI_API_KEY") or "none"
        self.timeout = timeout
        self.max_file_chars = max_file_chars
        self.temperature = temperature
        self.attempts = max(1, attempts)
        self.test_command = test_command
        self.test_timeout = test_timeout
        # Called with (task id, try, problem) each time a try has to be repeated.
        self.on_problem: Callable[[str, int, str], None] = lambda task, attempt, problem: None

    def build_messages(self, task: Task, assignment: Assignment) -> list[dict]:
        tree = gitutil.ls_files(assignment.worktree, "HEAD")
        parts = [f"Task `{task.id}`: {task.description}", "", "Repository files:"]
        parts += [f"- {p}" for p in tree[:200]]
        for rel in assignment.expected_files:
            path = assignment.worktree / rel
            if not path.is_file():
                continue
            content = path.read_text(encoding="utf-8", errors="replace")
            if len(content) > self.max_file_chars:
                content = content[: self.max_file_chars] + "\n... (truncated)\n"
            parts.append(f"\nCurrent contents of {rel}:\n\n{content}")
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
        deadline = time.monotonic() + self.timeout
        wait = 1.0
        while True:
            try:
                payload = json.loads(self._exchange(request, deadline))
                break
            except urllib.error.HTTPError as exc:
                detail = exc.read(500).decode("utf-8", errors="replace")
                # Many agents at once is what makes a server say "later".
                if exc.code in BUSY and time.monotonic() + wait < deadline:
                    time.sleep(wait)
                    wait *= 2
                    continue
                raise AgentError(f"{self.base_url} returned {exc.code}: {detail}") from exc
            except (OSError, http.client.HTTPException) as exc:
                raise AgentError(f"no answer from {self.base_url}: {exc!r}") from exc
            except ValueError as exc:
                raise AgentError(f"{self.base_url} did not send JSON: {exc}") from exc
        try:
            return payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AgentError(f"unexpected response shape: {json.dumps(payload)[:300]}") from exc

    @staticmethod
    def _exchange(request: urllib.request.Request, deadline: float) -> bytes:
        """The response body. A socket timeout alone never ends a server that trickles bytes."""
        chunks = []
        remaining = max(0.1, deadline - time.monotonic())
        with urllib.request.urlopen(request, timeout=remaining) as response:
            while chunk := response.read1(65536):
                chunks.append(chunk)
                if time.monotonic() > deadline:
                    raise TimeoutError("the response did not finish in time")
        return b"".join(chunks)

    def run(self, task: Task, assignment: Assignment, repo: Path) -> AgentResult:
        messages = self.build_messages(task, assignment)
        worktree = assignment.worktree
        problem = ""
        applied = False
        for attempt in range(1, self.attempts + 1):
            reply = self.complete(messages)
            try:
                # Each try starts from the base, so tries do not pile up.
                edits = resolve_blocks(worktree, *parse_reply(reply))
                write_edits(worktree, edits)
                applied = True
                problem = self._test_problem(worktree)
            except (AgentError, UnicodeDecodeError) as exc:
                applied, problem = False, str(exc)
            if not problem or attempt == self.attempts:
                break
            self.on_problem(task.id, attempt, problem)
            gitutil.git(worktree, "reset", "-q", "--hard")
            gitutil.git(worktree, "clean", "-qfd")
            advice = f"{problem}\n\nThe files are back to how they were. Send all edits again."
            messages += [
                {"role": "assistant", "content": reply},
                {"role": "user", "content": advice},
            ]
        if not applied:
            raise AgentError(f"no usable edits after {self.attempts} tries: {problem}")
        # Work that still fails its tests is committed too: the queue reports why it is held.
        return commit_result(
            task, assignment, repo, f"{self.model}, {attempt} of {self.attempts} tries"
        )

    def _test_problem(self, worktree: Path) -> str:
        if not self.test_command:
            return ""
        rc, output = run_shell(self.test_command, worktree, self.test_timeout)
        if rc == 0:
            return ""
        return "The tests fail with your edits:\n" + "\n".join(output.strip().splitlines()[-30:])


def make_agent(
    base_url: str | None = None, model: str | None = None, **options
) -> OpenAICompatibleAgent:
    """Build the agent from arguments, falling back to the OPENAI_* environment variables."""
    base_url = base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    model = model or os.environ.get("OPENAI_MODEL")
    if not model:
        raise AgentError("no model given: pass --model or set OPENAI_MODEL")
    return OpenAICompatibleAgent(base_url, model, **options)
