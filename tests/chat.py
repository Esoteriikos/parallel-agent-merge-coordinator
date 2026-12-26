"""A local chat-completions endpoint that gives replies chosen by the test."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler


class ChatStub(BaseHTTPRequestHandler):
    """Replies with ``by_task[id]`` when the prompt is about that task, else ``reply``."""

    requests: list[dict] = []
    reply = ""
    by_task: dict[str, str] = {}

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        ChatStub.requests.append(request)
        prompt = request["messages"][-1]["content"]
        task_id = prompt.split("`", 2)[1]
        content = ChatStub.by_task.get(task_id, ChatStub.reply)
        body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        self.send_response(200 if self.path == "/v1/chat/completions" else 404)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass
