"""Pinned HTTPS + real touch viewer, with an in-memory monitor and zero native input."""

import argparse
import base64
import hashlib
import io
import json
import platform
import subprocess
import time
from pathlib import Path

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from baton.remote_gateway import RemoteGateway
from scripts.remote_browser_smoke import browser_spki
from tests.test_remote_gateway import TaskFixture


class MonitorFixture:
    def __init__(self):
        image = Image.new("RGB", (960, 600), "#a8b7c6")
        output = io.BytesIO()
        image.save(output, "JPEG", quality=75)
        self.image = base64.b64encode(output.getvalue()).decode("ascii")
        self.n = 0
        self.allow_control = True
        self.unavailable = False
        self.clicks = []
        self.typed = []

    def frame(self):
        if self.unavailable:
            raise RuntimeError("Simulated locked desktop")
        self.n += 1
        return {"frame_id": str(self.n), "width": 960, "height": 600,
                "mime": "image/jpeg", "image": self.image}

    def click(self, frame_id, x, y):
        self.clicks.append((x, y))
        return {"editable": x > 400}

    def type_text(self, frame_id, value):
        self.typed.append(value)


def eventually(page, predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        page.wait_for_timeout(40)
    assert predicate()


def pair(page, gateway):
    page.locator("#code").fill(gateway.invite())
    page.locator("#connect").click()


def tap(page, x, y):
    # A host-side click can precede its browser acknowledgment and the next frame.
    # Wait for that frame before pressing once. Never retry a possibly delivered tap.
    page.wait_for_function("() => !busy && fresh(frame) && image?.isConnected", timeout=5000)
    # Image nodes change on each decode. Read the live geometry within one browser task.
    r = page.evaluate("() => document.querySelector('#screen :is(img,canvas)').getBoundingClientRect().toJSON()")
    assert r["width"] > 0 and r["height"] > 0, r
    page.touchscreen.tap(r["x"] + x * r["width"], r["y"] + y * r["height"])


def exercise_patches(page, target, gateway, checks):
    # The fixture sends one dark square, then no changes. An accepted tap
    # must refer to a refreshed ID while the pixels stay on the canvas.
    patch = io.BytesIO()
    Image.new("RGB", (64, 64), "black").save(patch, "JPEG")
    observations = []

    def frame_jpeg(*, quality=75, max_edge=None, base_id=None):
        full = target.frame()
        data = {**full, "image": base64.b64decode(full["image"])}
        if base_id:
            redraw = not observations or observations[-1][0] is None
            data.update(base_id=base_id, image=patch.getvalue() if redraw else b"",
                        rect=[64, 64, 64, 64] if redraw else [0, 0, 0, 0])
        observations.append((base_id, max_edge, quality))
        return data

    gateway.revoke()
    expect(page.locator("#pair")).to_be_visible()
    target.frame_jpeg = frame_jpeg
    pair(page, gateway)
    expect(page.locator("#screen canvas")).to_be_visible()
    eventually(page, lambda: len(observations) >= 8)
    assert page.evaluate("""() => {
        const pixels = document.querySelector('#screen canvas').getContext('2d');
        return pixels.getImageData(90,90,1,1).data[0] < 10 && pixels.getImageData(20,20,1,1).data[0] > 130;
    }""")
    before = len(target.clicks)
    tap(page, .5, .5)
    eventually(page, lambda: len(target.clicks) == before + 1)
    assert abs(target.clicks[-1][0] - 480) <= 2 and abs(target.clicks[-1][1] - 300) <= 2
    checks.append("patch preserves background and zero-byte refresh keeps tap coordinates valid")
    page.locator("#quality").select_option("smooth")
    eventually(page, lambda: observations[-1][1:] == (960, 55))
    page.locator("#quality").select_option("detail")
    eventually(page, lambda: observations[-1] == (None, None, 75))
    expect(page.locator("#screen img")).to_be_visible()
    checks.append("manual smooth and detail switches update the requested frame format")
    page.locator("#quality").select_option("auto")
    expect(page.locator("#screen canvas")).to_be_visible()
    page.locator("#screen canvas").dispatch_event("contextlost")
    expect(page.locator("#screen img")).to_be_visible()
    expect(page.locator("#screen canvas")).to_have_count(0)
    checks.append("lost drawing context discards the reference and refreshes full pixels")
    gateway.revoke()
    expect(page.locator("#pair")).to_be_visible()
    expect(page.locator("#screen :is(img,canvas)")).to_have_count(0)
    expect(page.locator("#quality")).to_be_hidden()
    checks.append("revoked sessions clear both representations and the quality control")


def run(*, sample_output=None):
    target = MonitorFixture()
    page_file = Path(__file__).resolve().parents[1] / "web" / "display.html"
    checks = []
    with RemoteGateway("127.0.0.1", 0, target, None, page_file) as gateway, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="msedge", headless=True, chromium_sandbox=True,
            args=["--ignore-certificate-errors-spki-list=" + browser_spki(gateway)])
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(gateway.url)
            expect(page.locator("#pair")).to_be_visible()
            expect(page.locator("#screen img")).to_have_count(0)
            checks.append("unpaired hides pixels")
            pair(page, gateway)
            expect(page.locator("#state")).to_have_text("Live")
            expect(page.locator("#chat-toggle")).to_be_hidden()
            page.touchscreen.tap(120, 135)
            page.wait_for_timeout(200)
            assert not target.clicks
            checks.append("portrait letterbox ignores touches")
            tap(page, .25, .5)
            eventually(page, lambda: len(target.clicks) == 1)
            assert abs(target.clicks[-1][0] - 240) <= 2 and abs(target.clicks[-1][1] - 300) <= 2
            expect(page.locator("#keyboard")).to_be_disabled()
            checks.append("portrait maps to source pixels")
            page.set_viewport_size({"width": 844, "height": 390})
            tap(page, .75, .4)
            eventually(page, lambda: len(target.clicks) == 2)
            assert abs(target.clicks[-1][0] - 720) <= 2 and abs(target.clicks[-1][1] - 240) <= 2
            checks.append("landscape maps to source pixels")
            page.locator("#keyboard").click()
            field = page.locator("#typing")
            field.dispatch_event("compositionstart")
            field.fill("ni")
            page.wait_for_timeout(250)
            assert not target.typed
            field.fill("你")
            field.dispatch_event("compositionend")
            eventually(page, lambda: target.typed == ["你"])
            field.fill("你好")
            eventually(page, lambda: target.typed == ["你", "好"])
            checks.append("IME commits and ordered incremental text")
            field.fill("你")
            expect(page.locator("#note")).to_contain_text("Only new text")
            assert target.typed == ["你", "好"]
            checks.append("unsupported deletion stays local")
            page.locator("#done").click()
            expect(page.locator("#editor")).to_be_hidden()
            page.wait_for_function("() => !busy && fresh(frame)", timeout=5000)
            cdp = page.context.new_cdp_session(page)
            r = page.evaluate("() => document.querySelector('#screen img').getBoundingClientRect().toJSON()")
            contact = {"x": r["x"] + r["width"] / 2, "y": r["y"] + r["height"] / 2}
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [contact]})
            page.wait_for_timeout(3200)
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            page.wait_for_timeout(180)
            assert len(target.clicks) == 2
            checks.append("held tap cannot use an expired frame")
            target.unavailable = True
            expect(page.locator("#screen img")).to_have_count(0)
            expect(page.locator("#typing")).to_be_hidden()
            expect(page.locator("#keyboard")).to_be_disabled()
            checks.append("unavailable source clears pixels and input")
            target.unavailable = False
            expect(page.locator("#state")).to_have_text("Live")
            gateway.revoke()
            expect(page.locator("#pair")).to_be_visible()
            expect(page.locator("#screen img")).to_have_count(0)
            checks.append("revocation discards the frame")
            target.allow_control = False
            pair(page, gateway)
            expect(page.locator("#state")).to_have_text("View only")
            tap(page, .75, .4)
            page.wait_for_timeout(200)
            assert len(target.clicks) == 2
            expect(page.locator("#keyboard")).to_be_hidden()
            checks.append("read-only sessions display without input")
            page.locator("#disconnect").click()
            expect(page.locator("#pair")).to_be_visible()
            checks.append("disconnect closes session")
            target.allow_control = True
            pair(page, gateway)
            expect(page.locator("#state")).to_have_text("Live")

            # The real gateway receives the action. The fixture drops its acknowledgement locally.
            page.evaluate("""() => {
                const original = window.fetch.bind(window);
                window.fetch = async (...args) => {
                    const response = await original(...args);
                    if (args[0] === '/api/action') throw new TypeError('Simulated loss');
                    return response;
                };
            }""")
            tap(page, .75, .4)
            expect(page.locator("#pair-msg")).to_contain_text("Action unconfirmed")
            page.wait_for_timeout(350)
            assert len(target.clicks) == 3
            checks.append("ack loss halts without replay")
            page.reload()
            expect(page.locator("#state")).to_have_text("Live")
            gateway.revoke()
            expect(page.locator("#pair")).to_be_visible()
            gateway.tasks = TaskFixture()
            pair(page, gateway)
            expect(page.locator("#chat-toggle")).to_be_visible()
            page.locator("#chat-toggle").click()
            layout = page.evaluate("""() => {
                const chat = document.querySelector('#chat').getBoundingClientRect();
                const screen = document.querySelector('#screen').getBoundingClientRect();
                return chat.right <= screen.left && chat.width > 0 && screen.width > 400;
            }""")
            assert layout
            checks.append("landscape chat sits to the left of the live screen")
            page.locator("#prompt").fill("Synthetic chat check")
            page.locator("#send").click()
            expect(page.locator("#chat-state")).to_have_text("running")
            page.locator("#stop").click()
            expect(page.locator("#chat-state")).to_have_text("interrupted")
            page.locator("#chat-toggle").click()
            expect(page.locator("#chat")).to_be_hidden()
            checks.append("optional chat opens, starts a fixture task, interrupts and closes")
            expect(page.locator("#measure")).to_be_hidden()
            page.evaluate("location.hash = 'measure'")
            page.locator("#measure-start").click()
            expect(page.locator("#measure-save")).to_be_visible(timeout=18000)
            with page.expect_download() as saved:
                page.locator("#measure-save").click()
            sample = json.loads(Path(saved.value.path()).read_text("utf-8"))
            assert set(sample) == {"method", "utc", "elapsed_ms", "fps", "frames"}
            assert sample["elapsed_ms"] >= 9900 and sample["fps"] > 0
            assert abs(sample["fps"] * sample["elapsed_ms"] / 1000 - len(sample["frames"])) < .00001
            for row in sample["frames"]:
                assert set(row) == {"at_ms", "request_to_raf_ms", "bytes", "width", "height"}
                assert 0 < row["request_to_raf_ms"] <= row["at_ms"] <= sample["elapsed_ms"]
                assert (row["width"], row["height"]) == (960, 600) and row["bytes"] > 0
            if sample_output is not None:
                root = page_file.parents[1]
                files = ("web/display.html", "baton/remote_gateway.py", "scripts/display_browser_smoke.py")
                record = {"sample": sample, "source": "loopback HTTPS, static synthetic image, emulated touch",
                          "model": None, "browser": browser.version, "os": platform.platform(),
                          "python": platform.python_version(), "viewport": page.viewport_size,
                          "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root,
                                                            text=True).strip(),
                          "sha256": {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                                     for name in files}}
                with sample_output.open("x", encoding="utf-8") as output:
                    json.dump(record, output, indent=2)
                    output.write("\n")
            page.evaluate("location.hash = ''")
            expect(page.locator("#measure")).to_be_hidden()
            assert page.locator("#measure-save").get_attribute("href") is None
            checks.append("opt-in 10s frame sample downloads only timings, sizes and counts")
            exercise_patches(page, target, gateway, checks)
            assert not errors, errors
            checks.append("no browser exceptions")
        finally:
            browser.close()
    return {"gateway": "real pinned loopback HTTPS", "input": "emulated Edge touchscreen",
            "source": "synthetic in-memory monitor", "native_input": 0, "physical_phones": 0,
            "passed": len(checks), "checks": checks}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="new JSON result file")
    parser.add_argument("--sample-output", type=Path, help="new JSON file for raw synthetic viewer timings")
    args = parser.parse_args()
    result = json.dumps(run(sample_output=args.sample_output), ensure_ascii=False, indent=2)
    if args.output:
        with args.output.open("x", encoding="utf-8") as out:
            out.write(result + "\n")
    print(result)
