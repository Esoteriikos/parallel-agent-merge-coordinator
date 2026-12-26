"""What happens during a run, one JSON object per line, written as it happens.

Each run gets a file in ``.mergecoord/runs``. A reader can follow a run by reading what was
added, and a finished file holds everything needed to show the run again. While the run is
alive the file is touched every few seconds, so a file that stopped changing without a final
event belongs to a run that was killed.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

BEAT = 2.0  # seconds between signs of life
LAST = frozenset({"run_finished", "run_failed"})


class EventLog:
    """Appends events to a file. Without a path it does nothing."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self._started = time.perf_counter()
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._handle = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = path.open("x", encoding="utf-8", newline="\n")
            threading.Thread(target=self._beat, daemon=True).start()

    @property
    def enabled(self) -> bool:
        return self._handle is not None

    def emit(self, kind: str, /, **fields: object) -> None:
        """Record one event. A log that cannot be written must not stop the run."""
        with self._lock:
            if self._handle is None:
                return
            event = {"t": round(time.perf_counter() - self._started, 3), "type": kind, **fields}
            try:
                self._handle.write(json.dumps(event, ensure_ascii=False) + "\n")
                self._handle.flush()
            except OSError:
                self._handle = None

    def _beat(self) -> None:
        while not self._closed.wait(BEAT):
            try:
                os.utime(self.path)
            except OSError:
                return

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            if self._handle is not None:
                self._handle.close()
                self._handle = None


def runs_dir(repo: Path) -> Path:
    return repo / ".mergecoord" / "runs"


@contextmanager
def record(repo: Path, command: str) -> Iterator[EventLog]:
    """Log one run of ``command``. How it ended is recorded even if it raises."""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")[:-3]
    log = EventLog(runs_dir(repo) / f"{stamp}-{command}.jsonl")
    try:
        yield log
    except BaseException as exc:
        reason = "stopped by the user" if isinstance(exc, KeyboardInterrupt) else str(exc)
        log.emit("run_failed", error=reason or type(exc).__name__)
        raise
    finally:
        log.close()


def read_events(path: Path, start: int = 0) -> tuple[list[dict], int]:
    """Complete events from byte ``start`` on, and where to continue reading.

    The last line may still be being written. It is left for the next read.
    """
    with path.open("rb") as handle:
        handle.seek(start)
        data = handle.read()
    end = data.rfind(b"\n") + 1
    events = [json.loads(line) for line in data[:end].splitlines() if line.strip()]
    return events, start + end
