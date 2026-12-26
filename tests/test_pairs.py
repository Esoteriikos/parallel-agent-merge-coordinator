"""The measurement is only meaningful if each side of a pair is fine by itself."""

from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.pairs import FILES, PAIRS


def test_every_side_passes_the_tests_alone(tmp_path: Path) -> None:
    def failure(item: tuple[str, dict[str, str | None]]) -> str | None:
        name, edits = item
        for path, content in {**FILES, **edits}.items():
            target = tmp_path / name / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content or "", encoding="utf-8")
        run = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-q", "-s", "tests", "-t", "."],
            cwd=tmp_path / name,
            capture_output=True,
            text=True,
        )
        return None if run.returncode == 0 else f"{name}: {run.stderr[-400:]}"

    sides = [(f"{p.name}-{s}", getattr(p, s)) for p in PAIRS for s in ("left", "right")]
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert [f for f in pool.map(failure, sides) if f] == []
