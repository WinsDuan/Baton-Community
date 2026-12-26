"""Explicit sharing of one physical Windows display on the unlocked standard desktop."""

import base64
import ctypes as ct
from ctypes import wintypes as wt
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import os
import secrets
import struct
import threading
import time
import unicodedata

from PIL import Image, ImageDraw
import win32api
import win32con as C
import win32gui as G
import win32process
import win32security
import pywintypes

from .win32_display import (WindowUnavailable, _active_desktop, _create_dib, _dpi_context, _function,
                             _gdi, _on_current_desktop, _replace_sel, _send, _user,
                             _GuiInfo, _gui_info, _local_input_tick)


_TTL = 3.5
_TILE = 64
_MAX_EDGE = 1440
_COMPACT_EDGE = 960
_MCU = 16  # JPEG 4:2:0 sampling unit, matching the encoder below.
_POINTER = ((0, 0), (0, 16), (4, 12), (7, 18), (10, 16), (7, 10), (13, 10))
_POINTER_WIDTH = max(x for x, y in _POINTER) + 1
_POINTER_HEIGHT = max(y for x, y in _POINTER) + 1
_AFFINITY = 0x11
_set_affinity = _function(_user, "SetWindowDisplayAffinity", wt.BOOL, wt.HWND, wt.DWORD)
_get_affinity = _function(_user, "GetWindowDisplayAffinity", wt.BOOL, wt.HWND, ct.POINTER(wt.DWORD))
_get_clip = _function(_user, "GetClipCursor", wt.BOOL, ct.POINTER(wt.RECT))
_create_dc = _function(_gdi, "CreateDCW", wt.HDC, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ct.c_void_p)
_bitblt = _function(_gdi, "BitBlt", wt.BOOL, wt.HDC, ct.c_int, ct.c_int, ct.c_int, ct.c_int,
                    wt.HDC, ct.c_int, ct.c_int, wt.DWORD)
_stretch_blt = _function(_gdi, "StretchBlt", wt.BOOL, wt.HDC, ct.c_int, ct.c_int, ct.c_int, ct.c_int,
                         wt.HDC, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.DWORD)
_device_caps = _function(_gdi, "GetDeviceCaps", ct.c_int, wt.HDC, ct.c_int)


