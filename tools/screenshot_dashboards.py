# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "playwright>=1.49",
# ]
# ///

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import Page, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeout

VARIABLES: dict[str, dict[str, str]] = {}

# The newest day is usually cut short by the end of the data, so these start
# from the day the dashboard picks by default and step back to a complete one.
DAY_OFFSETS: dict[str, dict[str, int]] = {"day-summary": {"day": -1}}

PANEL_SELECTOR = '.react-grid-item, [data-testid^="data-testid Panel header"]'
LOADING_SELECTOR = '[aria-label="Panel loading bar"]'
ERROR_SELECTOR = '[data-testid="data-testid Panel status error"]'

# Grafana scrolls either the document or one tall container near the top of the
# page, depending on version; panels with their own scrollbars (tables) are
# shorter than the viewport or start lower, so they don't count.
HIDDEN_HEIGHT_JS = """
() => {
  const root = document.scrollingElement;
  let hidden = root.scrollHeight - root.clientHeight;
  for (const el of document.querySelectorAll('*')) {
    const overflow = getComputedStyle(el).overflowY;
    if (overflow !== 'auto' && overflow !== 'scroll') continue;
    if (el.clientHeight < window.innerHeight * 0.8) continue;
    if (el.getBoundingClientRect().top > 120) continue;
    hidden = Math.max(hidden, el.scrollHeight - el.clientHeight);
  }
  return Math.ceil(hidden);
}
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Screenshot every dashboard of a running Grafana.")
    parser.add_argument("--url", default="http://localhost:3000")
    parser.add_argument("--out", type=Path, default=Path("docs/screenshots"))
    parser.add_argument("--width", type=int, default=1600)
    parser.add_argument("--crop-height", type=int, default=1000)
    parser.add_argument("--scale", type=float, default=1)
    parser.add_argument("--theme", choices=("dark", "light"), default="dark")
    parser.add_argument("--timezone", default="America/Los_Angeles")
    parser.add_argument("--chromium", help="path to a Chromium executable")
    parser.add_argument("--only", nargs="+", metavar="UID", help="dashboard uids")
    parser.add_argument("--settle", type=float, default=3, help="seconds")
    parser.add_argument("--timeout", type=float, default=120, help="seconds")
    return parser.parse_args()


def get_json(url: str):
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.load(response)


def wait_for_grafana(base_url: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            get_json(f"{base_url}/api/health")
            return
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if time.monotonic() > deadline:
                raise SystemExit(f"Grafana at {base_url} did not answer: {exc}")
            time.sleep(2)


def list_dashboards(base_url: str, only: list[str] | None) -> list[dict]:
    found = get_json(f"{base_url}/api/search?type=dash-db")
    dashboards = sorted(found, key=lambda d: d["uid"])
    if only:
        missing = set(only) - {d["uid"] for d in dashboards}
        if missing:
            raise SystemExit(f"No such dashboard: {', '.join(sorted(missing))}")
        dashboards = [d for d in dashboards if d["uid"] in only]
    return dashboards


def dashboard_url(base_url: str, uid: str, theme: str, variables: dict[str, str]) -> str:
    params = {"kiosk": "true", "theme": theme}
    params |= {f"var-{k}": v for k, v in (VARIABLES.get(uid, {}) | variables).items()}
    return f"{base_url}/d/{uid}?{urlencode(params)}"


def shifted_days(page: Page, uid: str) -> dict[str, str]:
    current = parse_qs(urlsplit(page.url).query)
    shifted = {}
    for name, offset in DAY_OFFSETS.get(uid, {}).items():
        try:
            day = date.fromisoformat(current[f"var-{name}"][0])
        except (KeyError, ValueError):
            print(f"{uid}: no ${name} date in the URL, keeping the default", file=sys.stderr)
            continue
        shifted[name] = (day + timedelta(days=offset)).isoformat()
    return shifted


def settle(page: Page, seconds: float, timeout_ms: float) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except PlaywrightTimeout:
        pass
    page.wait_for_function(
        "selector => !document.querySelector(selector)",
        arg=LOADING_SELECTOR,
        timeout=timeout_ms,
    )
    page.wait_for_timeout(seconds * 1000)


def expand_to_content(page: Page, width: int, seconds: float, timeout_ms: float) -> int:
    height = page.viewport_size["height"]
    for _ in range(5):
        hidden = page.evaluate(HIDDEN_HEIGHT_JS)
        if hidden <= 0:
            break
        height += hidden
        page.set_viewport_size({"width": width, "height": height})
        settle(page, seconds, timeout_ms)
    return height


def load(page: Page, url: str, args: argparse.Namespace) -> None:
    timeout_ms = args.timeout * 1000
    page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    page.wait_for_selector(PANEL_SELECTOR, timeout=timeout_ms)
    settle(page, args.settle, timeout_ms)


def capture(page: Page, base_url: str, uid: str, args: argparse.Namespace) -> list[str]:
    timeout_ms = args.timeout * 1000
    page.set_viewport_size({"width": args.width, "height": args.crop_height})
    load(page, dashboard_url(base_url, uid, args.theme, {}), args)
    shifted = shifted_days(page, uid)
    if shifted:
        load(page, dashboard_url(base_url, uid, args.theme, shifted), args)
    height = expand_to_content(page, args.width, args.settle, timeout_ms)

    full = args.out / f"{uid}.png"
    top = args.out / f"{uid}-top.png"
    page.screenshot(path=full)
    page.screenshot(
        path=top,
        clip={
            "x": 0,
            "y": 0,
            "width": args.width,
            "height": min(args.crop_height, height),
        },
    )
    print(f"{full} ({args.width}x{height})")
    print(top)

    problems = []
    errors = page.locator(ERROR_SELECTOR).count()
    if errors:
        problems.append(f"{uid}: {errors} panel(s) show an error")
    return problems


def main() -> int:
    args = parse_args()
    base_url = args.url.rstrip("/")
    wait_for_grafana(base_url, args.timeout)
    dashboards = list_dashboards(base_url, args.only)
    if not dashboards:
        raise SystemExit(f"Grafana at {base_url} has no dashboards")
    args.out.mkdir(parents=True, exist_ok=True)

    problems = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, args=["--no-sandbox"])
        context = browser.new_context(
            device_scale_factor=args.scale,
            timezone_id=args.timezone,
            color_scheme=args.theme,
        )
        for dashboard in dashboards:
            uid = dashboard["uid"]
            page = context.new_page()
            try:
                problems += capture(page, base_url, uid, args)
            except PlaywrightTimeout as exc:
                problems.append(f"{uid}: {exc.message.splitlines()[0]}")
            finally:
                page.close()
        browser.close()

    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
