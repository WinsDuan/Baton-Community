"""Exercise task admission against a slow real stdin pipe and a synthetic RPC peer."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from baton.codex import CodexSession, PIPE_WRITE_TIMEOUT, file_hash
from baton.remote_tasks import RemoteTasks


PEER = """
import json, pathlib, sys, time
time.sleep(float(sys.argv[1]))
for line in sys.stdin.buffer:
    msg = json.loads(line)
    with pathlib.Path(sys.argv[2]).open("a") as receipt:
        receipt.write(msg["method"] + "\\n")
    if sys.argv[3] == "ack_timeout":
        continue
    print(json.dumps({"id": msg["id"], "result": {"turn": {"id":"turn"}}}), flush=True)
    print(json.dumps({"method":"turn/completed","params":{"threadId":"thread",
                          "turn":{"id":"turn","status":"completed"}}}), flush=True)
"""


def measure(mode):
    delay = 1.4 if mode in ("slow", "ack_timeout") else PIPE_WRITE_TIMEOUT + 3
    blocked = threading.Event()
    real_write = os.write
    bytes_sent = 0
    owners = []

    def observe_write(fd, data):
        nonlocal bytes_sent
        try:
            size = real_write(fd, data)
        except BlockingIOError:
            blocked.set()
            raise
        bytes_sent += size
        return size

    with tempfile.TemporaryDirectory() as folder:
        receipt = Path(folder) / "receipt"

        class PipeSession(CodexSession):
            def __enter__(self):
                self._owner = threading.get_ident()
                self.proc = subprocess.Popen([sys.executable, "-c", PEER, str(delay), str(receipt), mode],
                                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                self._closed = threading.Event()
                self._reader = threading.Thread(target=self._read_stdout, daemon=True)
                self._reader.start()
                owners.append(self)
                return self

            def start_thread(self):
                self._loaded.add("thread")
                return "thread"

            def _request(self, method, params, timeout=35, **options):
                return super()._request(method, params, .3 if mode == "ack_timeout" else timeout, **options)

        tasks = RemoteTasks(Path(folder), session_factory=PipeSession)
        try:
            beginning = time.perf_counter()
            with patch("baton.codex.os.write", new=observe_write):
                # Encoded JSONL is longer than the Windows anonymous pipe buffer.
                tasks.start("\u5408" * 2048)
                if not blocked.wait(2):
                    raise AssertionError("Real OS pipe did not report a full buffer.")
                before = time.perf_counter()
                first = tasks.state()
                state_ms = (time.perf_counter() - before) * 1000
                revoke_ms = None
                if mode == "revoke":
                    before = time.perf_counter()
                    tasks.close()
                    revoke_ms = (time.perf_counter() - before) * 1000
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline:
                    last = tasks.state()
                    if last["status"] in ("failed", "completed") or last["closed"]:
                        break
                    time.sleep(.01)
                if mode != "slow":
                    assert tasks.wait_closed(3), "The failed/revoked owner did not drain."
                    try:
                        tasks.start("do not replay")
                    except RuntimeError:
                        pass
                    else:
                        raise AssertionError("A failed or revoked owner admitted another start.")
            duration = (time.perf_counter() - beginning) * 1000
            parsed = receipt.read_text().splitlines() if receipt.exists() else []
            failures = [event for event in owners[0].audit if event["event"] == "stdio/writeFailed"]
            return {"mode": mode, "peer_delay_s": delay, "state_wait_ms": round(state_ms, 3),
                    "revoke_wait_ms": round(revoke_ms, 3) if revoke_ms is not None else None,
                    "elapsed_ms": round(duration, 2), "wire_bytes": bytes_sent,
                    "peer_parsed_methods": parsed, "first_status": first["status"],
                    "last_status": last["status"], "outcome_unknown": last["outcome_unknown"],
                    "revoked": last["closed"], "write_failures": len(failures)}
        finally:
            tasks.close()
            assert tasks.wait_closed(6)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    result = {"utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
              "python": platform.python_version(), "model": None, "write_timeout_s": PIPE_WRITE_TIMEOUT,
              "base": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
              "source_sha256": {name: file_hash(root / name) for name in
                                ("scripts/task_pipe_probe.py", "baton/codex.py", "baton/remote_tasks.py")}}
    options.output.parent.mkdir(parents=True, exist_ok=True)
    with options.output.open("x", encoding="utf-8") as file:
        result["runs"] = [measure(mode) for mode in ("slow", "revoke", "timeout", "ack_timeout")]
        json.dump(result, file, indent=2)
        file.write("\n")
