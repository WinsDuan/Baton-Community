"""Single-controller, text-only client for a pinned Codex App Server over stdio."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

from baton.codex_approval import METHOD as FILE_APPROVAL, decline, rpc_id


SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas" / "codex"
MODEL = "gpt-6.2-sol"
PIPE_WRITE_TIMEOUT = 2.0
NO_HOST_FEATURES = (
    "apps", "plugins", "computer_use", "browser_use", "browser_use_external",
    "in_app_browser", "shell_tool", "unified_exec", "multi_agent", "multi_agent_v2",
    "memories", "hooks", "image_generation", "view_image", "code_mode", "code_mode_host",
    "remote_plugin", "artifact", "tool_suggest", "workspace_dependencies",
)


class ProtocolError(RuntimeError):
    """An authentication, policy, framing or RPC failure (no automatic replay)."""


class CodexInstallationError(ProtocolError):
    """Local executable or schema preflight failed before starting the server."""


class WriteNotAdmitted(Exception):
    """The caller revoked this write before its next nonblocking pipe operation."""


def file_hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _desktop_codex_paths():
    """Look up the current user's official desktop package without launching Codex."""
    if os.name != "nt":
        return []
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        raise CodexInstallationError("Windows SystemRoot is missing. Cannot locate the Codex desktop package.")
    ps_dir = Path(system_root) / "System32/WindowsPowerShell/v1.0"
    script = (
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
        "foreach ($pkg in (Appx\\Get-AppxPackage -Name OpenAI.Codex)) { "
        "if ($pkg.PackageFamilyName -eq 'OpenAI.Codex_2p2nqsd0c76g0' -and $pkg.InstallLocation) "
        "{ [Console]::WriteLine($pkg.InstallLocation) } }"
    )
    env = child_env()
    env["PSModulePath"] = str(ps_dir / "Modules")
    try:
        result = subprocess.run(
            [str(ps_dir / "powershell.exe"), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            env=env, cwd=ps_dir, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        roots = (Path(line) for line in result.stdout.decode("utf-8-sig").splitlines() if line)
        return [root / "app/resources/codex.exe" for root in roots if root.is_absolute()]
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise CodexInstallationError("Cannot look up the Codex desktop package for this Windows user.") from exc


def _codex_candidates():
    if on_path := shutil.which("codex.exe"):
        yield Path(on_path).absolute()
    yield from _desktop_codex_paths()


def pinned_codex():
    try:
        pin = json.loads((SCHEMA_DIR / "pin.json").read_text("utf-8"))
        digests = {pin["exe_sha256"], pin["release_exe_sha256"]}
        if (not isinstance(pin["version"], str) or not all(re.fullmatch("[0-9a-f]{64}", h) for h in digests)
                or set(pin["schemas"]) != {"protocol.json", "protocol.experimental.json"}):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CodexInstallationError("Cannot read the Baton version pin in schemas/codex/pin.json.") from exc
    for name, digest in pin["schemas"].items():
        try:
            actual = file_hash(SCHEMA_DIR / name)
        except OSError as exc:
            raise CodexInstallationError(f"Cannot read the pinned protocol file {name}.") from exc
        if actual != digest:
            raise CodexInstallationError(f"The SHA-256 digest of protocol file {name} does not match the pin.")
    issues = []
    seen = set()
    for exe in _codex_candidates():
        if exe in seen:
            continue
        seen.add(exe)
        try:
            actual = file_hash(exe)
        except FileNotFoundError:
            continue
        except OSError:
            issues.append(f"Cannot read {exe}")
            continue
        if actual in digests:
            return str(exe), pin
        issues.append(f"The SHA-256 digest of {exe} does not match the pin (got {actual[:12]}...)")
    if issues:
        raise CodexInstallationError(f"Baton requires {pin['version']}. {'. '.join(issues)}.")
    raise CodexInstallationError(f"Could not find codex.exe on PATH or in the current user's Codex desktop package. "
                                 f"Baton requires {pin['version']}.")


def child_env():
    # No parent agent IDs, tool pipes, provider credentials or alternate endpoint variables.
    keep = {"PATH", "SYSTEMROOT", "WINDIR", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
            "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "COMMONPROGRAMFILES", "TEMP", "TMP", "COMSPEC", "PATHEXT", "USERNAME",
            "SYSTEMDRIVE", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "CODEX_HOME"}
    return {name: value for name, value in os.environ.items() if name.upper() in keep}


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class CodexSession:
    """Use as a context manager from one controller thread; use a dedicated empty cwd."""

    def __init__(self, synthetic_cwd):
        self.cwd = Path(synthetic_cwd).resolve(strict=True)
        self.proc = None
        self._write_failed = False
        self._wire = queue.Queue(maxsize=512)
        self._id = 0
        self._active = {}
        self._terminal = {}
        # Per-turn maps preserve protocol item order and distinguish draft text from receipts.
        self._answers = {}
        self.on_public_event = None
        self.on_decline_request = None
        self._opening_thread = None
        self._early_public = None
        self._early_count = 0
        self._early_bytes = 0
        self._loaded = set()
        self._mcp_names = []
        self.audit = []

    def record(self, event, **safe_fields):
        self.audit.append(dict(time=utc_now(), event=event, **safe_fields))

    def __enter__(self):
        if hasattr(self, "_owner"):
            raise ProtocolError("each CodexSession is single-use")
        self._owner = threading.get_ident()
        exe, pin = pinned_codex()
        env = child_env()
        def cli(*args):
            out = subprocess.run([exe, *args], cwd=self.cwd, env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=20, check=False)
            return out.returncode, out.stdout.decode("utf-8", "replace").strip()
        if cli("--version") != (0, pin["version"]):
            raise ProtocolError("unexpected Codex CLI version")
        if cli("login", "status") != (0, "Logged in using ChatGPT"):
            raise ProtocolError("ChatGPT login required via official codex login")
        self.record("cli/verified", version=pin["version"], login="chatgpt")
        args = [exe, "app-server", "--listen", "stdio://"]
        for feature in NO_HOST_FEATURES:
            args += ["--disable", feature]
        for setting in (
            'model_provider="openai"', 'forced_login_method="chatgpt"', 'approval_policy="on-request"',
            'approvals_reviewer="user"', 'sandbox_mode="read-only"', 'web_search="disabled"',
            'skills.include_instructions=false', 'cloud.skills.enabled=false', 'project_doc_max_bytes=0',
            'memories.use_memories=false', 'memories.generate_memories=false',
            'include_environment_context=false', 'include_apps_instructions=false',
            'analytics.enabled=false', 'notify=[]', 'shell_environment_policy.inherit="none"',
        ):
            args += ["-c", setting]
        self.proc = subprocess.Popen(args, cwd=self.cwd, env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self._closed = threading.Event()
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()
        try:
            self._request("initialize", {"clientInfo": {"name": "baton", "title": "Baton",
                          "version": "0.1.0"}, "capabilities": {"experimentalApi": True}})
            self._write({"method": "initialized", "params": {}})
            self.record("initialize", transport="stdio", experimentalApi=True)
            account = self._request("account/read", {"refreshToken": False}).get("account")
            if not account or account.get("type") != "chatgpt":
                raise ProtocolError("expected official ChatGPT account")
            self.record("account/read", account_type="chatgpt")
            config = self._request("config/read", {"includeLayers": False, "cwd": str(self.cwd)})["config"]
            unsafe_fields = ("model_instructions_file",
                             "experimental_compact_prompt_file", "compact_prompt", "instructions",
                             "model_catalog_json", "responses_api_metadata")
            official_endpoints = {"openai_base_url": "https://api.openai.com/v1",
                                  "chatgpt_base_url": "https://chatgpt.com/backend-api"}
            if (any(config.get(key) for key in unsafe_fields)
                    or any(config.get(key) and config[key].rstrip("/") != url
                           for key, url in official_endpoints.items())):
                raise ProtocolError("custom endpoint, catalog or instructions need an isolated official login profile")
            self._mcp_names = list(config.get("mcp_servers") or {})
            if any(not re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in self._mcp_names):
                raise ProtocolError("unsupported custom MCP name; use an isolated profile")
            catalog = self._request("model/list", {"modelProvider": "openai", "limit": 100})
            if MODEL not in [item.get("model") for item in catalog["data"]]:
                raise ProtocolError("pinned model is absent from first catalog page")
            self.record("model/list", selected=MODEL, candidates=len(catalog["data"]))
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self.proc is None:
            return
        self._closed.set()
        try:
            if not self.proc.stdin.closed:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
            graceful = True
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                graceful = False
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.record("process/exit", graceful=graceful, exit_code=self.proc.returncode)
        finally:
            self._reader.join(timeout=2)
            self.proc.stdout.close()
            self.proc = None

    def _read_stdout(self):
        stream = self.proc.stdout
        while not self._closed.is_set():
            line = stream.readline(4_194_305)
            try:
                if not line or len(line) > 4_194_304 or not line.endswith(b"\n"):
                    raise ValueError
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError
            except (ValueError, UnicodeError):
                message = None
            while not self._closed.is_set():
                try:
                    self._wire.put(message, timeout=0.2)
                    break
                except queue.Full:
                    continue
            if message is None:
                return

    def _write(self, msg, *, send_guard=None):
        if threading.get_ident() != self._owner or self.proc is None or self._write_failed:
            raise ProtocolError("session is closed or belongs to another controller")
        data = memoryview((json.dumps(msg, ensure_ascii=True) + "\n").encode("ascii"))
        offset = 0
        deadline = time.monotonic() + PIPE_WRITE_TIMEOUT
        guard = send_guard if send_guard is not None else nullcontext()
        try:
            # Python 3.12 supports nonblocking writes on Windows anonymous pipes.
            # Write through the fd exclusively, so no Python flush can block or
            # later complete a partially revoked JSON record.
            fd = self.proc.stdin.fileno()
            os.set_blocking(fd, False)
            while offset < len(data):
                if time.monotonic() >= deadline:
                    raise TimeoutError("stdio write deadline")
                with guard:
                    try:
                        written = os.write(fd, data[offset:])
                    except BlockingIOError:
                        written = 0
                if written:
                    offset += written
                else:
                    time.sleep(.005)
        except Exception as exc:
            if not offset and isinstance(exc, WriteNotAdmitted):
                # Revoked by the caller's admission guard before writing anything.
                raise
            self._write_failed = True
            self.record("stdio/writeFailed", bytes_written=offset)
            # Only the App Server owned by this client. An EOF on a partially
            # written line must not be used to complete a request after revocation.
            if self.proc.poll() is None:
                self.proc.kill()
            raise ProtocolError("stdio write failed; remote outcome unknown") from exc

    def _next(self, deadline, *, idle_ok=False):
        remaining = deadline - time.monotonic()
        try:
            if remaining <= 0 and not idle_ok:
                raise queue.Empty
            msg = self._wire.get(timeout=max(0, remaining))
        except queue.Empty:
            if idle_ok:
                return None
            self.close()
            raise ProtocolError("timeout; remote outcome unknown") from None
        if msg is None:
            self.close()
            raise ProtocolError("stdio disconnected or invalid frame; remote outcome unknown")
        return msg

    def _request(self, method, params, timeout=35, *, send_guard=None):
        if threading.get_ident() != self._owner:
            raise ProtocolError("session belongs to another controller")
        self._id += 1
        request_id = self._id
        self._write({"id": request_id, "method": method, "params": params}, send_guard=send_guard)
        deadline = time.monotonic() + timeout
        while True:
            msg = self._next(deadline)
            if "method" in msg:
                self._event(msg)
                continue
            if type(msg.get("id")) is not int or msg["id"] != request_id or "result" not in msg or "error" in msg:
                error_code = (msg.get("error") or {}).get("code")
                self.close()
                raise ProtocolError(f"{method} RPC failed or mismatched, code={error_code}")
            return msg["result"]

    def _answer_item(self, scope, item_id, event, text):
        items = self._answers.get(scope, {})
        previous = items.get(item_id)
        if event == "delta" and (previous is None or previous[1]):
            return
        if self._opening_thread == scope[0]:
            self._early_count += 1
            self._early_bytes += len(text.encode("utf-8"))
            # A full reply can arrive twice, as deltas and as completed item text.
            if self._early_count > 1024 or self._early_bytes > 32768:
                raise ProtocolError("public events exceeded the pre-receipt buffer")
        if event == "delta":
            text = previous[0] + text
        elif previous is not None:
            if event == "started" or (previous[1] and previous[0] == text):
                return
            if previous[1]:
                raise ProtocolError("completed item changed")
        if (len(items) >= 1024 and previous is None) or len(text.encode("utf-8")) > 16384:
            raise ProtocolError("public response exceeds the item or text limit")
        updated = dict(items)
        updated[item_id] = (text, event == "completed")
        answer = "\n\n".join(part for part, _ in updated.values() if part)
        if len(answer.encode("utf-8")) > 16384:
            raise ProtocolError("public response exceeds 16 KiB")
        self._answers[scope] = updated
        if self.on_public_event and self._opening_thread != scope[0]:
            self.on_public_event(*scope, "message_started" if event == "started" else "answer", answer)

    def _event(self, msg):
        method = msg.get("method")
        p = msg.get("params") or {}
        thread, turn_id = p.get("threadId"), p.get("turnId")
        active = bool(thread and turn_id and self._active.get(thread) == turn_id)
        admitted = bool(thread and turn_id and (active or self._opening_thread == thread)
                        and (thread, turn_id) not in self._terminal)
        if "id" in msg:
            # A paired text viewer may acknowledge a refusal. This path can only emit decline.
            if (active and self.on_decline_request and rpc_id(msg["id"]) and
                    method in {FILE_APPROVAL, "item/commandExecution/requestApproval"}):
                kind = "file change" if method == FILE_APPROVAL else "command"
                self.on_decline_request(thread, turn_id, kind)
                self._write(decline(msg["id"]))
                self.record("server/requestRefused", known_approval=True, decision="decline")
                return
            if method == FILE_APPROVAL and rpc_id(msg["id"]):
                self._write(decline(msg["id"]))
                self.record("server/requestRefused", known_approval=True, decision="decline")
                self.close()
                raise ProtocolError("file change declined by text-only session")
            # No approval UI in text chat. An error answers this exact request.
            self._write({"id": msg["id"], "error": {"code": -32601,
                         "message": "No interactive approval handler in text chat"}})
            self.record("server/requestRefused", known_approval=method in {
                "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                "item/permissions/requestApproval"})
            self.close()
            raise ProtocolError("server initiated a request requiring an interactive client")
        if method in {"turn/started", "turn/completed"}:
            turn = p["turn"]
            key = thread, turn["id"]
            self.record(method, thread_id=thread, turn_id=turn["id"], status=turn["status"])
            if method == "turn/completed" and (self._active.get(thread) == turn["id"] or self._opening_thread == thread):
                self._terminal[key] = turn["status"]
        elif method == "item/agentMessage/delta" and admitted and self.on_public_event:
            if isinstance(p.get("itemId"), str) and isinstance(p.get("delta"), str):
                self._answer_item((thread, turn_id), p["itemId"], "delta", p["delta"])
        elif method in {"item/started", "item/completed"}:
            item = p["item"]
            kind = item.get("type")
            if kind not in {"agentMessage", "reasoning", "userMessage", "plan"}:
                self.close()
                raise ProtocolError("unexpected item in read-only text probe")
            fields = {}
            phase, item_id = item.get("phase"), item.get("id")
            explicit = phase in ("partial_answer", "final_answer") and isinstance(item_id, str) and bool(item_id)
            # Legacy local receipts can omit phase/id. Mobile publication requires an explicit answer phase.
            legacy_local = phase is None and not self.on_public_event and method == "item/completed"
            if admitted and kind == "agentMessage" and (explicit or legacy_local):
                if method == "item/completed":
                    self._answer_item((thread, turn_id), item_id, "completed", item["text"])
                    fields["output_sha256"] = hashlib.sha256(item["text"].encode("utf-8")).hexdigest()
                else:
                    self._answer_item((thread, turn_id), item_id, "started", "")
            elif admitted and isinstance(item_id, str) and item_id in self._answers.get((thread, turn_id), {}):
                raise ProtocolError("public item changed type or phase")
            self.record(method, thread_id=thread, turn_id=p["turnId"], item_type=kind, **fields)

    def _thread_params(self):
        config = {f"mcp_servers.{name}.enabled": False for name in self._mcp_names}
        return {"cwd": str(self.cwd), "model": MODEL, "modelProvider": "openai",
                  "sandbox": "read-only", "approvalPolicy": "on-request", "approvalsReviewer": "user",
                  "developerInstructions": "Answer the user's text request using the information "
                  "in this thread. "
                  "Use no tools or external actions.",
                  "config": config}

    def start_thread(self):
        params = self._thread_params()
        params.update(environments=[], ephemeral=True, allowProviderModelFallback=False)
        result = self._request("thread/start", params)
        return self._validate_thread(result, "thread/start", True)

    def _validate_thread(self, result, method, ephemeral):
        thread = result["thread"]
        if (thread.get("environments") != [] or result.get("instructionSources") != []
                or result.get("sandbox", {}).get("type") != "readOnly"
                or result["sandbox"].get("networkAccess", False)
                or result.get("approvalsReviewer") != "user" or result.get("approvalPolicy") != "on-request"
                or result.get("modelProvider") != "openai" or result.get("model") != MODEL
                or thread.get("ephemeral") is not ephemeral or Path(result["cwd"]).resolve() != self.cwd):
            self.close()
            raise ProtocolError("thread did not confirm expected text-only settings")
        thread_id = thread["id"]
        inventory = self._request("mcpServerStatus/list", {"threadId": thread_id, "limit": 100,
                                                           "detail": "toolsAndAuthOnly"})
        rows = inventory["data"]
        if (inventory.get("nextCursor") or any(
            row.get("runtimeStatus") != "disabled" or row.get("tools") != {}
            or row.get("serverInfo") is not None or row.get("serverCapabilities") is not None
            for row in rows
        )):
            self.close()
            raise ProtocolError("MCP registration is enabled or its status is unknown")
        self._loaded.add(thread_id)
        self.record(method, thread_id=thread_id, model=MODEL, provider="openai",
                    sandbox="readOnly", environments=[], instruction_sources=[], enabled_mcp_servers=0,
                    disabled_mcp_registrations=len(rows),
                    ephemeral=ephemeral, approval_policy="on-request", approvals_reviewer="user")
        return thread_id

    def start_turn(self, thread_id, text, *, send_guard=None):
        if thread_id not in self._loaded or thread_id in self._active:
            raise ProtocolError("thread not loaded or previous turn unresolved")
        if not isinstance(text, str) or not text or len(text.encode("utf-8")) > 32768:
            raise ValueError("supply at most 32 KiB of text")
        self._opening_thread = thread_id
        self._early_public = None
        self._early_count = 0
        self._early_bytes = 0
        try:
            turn = self._request("turn/start", {"threadId": thread_id, "environments": [], "effort": "low",
                                 "serviceTierForTurn": "default",
                                 "input": [{"type": "text", "text": text}]}, send_guard=send_guard)["turn"]["id"]
        finally:
            self._opening_thread = None
        self._active[thread_id] = turn
        key = thread_id, turn
        for store in (self._answers, self._terminal):
            for other in list(store):
                if other[0] == thread_id and other != key:
                    del store[other]
        if key in self._answers and self.on_public_event:
            self._early_public = key
        self.record("turn/start", thread_id=thread_id, turn_id=turn,
                    input_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest())
        return turn

    def interrupt(self, thread_id, turn_id):
        if self._active.get(thread_id) != turn_id:
            raise ProtocolError("interrupt requires the active turn")
        self._request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
        self.record("turn/interrupt", thread_id=thread_id, turn_id=turn_id)

    def poll_turn(self, thread_id, turn_id, timeout=0.1):
        """Process at most one frame; a quiet interval is not a transport failure."""
        if threading.get_ident() != self._owner:
            raise ProtocolError("session belongs to another controller")
        if self._active.get(thread_id) != turn_id:
            raise ProtocolError("wait requires the active turn")
        key = thread_id, turn_id
        if self._early_public == key:
            self._early_public = None
            answer = "\n\n".join(part for part, _ in self._answers[key].values() if part)
            self.on_public_event(*key, "answer", answer)
        if key not in self._terminal:
            msg = self._next(time.monotonic() + timeout, idle_ok=True)
            if msg is not None:
                self._event(msg)
        if key not in self._terminal:
            return None
        del self._active[thread_id]
        parts = self._answers.pop(key, {}).values()
        return self._terminal.pop(key), "\n\n".join(text for text, complete in parts if text and complete)

    def wait_turn(self, thread_id, turn_id, timeout=90):
        deadline = time.monotonic() + timeout
        while True:
            outcome = self.poll_turn(thread_id, turn_id, max(0, deadline - time.monotonic()))
            if outcome is not None:
                return outcome
            if time.monotonic() >= deadline:
                self.close()
                raise ProtocolError("timeout; remote outcome unknown")
