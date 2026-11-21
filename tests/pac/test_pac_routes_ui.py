"""The Routes panel in a real browser (headless Chromium via Playwright) against the real API
and static files, with a fake router that applies commands with the real policy.

Skipped, not passed, where Playwright or its browser is not installed:
    pip install playwright && playwright install chromium
Set PAC_UI_SCREENSHOTS=<dir> to also write the delivery screenshots.
"""

import os
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("fastapi")
sync_api = pytest.importorskip("playwright.sync_api")
uvicorn = pytest.importorskip("uvicorn")

from test_pac_control_api import ARGON, ROUTES, TOKENS, FakeGateway, auth_config  # noqa: E402

from pac import control_api as api  # noqa: E402
from pac import route_control as rc  # noqa: E402
from pac import router  # noqa: E402

SHOTS = os.environ.get("PAC_UI_SCREENSHOTS")
CLAUDE = "claude/a/standard"


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # browser binary not installed
            pytest.skip(f"Chromium unavailable: {exc}")
        yield b
        b.close()


@pytest.fixture()
def server():
    gw = FakeGateway()
    cfg = auth_config()
    cfg.secure_cookies = False          # plain http on loopback in the test only
    app = api.create_app(ROUTES, gw, api.Auth(cfg))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", gw
    srv.should_exit = True
    thread.join(5)


def open_panel(browser, base, role="operator", tz="Europe/Berlin", **ctx):
    context = browser.new_context(timezone_id=tz, viewport={"width": 1500, "height": 900}, **ctx)
    page = context.new_page()
    page.on("dialog", lambda d: (_ for _ in ()).throw(AssertionError(f"unexpected JS dialog: {d.message}")))
    page.goto(f"{base}/routes")
    page.fill("#token", TOKENS[role])
    page.click("#sign-in-form button[type=submit]")
    page.wait_for_selector("#rows tr")
    return page


def row(page, route):
    return page.locator(f'#rows tr[data-route="{route}"]')


def shot(page, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(SHOTS) / f"{name}.png"), full_page=True)


def test_sign_in_then_every_configured_route_is_listed_including_unused(browser, server):
    base, gw = server
    ctx = browser.new_context()
    page = ctx.new_page()
    page.goto(f"{base}/routes")
    assert page.locator("#sign-in").is_visible() and not page.locator("#panel").is_visible()
    shot(page, "01-sign-in")
    page.fill("#token", "wrong-token")
    page.click("#sign-in-form button[type=submit]")
    assert "not recognised" in page.locator("#sign-in-error").inner_text()
    page = open_panel(browser, base)
    assert page.locator("#rows tr").count() == len(ROUTES.pools)
    first = row(page, ARGON)
    assert "gemini-4-argon-medium" in first.inner_text() and "concurrency 3" in first.inner_text()
    # configured available is not provider verified
    assert "Available" in first.inner_text() and "Unknown (not verified)" in first.inner_text()
    assert "Configured available is not provider verified" in page.locator(".legend").inner_text()
    shot(page, "02-overview")


def test_reader_sees_everything_and_can_change_nothing(browser, server):
    base, gw = server
    page = open_panel(browser, base, role="reader")
    buttons = row(page, ARGON).locator("button")
    assert buttons.count() == 3 and all(buttons.nth(i).is_disabled() for i in range(3))
    assert "read-only" in row(page, ARGON).inner_text()


def test_pause_with_a_hostile_reason_shows_as_text_and_is_confirmed_from_the_server(browser, server):
    base, gw = server
    page = open_panel(browser, base)
    page.locator(f'button[data-route="{ARGON}"][data-mode="paused"]').click()
    assert page.locator("#dialog").is_visible() and page.locator("#cooldown-fields").is_hidden()
    page.fill("#reason", '<img src=x onerror="window.pwned=1"><b>login rotation</b>')
    shot(page, "03-pause-dialog")
    page.click("#dialog-submit")
    page.wait_for_selector("#flash.ok")
    assert "acknowledged as revision 1" in page.locator("#flash").inner_text()
    cell = row(page, ARGON)
    assert "Paused" in cell.inner_text() and "Blocked" in cell.inner_text() and "until resumed" in cell.inner_text()
    assert "<b>login rotation</b>" in cell.inner_text()                 # the markup is visible text
    assert cell.locator("b", has_text="login rotation").count() == 0     # and was never parsed as markup
    assert page.evaluate("window.pwned") is None and page.locator("img").count() == 0
    assert gw.state.controls[ARGON].mode == "paused" and gw.state.controls[ARGON].changed_by == "oscar"
    assert "oscar" in cell.inner_text()
    shot(page, "04-paused")


