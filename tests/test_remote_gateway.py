import hashlib
import http.client
import json
import socket
import ssl
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from baton.remote_gateway import RemoteGateway, RequestError, _permitted_ip


class WindowFixture:
    def __init__(self):
        self.inputs = []

    def frame(self):
        return {"frame_id": "frame-1", "width": 100, "height": 80, "image": "fixture"}

    def click(self, frame_id, x, y):
        self.inputs.append(("click", x, y))
        return {"ok": True}

    def type_text(self, frame_id, text):
        self.inputs.append(("text", text))
        return {"ok": True}


class TaskFixture:
    def __init__(self):
        self.status = "idle"
        self.revision = 0
        self.resets = 0
        self.reset_done = threading.Event()

    def state(self):
        return {"status": self.status, "revision": self.revision}

    def start(self, text, *, expected_revision=None):
        self.status = "running"
        self.revision += 1
        return self.state()

    def interrupt(self, *, expected_revision=None):
        self.status = "interrupted"
        self.revision += 1
        return self.state()

    def reset(self):
        self.resets += 1
        self.status = "idle"
        self.revision = 0
        self.reset_done.set()


class RemoteGatewayTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        page = Path(folder) / "remote.html"
        page.write_text("test client", encoding="utf-8")
        self.target = WindowFixture()
        self.tasks = TaskFixture()
        self.host = self.enterContext(RemoteGateway("127.0.0.1", 0, self.target, self.tasks,
                                                   page, on_session_end=self.tasks.reset))
        self.port = self.host.http.server_port
        # Out-of-band trust anchor from the host; verify every following TLS connection.
        certificate = ssl.get_server_certificate(("127.0.0.1", self.port))
        raw = ssl.PEM_cert_to_DER_cert(certificate)
        self.assertEqual(self.host.fingerprint.replace(":", "").lower(), hashlib.sha256(raw).hexdigest())
        self.trust = ssl.create_default_context(cadata=certificate)

    def request(self, path, data=None, *, cookie="", extra=None):
        headers = {"Cookie": cookie} if cookie else {}
        body = None
        if data is not None:
            headers.update({"Content-Type": "application/json", "Origin": self.host.url})
            body = json.dumps(data)
        headers.update(extra or {})
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.trust, timeout=5)
        try:
            conn.request("GET" if data is None else "POST", path, body=body, headers=headers)
            response = conn.getresponse()
            payload = response.read()
            if response.getheader("Content-Type", "").startswith("application/json"):
                payload = json.loads(payload)
            return response.status, payload, response.getheader("Set-Cookie", "")
        finally:
            conn.close()

    def pair(self):
        code = self.host.invite()
        status, payload, cookie = self.request("/api/pair", {"code": code.lower().replace("-", "")})
        self.assertEqual((status, payload["next_seq"]), (200, 1))
        self.assertIn("Secure; SameSite=Strict", cookie)
        self.assertIn("HttpOnly", cookie)
        return cookie.split(";")[0]

    def action(self, cookie, seq, kind, **rest):
        return self.request("/api/action", {"seq": seq, "kind": kind, **rest}, cookie=cookie)

    def test_ip_policy_and_tls_public_page(self):
        for address in ("127.0.0.1", "192.168.1.25", "172.31.0.5", "10.2.3.4"):
            self.assertTrue(_permitted_ip(address))
        for address in ("0.0.0.0", "::", "8.8.8.8", "192.0.2.3", "169.254.4.1", "100.64.0.2"):
            self.assertFalse(_permitted_ip(address))
        self.assertEqual(self.request("/")[:2], (200, b"test client"))
        self.assertEqual(self.request("/api/frame")[0], 401)
        self.assertEqual(self.request("/api/tasks")[0], 401)
        self.assertEqual(self.request("/", extra={"Host": "different.example"})[0], 403)

    def test_display_permissions_apply_to_direct_requests(self):
        self.target.allow_control = False
        self.host.tasks = None
        status, info, cookie = self.request("/api/pair", {"code": self.host.invite()})
        self.assertEqual(status, 200)
        self.assertFalse(info["allow_control"])
        self.assertFalse(info["chat_available"])
        cookie = cookie.split(";")[0]
        self.assertEqual(self.request("/api/session", cookie=cookie)[1], info)
        self.assertEqual(self.request("/api/frame", cookie=cookie)[0], 200)
        self.assertEqual(self.request("/api/tasks", cookie=cookie)[0], 403)
        for seq, kind in enumerate(("click", "text", "task_start", "task_interrupt"), start=1):
            self.assertEqual(self.action(cookie, seq, kind, frame_id="frame-1", x=1, y=1,
                                         text="sample", expected_revision=0)[0], 403)
        self.assertEqual(self.target.inputs, [])
        self.assertEqual(self.tasks.revision, 0)

    def test_pairing_is_single_use_stale_and_rate_limited(self):
        self.assertFalse(self.host.local_status()["invite_open"])
        code = self.host.invite()
        self.assertTrue(self.host.local_status()["invite_open"])
        for _ in range(5):
            self.assertEqual(self.request("/api/pair", {"code": "wrong"})[0], 403)
        self.assertEqual(self.request("/api/pair", {"code": code})[0], 429)
        self.assertFalse(self.host.local_status()["invite_open"])
        with patch("baton.remote_gateway._INVITE_SECONDS", -1):
            expired = self.host.invite()
        self.assertEqual(self.request("/api/pair", {"code": expired})[0], 403)
        code = self.host.invite()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request("/api/pair", {"code": code})[0], range(2)))
        self.assertEqual(sorted(results), [200, 403])
        self.assertEqual(self.host.local_status(), {"paired": True, "invite_open": False,
                                                   "draining": False, "fault": False})

    def test_headers_and_revocation_do_not_admit_input(self):
        cookie = self.pair()
        obj = {"seq": 1, "kind": "task_start", "text": "test"}
        self.assertEqual(self.request("/api/action", obj, cookie=cookie, extra={"Origin": "null"})[0], 403)
        self.assertEqual(self.request("/api/action", obj, cookie=cookie, extra={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("/api/session", cookie=cookie)[1]["next_seq"], 1)
        self.host.revoke()
        self.assertEqual(self.request("/api/action", obj, cookie=cookie)[0], 401)
        self.assertEqual(self.tasks.resets, 1)
        self.assertEqual(self.tasks.status, "idle")

    def test_session_requires_issued_frame_and_consumes_failed_seq(self):
        cookie = self.pair()
        st, err, _ = self.action(cookie, 1, "click", frame_id="frame-1", x=5, y=4)
        self.assertEqual((st, err["next_seq"]), (409, 2))
        self.assertEqual(self.request("/api/frame", cookie=cookie)[1]["height"], 80)
        self.assertEqual(self.action(cookie, 2, "click", frame_id="frame-1", x=True, y=-1)[0], 400)
        self.assertEqual(self.action(cookie, 3, "click", frame_id="frame-1", x=5, y=4)[0], 200)
        self.assertEqual(self.action(cookie, 4, "text", frame_id="frame-1", text="远程便笺")[0], 200)
        self.assertEqual(self.target.inputs, [("click", 5, 4), ("text", "远程便笺")])
        new_cookie = self.pair()
        self.assertEqual(self.action(new_cookie, 1, "text", frame_id="frame-1", text="superseded")[0], 409)
        self.request("/api/frame", cookie=new_cookie)
        self.assertEqual(self.action(new_cookie, 2, "text", frame_id="frame-1", text="missing click")[0], 409)
        self.assertEqual(self.action(cookie, 5, "click", frame_id="frame-1", x=5, y=4)[0], 401)

    def test_duplicate_sequence_is_admitted_exactly_once(self):
        cookie = self.pair()
        self.request("/api/frame", cookie=cookie)
        self.action(cookie, 1, "click", frame_id="frame-1", x=5, y=4)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.action(cookie, 2, "text", frame_id="frame-1", text="once")[0],
                                    range(2)))
        self.assertEqual(sorted(results), [200, 409])
        self.assertEqual(self.target.inputs, [("click", 5, 4), ("text", "once")])

    def test_binary_frame_requires_current_session_and_registers_click(self):
        self.assertEqual(self.request("/api/frame.jpg")[0], 401)
        cookie = self.pair()
        raw = {"frame_id": "binary-1", "width": 100, "height": 80, "mime": "image/jpeg",
               "image": b"fixture-jpeg"}
        with patch.object(self.target, "frame_jpeg", return_value=raw, create=True):
            conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.trust, timeout=3)
            try:
                conn.request("GET", "/api/frame.jpg", headers={"Cookie": cookie})
                response = conn.getresponse()
                self.assertEqual(response.getheader("Content-Type"), "image/jpeg")
                self.assertEqual(response.getheader("X-Baton-Frame"), "binary-1")
                self.assertEqual(response.read(), raw["image"])
            finally:
                conn.close()
        self.assertEqual(self.action(cookie, 1, "click", frame_id="binary-1", x=1, y=2)[0], 200)

    def test_compact_frame_uses_exact_profile_and_permissions(self):
        path = "/api/frame.jpg?quality=low&edge=960"
        self.assertEqual(self.request(path)[0], 401)
        cookie = self.pair()
        raw = {"frame_id": "small", "width": 960, "height": 600,
               "mime": "image/jpeg", "image": b"fixture-jpeg"}
        with patch.object(self.target, "frame_jpeg", return_value=raw, create=True) as frame:
            self.assertEqual(self.request(path, cookie=cookie)[:2], (200, raw["image"]))
            self.assertEqual(self.request(path + "0", cookie=cookie)[0], 404)
            frame.assert_called_once_with(quality=55, max_edge=960)
        self.assertEqual(self.action(cookie, 1, "click", frame_id="small", x=960, y=0)[0], 400)
        self.assertEqual(self.action(cookie, 2, "click", frame_id="small", x=959, y=599)[0], 200)

    def connection(self):
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.trust, timeout=3)
        self.addCleanup(conn.close)
        return conn

    def test_incremental_images_are_bound_to_a_current_full_sized_frame(self):
        cookie = self.pair()
        conn = self.connection()
        path = "/api/frame.jpg?quality=low&edge=960"
        full = dict(frame_id="initial", width=960, height=600, mime="image/jpeg", image=b"full")
        partial = dict(full, frame_id="changed", base_id="initial", rect=[30, 40, 20, 10], image=b"partial")
        same = dict(full, frame_id="same", base_id="changed", rect=[0, 0, 0, 0], image=b"")
        with patch.object(self.target, "frame_jpeg", side_effect=(full, partial, same), create=True) as capture:
            for result in (full, partial, same):
                headers = {"Cookie": cookie}
                if "base_id" in result:
                    headers["X-Baton-Base"] = result["base_id"]
                conn.request("GET", path, headers=headers)
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), result["image"])
                self.assertEqual(response.getheader("Content-Length"), str(len(result["image"])))
                self.assertEqual(response.getheader("X-Baton-Frame"), result["frame_id"])
                self.assertEqual(response.getheader("X-Baton-Base"), result.get("base_id"))
                expected = ",".join(map(str, result["rect"])) if "rect" in result else None
                self.assertEqual(response.getheader("X-Baton-Rect"), expected)
                self.assertEqual(response.getheader("X-Baton-Width"), "960")
                self.assertEqual(response.getheader("X-Baton-Height"), "600")
                options = dict(quality=55, max_edge=960)
                if "base_id" in result:
                    options["base_id"] = result["base_id"]
                capture.assert_called_with(**options)
        self.assertEqual(self.action(cookie, 1, "click", frame_id="same", x=959, y=599)[0], 200)

    def test_unknown_expired_and_other_device_bases_get_full_frames(self):
        cookie = self.pair()
        header = {"X-Baton-Base": "first"}
        reply = dict(frame_id="first", width=100, height=80, image=b"full", mime="image/jpeg")
        with patch.object(self.target, "frame_jpeg", return_value=reply, create=True) as capture:
            def check_full():
                status, body, _ = self.request("/api/frame.jpg", cookie=cookie, extra=header)
                self.assertEqual((status, body), (200, b"full"))
                capture.assert_called_with()
            check_full()
            reply["frame_id"] = "next"
            with patch("baton.remote_gateway._FRAME_SECONDS", 0):
                check_full()
            cookie = self.pair()
            check_full()
        self.assertEqual(capture.call_count, 3)

    def test_base_header_rejects_wrong_route_invalid_or_duplicate_values(self):
        cookie = self.pair()
        for value in ("", "a" * 65, "two words", "x,y", "+/="):
            self.assertEqual(self.request("/api/frame.jpg", cookie=cookie,
                                          extra={"X-Baton-Base": value})[0], 400)
        headers = {"X-Baton-Base": "valid"}
        self.assertEqual(self.request("/api/frame", cookie=cookie, extra=headers)[0], 400)
        self.assertEqual(self.request("/api/tasks", cookie=cookie, extra=headers)[0], 400)
        self.assertEqual(self.request("/api/action", {}, cookie=cookie, extra=headers)[0], 400)
        conn = self.connection()
        conn.putrequest("GET", "/api/frame.jpg")
        conn.putheader("Cookie", cookie)
        conn.putheader("X-Baton-Base", "one")
        conn.putheader("x-baton-base", "two")
        conn.endheaders()
        response = conn.getresponse()
        self.assertEqual(response.status, 400)
        self.assertTrue(response.will_close)
        response.read()

    def test_invalid_patch_is_not_sent_or_registered_for_control(self):
        cookie = self.pair()
        self.request("/api/frame", cookie=cookie)
        result = dict(frame_id="bad", width=100, height=80, image=b"patch", mime="image/jpeg",
                      base_id="frame-1", rect=[0, 0, 1, 1])
        for invalid in ({"rect": [-1, 0, 5, 5]}, {"rect": [90, 70, 11, 10]}, {"rect": [0, 0, 0, 0]},
                        {"rect": [0, 0, 1, False]}, {"image": b""}, {"base_id": "wrong"}, {"width": 99}):
            with self.subTest(invalid=invalid), patch.object(self.target, "frame_jpeg",
                                                            return_value={**result, **invalid}, create=True):
                self.assertEqual(self.request("/api/frame.jpg", cookie=cookie,
                                              extra={"X-Baton-Base": "frame-1"})[0], 409)
        self.assertEqual(self.action(cookie, 1, "click", frame_id="bad", x=0, y=0)[0], 409)

    def fetch(self, conn, cookie, *, status=200, extra=None):
        conn.request("GET", "/api/session", headers={"Cookie": cookie, **(extra or {})})
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, status)
        return response

    def test_same_tls_connection_rechecks_lease_and_cookie_on_every_request(self):
        cookie = self.pair()
        conn = self.connection()
        self.assertFalse(self.fetch(conn, cookie).will_close)
        sock = conn.sock
        self.assertFalse(self.fetch(conn, cookie).will_close)
        self.assertIs(conn.sock, sock)
        self.assertTrue(self.fetch(conn, "", status=401).will_close)
        self.assertFalse(self.fetch(conn, cookie).will_close)
        self.host.revoke()
        self.assertTrue(self.fetch(conn, cookie, status=401).will_close)

    def test_reused_post_consumes_body_once_and_disconnect_closes_socket(self):
        cookie = self.pair()
        conn = self.connection()
        self.fetch(conn, cookie)
        original = conn.sock
        headers = {"Cookie": cookie, "Origin": self.host.url, "Content-Type": "application/json"}
        start = {"kind": "task_start", "seq": 1, "text": "fixture", "expected_revision": 0}
        conn.request("POST", "/api/task/action", json.dumps(start), headers)
        response = conn.getresponse()
        self.assertEqual(json.loads(response.read())["next_seq"], 2)
        self.assertEqual(self.tasks.revision, 1)
        self.fetch(conn, cookie)
        self.assertIs(conn.sock, original)
        conn.request("POST", "/api/action", json.dumps({"kind": "disconnect", "seq": 1}), headers)
        response = conn.getresponse()
        response.read()
        self.assertTrue(response.will_close)
        self.assertEqual(self.tasks.resets, 1)
        self.fetch(conn, cookie, status=401)

    def test_reuse_has_request_and_idle_limits_and_releases_slots(self):
        cookie = self.pair()
        with patch("baton.remote_gateway._REQUESTS_PER_CONNECTION", 2):
            conn = self.connection()
            self.assertFalse(self.fetch(conn, cookie).will_close)
            self.assertTrue(self.fetch(conn, cookie).will_close)
        self.assertTrue(self.fetch(conn, cookie, extra={"Connection": "close"}).will_close)
        with patch("baton.remote_gateway._KEEP_ALIVE_SECONDS", 0.25):
            self.assertFalse(self.fetch(conn, cookie).will_close)
            self.assertEqual(conn.sock.recv(1), b"")
        # The same gateway can retain all four allowed idle connections again.
        retained = [self.connection() for _ in range(4)]
        for client in retained:
            self.assertFalse(self.fetch(client, cookie).will_close)
        self.assertTrue(self.fetch(self.connection(), cookie).will_close)
        for client in retained:
            client.close()
        for _ in range(4):
            self.assertTrue(self.host.http.reuse_slots.acquire(timeout=1))
            self.addCleanup(self.host.http.reuse_slots.release)

    def test_invalid_request_framing_terminates_transport(self):
        cookie = self.pair()
        for method, headers, status in [
                ("GET", "Content-Length: 1", 400),
                ("GET", "Transfer-Encoding: chunked", 400),
                ("POST", "Content-Length: 0", 413),
                ("POST", "Content-Length: 2\r\nContent-Length: 2", 400),
                ("POST", "Content-Length: 2\r\nTransfer-Encoding:", 400),
                ("POST", "Expect: 100-continue\r\nContent-Length: 2", 417)]:
            with self.subTest(headers=headers), socket.create_connection(("127.0.0.1", self.port), timeout=2) as raw:
                with self.trust.wrap_socket(raw, server_hostname="127.0.0.1") as secured:
                    request = (f"{method} /api/session HTTP/1.1\r\nHost: {self.host.authority}\r\n"
                               f"Cookie: {cookie}\r\n{headers}\r\n\r\n")
                    secured.sendall(request.encode("ascii"))
                    response = http.client.HTTPResponse(secured)
                    response.begin()
                    response.read()
                    self.assertEqual(response.status, status)
                    self.assertTrue(response.will_close)
                    self.assertEqual(secured.recv(1), b"")

    def test_blocked_frame_does_not_delay_tasks_and_revoke_discards_frame(self):
        cookie = self.pair()
        entered, finish = threading.Event(), threading.Event()

        def slow_frame():
            entered.set()
            if not finish.wait(4):
                raise RuntimeError("Fixture timed out")
            return {"frame_id": "waiting", "width": 2, "height": 2, "image": ""}

        with patch.object(self.target, "frame", slow_frame), ThreadPoolExecutor(3) as pool:
            frame = pool.submit(self.request, "/api/frame.jpg", cookie=cookie)
            self.assertTrue(entered.wait(2))
            try:
                task = {"kind": "task_start", "expected_revision": 0, "seq": 1, "text": "fixture"}
                self.assertEqual(self.request("/api/task/action", task, cookie=cookie)[0], 200)
                self.assertEqual(self.request("/api/tasks", cookie=cookie)[1]["status"], "running")
                self.assertEqual(self.request("/api/task/action", task, cookie=cookie)[0], 409)
                session = self.request("/api/session", cookie=cookie)[1]
                self.assertEqual((session["next_seq"], session["task_next_seq"]), (1, 2))
                self.assertFalse(frame.done())
                revoke = pool.submit(self.host.revoke)
                deadline = time.monotonic() + 2
                while self.host.local_status()["paired"] and time.monotonic() < deadline:
                    time.sleep(.005)
                self.assertEqual(self.request("/api/tasks", cookie=cookie)[0], 401)
            finally:
                finish.set()
            self.assertEqual(frame.result()[0], 401)
            revoke.result()

    def test_slow_task_callback_keeps_media_and_local_revocation_responsive(self):
        cookie = self.pair()
        entered, finish = threading.Event(), threading.Event()

        def slow_interrupt(*, expected_revision):
            entered.set()
            if not finish.wait(4):
                raise RuntimeError("Fixture timed out")
            return {"revision": expected_revision+1}

        with patch.object(self.tasks, "interrupt", slow_interrupt), ThreadPoolExecutor(3) as pool:
            action = pool.submit(self.request, "/api/task/action",
                                 {"kind": "task_interrupt", "seq": 1, "expected_revision": 0}, cookie=cookie)
            self.assertTrue(entered.wait(2))
            try:
                self.assertEqual(self.request("/api/frame", cookie=cookie)[0], 200)
                revoke = pool.submit(self.host.revoke)
                deadline = time.monotonic()+2
                while self.host.local_status()["paired"] and time.monotonic() < deadline:
                    time.sleep(.005)
                self.assertEqual(self.request("/api/frame", cookie=cookie)[0], 401)
                self.assertFalse(revoke.done())
            finally:
                finish.set()
            self.assertEqual(action.result()[0], 401)
            revoke.result()

    def test_tasks_disconnect_and_repair(self):
        cookie = self.pair()
        self.assertEqual(self.action(cookie, 1, "task_start", text="synthetic", expected_revision=0)[1]["result"]["status"], "running")
        self.assertEqual(self.request("/api/tasks", cookie=cookie)[1]["status"], "running")
        self.assertEqual(self.action(cookie, 2, "task_interrupt", expected_revision=0)[0], 409)
        self.assertEqual(self.tasks.status, "running")
        self.assertEqual(self.action(cookie, 3, "task_interrupt", expected_revision=1)[1]["result"]["status"], "interrupted")
        st, _, cleared = self.action(cookie, 4, "disconnect")
        self.assertEqual(st, 200)
        self.assertIn("Max-Age=0", cleared)
        self.assertEqual(self.request("/api/tasks", cookie=cookie)[0], 401)
        self.assertEqual(self.tasks.resets, 1)
        self.assertEqual(self.request("/api/tasks", cookie=self.pair())[1]["status"], "idle")

    def test_watchdog_retires_idle_session_without_another_request(self):
        with patch("baton.remote_gateway._IDLE_SECONDS", 0.3):
            cookie = self.pair()
            self.assertEqual(self.action(cookie, 1, "task_start", text="synthetic", expected_revision=0)[0], 200)
            self.assertTrue(self.tasks.reset_done.wait(2))
            self.assertEqual(self.request("/api/tasks", cookie=cookie)[0], 401)

    def test_closed_host_window_immediately_denies_new_tasks_and_invites(self):
        cookie = self.pair()
        with self.host._state:
            self.target.closed = True
            with self.assertRaises(RequestError) as context:
                self.host.action(cookie, {"seq": 1, "kind": "task_start", "text": "must not start"})
            self.assertEqual(context.exception.status, 401)
        self.assertEqual(self.tasks.status, "idle")
        self.assertFalse(self.host.local_status()["paired"])
        with self.assertRaisesRegex(RuntimeError, "closed"):
            self.host.invite()

    def test_revoke_drains_accepted_action_before_reset_and_new_grant(self):
        cookie = self.pair()
        self.request("/api/frame", cookie=cookie)
        entered, finish = threading.Event(), threading.Event()

        def slow(frame, x, y):
            entered.set()
            self.assertTrue(finish.wait(2))
            self.target.inputs.append("finished")

        with patch.object(self.target, "click", slow), ThreadPoolExecutor(max_workers=2) as pool:
            active = pool.submit(self.action, cookie, 1, "click", frame_id="frame-1", x=5, y=4)
            self.assertTrue(entered.wait(2))
            revoke = pool.submit(self.host.revoke)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with self.host._state:
                    if self.host._token is None:
                        break
                time.sleep(0.01)
            self.assertFalse(revoke.done())
            self.assertEqual(self.tasks.resets, 0)
            finish.set()
            self.assertEqual(active.result()[0], 401)
            revoke.result()
        self.assertEqual(self.tasks.resets, 1)
        self.assertEqual(self.target.inputs, ["finished"])

    def test_slow_reset_returns_local_control_while_new_admission_stays_closed(self):
        self.pair()
        finish = threading.Event()
        self.host.on_session_end = lambda: finish.wait(2)
        try:
            with patch("baton.remote_gateway._DRAIN_SECONDS", 0.05):
                with self.assertRaisesRegex(RuntimeError, "previous session finishes"):
                    self.host.revoke()
                self.assertEqual(self.host.local_status(), {"paired": False, "invite_open": False,
                                                           "draining": True, "fault": False})
                with self.assertRaisesRegex(RuntimeError, "previous session finishes"):
                    self.host.invite()
        finally:
            finish.set()
        self.assertTrue(self.host._reset_done.wait(2))
        self.assertTrue(self.pair())
