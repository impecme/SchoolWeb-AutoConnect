"""Optional Windows notification icon for the campus network monitor."""

from __future__ import annotations

import ctypes
import logging
import math
import os
import struct
import subprocess
import threading
from contextlib import ExitStack
from ctypes import wintypes as w
from pathlib import Path
from typing import Callable, Optional

from . import __version__


WINDOW_CLASS = f"SchoolWebAutoConnect.Tray.{os.getpid()}"
CMD_RECONNECT, CMD_LOG = 1001, 1002
CMD_EXIT, CMD_DISABLE = 1003, 1004
CMD_ROAM = 1005
_WM_CLOSE, _WM_COMMAND, _WM_RBUTTONUP = 0x0010, 0x0111, 0x0205
_WM_TRAY, _WM_UPDATE = 0x8001, 0x8002  # WM_APP + 1, 2
_NIM_ADD, _NIM_MODIFY, _NIM_DELETE = 0, 1, 2
_COLORS = {
    "online": 0x069669, "waiting": 0xD88A09, "checking": 0x2378EA,
    "manual": 0x8651D7, "error": 0xDC3545, "offline": 0x64748B,
}

_WndProc = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    w.LPARAM, w.HWND, w.UINT, w.WPARAM, w.LPARAM
)


class _WindowClass(ctypes.Structure):
    _fields_ = [
        ("style", w.UINT), ("lpfnWndProc", _WndProc), ("cbClsExtra", w.INT),
        ("cbWndExtra", w.INT), ("hInstance", w.HINSTANCE), ("hIcon", w.HICON),
        ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH),
        ("lpszMenuName", w.LPCWSTR), ("lpszClassName", w.LPCWSTR),
    ]


class _NotifyIconData(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
        ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
        ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
        ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
        ("guidItem", ctypes.c_ubyte * 16), ("hBalloonIcon", w.HICON),
    ]


