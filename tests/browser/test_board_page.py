"""Opens the board in a real browser while a run is going on.

Set BOARD_BROWSER to a Playwright channel such as msedge to use an installed browser.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect

from merge_coordinator.agents import AgentError, AgentResult  # noqa: E402
from merge_coordinator.board import make_server  # noqa: E402
from merge_coordinator.coordinator import coordinate  # noqa: E402
from merge_coordinator.splitter import Assignment  # noqa: E402
from merge_coordinator.tasks import Task, TaskSet  # noqa: E402
from tests.fixture import PLANTED_EDITS, TEST_COMMAND, make_fixture_repo  # noqa: E402
from tests.prepared import PreparedAgent  # noqa: E402

HOSTILE = "<img src=x onerror=\"document.title='broken in'\">"


@pytest.fixture(scope="module")
def browser() -> Iterator:
    with playwright.sync_playwright() as tool:
        chosen = tool.chromium.launch(channel=os.environ.get("BOARD_BROWSER"))
        yield chosen
        chosen.close()


@pytest.fixture
def page(browser) -> Iterator:
    """A page that fails the test on console errors and on requests to anywhere else."""
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    opened = context.new_page()
    problems: list[str] = []
    opened.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    opened.on("pageerror", lambda e: problems.append(str(e)))
    opened.on(
        "request",
        lambda r: (
            None
            if r.url.startswith(("http://127.0.0.1:", "data:"))
            else problems.append(f"outside request: {r.url}")
        ),
    )
    yield opened
    context.close()
    assert problems == []


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, str]]:
    monkeypatch.delenv("UV_RUN_RECURSION_DEPTH", raising=False)
    repo = make_fixture_repo(tmp_path / "repo")
    server = make_server(repo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield repo, f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()
    server.server_close()


class Gated(PreparedAgent):
    """Works until the test lets it finish. One task fails."""

    def __init__(self) -> None:
        super().__init__(PLANTED_EDITS)
        self.gate = threading.Event()

    def run(self, task: Task, assignment: Assignment, repo: Path) -> AgentResult:
        assert self.gate.wait(60)
        if task.id == "lost":
            raise AgentError(f"model unavailable {HOSTILE}")
        return super().run(task, assignment, repo)


def test_following_a_run_from_start_to_finish(page, board: tuple[Path, str]) -> None:
    repo, url = board
    page.goto(url)
    expect(page.get_by_role("status")).to_contain_text("No runs recorded yet")

    # A run starts while the page is open.
    agent = Gated()
    ids = ["rename-total", "report-total", "multiply", "lost"]
    tasks = TaskSet([Task(i, f"do {i} {HOSTILE}") for i in ids], test_command=TEST_COMMAND)
    run = threading.Thread(target=coordinate, args=(repo, tasks, agent), kwargs={"jobs": 3})
    run.start()
    rows = page.locator("#agents tbody tr")
    expect(rows).to_have_count(4, timeout=30_000)
    expect(page.locator("#agents .state.working")).to_have_count(3, timeout=30_000)
    expect(rows.nth(3)).to_contain_text("waiting")  # three at a time
    expect(page.locator("#status")).to_contain_text("live")
    agent.gate.set()

    # It ends, and the page says so without a reload.
    expect(page.locator("#status")).to_contain_text("finished", timeout=60_000)
    run.join()
    for row, state in enumerate(("merged", "held", "merged", "failed")):
        expect(rows.nth(row).locator(".state").first).to_contain_text(state)
    expect(rows.nth(1)).to_contain_text("reference conflict with rename-total")
    expect(rows.nth(0)).to_contain_text("grand_total")
    expect(page.locator("#tests tbody tr")).to_have_count(2)

    # The conflict is open already: both changes, the shared name marked, the next step.
    detail = page.locator("#detail")
    expect(detail.get_by_role("heading", level=2)).to_contain_text("reference conflict")
    expect(detail.locator(".side")).to_have_count(2)
    expect(detail.locator(".side").nth(0).locator(".del mark").first).to_have_text("total")
    expect(detail.locator(".side").nth(1).locator(".add mark").first).to_have_text("total")
    expect(detail.locator(".side").nth(0).locator("mark").first).to_be_in_viewport()
    commands = detail.locator(".next code").all_text_contents()
    assert [c.split()[:2] for c in commands] == [["mergecoord", "land"], ["mergecoord", "drop"]]
    assert all(c.endswith("report-total") and str(repo) in c for c in commands)

    # Text from tasks and errors is shown as text.
    page.get_by_role("button", name="lost", exact=True).click()
    expect(detail).to_contain_text(f"model unavailable {HOSTILE}")
    assert page.title() == "Merge board"
    assert page.locator("img").count() == 0

    # Filters apply to agents, pairs and events, and the link brings the view back.
    page.get_by_label("State").select_option("held")
    expect(rows).to_have_count(1)
    expect(page.locator("#events li")).to_have_count(1)
    page.get_by_label("Agent", exact=True).fill("nobody")
    expect(rows).to_contain_text("No agent matches")
    page.get_by_label("Agent", exact=True).fill("report")
    again = page.context.new_page()
    again.goto(page.url)
    expect(again.locator("#agents tbody tr")).to_have_count(1)
    expect(again.get_by_label("State")).to_have_value("held")
    again.close()


def test_keyboard_phone_and_dark(page, board: tuple[Path, str]) -> None:
    repo, url = board
    agent = Gated()
    agent.gate.set()
    ids = ["rename-total", "report-total"]
    coordinate(repo, TaskSet([Task(i, i) for i in ids], test_command=TEST_COMMAND), agent)
    page.set_viewport_size({"width": 375, "height": 812})
    page.emulate_media(color_scheme="dark")
    page.goto(url)
    expect(page.locator("#agents tbody tr")).to_have_count(2)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    # Exact times appear on keyboard focus, and a task opens with Enter.
    task = page.get_by_role("button", name="report-total", exact=True)
    task.focus()
    page.keyboard.press("Tab")
    expect(page.get_by_role("tooltip")).to_contain_text("held at")
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Enter")
    expect(page.locator("#detail")).to_contain_text("Task report-total")
    expect(task).to_be_focused()  # drawing again does not lose the place
    page.wait_for_timeout(1500)
    expect(task).to_be_focused()