def test_five_hour_cooldown_preset_shows_local_time_countdown_and_stores_utc(browser, server):
    base, gw = server
    page = open_panel(browser, base, tz="America/New_York")
    page.locator(f'button[data-route="{CLAUDE}"][data-mode="cooldown"]').click()
    assert page.locator('input[name="preset"]:checked').get_attribute("value") == "18000"     # 5 hours is the default
    labels = page.locator(".presets label").all_inner_texts()
    assert any("5 hours" in t for t in labels) and any("Custom duration" in t for t in labels)
    assert "Ends" in page.locator("#preview").inner_text()
    shot(page, "05-cooldown-dialog")
    page.fill("#reason", "weekly limit, waiting for reset")
    page.click("#dialog-submit")
    page.wait_for_selector("#flash.ok")
    cell = row(page, CLAUDE)
    assert "Cooldown" in cell.inner_text()
    assert "4h 59m" in cell.inner_text() or "5h 00m" in cell.inner_text()    # the countdown
    shown = cell.locator("td").nth(4).locator("time")
    assert shown.inner_text().endswith(("EST", "EDT")), shown.inner_text()      # the user's timezone
    assert shown.get_attribute("title").startswith("UTC ") and shown.get_attribute("title").endswith("Z")
    stored = gw.state.controls[CLAUDE]
    assert stored.until.endswith("+00:00")                                      # UTC in the API
    left = datetime.fromisoformat(stored.until) - datetime.now(timezone.utc)
    assert timedelta(hours=4, minutes=58) < left <= timedelta(hours=5)
    shot(page, "06-cooldown-active")


def test_custom_duration_and_until_time_are_sent_as_valid_commands(browser, server):
    base, gw = server
    page = open_panel(browser, base)
    page.locator(f'button[data-route="{ARGON}"][data-mode="cooldown"]').click()
    page.check('input[value="duration"]')
    page.fill("#dur-n", "90")
    page.select_option("#dur-u", "60")                 # minutes
    page.click("#dialog-submit")
    page.wait_for_selector("#flash.ok")
    left = datetime.fromisoformat(gw.state.controls[ARGON].until) - datetime.now(timezone.utc)
    assert timedelta(minutes=88) < left <= timedelta(minutes=90)
    page.locator(f'button[data-route="{ARGON}"][data-mode="cooldown"]').click()
    page.check('input[value="until"]')
    page.click("#dialog-submit")                       # no time chosen
    assert "Choose a date and time" in page.locator("#dialog-error").inner_text()
    # three hours from now as the browser's own local wall-clock time (its timezone is not the host's)
    soon = page.evaluate("new Date(Date.now() + 3 * 3600e3 - new Date().getTimezoneOffset() * 60e3)"
                         ".toISOString().slice(0, 16)")
    page.fill("#until", soon)
    page.click("#dialog-submit")
    page.wait_for_timeout(1500)
    assert page.locator("#flash.ok").is_visible(), page.locator("#dialog-error").inner_text()
    assert gw.state.controls[ARGON].revision == 2


def test_resume_removes_only_the_operator_restriction(browser, server):
    base, gw = server
    now = datetime.now(timezone.utc)
    router.apply_report(gw.state, ARGON, "quota", 7200, "usage limit, resets in 2 hours", None, now)
    page = open_panel(browser, base)
    page.locator(f'button[data-route="{ARGON}"][data-mode="paused"]').click()
    page.click("#dialog-submit")
    page.wait_for_selector("#flash.ok")
    page.locator(f'button[data-route="{ARGON}"][data-mode="available"]').click()
    page.click("#dialog-submit")
    page.locator("#flash.ok", has_text="resumed").wait_for()
    cell = row(page, ARGON)
    assert "Available" in cell.inner_text()                      # operator setting: resumed
    assert "Cooling" in cell.inner_text() and "Blocked" in cell.inner_text()   # provider still blocks
    assert "provider cooldown until" in cell.inner_text()
    shot(page, "07-resumed-provider-still-cooling")


