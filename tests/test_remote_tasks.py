"""Controller tests use a local protocol fixture; the real App Server smoke is separate."""

import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

from baton.codex import CodexSession, ProtocolError
from baton.remote_tasks import RemoteTasks


class ControlledSession:
    def __init__(self):
        self.threads = set()
        self.turns = []
        self.interrupts = []
        self.events = queue.Queue()
        self.opening = threading.Event()
        self.allow_open = threading.Event()
        self.allow_open.set()
        self.interrupt_seen = threading.Event()
        self.closed = threading.Event()
        self.lost_ack = False
        self.ready_to_send = threading.Event()
        self.allow_send = threading.Event()
        self.allow_send.set()

    def __enter__(self):
        self.threads.add(threading.get_ident())
        self.opening.set()
        if not self.allow_open.wait(5):
            raise TimeoutError()
        return self

    def __exit__(self, *exc):
        self.closed.set()

    def start_thread(self):
        self.threads.add(threading.get_ident())
        return "ephemeral-test-thread"

    def start_turn(self, thread, prompt, *, send_guard):
        self.threads.add(threading.get_ident())
        self.ready_to_send.set()
        if not self.allow_send.wait(5):
            raise TimeoutError()
        with send_guard:
            self.turns.append((thread, prompt))
        if self.lost_ack:
            raise ProtocolError("unknown outcome")
        return f"turn-{len(self.turns)}"

    def poll_turn(self, thread, turn):
        self.threads.add(threading.get_ident())
        try:
            return self.events.get(timeout=0.01)
        except queue.Empty:
            return None

    def interrupt(self, thread, turn):
        self.threads.add(threading.get_ident())
        self.interrupts.append((thread, turn))
        self.interrupt_seen.set()


class RemoteTaskTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.client = ControlledSession()
        self.cwds = []

        def factory(cwd):
            self.cwds.append(cwd)
            return self.client
        self.tasks = RemoteTasks(self.root, session_factory=factory)
        self.addCleanup(self.clean)

    def clean(self):
        self.client.allow_open.set()
        self.client.allow_send.set()
        self.client.events.put(("interrupted", ""))
        self.tasks.close()
        self.assertTrue(self.tasks.wait_closed(5))

    def test_stale_chat_controls_do_not_start_or_interrupt_another_turn(self):
        self.client.allow_open.clear()
        revision = self.tasks.state()["revision"]
        pending = self.tasks.start("first", expected_revision=revision)
        with self.assertRaises(RuntimeError):
            self.tasks.interrupt(expected_revision=revision)
        self.assertEqual(self.tasks.state()["status"], "starting")
        self.tasks.interrupt(expected_revision=pending["revision"])
        with self.assertRaises(RuntimeError):
            self.tasks.start("replayed", expected_revision=revision)
        self.assertEqual(self.client.turns, [])

    def wait(self, status):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            view = self.tasks.state()
            if view["status"] == status:
                return view
            time.sleep(0.005)
        self.fail(f"{status} missing; got {self.tasks.state()}")

    def test_opening_and_polling_never_start_a_model(self):
        view = self.tasks.state()
        view["status"] = "changed"
        self.assertEqual(self.tasks.state()["status"], "idle")
        self.assertEqual(self.cwds, [])
        for invalid in (None, "  ", "汉" * 11000):
            with self.assertRaises(ValueError):
                self.tasks.start(invalid)
        self.assertEqual(self.cwds, [])

    def test_followup_uses_same_thread_and_one_owner(self):
        self.assertEqual(self.tasks.start("first")["status"], "starting")
        self.wait("running")
        self.assertNotEqual(self.cwds[0], self.root)
        self.assertEqual(list(self.cwds[0].iterdir()), [])
        with self.assertRaises(RuntimeError):
            self.tasks.start("duplicate")
        self.client.events.put(("completed", "one"))
        first = self.wait("completed")
        self.tasks.start("follow up")
        self.wait("running")
        self.client.events.put(("completed", "two"))
        second = self.wait("completed")
        self.assertEqual(second["thread_id"], first["thread_id"])
        self.assertNotEqual(second["turn_id"], first["turn_id"])
        self.assertEqual(second["answer"], "two")
        self.assertEqual(len(self.client.threads), 1)
        self.assertNotIn(threading.get_ident(), self.client.threads)

    def test_interrupt_is_not_terminal_until_server_confirms(self):
        self.tasks.start("slow")
        active = self.wait("running")
        self.assertEqual(self.tasks.interrupt()["status"], "interrupting")
        self.assertTrue(self.client.interrupt_seen.wait(3))
        self.assertEqual(self.tasks.interrupt()["status"], "interrupting")
        self.assertEqual(self.client.interrupts, [(active["thread_id"], active["turn_id"])])
        self.client.events.put(("completed", "finished during cancellation"))
        self.assertEqual(self.wait("completed")["answer"], "finished during cancellation")

    def test_revocation_clears_state_and_drains_without_lending_old_thread(self):
        self.tasks.start("private to this lease")
        self.wait("running")
        self.tasks.close()
        self.assertTrue(self.tasks.state()["closed"])
        self.assertIsNone(self.tasks.state()["thread_id"])
        self.assertEqual(self.tasks.state()["answer"], "")
        with self.assertRaises(RuntimeError):
            self.tasks.start("after revoke")
        self.assertTrue(self.client.interrupt_seen.wait(3))
        self.client.events.put(("interrupted", ""))
        self.assertTrue(self.tasks.wait_closed(3))
        self.assertTrue(self.client.closed.is_set())
        self.assertFalse(self.cwds[0].exists())

    def test_pre_dispatch_cancellation_does_not_claim_remote_terminal(self):
        self.client.allow_open.clear()
        self.tasks.start("cancel me during handshake")
        self.assertTrue(self.client.opening.wait(3))
        self.tasks.interrupt()
        self.client.allow_open.set()
        self.assertIsNone(self.wait("idle")["turn_id"])
        self.assertEqual(self.client.turns, [])
        self.assertEqual(self.client.interrupts, [])

    def test_lost_start_receipt_closes_admission_without_replay(self):
        self.client.lost_ack = True
        self.tasks.start("send only once")
        self.assertTrue(self.wait("failed")["outcome_unknown"])
        self.assertTrue(self.tasks.wait_closed(3))
        with self.assertRaises(RuntimeError):
            self.tasks.start("try again")
        self.assertEqual(len(self.client.turns), 1)

    def test_disconnect_fences_a_turn_at_the_stdio_write_boundary(self):
        self.client.allow_send.clear()
        self.tasks.start("held before sending bytes")
        self.assertTrue(self.client.ready_to_send.wait(3))
        self.tasks.close()
        self.client.allow_send.set()
        self.assertTrue(self.tasks.wait_closed(3))
        self.assertEqual(self.client.turns, [])

    def test_quiet_poll_keeps_active_wire_open(self):
        client = CodexSession(self.root)
        client._owner = threading.get_ident()
        client._active["thread"] = "turn"
        self.assertIsNone(client.poll_turn("thread", "turn", 0.005))
        client._wire.put({"method": "turn/completed", "params": {
            "threadId": "thread", "turn": {"id": "turn", "status": "interrupted"}}})
        self.assertEqual(client.poll_turn("thread", "turn"), ("interrupted", ""))

    def test_public_stream_is_item_bound_and_does_not_invalidate_interrupt(self):
        self.tasks.start("first")
        live = self.wait("running")
        wire = CodexSession(self.root)
        wire._active[live["thread_id"]] = live["turn_id"]
        wire.on_public_event = self.tasks._public_event
        scope = {"threadId":live["thread_id"], "turnId":live["turn_id"]}
        def delta(item, text, **extra):
            wire._event({"method":"item/agentMessage/delta",
                         "params":{**scope, "itemId":item, "delta":text, **extra}})
        def start_item(item, kind, phase):
            wire._event({"method":"item/started","params":{**scope, "item":{"id":item,"type":kind,"phase":phase}}})
        start_item("private","reasoning",None)
        delta("private","discard")
        start_item("commentary","agentMessage","commentary")
        delta("commentary","discard")
        start_item("answer","agentMessage","final_answer")
        delta("answer","discard",threadId="different")
        delta("wrong","discard")
        delta("answer","safe")
        view = self.tasks.state()
        self.assertEqual(view["answer"], "safe")
        self.assertGreater(view["event_cursor"], live["event_cursor"])
        self.assertEqual(view["revision"], live["revision"])
        self.tasks.interrupt(expected_revision=live["revision"])
        self.client.events.put(("completed","canonical reply"))
        self.wait("completed")
        self.tasks.start("follow up")
        again = self.wait("running")
        self.assertEqual(again["history"][0]["answer"],"canonical reply")
        again["history"][0]["answer"] = "outside mutation"
        self.assertEqual(self.tasks.state()["history"][0]["answer"],"canonical reply")
        self.tasks.close()
        self.assertEqual(self.tasks.state()["history"],[])

    def test_approval_view_can_only_decline_once_and_never_exposes_raw_params(self):
        self.tasks.start("first")
        live = self.wait("running")
        session = CodexSession(self.root)
        session._active[live["thread_id"]] = live["turn_id"]
        session.on_decline_request = self.tasks._wait_for_decline
        session._write = Mock()
        msg = {"method":"item/commandExecution/requestApproval", "id":79, "params":{
            "threadId":live["thread_id"], "turnId":live["turn_id"], "itemId":"i",
            "command":"NEVER_RELAY_COMMAND","startedAtMs":int(time.time()*1000)}}
        thread = threading.Thread(target=session._event,args=(msg,))
        thread.start()
        try:
            end = time.monotonic()+2
            while not self.tasks.state()["approval"] and time.monotonic()<end:
                time.sleep(.01)
            view = self.tasks.state()
            self.assertNotIn("NEVER_RELAY_COMMAND",str(view))
            approval = view["approval"]
            self.assertEqual(approval["kind"],"command")
            with self.assertRaises(RuntimeError):
                self.tasks.decline("wrong",expected_revision=view["revision"])
            self.tasks.decline(approval["id"],expected_revision=view["revision"])
            with self.assertRaises(RuntimeError):
                self.tasks.decline(approval["id"],expected_revision=view["revision"])
            thread.join(2)
            session._write.assert_called_once_with({"id":79,"result":{"decision":"decline"}})
        finally:
            self.tasks.close()
            thread.join(2)

    def test_event_before_start_receipt_is_published_only_for_acknowledged_turn(self):
        session = CodexSession(self.root)
        session._owner = threading.get_ident()
        session._loaded.add("thread")
        session.on_public_event = Mock()
        session._write = Mock()
        for turn in ("stale", "accepted"):
            scope = {"threadId": "thread", "turnId": turn}
            session._wire.put({"method": "item/started", "params": {**scope, "item": {
                "id": "answer", "type": "agentMessage", "phase": "final_answer"}}})
            session._wire.put({"method": "item/agentMessage/delta", "params": {
                **scope, "itemId": "answer", "delta": turn}})
        session._wire.put({"id": 1, "result": {"turn": {"id": "accepted"}}})
        turn = session.start_turn("thread", "hello")
        session.on_public_event.assert_not_called()
        session.poll_turn("thread", turn, timeout=0)
        # Early snapshots are coalesced; no candidate turn is published before its receipt.
        session.on_public_event.assert_called_once_with("thread", turn, "answer", turn)

    def test_multiple_public_items_survive_stream_correction_and_reconnect_history(self):
        self.tasks.start("fixture")
        live = self.wait("running")
        scope = {"threadId": live["thread_id"], "turnId": live["turn_id"]}
        session = CodexSession(self.root)
        session._owner = threading.get_ident()
        session._active[scope["threadId"]] = scope["turnId"]
        session.on_public_event = self.tasks._public_event

        def item(method, key, phase, text):
            session._event({"method": "item/" + method, "params": {**scope, "item": {
                "type": "agentMessage", "phase": phase, "id": key, "text": text}}})

        def delta(key, text):
            session._event({"method": "item/agentMessage/delta", "params": {**scope, "itemId": key, "delta": text}})

        for phase in ("commentary", "future_value", None):
            item("started", "excluded", phase, "")
            delta("excluded", "private")
            item("completed", "excluded", phase, "private")
        item("started", "one", "partial_answer", "")
        delta("one", "prefix")
        item("started", "two", "final_answer", "")
        delta("two", "draft two")
        item("completed", "one", "partial_answer", "corrected one")
        self.assertEqual(self.tasks.state()["answer"], "corrected one\n\ndraft two")
        item("completed", "two", "final_answer", "final two")
        item("completed", "two", "final_answer", "final two")
        delta("two", "late")
        session._event({"method": "turn/completed", "params": {
            "threadId": scope["threadId"], "turn": {"id": scope["turnId"], "status": "completed"}}})
        expected = "corrected one\n\nfinal two"
        self.client.events.put(session.poll_turn(scope["threadId"], scope["turnId"]))
        self.assertEqual(self.wait("completed")["answer"], expected)
        self.tasks.start("follow up")
        self.assertEqual(self.wait("running")["history"][0]["answer"], expected)

    def test_limit_is_on_all_public_items_including_separator_and_utf8(self):
        session = CodexSession(self.root)
        session._active["t"] = "v"
        session.on_public_event = Mock()
        def complete(key, text):
            session._event({"method": "item/completed", "params": {"threadId": "t", "turnId": "v", "item": {
                "type": "agentMessage", "phase": "final_answer", "id": key, "text": text}}})
        complete("one", "a" * 16379)
        complete("two", "汉")
        self.assertEqual(len(session.on_public_event.call_args.args[-1].encode()), 16384)
        with self.assertRaises(ProtocolError):
            complete("three", "x")
        self.assertEqual(session.on_public_event.call_count, 2)

    def test_unanswered_file_request_expires_with_exact_decline(self):
        self.tasks.start("fixture")
        live = self.wait("running")
        session = CodexSession(self.root)
        session._active[live["thread_id"]] = live["turn_id"]
        session.on_decline_request = self.tasks._wait_for_decline
        session._write = Mock()
        with patch("baton.remote_tasks.DECLINE_TIMEOUT_SECONDS", .005):
            session._event({"id": 9, "method": "item/fileChange/requestApproval", "params": {
                "threadId": live["thread_id"], "turnId": live["turn_id"], "itemId": "f"}})
        session._write.assert_called_once_with({"id": 9, "result": {"decision": "decline"}})
        self.assertIsNone(self.tasks.state()["approval"])
        self.assertIn("Request refused on timeout", self.tasks.state()["activity"])
