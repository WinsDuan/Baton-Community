"""Local protocol fixtures; these never start Codex or contact an account."""

import hashlib
import json
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from baton.codex import (CodexInstallationError, CodexSession, MODEL, ProtocolError, SCHEMA_DIR,
                         child_env, file_hash, pinned_codex)


class CodexInstallationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.exe = self.root / "codex.exe"
        self.exe.write_bytes(b"synthetic executable; must never run")
        names = ("protocol.json", "protocol.experimental.json")
        for name in names:
            (self.root / name).write_bytes(b"{}")
        self.release = self.root / "release.exe"
        self.release.write_bytes(b"synthetic standalone executable")
        pin = {"version": "codex-cli test", "exe_sha256": file_hash(self.exe),
               "release_exe_sha256": file_hash(self.release),
               "schemas": {name: file_hash(self.root / name) for name in names}}
        (self.root / "pin.json").write_text(json.dumps(pin), encoding="utf-8")
        self.enterContext(patch("baton.codex.SCHEMA_DIR", self.root))
        self.which = self.enterContext(patch("baton.codex.shutil.which", return_value=None))
        self.package = self.enterContext(patch("baton.codex._desktop_codex_paths", return_value=[self.exe]))

    def test_pinned_package_when_terminal_path_does_not_include_codex(self):
        self.assertEqual(pinned_codex()[0], str(self.exe))

    def test_standalone_build_must_match_its_exact_digest(self):
        self.which.return_value = str(self.release)
        self.assertEqual(pinned_codex()[0], str(self.release))
        self.package.assert_not_called()
        self.package.return_value = []
        self.release.write_bytes(b"modified release")
        with self.assertRaisesRegex(CodexInstallationError, "SHA-256"):
            pinned_codex()

    def test_invalid_secondary_pin_fails_before_executable_lookup(self):
        path = self.root / "pin.json"
        pin = json.loads(path.read_text("utf-8"))
        pin["release_exe_sha256"] = "invalid"
        path.write_text(json.dumps(pin), encoding="utf-8")
        with self.assertRaises(CodexInstallationError):
            pinned_codex()
        self.which.assert_not_called()

    def test_pinned_path_needs_no_package_lookup(self):
        self.which.return_value = str(self.exe)
        self.assertEqual(pinned_codex()[0], str(self.exe))
        self.package.assert_not_called()

    def test_mismatched_path_falls_back_only_to_matching_package(self):
        other = self.root / "unmatched.exe"
        other.write_bytes(b"other version")
        self.which.return_value = str(other)
        self.assertEqual(pinned_codex()[0], str(self.exe))
        self.package.return_value = []
        with self.assertRaisesRegex(CodexInstallationError, "SHA-256"):
            pinned_codex()

    def test_missing_installation_and_schema_drift_are_distinct(self):
        self.package.return_value = []
        with self.assertRaisesRegex(CodexInstallationError, "Could not find codex.exe"):
            pinned_codex()
        (self.root / "protocol.json").write_bytes(b"changed")
        with self.assertRaisesRegex(CodexInstallationError, "protocol file protocol.json"):
            pinned_codex()


