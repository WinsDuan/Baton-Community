"""Exercise a shared task through Edge, real HTTPS and a pinned, read-only model turn."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
from pathlib import Path
import platform
import subprocess
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

from baton.codex import MODEL, SCHEMA_DIR, file_hash
from baton.remote_gateway import RemoteGateway
from scripts.display_browser_smoke import MonitorFixture, pair
from scripts.remote_browser_smoke import browser_spki
from scripts.remote_host import TaskSlot


ROOT = Path(__file__).resolve().parents[1]
PROMPT = ("List the integers 1 through 80 on separate lines. After each number write the same "
          "two words blue sky. No heading or explanation.")


def run(output):
    output.mkdir(parents=True, exist_ok=False)
    pin = json.loads((SCHEMA_DIR / "pin.json").read_text("utf-8"))
    files = ("baton/codex.py", "baton/remote_tasks.py", "baton/remote_gateway.py",
             "scripts/remote_host.py", "scripts/task_viewer_smoke.py", "web/display.html")
    result = {"utc": datetime.now(timezone.utc).isoformat(), "cli": pin["version"], "model": MODEL,
              "runtime": platform.platform(), "python": platform.python_version(), "effort": "low",
              "base": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
              "sources": {f: file_hash(ROOT / f) for f in files}, "private_screen_reads": 0}
    started = time.monotonic()
    rows = []
    def record(event, **metadata):
        rows.append({"ms": round((time.monotonic() - started) * 1000, 2), "event": event, **metadata})

    try:
        with ExitStack() as stack:
            directory = stack.enter_context(tempfile.TemporaryDirectory())
            slot = TaskSlot(Path(directory))
            stack.callback(slot.close)
            target = MonitorFixture()
            target.unavailable = True  # Intentional. All media requests fail, including during Stop.
            gateway = stack.enter_context(RemoteGateway("127.0.0.1", 0, target, slot, ROOT / "web/display.html",
                                                         on_session_end=slot.reset))
            playwright = stack.enter_context(sync_playwright())
            browser = playwright.chromium.launch(channel="msedge", headless=True, chromium_sandbox=True,
                args=["--ignore-certificate-errors-spki-list=" + browser_spki(gateway),
                      "--disable-background-networking", "--disable-component-update"])
            stack.callback(browser.close)
            result["browser"] = browser.version
            context = browser.new_context(viewport={"width": 1024, "height": 768}, is_mobile=True, has_touch=True,
                                          service_workers="block", accept_downloads=False)
            page = context.new_page()
            page.set_default_timeout(30000)
            controls = []
            def observe(req):
                if req.url == gateway.url + "/api/task/action" and req.method == "POST":
                    controls.append(req.post_data_json["kind"])
            page.on("request", observe)
            page.goto(gateway.url)
            pair(page, gateway)
            toggle = page.locator("#chat-toggle")
            toggle.click()
            page.locator("#prompt").fill(PROMPT)
            page.locator("#send").click()
            page.wait_for_function("() => document.querySelector('#chat-state').textContent==='running' && "
                                   "document.querySelector('#answer').textContent.length > 0", timeout=90000)
            view = slot.state()
            identity = view["thread_id"], view["turn_id"]
            assert all(identity)
            record("partial_visible_while_running", length=len(page.locator("#answer").inner_text()))
            context.set_offline(True)
            expect(page.locator("#chat-state")).to_contain_text("Connection lost", timeout=8000)
            record("network_offline_visible")
            context.set_offline(False)
            page.reload()
            toggle.click()
            expect(page.locator("#answer")).not_to_be_empty(timeout=10000)
            view = slot.state()
            assert identity == (view["thread_id"], view["turn_id"])
            record("same_cookie_and_turn_after_reload", length=len(page.locator("#answer").inner_text()))
            expect(page.locator("#chat-state")).to_have_text("completed", timeout=90000)
            record("completed_visible", length=len(page.locator("#answer").inner_text()))
            page.locator("#prompt").fill("Write a 1600-word essay about the phases of the Moon.")
            page.locator("#send").click()
            expect(page.locator("#chat-state")).to_have_text("running", timeout=30000)
            expect(page.locator("#chat-history")).to_be_visible()
            followup = slot.state()
            assert followup["thread_id"] == identity[0] and followup["turn_id"] != identity[1]
            page.locator("#stop").click()
            expect(page.locator("#chat-state")).to_have_text("interrupted", timeout=30000)
            record("same_thread_followup_interrupted_during_media_outage")
            assert controls == ["task_start", "task_start", "task_interrupt"]
            page.locator("#disconnect").click()
            expect(page.locator("#pair")).to_be_visible()
            other = browser.new_context()
            new_page = other.new_page()
            new_page.goto(gateway.url)
            pair(new_page, gateway)
            new_page.locator("#chat-toggle").click()
            expect(new_page.locator("#chat-state")).to_have_text("idle")
            expect(new_page.locator("#answer")).to_be_empty()
            assert not slot.state()["history"] and not slot.state()["thread_id"]
            record("fresh_pair_has_no_old_task")
            result.update(passed=True, task_requests=controls, media="synthetic source unavailable throughout",
                          physical_devices=0)
    except Exception as exc:
        # Browser exceptions can carry pairing credentials. Persist only the result class.
        result.update(passed=False, failure=type(exc).__name__)
        raise RuntimeError("Task viewer check failed. See redacted events.") from None
    finally:
        (output / "events.jsonl").write_text("".join(json.dumps(row)+"\n" for row in rows), encoding="utf-8")
        (output / "result.json").write_text(json.dumps(result, indent=2)+"\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--live", action="store_true", required=True,
                        help="send two synthetic requests via the signed-in Codex account")
    run(parser.parse_args().output)
