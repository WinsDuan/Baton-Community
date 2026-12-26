"""A single paired device's text-only Codex controller. No listener or startup turn."""

from __future__ import annotations

import tempfile
import threading
import time
import secrets
from collections import deque
from contextlib import ExitStack
from pathlib import Path

from baton.codex import CodexInstallationError, CodexSession, MODEL, ProtocolError, WriteNotAdmitted

DECLINE_TIMEOUT_SECONDS = 15


class _SendGuard:
    """Serialize each nonblocking pipe write against local interruption and revocation."""

    def __init__(self, tasks):
        self.tasks = tasks

    def __enter__(self):
        self.tasks._send_lock.acquire()
        if self.tasks._closed or self.tasks._cancel:
            self.tasks._send_lock.release()
            raise WriteNotAdmitted()

    def __exit__(self, *exc):
        self.tasks._send_lock.release()


class RemoteTasks:
    """Create one instance per device lease and discard it when the lease ends."""

    def __init__(self, synthetic_cwd: Path, *, session_factory=CodexSession):
        self._base = Path(synthetic_cwd)
        self._factory = session_factory
        self._cv = threading.Condition()
        self._send_lock = threading.Lock()
        self._done = threading.Event()
        self._worker = None
        self._pending = None
        self._cancel = False
        self._closed = False
        self._faulted = False
        self._history = deque(maxlen=4)
        self._activity = deque(maxlen=16)
        self._approval = None
        self._view = dict(status="idle", answer="", error="", detail="", thread_id=None,
                          turn_id=None, prompt="", revision=0, event_cursor=0,
                          closed=False, outcome_unknown=False, model=MODEL)

    def _update(self, **changes):
        self._view.update(changes)
        self._view["revision"] += 1
        self._view["event_cursor"] += 1
        self._cv.notify_all()

    def state(self):
        with self._cv:
            return {**self._view, "history": [dict(row) for row in self._history],
                    "activity": list(self._activity), "approval": dict(self._approval) if self._approval else None}

    def _public_event(self, thread_id, turn_id, kind, text):
        with self._cv:
            if self._closed or (thread_id, turn_id) != (self._view["thread_id"], self._view["turn_id"]):
                return
            if kind == "message_started":
                self._activity.append("Writing a reply")
            elif kind != "answer":
                return
            self._view["answer"] = text
            # Output alone does not invalidate a pending Start/Stop decision.
            self._view["event_cursor"] += 1

    def _wait_for_decline(self, thread_id, turn_id, kind):
        with self._cv:
            if (self._closed or self._cancel or self._view["status"] != "running" or
                    (thread_id, turn_id) != (self._view["thread_id"], self._view["turn_id"])):
                return
            self._approval = {"id": secrets.token_urlsafe(18), "kind": kind}
            self._activity.append("Approval requested")
            self._update()
            responded = self._cv.wait_for(lambda: self._approval is None or self._cancel or self._closed,
                                          timeout=DECLINE_TIMEOUT_SECONDS)
            if not self._closed and self._approval is not None:
                self._approval = None
                self._activity.append("Request refused after cancellation" if responded else "Request refused on timeout")
                self._update()

    def decline(self, approval_id, *, expected_revision):
        with self._cv:
            self._check_revision(expected_revision)
            if (self._closed or self._approval is None or not isinstance(approval_id, str)
                    or approval_id != self._approval["id"]):
                raise RuntimeError("This approval is no longer pending.")
            self._approval = None
            self._activity.append("Refusal requested")
            self._update()
            return self.state()

    def _check_revision(self, revision):
        if revision is not None and revision != self._view["revision"]:
            raise RuntimeError("The session changed. Check its current status.")

    def start(self, text, *, expected_revision=None):
        if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 32768:
            raise ValueError("Enter a message between 1 and 32768 bytes.")
        with self._cv:
            self._check_revision(expected_revision)
            if self._closed or self._faulted:
                raise RuntimeError("Chat on this device has ended. Pair again.")
            if self._view["status"] in {"starting", "running", "interrupting"}:
                raise RuntimeError("A task is already running.")
            self._pending = text
            self._cancel = False
            if self._view["turn_id"] and self._view["status"] in {"completed", "interrupted", "failed"}:
                self._history.append({k:self._view[k] for k in ("turn_id", "prompt", "answer", "status")})
            self._activity.clear()
            self._update(status="starting", prompt=text, answer="", error="", detail="", turn_id=None,
                         outcome_unknown=False)
            if self._worker is None:
                self._worker = threading.Thread(target=self._run, name="baton-codex", daemon=True)
                self._worker.start()
            return self.state()

    def interrupt(self, *, expected_revision=None):
        with self._send_lock, self._cv:
            self._check_revision(expected_revision)
            if self._closed or self._view["status"] not in {"starting", "running", "interrupting"}:
                raise RuntimeError("There is no running task to stop.")
            self._cancel = True
            self._update(status="interrupting", detail="Checking the final task status")
            return self.state()

    def close(self):
        """Immediately revoke admission and visibility; the owner thread drains the turn."""
        with self._send_lock, self._cv:
            if self._closed:
                return
            self._closed = self._cancel = True
            self._pending = None
            self._history.clear()
            self._activity.clear()
            self._approval = None
            self._update(status="idle", closed=True, thread_id=None, turn_id=None, outcome_unknown=False,
                         prompt="", answer="", error="", detail="Device session closed")
            if self._worker is None:
                self._done.set()

    def wait_closed(self, timeout=None):
        """Wait for the local client to exit; a transport fault can leave the remote state unknown."""
        return self._done.wait(timeout)

    def _admit(self):
        with self._cv:
            if self._closed:
                return False
            if self._cancel:
                self._update(status="idle", detail="Task canceled before it reached the model.")
                return False
            return True

    def _send_guard(self):
        return _SendGuard(self)

    def _finish_turn(self, session, thread_id, turn_id):
        deadline = time.monotonic() + 180
        interrupt_sent = False
        while True:
            outcome = session.poll_turn(thread_id, turn_id)
            if outcome is not None:
                return outcome
            now = time.monotonic()
            if interrupt_sent and now >= deadline:
                raise ProtocolError("interrupt outcome unknown")
            with self._cv:
                cancel = self._cancel or now >= deadline
                if cancel and not self._closed and self._view["status"] != "interrupting":
                    self._update(status="interrupting", detail="Waiting for Codex to confirm the task stopped")
            if cancel and not interrupt_sent:
                session.interrupt(thread_id, turn_id)
                interrupt_sent = True
                deadline = time.monotonic() + 15

    def _run(self):
        session = None
        thread_id = None
        uncertain = False
        try:
            with ExitStack() as scope:
                while True:
                    with self._cv:
                        self._cv.wait_for(lambda: self._closed or self._pending is not None)
                        if self._closed:
                            break
                        prompt, self._pending = self._pending, None
                    if not self._admit():
                        continue
                    if session is None:
                        self._base.mkdir(parents=True, exist_ok=True)
                        cwd = scope.enter_context(tempfile.TemporaryDirectory(dir=self._base, prefix="text-"))
                        session = scope.enter_context(self._factory(Path(cwd)))
                        session.on_public_event = self._public_event
                        session.on_decline_request = self._wait_for_decline
                    if thread_id is None:
                        if not self._admit():
                            continue
                        thread_id = session.start_thread()
                    if not self._admit():
                        continue
                    # From this point until a terminal event, a transport loss is ambiguous.
                    uncertain = True
                    try:
                        turn_id = session.start_turn(thread_id, prompt, send_guard=self._send_guard())
                    except WriteNotAdmitted:
                        uncertain = False
                        self._admit()  # Publish a local withdrawal unless the device was revoked.
                        continue
                    with self._cv:
                        if not self._closed:
                            self._update(status="interrupting" if self._cancel else "running",
                                         thread_id=thread_id, turn_id=turn_id)
                    status, answer = self._finish_turn(session, thread_id, turn_id)
                    uncertain = False
                    if status not in {"completed", "interrupted", "failed"}:
                        raise ProtocolError("unexpected terminal status")
                    with self._cv:
                        if not self._closed:
                            self._update(status=status, answer=answer if status == "completed" else "",
                                         error="Codex reported that the task failed." if status == "failed" else "",
                                         detail="")
        except Exception as exc:
            with self._cv:
                self._faulted = True
                if not self._closed:
                    if uncertain:
                        message = "Connection lost. Check the computer to see whether the task finished."
                    elif isinstance(exc, CodexInstallationError):
                        message = "The Codex version or protocol files on the computer failed verification."
                    else:
                        message = "Codex is unavailable. Check sign-in and the connection on the computer."
                    self._update(status="failed", answer="", error=message, detail="", outcome_unknown=uncertain)
        finally:
            self._done.set()