class _Mouse(ct.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("data", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("extra", ct.c_size_t)]


class _Input(ct.Structure):
    # MOUSEINPUT is the largest INPUT union member on both Win32 and Win64.
    _fields_ = [("kind", wt.DWORD), ("mouse", _Mouse)]


_send_input = _function(_user, "SendInput", wt.UINT, wt.UINT, ct.POINTER(_Input), ct.c_int)


@contextmanager
def _physical_pixels():
    previous = _dpi_context(-4)  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    if not previous:
        raise WindowUnavailable("Physical display coordinates are unavailable.")
    try:
        yield
    finally:
        _dpi_context(previous)


@dataclass(frozen=True)
class Display:
    device: str
    bounds: tuple
    primary: bool

    @property
    def label(self):
        left, top, right, bottom = self.bounds
        name = self.device.rsplit(chr(92), 1)[-1]
        return f"{name} · {right-left} × {bottom-top}" + (" · Primary" if self.primary else "")


def list_displays():
    with _physical_pixels():
        displays = []
        for handle, _, _ in win32api.EnumDisplayMonitors():
            info = win32api.GetMonitorInfo(handle)
            displays.append(Display(info["Device"], tuple(info["Monitor"]), bool(info["Flags"] & 1)))
        return sorted(displays, key=lambda monitor: (not monitor.primary, monitor.device))


def _pid(hwnd):
    return win32process.GetWindowThreadProcessId(hwnd)[1]


def _protected(hwnd):
    affinity = wt.DWORD()
    return bool(hwnd and G.IsWindow(hwnd) and _pid(hwnd) == os.getpid()
                and _get_affinity(hwnd, ct.byref(affinity)) and affinity.value == _AFFINITY)


def exclude_panel_from_capture(hwnd):
    root = G.GetAncestor(hwnd, 2)  # GA_ROOT
    if not root or _pid(root) != os.getpid() or not _set_affinity(root, _AFFINITY) or not _protected(root):
        raise WindowUnavailable("This Windows session cannot protect the local sharing controls.")
    return root


def _standard_process(pid):
    process = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    try:
        token = win32security.OpenProcessToken(process, C.TOKEN_QUERY)
        try:
            sid, _ = win32security.GetTokenInformation(token, win32security.TokenIntegrityLevel)
            integrity = int(win32security.ConvertSidToStringSid(sid).rsplit("-", 1)[1])
            return (integrity <= 0x2000 and not win32security.GetTokenInformation(token, win32security.TokenElevation)
                    and not win32security.GetTokenInformation(token, win32security.TokenUIAccess))
        finally:
            token.Close()
    finally:
        process.Close()


def _contains(rect, point):
    return rect[0] <= point[0] < rect[2] and rect[1] <= point[1] < rect[3]


def _cursor_marker(image, display, panel):
    """None means unknown, () means definitely hidden, otherwise (x, y, cursor handle)."""
    try:
        flags, handle, point = G.GetCursorInfo()
    except pywintypes.error:
        return None
    # CURSOR_SHOWING only. Hidden and touch-suppressed pointers have no visible marker.
    if flags != 1 or not handle or not _contains(display.bounds, point) or (panel and _contains(panel, point)):
        return ()
    left, top, right, bottom = display.bounds
    x = (point[0] - left) * image.width // (right - left)
    y = (point[1] - top) * image.height // (bottom - top)
    return x, y, handle


def _panel_rect(hwnd):
    return G.GetWindowRect(hwnd) if G.IsWindowVisible(hwnd) and not G.IsIconic(hwnd) else None


def _copy_pixels(source, width, height, output_size=None):
    dc = bitmap = old = None
    out_width, out_height = output_size or (width, height)
    try:
        dc = G.CreateCompatibleDC(source)
        header = struct.pack("<IiiHHIIiiII", 40, out_width, -out_height, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ct.c_void_p()
        bitmap = _create_dib(dc, header, 0, ct.byref(bits), None, 0)
        if not bitmap or not bits.value:
            raise WindowUnavailable("Could not allocate a display frame.")
        old = G.SelectObject(dc, bitmap)
        if (width, height) == (out_width, out_height):
            copied = _bitblt(dc, 0, 0, width, height, source, 0, 0, 0x40CC0020)
        else:
            if not _gdi.SetStretchBltMode(wt.HDC(dc), 4):  # HALFTONE
                raise WindowUnavailable("Cannot scale the display.")
            if not _gdi.SetBrushOrgEx(wt.HDC(dc), 0, 0, None):
                raise WindowUnavailable("Cannot align the scaled display.")
            copied = _stretch_blt(dc, 0, 0, out_width, out_height, source, 0, 0, width, height, 0x40CC0020)
        if not copied or not _gdi.GdiFlush():
            raise WindowUnavailable("Windows could not capture this display.")
        pixels = (ct.c_ubyte * (out_width * out_height * 4)).from_address(bits.value)
        return Image.frombytes("RGB", (out_width, out_height), pixels, "raw", "BGRX")
    finally:
        if old:
            G.SelectObject(dc, old)
        if bitmap:
            G.DeleteObject(bitmap)
        if dc:
            G.DeleteDC(dc)


def _capture_surface(source, display, mask, *, max_edge=None):
    left, top, right, bottom = display.bounds
    width, height = right-left, bottom-top
    edge = _MAX_EDGE if max_edge is None else max_edge
    intersects = mask and mask[0] < right and mask[2] > left and mask[1] < bottom and mask[3] > top
    if not intersects:
        scale = min(1.0, edge / max(width, height))
        size = max(1, round(width * scale)), max(1, round(height * scale))
        if size == (width, height):
            return _copy_pixels(source, width, height)
        try:
            return _copy_pixels(source, width, height, size)
        except WindowUnavailable:
            # Some display drivers cannot stretch the selected DC. Use the
            # established full-resolution copy of the same authorized source.
            pass
    image = _copy_pixels(source, width, height)
    if intersects:
        # Redact the local panel before any resampling. A scaled-only mask could leak edge pixels.
        ImageDraw.Draw(image).rectangle((mask[0]-left, mask[1]-top, mask[2]-left-1, mask[3]-top-1),
                                        fill=(38, 38, 38))
    image.thumbnail((edge, edge), Image.Resampling.BILINEAR)
    return image


def _capture(display, mask, *, max_edge=None):
    left, top, right, bottom = display.bounds
    width, height = right - left, bottom - top
    if min(width, height) < 2 or width * height > 34_000_000:
        raise WindowUnavailable("Display dimensions are unsupported.")
    # The source DC addresses this specific monitor; (0, 0) is its physical origin.
    source = _create_dc("DISPLAY", display.device, None, None)
    if not source:
        raise WindowUnavailable("Could not open the selected display.")
    try:
        if (_device_caps(source, 8), _device_caps(source, 10)) != (width, height):
            raise WindowUnavailable("The selected display changed.")
        return _capture_surface(source, display, mask, max_edge=max_edge)
    finally:
        G.DeleteDC(source)


def _focus():
    root = G.GetForegroundWindow()
    if not root:
        return None
    thread, pid = win32process.GetWindowThreadProcessId(root)
    info = _GuiInfo()
    info.size = ct.sizeof(info)
    if not _gui_info(thread, ct.byref(info)) or not _standard_process(pid):
        raise WindowUnavailable("The foreground window is unavailable.")
    return (root, pid, info.focus, info.capture, info.menu, info.move, _local_input_tick())


def _hit(point, panel, focus):
    clip = wt.RECT()
    if (not _get_clip(ct.byref(clip)) or not _contains((clip.left, clip.top, clip.right, clip.bottom), point)
            or any(focus[3:6]) or (panel and _contains(panel, point))
            or any(win32api.GetAsyncKeyState(key) & 0x8000 for key in
                   (C.VK_SHIFT, C.VK_CONTROL, C.VK_MENU, C.VK_LWIN, C.VK_RWIN,
                    C.VK_LBUTTON, C.VK_RBUTTON, C.VK_MBUTTON, C.VK_XBUTTON1, C.VK_XBUTTON2))):
        raise WindowUnavailable("Close menus, release modifiers and select a regular application on the computer.")
    hwnd = G.WindowFromPoint(point)
    root = G.GetAncestor(hwnd, 2) if hwnd else None
    if not root or not G.IsWindowEnabled(hwnd) or not G.IsWindowVisible(hwnd) or not _on_current_desktop(root):
        raise WindowUnavailable("This point cannot receive input.")
    thread, pid = win32process.GetWindowThreadProcessId(hwnd)
    if pid == os.getpid() or _pid(root) != pid or not _standard_process(pid):
        raise WindowUnavailable("This window cannot receive remote input.")
    return (hwnd, root, thread, pid)


def _editable(hit, focus):
    hwnd, root, _, pid = hit
    return (focus[:3] == (root, pid, hwnd) and not any(focus[3:6]) and G.GetClassName(hwnd).lower() == "edit"
            and not G.GetWindowLong(hwnd, C.GWL_STYLE) & (C.ES_READONLY | C.ES_PASSWORD)
            and not _send(hwnd, 0x00D2))  # EM_GETPASSWORDCHAR


def _absolute(point, layout):
    left = min(m.bounds[0] for m in layout)
    top = min(m.bounds[1] for m in layout)
    width = max(m.bounds[2] for m in layout) - left
    height = max(m.bounds[3] for m in layout) - top
    if max(width, height) > 65536:
        raise WindowUnavailable("The virtual desktop cannot be mapped to absolute mouse coordinates.")
    # Pick the middle of the 16-bit bin for each physical pixel.
    return (((point[0] - left) * 65536 + 32768) // width,
            ((point[1] - top) * 65536 + 32768) // height)


def _system_click(point, layout):
    dx, dy = _absolute(point, layout)
    events = (_Input * 3)()
    events[0].mouse = _Mouse(dx, dy, 0, 0xC001, 0, 0)  # absolute move on entire virtual desktop
    events[1].mouse.flags = C.MOUSEEVENTF_LEFTDOWN
    events[2].mouse.flags = C.MOUSEEVENTF_LEFTUP
    sent = _send_input(3, events, ct.sizeof(_Input))
    if sent != 3:
        if sent == 2:
            _send_input(1, ct.byref(events[2]), ct.sizeof(_Input))
        raise WindowUnavailable("Windows did not accept the complete click.")


def _tile(image, x, y):
    left, top = x * _TILE, y * _TILE
    area = image.crop((left, top, min(left+_TILE, image.width), min(top+_TILE, image.height)))
    return hashlib.sha256(area.tobytes()).digest()


@dataclass
class _Frame:
    key: str
    at: float
    size: tuple
    max_edge: int | None
    focus: tuple | None
    panel: tuple | None
    tiles: dict
    quality: int
    cursor: tuple | None

    def changed_rect(self, base):
        """Return a single JPEG patch, a zero-sized refresh, or None for a full frame."""
        # Local input ticks change when the mouse moves. They belong to the new
        # input proof, not to the geometric compatibility of the JPEG canvases.
        if (base is None or time.monotonic() - base.at >= _TTL or not self.focus or not base.focus
                or self.focus[:6] != base.focus[:6]
                or self.size != base.size or self.max_edge != base.max_edge or self.panel != base.panel
                or self.quality != base.quality or self.cursor is None or base.cursor is None
                or not self.tiles or self.tiles.keys() != base.tiles.keys()):
            return None
        dirty = [(x * _TILE, y * _TILE, (x+1) * _TILE, (y+1) * _TILE)
                 for (x, y), digest in self.tiles.items() if digest != base.tiles[x, y]]
        if not dirty and self.cursor == base.cursor:
            return [0, 0, 0, 0]
        # Always repaint both ends of a move. The marker is absent from click hashes.
        if self.cursor != base.cursor:
            for marker in (base.cursor, self.cursor):
                if marker:
                    x, y, _ = marker
                    dirty.append((x, y, x + _POINTER_WIDTH, y + _POINTER_HEIGHT))
        width, height = self.size
        left, top = min(r[0] for r in dirty), min(r[1] for r in dirty)
        right, bottom = max(r[2] for r in dirty), max(r[3] for r in dirty)
        if self.cursor and self.cursor == base.cursor:
            # A stationary pointer straddling a dirty tile must not be clipped.
            x, y, _ = self.cursor
            if x < right and x + _POINTER_WIDTH > left and y < bottom and y + _POINTER_HEIGHT > top:
                left, top = min(left, x), min(top, y)
                right, bottom = max(right, x + _POINTER_WIDTH), max(bottom, y + _POINTER_HEIGHT)
        left, top = left // _MCU * _MCU, top // _MCU * _MCU
        right = min(width, (right + _MCU - 1) // _MCU * _MCU)
        bottom = min(height, (bottom + _MCU - 1) // _MCU * _MCU)
        if (right-left) * (bottom-top) > width * height * .55:
            return None
        return [left, top, right-left, bottom-top]


def _encode_jpeg(image, frame, rect):
    left = top = 0
    if rect is not None:
        left, top, width, height = rect
        if not width:
            return b""
        image = image.crop((left, top, left + width, top + height))
    elif frame.cursor:
        image = image.copy()
    if frame.cursor:
        x, y, _ = frame.cursor
        pointer = [(x - left + dx, y - top + dy) for dx, dy in _POINTER]
        ImageDraw.Draw(image).polygon(pointer, fill="white", outline="black")
    encoded = io.BytesIO()
    image.save(encoded, "JPEG", quality=frame.quality, subsampling=2)
    return encoded.getvalue()


class DisplayTarget:
    def __init__(self, display, *, panel_hwnd, allow_control=False):
        self.display = display
        self._panel = panel_hwnd
        self._control = allow_control is True
        self._lock = threading.RLock()
        self._ended = threading.Event()
        self._frames = deque(maxlen=8)
        self._editor = None
        self._layout = list_displays()
        if display not in self._layout or not _standard_process(os.getpid()) or self.closed:
            raise WindowUnavailable("Select an available display from an unlocked, standard Windows session.")

    @property
    def allow_control(self):
        return self._control

    @property
    def closed(self):
        # Task status and revocation must not wait behind a frame capture. Once
        # any observer sees authorization lapse, later checks cannot reopen it.
        if not self._ended.is_set():
            try:
                if not (_active_desktop() and _protected(self._panel) and self._layout == list_displays()):
                    self._ended.set()
            except Exception:
                self._ended.set()
        return self._ended.is_set()

    def _check(self):
        if self.closed:
            self.reset_input()
            raise WindowUnavailable("Display sharing ended. Select the display again on the computer.")

    def _snapshot(self, *, max_edge=None):
        self._check()
        focus, panel = _focus(), _panel_rect(self._panel)
        image = (_capture(self.display, panel) if max_edge is None
                 else _capture(self.display, panel, max_edge=max_edge))
        self._check()
        latest = _focus()
        if panel != _panel_rect(self._panel):
            raise WindowUnavailable("The display changed. Refresh the frame.")
        return image, focus if focus == latest else None, panel

    def frame(self):
        result = self.frame_jpeg()
        result["image"] = base64.b64encode(result["image"]).decode("ascii")
        return result

    def frame_jpeg(self, *, quality=75, max_edge=None, base_id=None):
        if quality not in (55, 75):
            raise ValueError("Unsupported display quality")
        if max_edge is not None and (type(max_edge) is not int or max_edge not in (_COMPACT_EDGE, _MAX_EDGE)):
            raise ValueError("Unsupported display size")
        with self._lock, _physical_pixels():
            at = time.monotonic()
            image, focus, panel = self._snapshot() if max_edge is None else self._snapshot(max_edge=max_edge)
            key = secrets.token_urlsafe(18)
            tiles = {}
            # View-only clients opt in on the first base request. Their first
            # full frame stays cheap and the next full reply seeds patch hashes.
            if (self._control or base_id) and focus is not None:
                tiles = {(x, y): _tile(image, x, y) for y in range((image.height+_TILE-1)//_TILE)
                         for x in range((image.width+_TILE-1)//_TILE)}
            frame = _Frame(key, at, image.size, max_edge, focus, panel, tiles, quality,
                           _cursor_marker(image, self.display, panel))
            base = next((old for old in reversed(self._frames) if old.key == base_id), None) if base_id else None
            rect = frame.changed_rect(base)
            result = {"frame_id": key, "image": _encode_jpeg(image, frame, rect),
                      "width": image.width, "height": image.height, "mime": "image/jpeg",
                      "captured_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
            if rect is not None:
                result.update(base_id=base.key, rect=rect)
            self._frames.append(frame)
            return result

    def _take(self, key):
        self._check()
        frame = next((f for f in self._frames if f.key == key), None)
        self._frames.clear()
        if not self._control or not frame or frame.focus is None or time.monotonic() - frame.at >= _TTL:
            raise WindowUnavailable("Input requires permission and a fresh frame.")
        return frame

    def click(self, frame_id, x, y):
        with self._lock, _physical_pixels():
            self._editor = None
            frame = self._take(frame_id)
            width, height = frame.size
            if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height):
                raise WindowUnavailable("Point outside the shared display.")
            # The next poll can change resolution while a tap is travelling to the host.
            # Recheck this frame's pixels at the scale seen by the operator.
            image, focus, panel = (self._snapshot() if frame.max_edge is None
                                   else self._snapshot(max_edge=frame.max_edge))
            tile = x // _TILE, y // _TILE
            if (image.size != frame.size or focus != frame.focus or panel != frame.panel
                    or _tile(image, *tile) != frame.tiles[tile]):
                raise WindowUnavailable("The window or pixels at this point changed. Tap a fresh frame.")
            left, top, right, bottom = self.display.bounds
            point = (left + (2*x+1)*(right-left)//(2*width), top + (2*y+1)*(bottom-top)//(2*height))
            hit = _hit(point, panel, focus)
            native_edit = G.GetClassName(hit[0]).lower() == "edit"
            self._check()
            if (_focus() != focus or _panel_rect(self._panel) != panel or _hit(point, panel, focus) != hit
                    or time.monotonic() - frame.at >= _TTL):
                raise WindowUnavailable("Input target changed.")
            try:
                _system_click(point, self._layout)
            except Exception:
                self.close()
                raise
            # Only a click on an actual native edit control can arm typed text.
            if native_edit:
                for _ in range(4):
                    # The recipient may be processing activation, may close itself, or may
                    # take pointer capture temporarily. The mouse click is already dispatched.
                    try:
                        self._check()
                        current = _focus()
                        if (current and _editable(hit, current)
                                and _hit(point, _panel_rect(self._panel), current) == hit):
                            self._editor = (point, hit, current)
                            break
                    except (pywintypes.error, WindowUnavailable):
                        break
                    time.sleep(.015)
            return {"editable": self._editor is not None}

    def type_text(self, frame_id, text):
        with self._lock, _physical_pixels():
            frame = self._take(frame_id)
            if (not self._editor or not isinstance(text, str) or not 1 <= len(text) <= 1000
                    or any(unicodedata.category(ch) in ("Cc", "Cs") for ch in text)):
                raise WindowUnavailable("Tap an ordinary native text field and enter printable text.")
            point, hit, expected = self._editor
            current = _focus()
            panel = _panel_rect(self._panel)
            if (current != frame.focus or current != expected or panel != frame.panel or
                    _hit(point, panel, current) != hit or not _editable(hit, current)):
                self._editor = None
                raise WindowUnavailable("The editing target changed. Tap the field again.")
            self._check()
            if _focus() != current or time.monotonic() - frame.at >= _TTL:
                self._editor = None
                raise WindowUnavailable("Editing focus changed.")
            buf = ct.create_unicode_buffer(text)
            self._editor = None
            _send(hit[0], _replace_sel, 1, ct.addressof(buf))
            if _focus() == current:
                self._editor = (point, hit, current)
            return {"editable": self._editor is not None}

    def reset_input(self):
        with self._lock:
            self._frames.clear()
            self._editor = None

    def close(self):
        self._ended.set()
        self.reset_input()