class _Win32:
    """Load DLLs only on the tray thread. Handles and message parameters are pointer-sized."""

    def __init__(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        shell = ctypes.WinDLL("shell32", use_last_error=True)

        def bind(name, result, *args, dll=user):
            function = getattr(dll, name)
            function.argtypes = args
            function.restype = result
            setattr(self, name, function)

        bind("GetModuleHandleW", w.HMODULE, w.LPCWSTR, dll=kernel)
        bind("GetSystemDirectoryW", w.UINT, w.LPWSTR, w.UINT, dll=kernel)
        bind("Shell_NotifyIconW", w.BOOL, w.DWORD, ctypes.POINTER(_NotifyIconData), dll=shell)
        bind("RegisterWindowMessageW", w.UINT, w.LPCWSTR)
        bind("RegisterClassW", w.ATOM, ctypes.POINTER(_WindowClass))
        bind("UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)
        bind("CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
             w.INT, w.INT, w.INT, w.INT, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
        bind("DestroyWindow", w.BOOL, w.HWND)
        bind("SetWindowTextW", w.BOOL, w.HWND, w.LPCWSTR)
        bind("DefWindowProcW", w.LPARAM, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        bind("PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        bind("GetMessageW", w.INT, w.LPMSG, w.HWND, w.UINT, w.UINT)
        bind("DispatchMessageW", w.LPARAM, w.LPMSG)
        bind("PostQuitMessage", None, w.INT)
        bind("GetSystemMetrics", w.INT, w.INT)
        bind("CreateIconFromResourceEx", w.HICON, w.LPCVOID, w.DWORD, w.BOOL,
             w.DWORD, w.INT, w.INT, w.UINT)
        bind("DestroyIcon", w.BOOL, w.HICON)
        bind("CreatePopupMenu", w.HMENU)
        bind("AppendMenuW", w.BOOL, w.HMENU, w.UINT, w.WPARAM, w.LPCWSTR)
        bind("GetCursorPos", w.BOOL, w.LPPOINT)
        bind("SetForegroundWindow", w.BOOL, w.HWND)
        bind("TrackPopupMenu", w.BOOL, w.HMENU, w.UINT, w.INT, w.INT, w.INT, w.HWND, w.LPRECT)
        bind("EndMenu", w.BOOL)
        bind("DestroyMenu", w.BOOL, w.HMENU)


def _checked(value):
    if not value:
        raise ctypes.WinError(ctypes.get_last_error())
    return value


def _icon_bits(size: int, color: int) -> bytes:
    """Draw three white signal bars on a rounded tile, on a logical 16px grid."""
    # RT_ICON contains a bitmap header, bottom-up BGRA pixels and a 1-bit AND mask.
    header = struct.pack("<IiiHHIIiiII", 40, size, 2 * size, 1, 32, 0, 0, 0, 0, 0, 0)
    pixels = bytearray()
    scale = size / 16
    for row in reversed(range(size)):
        y = (row + 0.5) / scale
        for column in range(size):
            x = (column + 0.5) / scale
            corner = math.hypot(max(abs(x - 8) - 4, 0), max(abs(y - 8) - 4, 0))
            alpha = round(255 * min(1, max(0, (4 - corner) * scale + 0.5)))
            bar = (3 <= x < 5 and y >= 9) or (7 <= x < 9 and y >= 6) or (11 <= x < 13 and y >= 3)
            rgb = 0xFFFFFF if bar and y < 13 else color
            pixels.extend(struct.pack("<I", alpha << 24 | rgb))
    return header + pixels + bytes(((size + 31) // 32) * 4 * size)


def _tooltip(text: str) -> str:
    status = " ".join(text.replace("\0", " ").split())
    tip = f"SchoolWeb AutoConnect v{__version__}\n{status}"
    # szTip holds 127 UTF-16 code units plus NUL, including any surrogate pairs.
    return tip.encode("utf-16-le", "replace")[:254].decode("utf-16-le", "ignore")


class TrayIcon:
    """The callback runs on the UI thread and should only signal the watch loop."""

    def __init__(self, logger: logging.Logger, on_reconnect: Callable[[], None], log_path: Path,
                 on_stop: Optional[Callable[[bool], None]] = None, roaming=None):
        self._logger = logger
        self._on_reconnect = on_reconnect
        self._on_stop = on_stop
        self._roaming = roaming
        self._log_path = log_path
        self._lock = threading.Lock()
        self._status = ("正在检查网络", "checking")
        self._visible = False
        self._hwnd = None
        self._pending = False
        self._closing = False
        self._thread = threading.Thread(target=self._run, name="schoolweb-tray", daemon=True)

    def __enter__(self):
        try:
            self._thread.start()
        except (RuntimeError, OSError) as error:
            self._logger.warning("无法启动托盘线程：%s", error)
        return self

    def __exit__(self, *exc):
        with self._lock:
            self._closing = True
            if self._hwnd:
                self._api.PostMessageW(self._hwnd, _WM_CLOSE, 0, 0)
        if self._thread.is_alive():
            self._thread.join(timeout=2)
            if self._thread.is_alive():
                self._logger.warning("托盘线程未能及时关闭")

    def update(self, text: str, state: str) -> None:
        """Publish the latest snapshot, including updates before the window exists."""
        with self._lock:
            if self._closing or (self._visible and self._status == (text, state)):
                return
            self._status = (text, state)
            self._visible = False
            if self._hwnd and not self._pending:
                self._pending = bool(self._api.PostMessageW(self._hwnd, _WM_UPDATE, 0, 0))

    def _run(self):
        try:
            with ExitStack() as cleanup:
                api = self._api = _Win32()
                self._taskbar_created = _checked(api.RegisterWindowMessageW("TaskbarCreated"))
                instance = _checked(api.GetModuleHandleW(None))
                # Keep the ctypes callback alive until after UnregisterClassW.
                wc = _WindowClass(lpfnWndProc=_WndProc(self._window_proc),
                                  hInstance=instance, lpszClassName=WINDOW_CLASS)
                _checked(api.RegisterClassW(ctypes.byref(wc)))
                cleanup.callback(api.UnregisterClassW, WINDOW_CLASS, instance)
                # A hidden top-level window receives Explorer's broadcast. HWND_MESSAGE does not.
                hwnd = _checked(api.CreateWindowExW(0, WINDOW_CLASS, "", 0, 0, 0, 0, 0,
                                                   None, None, instance, None))
                cleanup.callback(api.DestroyWindow, hwnd)
                with self._lock:
                    if self._closing:
                        return
                    self._hwnd = hwnd
                cleanup.callback(self._remove_icon, hwnd)
                self._refresh(hwnd, add=True)
                message = w.MSG()
                while (result := api.GetMessageW(ctypes.byref(message), None, 0, 0)):
                    if result == -1:
                        raise ctypes.WinError(ctypes.get_last_error())
                    api.DispatchMessageW(ctypes.byref(message))
        except Exception as error:
            self._logger.warning("系统托盘不可用，监控将继续运行：%s", error)

    def _remove_icon(self, hwnd):
        with self._lock:
            self._hwnd = None
        data = _NotifyIconData(ctypes.sizeof(_NotifyIconData), hwnd, 1)
        self._api.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(data))

    def _refresh(self, hwnd, *, add=False):
        with self._lock:
            self._pending = False
            if self._closing or (self._visible and not add):
                return
            self._visible = False
            text, state = self._status
        api = self._api
        tip = _tooltip(text)
        api.SetWindowTextW(hwnd, tip)
        size = api.GetSystemMetrics(49) or 16  # SM_CXSMICON
        bits = _icon_bits(size, _COLORS.get(state, _COLORS["offline"]))
        icon = _checked(api.CreateIconFromResourceEx(bits, len(bits), True, 0x30000, size, size, 0))
        try:
            # NIF_MESSAGE | NIF_ICON | NIF_TIP. Explorer copies the HICON.
            data = _NotifyIconData(ctypes.sizeof(_NotifyIconData), hwnd, 1, 7, _WM_TRAY, icon, tip)
            action = _NIM_ADD if add else _NIM_MODIFY
            if not api.Shell_NotifyIconW(action, ctypes.byref(data)):
                # Explorer may have gone away, or the icon may already exist after a DPI change.
                retry = _NIM_MODIFY if add else _NIM_ADD
                if not api.Shell_NotifyIconW(retry, ctypes.byref(data)):
                    self._logger.debug("暂时无法显示托盘图标，等待任务栏重建或状态更新")
                    return
            with self._lock:
                # A newer update may already be queued while Explorer handles this call.
                self._visible = self._status == (text, state)
        finally:
            api.DestroyIcon(icon)

    def _window_proc(self, hwnd, message, wparam, lparam):
        try:
            if message == _WM_CLOSE:
                self._api.EndMenu()
                self._api.PostQuitMessage(0)
            elif message in (_WM_UPDATE, self._taskbar_created):
                self._refresh(hwnd, add=message == self._taskbar_created)
            elif message == _WM_TRAY and lparam == _WM_RBUTTONUP and not self._closing:
                self._menu(hwnd)
            elif message == _WM_COMMAND and not lparam and not self._closing:
                if wparam == CMD_RECONNECT:
                    self._on_reconnect()
                elif wparam == CMD_LOG:
                    self._open_log()
                elif wparam == CMD_ROAM and self._roaming is not None:
                    self._roaming.set_enabled(not self._roaming.enabled())
                elif wparam in (CMD_EXIT, CMD_DISABLE) and self._on_stop:
                    self._on_stop(wparam == CMD_DISABLE)
            else:
                return self._api.DefWindowProcW(hwnd, message, wparam, lparam)
        except Exception as error:
            self._logger.warning("处理托盘消息失败：%s", error)
        return 0

    def _menu(self, hwnd):
        api = self._api
        with self._lock:
            text, _ = self._status
        status = _tooltip(text).partition("\n")[2].replace("&", "&&")
        point = w.POINT()
        _checked(api.GetCursorPos(ctypes.byref(point)))
        menu = _checked(api.CreatePopupMenu())
        try:
            _checked(api.AppendMenuW(menu, 0x01, 0, "状态：" + status))  # MF_GRAYED
            _checked(api.AppendMenuW(menu, 0x800, 0, None))  # MF_SEPARATOR
            _checked(api.AppendMenuW(menu, 0, CMD_RECONNECT, "立即重连"))
            if self._roaming is not None and self._roaming.allowed:
                checked = 0x08 if self._roaming.enabled() else 0
                _checked(api.AppendMenuW(menu, checked, CMD_ROAM, "弱信号或故障时自动切换接入点"))
            _checked(api.AppendMenuW(menu, 0, CMD_LOG, "查看日志"))
            _checked(api.AppendMenuW(menu, 0x800, 0, None))
            _checked(api.AppendMenuW(menu, 0, CMD_EXIT, "退出监控（下次登录恢复）"))
            _checked(api.AppendMenuW(menu, 0, CMD_DISABLE, "停用并取消开机启动"))
            api.SetForegroundWindow(hwnd)
            api.TrackPopupMenu(menu, 0x02, point.x, point.y, 0, hwnd, None)  # TPM_RIGHTBUTTON
            api.PostMessageW(hwnd, 0, 0, 0)  # WM_NULL lets a second menu open normally.
        finally:
            api.DestroyMenu(menu)

    def _open_log(self):
        directory = ctypes.create_unicode_buffer(w.MAX_PATH)
        if _checked(self._api.GetSystemDirectoryW(directory, len(directory))) >= len(directory):
            raise OSError("系统目录路径过长")
        notepad = Path(directory.value) / "notepad.exe"
        subprocess.Popen([str(notepad), str(self._log_path.absolute())], shell=False)
