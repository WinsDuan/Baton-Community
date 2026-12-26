"""Win32 bindings for desktop state, display capture and input checks."""
import ctypes as ct
from ctypes import wintypes as wt

import pywintypes
import win32con as C
import win32service
import win32ts


class WindowUnavailable(RuntimeError):
    """Expired frame, closed target, unsupported window or inactive desktop."""


def _function(dll, name, result, *args):
    func = getattr(dll, name)
    func.restype, func.argtypes = result, args
    return func


_user = ct.WinDLL("user32", use_last_error=True)
_gdi = ct.WinDLL("gdi32", use_last_error=True)
_send_timeout = _function(_user, "SendMessageTimeoutW", ct.c_ssize_t, wt.HWND,
                          wt.UINT, ct.c_size_t, ct.c_ssize_t, wt.UINT, wt.UINT,
                          ct.POINTER(ct.c_size_t))
_create_dib = _function(_gdi, "CreateDIBSection", wt.HBITMAP, wt.HDC, ct.c_void_p,
                        wt.UINT, ct.POINTER(ct.c_void_p), wt.HANDLE, wt.DWORD)
_dpi_context = _function(_user, "SetThreadDpiAwarenessContext", wt.HANDLE, wt.HANDLE)
_dwm_attribute = _function(ct.WinDLL("dwmapi"), "DwmGetWindowAttribute", wt.LONG, wt.HWND,
                           wt.DWORD, ct.c_void_p, wt.DWORD)
_replace_sel = 0x00C2


class _SessionFlags(ct.Structure):
    _fields_ = [("session", wt.DWORD), ("state", wt.DWORD), ("flags", wt.LONG)]


class _SessionData(ct.Union):
    # WTSINFOEX_LEVEL1_W includes LARGE_INTEGER fields after this prefix.
    _fields_ = [("prefix", _SessionFlags), ("alignment", ct.c_longlong)]


class _SessionInfo(ct.Structure):
    _fields_ = [("level", wt.DWORD), ("data", _SessionData)]


_wts = ct.WinDLL("wtsapi32")
_session_info = _function(_wts, "WTSQuerySessionInformationW", wt.BOOL, wt.HANDLE, wt.DWORD,
                          wt.DWORD, ct.POINTER(ct.c_void_p), ct.POINTER(wt.DWORD))
_wts_free = _function(_wts, "WTSFreeMemory", None, ct.c_void_p)


def _unlocked_session():
    raw, length = ct.c_void_p(), wt.DWORD()
    if not _session_info(None, 0xffffffff, 25, ct.byref(raw), ct.byref(length)):
        return False
    try:
        if not raw.value or length.value < ct.sizeof(_SessionInfo):
            return False
        info = _SessionInfo.from_address(raw.value)
        return info.level == 1 and info.data.prefix.state == win32ts.WTSActive and info.data.prefix.flags == 1
    finally:
        _wts_free(raw)


def _active_desktop():
    try:
        desktop = win32service.OpenInputDesktop(0, False, C.DESKTOP_READOBJECTS)
        try:
            return win32service.GetUserObjectInformation(desktop, C.UOI_NAME) == "Default" and _unlocked_session()
        finally:
            desktop.CloseDesktop()
    except pywintypes.error:
        return False


def _on_current_desktop(hwnd):
    # DWM cloaks a visible-style window when its virtual desktop is inactive.
    cloaked = wt.DWORD()
    return _dwm_attribute(hwnd, 14, ct.byref(cloaked), ct.sizeof(cloaked)) == 0 and cloaked.value == 0


def _send(hwnd, msg, wp=0, lp=0):
    value = ct.c_size_t()
    if not _send_timeout(hwnd, msg, wp, lp, 0x23, 400, ct.byref(value)):
        raise WindowUnavailable("The window did not respond in time. Check it on the computer.")
    return value.value


class _GuiInfo(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("flags", wt.DWORD), ("active", wt.HWND),
                ("focus", wt.HWND), ("capture", wt.HWND), ("menu", wt.HWND),
                ("move", wt.HWND), ("caret", wt.HWND), ("caret_rect", wt.RECT)]


_gui_info = _function(_user, "GetGUIThreadInfo", wt.BOOL, wt.DWORD, ct.POINTER(_GuiInfo))


class _LastInput(ct.Structure):
    _fields_ = [("size", wt.UINT), ("tick", wt.DWORD)]


def _local_input_tick():
    state = _LastInput(ct.sizeof(_LastInput), 0)
    if not _user.GetLastInputInfo(ct.byref(state)):
        raise WindowUnavailable("Cannot verify that local input has stopped.")
    return state.tick
