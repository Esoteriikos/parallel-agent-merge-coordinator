"""A read-only web page that follows a run. Serves this machine only."""

from __future__ import annotations

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from merge_coordinator import gitutil
from merge_coordinator.events import BEAT, LAST, read_events, runs_dir

PAGES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/board.js": ("board.js", "text/javascript; charset=utf-8"),
    "/board.css": ("board.css", "text/css; charset=utf-8"),
}
POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
SHOWN_RUNS = 50
SILENT = 5 * BEAT  # seconds without a sign of life before a run counts as stopped


class Runs:
    """The recorded runs of a repository, or one file."""

    def __init__(self, source: Path) -> None:
        self.file = source if source.is_file() else None
        self.directory = None if self.file else runs_dir(gitutil.toplevel(source))
        # Commands on the page name the repository the way it was named to start the board.
        self.repo = "" if self.file else str(source)

    def paths(self) -> dict[str, Path]:
        """Run id to file, latest first."""
        if self.file:
            return {self.file.stem: self.file}
        found = sorted(self.directory.glob("*.jsonl"), reverse=True)[:SHOWN_RUNS]
        return {path.stem: path for path in found}

    def list(self) -> list[dict]:
        runs = []
        for name, path in self.paths().items():
            with path.open("rb") as handle:
                line = handle.readline()
            started = json.loads(line) if line.endswith(b"\n") else {}
            runs.append(
                {
                    "id": name,
                    "command": started.get("command", ""),
                    "started_at": started.get("started_at", ""),
                    "state": state_of(path),
                }
            )
        return runs


def state_of(path: Path) -> str:
    """live, finished, failed or stopped."""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        position, tail = handle.tell(), b""
        while position and tail.count(b"\n") < 2:  # back to the start of the last line
            step = min(65536, position)
            position -= step
            handle.seek(position)
            tail = handle.read(step) + tail
    lines = tail.splitlines()
    try:
        kind = json.loads(lines[-1])["type"] if lines else ""
    except ValueError:
        kind = ""  # still being written
    if kind in LAST:
        return kind.removeprefix("run_")
    return "live" if time.time() - path.stat().st_mtime < SILENT else "stopped"


class Handler(BaseHTTPRequestHandler):
    # The page asks every second: keep its connection instead of opening one each time.
    protocol_version = "HTTP/1.1"
    timeout = 120
    runs: Runs
    tool = "mergecoord"  # not "command": the base class keeps the HTTP method there

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        # A page elsewhere can point its own name at this address; it cannot fake the header.
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self._send(403, "text/plain", b"wrong host")
            return
        url = urlsplit(self.path)
        try:
            if url.path in PAGES:
                name, kind = PAGES[url.path]
                self._send(200, kind, files(__package__).joinpath(name).read_bytes())
            elif url.path == "/api/runs":
                self._json({"runs": self.runs.list(), "command": self.tool, "repo": self.runs.repo})
            elif url.path == "/api/run":
                self._run(parse_qs(url.query))
            else:
                self._send(404, "text/plain", b"not found")
        except (OSError, ValueError) as exc:
            self._json({"error": str(exc)}, 500)

    def _run(self, query: dict[str, list[str]]) -> None:
        path = self.runs.paths().get(query.get("id", [""])[0])
        if path is None:
            self._json({"error": "no such run"}, 404)
            return
        state = state_of(path)  # before reading, so a finished run is never cut short
        events, end = read_events(path, max(0, int(query.get("from", ["0"])[0])))
        self._json({"events": events, "next": end, "state": state})

    def _json(self, value: object, status: int = 200) -> None:
        self._send(status, "application/json", json.dumps(value).encode())

    def _send(self, status: int, kind: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", POLICY)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


def make_server(source: Path, port: int = 0) -> ThreadingHTTPServer:
    """A server for the runs of a repository, or for one recorded run."""
    runs = Runs(source)
    # Commands on the page should work when pasted where the board was started.
    prefix = "uv run " if "UV_RUN_RECURSION_DEPTH" in os.environ else ""
    handler = type("BoundHandler", (Handler,), {"runs": runs, "tool": f"{prefix}mergecoord"})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    server.daemon_threads = True
    return server
