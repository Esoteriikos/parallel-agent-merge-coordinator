"""Take the picture of the board that the README shows, from a recorded run.

Usage: python scripts/board_picture.py RUN.jsonl --pair TASK TASK [--out docs/board.png]
Needs the ``browser`` dependency group. Set BOARD_BROWSER=msedge to use an installed browser.
"""

from __future__ import annotations

import argparse
import os
import threading
from pathlib import Path
from urllib.parse import urlencode

from environment import ROOT
from playwright.sync_api import sync_playwright

from merge_coordinator.board import make_server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run", type=Path)
    parser.add_argument("--pair", nargs=2, required=True)
    parser.add_argument("--out", type=Path, default=ROOT / "docs" / "board.png")
    parser.add_argument("--height", type=int, default=900)
    args = parser.parse_args()
    server = make_server(args.run)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    view = urlencode({"pair": "|".join(sorted(args.pair))})
    with sync_playwright() as tool:
        browser = tool.chromium.launch(channel=os.environ.get("BOARD_BROWSER"))
        page = browser.new_page(viewport={"width": 1280, "height": args.height})
        page.goto(f"http://127.0.0.1:{server.server_address[1]}/#{view}")
        page.locator("#detail .side").nth(1).wait_for()
        page.screenshot(path=args.out)
        browser.close()
    server.shutdown()


if __name__ == "__main__":
    main()