def test_a_concurrent_edit_is_reported_as_a_conflict_and_the_panel_refreshes(browser, server):
    base, gw = server
    page = open_panel(browser, base)
    page.locator(f'button[data-route="{ARGON}"][data-mode="paused"]').click()   # dialog opened at revision 0
    rc.apply_command(gw.state, rc.RouteCommand("cmd-other-0001", ARGON, "cooldown", 0, "someone-else",
                                               duration_seconds=3600), datetime.now(timezone.utc))
    page.click("#dialog-submit")
    page.wait_for_selector("#flash.conflict")
    assert "someone else" in page.locator("#flash").inner_text() and "revision 1" in page.locator("#flash").inner_text()
    assert "someone-else" in row(page, ARGON).inner_text()                     # refreshed, nothing overwritten
    assert gw.state.controls[ARGON].mode == "cooldown"
    shot(page, "08-conflict")


def test_rejected_input_keeps_the_dialog_open_with_the_server_message(browser, server):
    base, gw = server
    page = open_panel(browser, base)
    page.locator(f'button[data-route="{ARGON}"][data-mode="cooldown"]').click()
    page.check('input[value="duration"]')
    page.fill("#dur-n", "40")
    page.select_option("#dur-u", "86400")             # 40 days: over the 30-day limit
    page.click("#dialog-submit")
    page.wait_for_selector("#dialog-error:not([hidden])")
    assert "Rejected" in page.locator("#dialog-error").inner_text() and page.locator("#dialog").is_visible()
    assert ARGON not in gw.state.controls


def test_router_unavailable_disables_controls_and_says_so(browser, server):
    base, gw = server
    page = open_panel(browser, base)
    gw.down = True
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    page.reload()                                       # a fresh load while the router is down
    page.fill("#token", TOKENS["operator"])
    page.click("#sign-in-form button[type=submit]")
    page.wait_for_selector("#banner.unavailable")
    assert "Router unavailable" in page.locator("#banner").inner_text()
    shot(page, "09-unavailable")
    gw.down = False


def test_data_that_stops_refreshing_is_labelled_stale_and_controls_lock(browser, server):
    base, gw = server
    context = browser.new_context(viewport={"width": 1500, "height": 900})
    page = context.new_page()
    page.clock.install()
    page.goto(f"{base}/routes")
    page.fill("#token", TOKENS["operator"])
    page.click("#sign-in-form button[type=submit]")
    page.wait_for_selector("#rows tr")
    assert page.locator("#banner").is_hidden()
    page.route("**/v1/routes", lambda r: None)         # requests hang: nothing refreshes
    page.clock.run_for(70_000)
    page.wait_for_selector("#banner.stale")
    assert "stale" in page.locator("#banner").inner_text()
    assert row(page, ARGON).locator("button").first.is_disabled()
    shot(page, "10-stale")


def test_worker_observations_and_unknown_attempt_counts_are_labelled(browser, server):
    base, gw = server
    gw.worker_info = {ARGON: {"available": True, "observed_at": (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()},
                      CLAUDE: {"available": True, "observed_at": datetime.now(timezone.utc).isoformat()},
                      "codex/a/default": {"available": False, "observed_at": None}}
    page = open_panel(browser, base)
    assert "Stale observation" in row(page, ARGON).inner_text()
    assert "Worker up" in row(page, CLAUDE).inner_text()
    assert "No worker polling" in row(page, "codex/a/default").inner_text()
    assert "active attempts: unknown" in row(page, CLAUDE).inner_text()
    assert "Unknown" in row(page, "claude/a/fable").inner_text()       # never observed


def test_keyboard_operation_and_focus_return(browser, server):
    base, gw = server
    page = open_panel(browser, base)
    opener = page.locator(f'button[data-route="{ARGON}"][data-mode="paused"]')
    assert opener.get_attribute("aria-label") == f"Pause {ARGON}"
    assert page.locator("table caption").count() == 1 and page.locator("th[scope=col]").count() == 8
    opener.focus()
    page.keyboard.press("Enter")
    assert page.locator("#dialog[open]").count() == 1
    assert page.evaluate("document.activeElement.id") == "reason"          # focus moves into the dialog
    page.keyboard.press("Escape")
    assert page.locator("#dialog[open]").count() == 0
    assert page.evaluate("document.activeElement.dataset.route") == ARGON   # and returns to the opener
    # cooldown: the radio group is reachable and operable by arrow keys
    page.locator(f'button[data-route="{ARGON}"][data-mode="cooldown"]').focus()
    page.keyboard.press("Enter")
    assert page.evaluate("document.activeElement.name") == "preset"
    page.keyboard.press("ArrowLeft")
    assert page.locator('input[name="preset"]:checked').get_attribute("value") == "7200"
    page.keyboard.press("Escape")
