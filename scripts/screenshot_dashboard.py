"""Take the README screenshots of the workspace (needs Playwright + Chromium; not a project dependency).

rk --home .recall-kit/demo demo --reset && rk --home .recall-kit/demo ui &
uv run --no-project --with playwright python scripts/screenshot_dashboard.py http://127.0.0.1:8766
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT = Path(__file__).resolve().parents[1] / "docs" / "img"
SHOTS = {
    "memory": "#/memory",
    "time-travel": "#/memory?as=2026-11-12",
    "review": "#/review",
    "agents": "#/agents/codex",
    "notices": "#/agents/claude-code",
    "recall": "#/recall?q=how%20long%20does%20the%20candle%20company%20have%20to%20settle%20a%20bill%3F",
    "receipt": "#/records/receipts",
}


def main(base: str) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM") or None)
        for name, route in SHOTS.items():
            page = browser.new_page(viewport={"width": 1400, "height": 1000}, device_scale_factor=1.5)
            page.goto(f"{base}/{route}")
            page.wait_for_selector("#list:not([aria-busy])", state="attached")
            page.wait_for_selector("#leaf.leaf")
            if name == "memory":  # one with a history
                page.click("a.open:has-text('main contact')")
                page.mouse.move(0, 0)
                page.evaluate("scrollTo(0, 0)")
            page.wait_for_timeout(500)
            page.screenshot(path=OUT / f"{name}.png")
            page.close()
        browser.close()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8766")
