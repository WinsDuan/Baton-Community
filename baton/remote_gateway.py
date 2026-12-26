"""Single-device HTTPS gateway for one locally authorized display and task session."""

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import socket
import ssl
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


_PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
_COOKIE = "__Host-baton"
_MAX_BODY = 24 * 1024
_INVITE_SECONDS = 120
_IDLE_SECONDS = 30
_SESSION_SECONDS = 1800
_FRAME_SECONDS = 5
_DRAIN_SECONDS = 4
_KEEP_ALIVE_SECONDS = 2
_REQUESTS_PER_CONNECTION = 120
_PAGE = Path(__file__).resolve().parents[1] / "web" / "display.html"
_FRAME_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_JPEG = {
    "/api/frame.jpg": {},
    "/api/frame.jpg?quality=low": {"quality": 55},
    "/api/frame.jpg?quality=low&edge=960": {"quality": 55, "max_edge": 960},
}


class RequestError(Exception):
    def __init__(self, status, message, **details):
        self.status = status
        self.body = {"error": message, **details}


def _permitted_ip(value):
    ip = ipaddress.ip_address(value)
    return ip.version == 4 and (ip.is_loopback or any(ip in subnet for subnet in _PRIVATE))


def private_lan_address(value):
    if not isinstance(value, str):
        return False
    try:
        ip = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return any(ip in subnet for subnet in _PRIVATE)


def pairing_code():
    code = base64.b32encode(secrets.token_bytes(8)).decode("ascii")[:12]
    return "-".join(code[i:i + 4] for i in range(0, len(code), 4))


def _certificate(ip, folder):
    # Imported only for ephemeral credentials. Existing certificate mode needs stdlib only.
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Baton local host")])
    now = datetime.now(timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
                   .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                   .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]),
                                  critical=False)
                   .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                   .sign(key, hashes.SHA256()))
    certfile, keyfile = Path(folder) / "host.pem", Path(folder) / "key.pem"
    certfile.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    return certfile, keyfile


def host_tls(ip, certfile=None, keyfile=None):
    if bool(certfile) != bool(keyfile):
        raise ValueError("Provide both a TLS certificate and its private key.")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with tempfile.TemporaryDirectory(prefix="baton-tls-") as folder:
        if not certfile:
            certfile, keyfile = _certificate(ip, folder)
        pem = Path(certfile).read_text("ascii")
        leaf = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", pem, re.S)
        if leaf is None:
            raise ValueError("Could not find a PEM certificate for the host.")
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(leaf.group())).digest()
        context.load_cert_chain(certfile, keyfile)
    return context, ":".join(f"{n:02X}" for n in digest)


class PrivateHTTPSServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 16

    def __init__(self, address, handler, tls):
        if not _permitted_ip(address[0]):
            raise ValueError("Choose a loopback or private IPv4 address.")
        self.tls = tls
        self.slots = threading.BoundedSemaphore(12)
        # Retained sockets must leave room for control, pairing and fresh handshakes.
        self.reuse_slots = threading.BoundedSemaphore(4)
        super().__init__(address, handler)

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def verify_request(self, request, client_address):
        return _permitted_ip(client_address[0])

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            request.settimeout(5)
            with self.tls.wrap_socket(request, server_side=True) as secured:
                self.finish_request(secured, client_address)
                self.shutdown_request(secured)
        except (OSError, TimeoutError):
            pass
        finally:
            request.close()
            self.slots.release()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Baton"
    sys_version = ""
    wbufsize = 65536
    disable_nagle_algorithm = True

    def handle(self):
        self.reusable = False
        self.remaining = _REQUESTS_PER_CONNECTION
        try:
            super().handle()
        finally:
            if self.reusable:
                self.server.reuse_slots.release()

    def handle_one_request(self):
        super().handle_one_request()
        if not self.close_connection:
            self.connection.settimeout(_KEEP_ALIVE_SECONDS)

    def parse_request(self):
        # The short timeout applies only while waiting for another request line.
        self.connection.settimeout(5)
        return super().parse_request()

    def handle_expect_100(self):
        self.send_error(417)
        return False

    def log_message(self, *args):
        pass  # No URLs, request bodies, cookies, window pixels or task content in access logs.

    @property
    def gateway(self):
        return self.server.gateway

    def _reply(self, status, data, *, page=False, cookie=None, frame=None):
        if not page and frame is None:
            data = json.dumps(data, ensure_ascii=True, allow_nan=False).encode("ascii")
        self.send_response(status)
        self.remaining -= 1
        # Only successful authenticated requests can retain a transport. The next
        # request must present its cookie and pass all ordinary admission checks.
        if (status == 200 and not page and cookie is None and not self.close_connection
                and self.request_version == "HTTP/1.1" and self.remaining > 0):
            if not self.reusable:
                self.reusable = self.server.reuse_slots.acquire(blocking=False)
            if not self.reusable:
                self.send_header("Connection", "close")
        else:
            self.send_header("Connection", "close")
        if frame is not None:
            self.send_header("Content-Type", frame["mime"])
            for name, key in (("Frame", "frame_id"), ("Width", "width"), ("Height", "height")):
                self.send_header("X-Baton-" + name, str(frame[key]))
            if "rect" in frame:
                self.send_header("X-Baton-Base", frame["base_id"])
                self.send_header("X-Baton-Rect", ",".join(map(str, frame["rect"])))
        else:
            self.send_header("Content-Type", "text/html; charset=utf-8" if page else "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data: blob:; "
                         "frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        if cookie is not None:
            self.send_header("Set-Cookie", f"{_COOKIE}={cookie}; Path=/; HttpOnly; Secure; SameSite=Strict"
                             + ("" if cookie else "; Max-Age=0"))
        self.end_headers()
        self.wfile.write(data)

    def _header(self, name):
        fields = self.headers.get_all(name) or []
        if len(fields) > 1:
            raise RequestError(400, "Duplicate request header.")
        return fields[0] if fields else ""

    def _check_host(self):
        if self.gateway._closed.is_set():
            raise RequestError(503, "Host closed.")
        # Ambiguous or unread bodies must never become the next request.
        if self.headers.defects or "Transfer-Encoding" in self.headers or "Expect" in self.headers:
            raise RequestError(400, "Unsupported request framing.")
        if self.command == "GET" and "Content-Length" in self.headers and self._header("Content-Length") != "0":
            raise RequestError(400, "GET requests cannot have a body.")
        if self._header("Connection").strip().lower() not in ("", "keep-alive"):
            self.close_connection = True
        if "X-Baton-Base" in self.headers and (self.command != "GET" or self.path not in _JPEG):
            raise RequestError(400, "A base frame is only valid for image requests.")
        if self._header("Host") != self.gateway.authority:
            raise RequestError(403, "The host address does not match the pairing address.")

    def _token(self):
        tokens = [part.strip().partition("=")[2] for part in self._header("Cookie").split(";")
                  if part.strip().partition("=")[0] == _COOKIE]
        return tokens[0] if len(tokens) == 1 else ""

    def _json(self):
        length = self._header("Content-Length")
        if not re.fullmatch(r"[0-9]{1,6}", length):
            raise RequestError(400, "Invalid request length.")
        n = int(length)
        if not 1 <= n <= _MAX_BODY:
            raise RequestError(413, "The request exceeds the size limit.")
        try:
            raw = self.rfile.read(n)
            if len(raw) != n:
                raise ValueError
            if self._header("Origin") != self.gateway.url:
                raise RequestError(403, "The request origin does not match the pairing address.")
            if self._header("Content-Type").split(";", 1)[0].strip().lower() != "application/json":
                raise RequestError(415, "The request must use JSON.")
            obj = json.loads(raw.decode("utf-8"))
            if not isinstance(obj, dict):
                raise ValueError
            return obj
        except (ValueError, RecursionError):
            raise RequestError(400, "Invalid request format.") from None

    def do_GET(self):
        try:
            self._check_host()
            if self.path == "/":
                self._reply(200, self.gateway.page, page=True)
                return
            base_id = self._header("X-Baton-Base") if "X-Baton-Base" in self.headers else None
            result = self.gateway.read(self._token(), self.path, base_id=base_id)
            if self.path in _JPEG:
                self._reply(200, result["image"], frame=result)
            else:
                self._reply(200, result)
        except RequestError as err:
            self._reply(err.status, err.body)

    def do_POST(self):
        try:
            self._check_host()
            obj = self._json()
            if self.path == "/api/pair":
                token = self.gateway.pair(obj.get("code"))
                self._reply(200, self.gateway.session_info(1), cookie=token)
            elif self.path == "/api/action":
                data = self.gateway.action(self._token(), obj)
                self._reply(200, data, cookie="" if obj.get("kind") == "disconnect" else None)
            elif self.path == "/api/task/action":
                self._reply(200, self.gateway.action(self._token(), obj, task_channel=True))
            else:
                raise RequestError(404, "Unknown endpoint.")
        except RequestError as err:
            self._reply(err.status, err.body)


class RemoteGateway:
    """Admission opens with a fresh local invite. Reset is drained before another device can pair."""

    def __init__(self, bind_ip, port, window, tasks, page=_PAGE, *, certfile=None, keyfile=None,
                 on_session_end=None):
        if not _permitted_ip(bind_ip):
            raise ValueError("Choose a specific loopback or private IPv4 address.")
        self.page = Path(page).read_bytes()
        self.window, self.tasks = window, tasks
        self.on_session_end = on_session_end
        self.tls, self.fingerprint = host_tls(bind_ip, certfile, keyfile)
        self._state = threading.RLock()
        self._ops = threading.Lock()
        self._task_ops = threading.RLock()
        self._admin = threading.Lock()
        self._closed = threading.Event()
        self._token = self._code = None
        self._reset_done = threading.Event()
        self._reset_done.set()
        self._reset_failed = False
        self._clicked = False
        self._frames = deque(maxlen=8)
        self._invite_until = self._idle_until = self._hard_until = 0
        self._attempts = self._seq = 0
        self._task_seq = 0
        self.http = PrivateHTTPSServer((str(bind_ip), port), _Handler, self.tls)
        self.http.gateway = self
        port = self.http.server_address[1]
        self.authority = str(bind_ip) if port == 443 else f"{bind_ip}:{port}"
        self.url = f"https://{self.authority}"
        self._server_thread = threading.Thread(target=self.http.serve_forever, args=(0.1,), daemon=True)
        self._watchdog = threading.Thread(target=self._watch_sessions, daemon=True)

    def __enter__(self):
        self._server_thread.start()
        self._watchdog.start()
        return self

    def __exit__(self, *args):
        self.close()

    def _retire_locked(self):
        if self._token is not None:
            self._reset_done.clear()
            threading.Thread(target=self._drain_reset, daemon=True).start()
        self._token = self._code = None
        self._clicked = False
        self._frames.clear()

    def _drain_reset(self):
        # Drain callbacks on a worker. A stalled host callback cannot freeze its local controls.
        with self._ops, self._task_ops:
            try:
                try:
                    if hasattr(self.window, "reset_input") and not getattr(self.window, "closed", False):
                        self.window.reset_input()
                finally:
                    if self.on_session_end is not None:
                        self.on_session_end()
            except Exception:
                with self._state:
                    self._reset_failed = True
            finally:
                self._reset_done.set()

    def _wait_reset(self):
        if not self._reset_done.wait(_DRAIN_SECONDS):
            raise RuntimeError("New actions are blocked while the previous session finishes.")
        if self._reset_failed:
            raise RuntimeError("The previous session failed to close cleanly. Restart the Baton host.")

    def _revoke(self):
        with self._state:
            self._retire_locked()
        self._wait_reset()

    def revoke(self):
        with self._admin:
            self._revoke()

    def local_status(self):
        with self._state:
            now = time.monotonic()
            enabled = not self._closed.is_set() and not getattr(self.window, "closed", False)
            return {
                "paired": bool(enabled and self._token and now < min(self._idle_until, self._hard_until)),
                "invite_open": bool(enabled and self._code and self._attempts < 5 and now < self._invite_until),
                "draining": not self._reset_done.is_set(),
                "fault": self._reset_failed,
            }

    def session_info(self, next_seq):
        return {"next_seq": next_seq, "task_next_seq": self._task_seq, "idle_seconds": _IDLE_SECONDS,
                "allow_control": getattr(self.window, "allow_control", True),
                "chat_available": self.tasks is not None}

    def invite(self):
        with self._admin:
            if self._closed.is_set() or getattr(self.window, "closed", False):
                raise RuntimeError("The host or display session is closed.")
            self._revoke()
            code = pairing_code()
            with self._state:
                self._code = code.replace("-", "")
                self._attempts = 0
                self._invite_until = time.monotonic() + _INVITE_SECONDS
            return code

    def pair(self, code):
        proposal = code.replace("-", "").strip().upper() if isinstance(code, str) else ""
        with self._ops, self._state:
            if (self._closed.is_set() or getattr(self.window, "closed", False)
                    or not self._reset_done.is_set() or self._reset_failed or not self._code
                    or time.monotonic() >= self._invite_until):
                raise RequestError(403, "This code was used or expired. Select New code on the computer and pair again.")
            if self._attempts >= 5:
                raise RequestError(429, "Too many attempts. Select New code on the computer and pair again.")
            if not proposal.isascii() or not hmac.compare_digest(self._code, proposal):
                self._attempts += 1
                raise RequestError(403, "The pairing code does not match.")
            self._code = None
            self._token = secrets.token_urlsafe(32)
            self._seq = 1
            self._task_seq = 1
            now = time.monotonic()
            self._idle_until, self._hard_until = now + _IDLE_SECONDS, now + _SESSION_SECONDS
            return self._token

    def _check_lease(self, token):
        now = time.monotonic()
        if (self._closed.is_set() or not self._token or not token.isascii()
                or not hmac.compare_digest(token, self._token)
                or now >= min(self._idle_until, self._hard_until)):
            raise RequestError(401, "Select New code on the computer and pair again.")

    def _authenticate(self, token):
        self._check_lease(token)
        if getattr(self.window, "closed", False):
            self._retire_locked()
            raise RequestError(401, "The computer stopped sharing this display.")

    def _watch_sessions(self):
        while not self._closed.wait(0.25):
            with self._state:
                if getattr(self.window, "closed", False) or (
                        self._token and time.monotonic() >= min(self._idle_until, self._hard_until)):
                    self._retire_locked()

    def close(self):
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            self.revoke()
        finally:
            if self._server_thread.is_alive():
                self.http.shutdown()
                self._server_thread.join()
            self.http.server_close()
            if self._watchdog.is_alive():
                self._watchdog.join()

    def read(self, token, path, *, base_id=None):
        if base_id is not None and (path not in _JPEG or not isinstance(base_id, str)
                                    or not _FRAME_ID.fullmatch(base_id)):
            raise RequestError(400, "Invalid base frame.")
        # A retired device must not queue behind cleanup of a different lane.
        with self._state:
            self._check_lease(token)
        with self._task_ops if path in ("/api/tasks", "/api/session") else self._ops:
            with self._state:
                self._authenticate(token)
                base = None
                if base_id is not None:
                    base = _fresh_frame(self._frames, base_id)
            try:
                if path == "/api/frame":
                    result = self.window.frame()
                elif path in _JPEG:
                    if hasattr(self.window, "frame_jpeg"):
                        options = _JPEG[path] if base is None else {**_JPEG[path], "base_id": base_id}
                        result = self.window.frame_jpeg(**options)
                    else:
                        result = dict(self.window.frame())
                        result["image"] = base64.b64decode(result["image"], validate=True)
                        result.setdefault("mime", "image/png")
                    _validate_image(result, base)
                elif path == "/api/tasks":
                    if self.tasks is None:
                        raise RequestError(403, "Chat is disabled on the computer.")
                    result = self.tasks.state()
                elif path == "/api/session":
                    result = self.session_info(self._seq)
                else:
                    raise RequestError(404, "Unknown endpoint.")
                with self._state:
                    self._authenticate(token)
                    now = time.monotonic()
                    if path == "/api/frame" or path in _JPEG:
                        self._frames.append((result["frame_id"], result["width"], result["height"], now))
                    self._idle_until = now + _IDLE_SECONDS
                return result
            except RequestError:
                raise
            except Exception:
                raise RequestError(409, "Status unavailable. Check the shared display or task on the computer.") from None

    def action(self, token, obj, *, task_channel=False):
        with self._state:
            self._check_lease(token)
        with self._task_ops if task_channel else self._ops:
            with self._state:
                self._authenticate(token)
                kind = obj.get("kind")
                if task_channel and kind not in ("task_start", "task_interrupt", "task_decline"):
                    raise RequestError(400, "Unknown task action.")
                if kind == "task_decline" and not task_channel:
                    raise RequestError(400, "Use the task channel.")
                expected = self._task_seq if task_channel else self._seq
                if type(obj.get("seq")) is not int or obj["seq"] != expected:
                    raise RequestError(409, "This action is out of sequence. Refresh the session status.", next_seq=expected)
                next_seq = expected + 1  # Consume before dispatch; a lost ACK cannot replay the action.
                if task_channel:
                    self._task_seq = next_seq
                else:
                    self._seq = next_seq
                frames = list(self._frames)
                if kind == "disconnect":
                    self._retire_locked()
            try:
                if kind != "disconnect":
                    result = self._dispatch(kind, obj, frames, token)
                    with self._state:
                        self._authenticate(token)
                        if kind == "click":
                            self._clicked = True
                        self._idle_until = time.monotonic() + _IDLE_SECONDS
                    return {"next_seq": next_seq, "result": result}
            except RequestError as err:
                err.body["next_seq"] = next_seq
                raise
            except Exception:
                raise RequestError(409, "Action unconfirmed. Check the computer and the latest frame before trying again.", next_seq=next_seq) from None
        # Release _ops before the retirement worker drains callbacks.
        try:
            self._wait_reset()
        except RuntimeError as err:
            raise RequestError(409, str(err), next_seq=next_seq) from None
        return {"next_seq": next_seq, "result": None}

    def _dispatch(self, kind, obj, frames, token):
        if kind in ("click", "text"):
            if not getattr(self.window, "allow_control", True):
                raise RequestError(403, "This display is view only.")
            frame_id = obj.get("frame_id")
            frame = _fresh_frame(frames, frame_id)
            if not frame:
                raise RequestError(409, "This frame is stale. Wait for a new frame and try again.")
            if kind == "click":
                x, y = obj.get("x"), obj.get("y")
                if type(x) is not int or type(y) is not int or not (0 <= x < frame[1] and 0 <= y < frame[2]):
                    raise RequestError(400, "Tap inside the shared display.")
                return self.window.click(frame_id, x, y)
            if not self._clicked:
                raise RequestError(409, "Tap an editable text field on the shared display first.")
            return self.window.type_text(frame_id, _text(obj, is_input=True))
        if kind in ("task_start", "task_interrupt", "task_decline"):
            if self.tasks is None:
                raise RequestError(403, "Chat is disabled on the computer.")
            revision = obj.get("expected_revision")
            # Both entry points drain this lane. Never hold the shared admissions
            # lock while calling a task controller that could be busy.
            with self._task_ops:
                with self._state:
                    self._authenticate(token)
                if type(revision) is not int or self.tasks.state().get("revision") != revision:
                    raise RequestError(409, "The task status changed. Check it before trying again.")
                if kind == "task_decline":
                    approval = obj.get("approval_id")
                    if not isinstance(approval, str) or not 0 < len(approval) <= 128:
                        raise RequestError(400, "Invalid approval identifier.")
                    return self.tasks.decline(approval, expected_revision=revision)
                if kind == "task_start":
                    return self.tasks.start(_text(obj), expected_revision=revision)
                return self.tasks.interrupt(expected_revision=revision)
        raise RequestError(400, "Unknown action.")


def _fresh_frame(frames, frame_id):
    now = time.monotonic()
    return next((f for f in reversed(frames)
                 if f[0] == frame_id and now - f[3] < _FRAME_SECONDS), None)


def _validate_image(frame, base):
    width, height = frame["width"], frame["height"]
    if (frame["mime"] not in ("image/png", "image/jpeg")
            or not _FRAME_ID.fullmatch(frame["frame_id"])
            or not all(type(n) is int and n > 0 for n in (width, height))
            or not isinstance(frame["image"], bytes)):
        raise RequestError(409, "Frame format unavailable.")
    if "rect" not in frame and "base_id" not in frame:
        return
    rect = frame.get("rect")
    if (base is None or frame.get("base_id") != base[0] or frame["frame_id"] == base[0]
            or (width, height) != base[1:3] or frame["mime"] != "image/jpeg"
            or not isinstance(rect, (tuple, list)) or len(rect) != 4
            or not all(type(n) is int for n in rect)):
        raise RequestError(409, "Frame patch does not match the base.")
    x, y, w, h = rect
    if not frame["image"] and (x, y, w, h) == (0, 0, 0, 0):
        return
    if not frame["image"] or not (0 <= x < x + w <= width and 0 <= y < y + h <= height):
        raise RequestError(409, "Invalid frame patch.")


def _text(obj, is_input=False):
    text = obj.get("text")
    limit = 1000 if is_input else 2048
    if (not isinstance(text, str) or not text or (not is_input and not text.strip()) or len(text) > limit
            or any(ord(ch) < 32 and ch not in "\n\t" for ch in text)
            or any(0xd800 <= ord(ch) <= 0xdfff for ch in text)):
        raise RequestError(400, f"Enter 1 to {limit} valid characters.")
    return text