class CodexProtocolFixtures(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.client = CodexSession(temp.name)
        self.client._owner = threading.get_ident()

    def test_generated_schema_digests(self):
        pin = json.loads((SCHEMA_DIR / "pin.json").read_text("utf-8"))
        for name, digest in pin["schemas"].items():
            self.assertEqual(file_hash(SCHEMA_DIR / name), digest)

    def test_child_env_has_no_api_or_parent_identity(self):
        with patch("baton.codex.os.environ", {"OPENAI_API_KEY": "fixture", "CODEX_THREAD_ID": "fixture",
                                             "CODEX_APP_TOOLS_PIPE_PATH": "fixture", "TEMP": "fixture"}):
            self.assertEqual(child_env(), {"TEMP": "fixture"})

    def test_rpc_refuses_an_unmatched_response_and_closes(self):
        self.client._wire.put({"id": 42, "result": {}})
        self.client._write = Mock()
        self.client.close = Mock()
        with self.assertRaises(ProtocolError):
            self.client._request("initialize", {})
        self.client.close.assert_called_once()
        self.client._write.assert_called_once()

    def test_no_default_approval_uses_incoming_server_id(self):
        self.client._write = Mock()
        self.client.close = Mock()
        for method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                       "item/permissions/requestApproval", "future/approval"):
            with self.assertRaises(ProtocolError):
                self.client._event({"id": "rpc-89", "method": method, "params": {}})
            reply, = self.client._write.call_args.args
            self.assertEqual(reply["id"], "rpc-89")
            if method == "item/fileChange/requestApproval":
                self.assertEqual(reply["result"], {"decision": "decline"})
            else:
                self.assertIn("error", reply)
                self.assertNotIn("result", reply)

    def test_events_keyed_by_thread_and_turn_with_no_message_text(self):
        self.client._active["a"] = "1"
        body = "synthetic 输出"
        for thread in ("other", "a"):
            self.client._wire.put({"method": "item/completed", "params": {"threadId": thread,
                "turnId": "1", "item": {"type": "agentMessage", "text": body if thread == "a" else "ignored"}}})
            self.client._wire.put({"method": "turn/completed", "params": {"threadId": thread,
                "turn": {"id": "1", "status": "completed" if thread == "a" else "failed"}}})
        self.assertEqual(self.client.wait_turn("a", "1"), ("completed", body))
        self.assertNotIn(body, json.dumps(self.client.audit, ensure_ascii=False))
        self.assertEqual(self.client.audit[-2]["output_sha256"], hashlib.sha256(body.encode()).hexdigest())

    def test_timeout_closes_connection_without_replaying(self):
        self.client._wire = Mock()
        self.client._wire.get.side_effect = queue.Empty
        self.client._write = Mock()
        self.client.close = Mock()
        with self.assertRaisesRegex(ProtocolError, "outcome unknown"):
            self.client._request("turn/start", {})
        self.client._write.assert_called_once()
        self.client.close.assert_called_once()

    def test_start_requires_known_thread_and_single_active_turn(self):
        self.client._request = Mock(return_value={"turn": {"id": "turn1"}})
        with self.assertRaises(ProtocolError):
            self.client.start_turn("foreign", "synthetic")
        self.client._loaded.add("ours")
        self.assertEqual(self.client.start_turn("ours", "合成"), "turn1")
        with self.assertRaises(ProtocolError):
            self.client.start_turn("ours", "duplicate")
        self.client._request.assert_called_once()
        self.assertEqual(self.client.audit[-1]["input_sha256"], hashlib.sha256("合成".encode()).hexdigest())

    def test_notification_backlog_cannot_extend_request_deadline(self):
        self.client._wire.put({"method": "other", "params": {}})
        self.client._wire.put({"id": 1, "result": {"turn": {"id": "late"}}})
        self.client._write = Mock()
        self.client.close = Mock()
        with self.assertRaisesRegex(ProtocolError, "timeout"):
            self.client._request("turn/start", {}, timeout=0)
        self.assertEqual(self.client._wire.qsize(), 2)
        self.client._write.assert_called_once()
        self.client.close.assert_called_once()

    def test_mcp_must_be_disabled_and_empty(self):
        result = {"thread": {"environments": [], "id": "ours", "ephemeral": True},
                  "instructionSources": [], "sandbox": {"type": "readOnly", "networkAccess": False},
                  "approvalsReviewer": "user", "approvalPolicy": "on-request", "modelProvider": "openai",
                  "model": MODEL, "cwd": str(self.client.cwd)}
        for runtime, tools in ((None, {}), ("connected", {}), ("disabled", {"tool": {}})):
            self.client._request = Mock(return_value={"data": [{"runtimeStatus": runtime, "tools": tools}]})
            with self.assertRaises(ProtocolError):
                self.client._validate_thread(result, "thread/start", True)
        self.assertFalse(self.client._loaded)
