"""A local chat-completions endpoint that gives replies chosen by the test."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler


class ChatStub(BaseHTTPRequestHandler):
    """Replies with ``by_task[id]`` when the prompt is about that task, else ``reply``.

    A list gives one reply per try.
    """

    requests: list[dict] = []
    reply = ""
    by_task: dict[str, str | list[str]] = {}

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        ChatStub.requests.append(request)
        prompt = request["messages"][1]["content"]
        task_id = prompt.split("`", 2)[1]
        content = ChatStub.by_task.get(task_id, ChatStub.reply)
        if isinstance(content, list):
            content = content[len(request["messages"]) // 2 - 1]
        body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200 if self.path == "/v1/chat/completions" else 404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


def as_blocks(edits: dict[str, str | None], old: dict[str, str]) -> str:
    """The reply a model would send to turn files ``old`` into ``edits``."""
    parts = []
    for path, content in edits.items():
        if content is None:
            parts.append(f"DELETE: {path}")
        else:
            before = old.get(path, "")
            blocks = f"<<<<<<< SEARCH\n{before}=======\n{content}>>>>>>> REPLACE"
            parts.append(f"FILE: {path}\n{blocks}")
    return "\n".join(parts)
