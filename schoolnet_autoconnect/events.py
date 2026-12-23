"""Passive Windows wake-ups for the campus network monitor."""

from __future__ import annotations

import ctypes
import itertools
import logging
import math
import socket
import threading
import time
from collections import deque
from contextlib import ExitStack
from functools import partial

from . import link
from .windows import StopSignal

try:
    import _winapi
except ImportError:
    _winapi = None


_DWORD = ctypes.c_uint32
_HANDLE = ctypes.c_void_p
_CALLBACK = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
_WLAN_ACM = 0x08
_DEBOUNCE = 0.75


# Only the keys of the Windows-owned MIB rows are valid in a notification.
class _Interface(ctypes.Structure):
    _fields_ = [("family", ctypes.c_uint16), ("luid", ctypes.c_uint64), ("index", _DWORD)]


class _Unicast(ctypes.Structure):
    # SOCKADDR_INET is a 28-byte union even for IPv4.
    _fields_ = [("family", ctypes.c_uint16), ("port", ctypes.c_uint16),
                ("ip", ctypes.c_ubyte * 4), ("padding", ctypes.c_ubyte * 20),
                ("luid", ctypes.c_uint64), ("index", _DWORD)]


class _WlanNotification(ctypes.Structure):
    _fields_ = [("source", _DWORD), ("code", _DWORD), ("guid", ctypes.c_ubyte * 16)]


_PowerCallback = _CALLBACK(_DWORD, _HANDLE, _DWORD, _HANDLE)


class _PowerRecipient(ctypes.Structure):
    _fields_ = [("callback", _PowerCallback), ("context", _HANDLE)]


# Windows keeps raw function pointers. Keep the thunks alive for the process
# and retire each context before unregistering, even if cancellation fails.
_tokens = itertools.count(1)
_listeners = {}
_lock = threading.Lock()


def _notify(context, source, change):
    with _lock:
        listener = _listeners.get(context)
        if listener is None:
            return
        now = time.monotonic()
        previous = listener._recent.get(source)
        if previous and previous[0] == change and now - previous[1] < _DEBOUNCE:
            return
        listener._recent[source] = (change, now)
        listener.generation += 1
        if source == "wlan":
            kind = "无线断开" if change[1] == 21 else "无线连接完成"
        elif source == "tunnel":
            kind = "隧道接口移除" if change[1] == 2 else "隧道接口新增"
        elif source == "power":
            kind = "系统唤醒"
        else:
            kind = "IPv4 地址变化" if source is _Unicast else "物理接口变化"
        listener._changes.append((now, kind))
        listener._wake.set()


def _ip_callback(row_type):
    @_CALLBACK(None, _HANDLE, ctypes.POINTER(row_type), _DWORD)
    def changed(context, pointer, change):
        if not pointer or change not in (0, 1, 2):  # parameter, add, delete
            return
        listener = _listeners.get(context)
        if listener is None:
            return
        row = pointer.contents
        # Tunnel changes can affect DNS even on sockets bound to the physical NIC.
        # Wake the consumer only. Never pass a tunnel as a candidate for login.
        kind = row.luid >> 48
        if row.family != socket.AF_INET or not row.index:
            return
        if kind in (53, 131) and change in (1, 2):
            _notify(context, "tunnel", (row.luid, change))
            return
        if kind not in link._LINK_KINDS:
            return
        # WLAN metrics can fluctuate every few seconds without a network
        # transition. Rely on the more precise notifications when available.
        if row_type is _Interface and change == 0 and kind == 71 and listener._wifi_events_ready:
            return
        # Virtual Ethernet can also advertise IF_TYPE_ETHERNET_CSMACD.
        # Only interface removal can leave us without an adapter to query.
        removed = row_type is _Interface and change == 2
        try:
            if not removed and link._is_hardware(row.index) is False:
                return
        except (AttributeError, OSError):
            pass  # Older systems may only provide the interface type.
        address = bytes(row.ip) if row_type is _Unicast else None
        _notify(context, row_type, (row.luid, change, address))

    return changed


_address_changed = _ip_callback(_Unicast)
_interface_changed = _ip_callback(_Interface)


@_CALLBACK(None, ctypes.POINTER(_WlanNotification), _HANDLE)
def _wlan_changed(pointer, context):
    if pointer:
        data = pointer.contents
        if data.source == _WLAN_ACM and data.code in (10, 21):  # connection_complete, disconnected
            _notify(context, "wlan", (bytes(data.guid), data.code))


@_PowerCallback
def _power_changed(context, message, setting):
    if message in (0x07, 0x12):  # PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC
        _notify(context, "power", "resume")
    return 0


def _api(dll, name, *args, result=_DWORD):
    function = getattr(dll, name)
    function.argtypes = args
    function.restype = result
    return function


def _check(status):
    if status:
        raise OSError(status, "Windows notification error")


class _Wake:
    """An unnamed auto-reset event. Repeated sets before a check coalesce."""

    def __init__(self):
        kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        create = _api(kernel, "CreateEventW", _HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p,
                      result=_HANDLE)
        self._set = _api(kernel, "SetEvent", _HANDLE)
        self.handle = create(None, False, False, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def set(self):
        self._set(self.handle)

    def consume(self):
        return _winapi.WaitForSingleObject(self.handle, 0) == _winapi.WAIT_OBJECT_0

    def wait(self, seconds, stop_event):
        # StopSignal owns the first handle. Windows selects it if both are set.
        stop = getattr(stop_event, "_handle", None)
        if isinstance(stop, int) and stop:
            milliseconds = min(0xfffffffe, math.ceil(seconds * 1000))
            result = _winapi.WaitForMultipleObjects((stop, self.handle), False, milliseconds)
            return result == _winapi.WAIT_OBJECT_0 + 1

        # A wait/is_set-only stop signal has no handle for the combined wait.
        deadline = time.monotonic() + seconds
        while not stop_event.is_set():
            remaining = max(0, deadline - time.monotonic())
            milliseconds = min(50, math.ceil(remaining * 1000))
            if _winapi.WaitForSingleObject(self.handle, milliseconds) == _winapi.WAIT_OBJECT_0:
                return True
            if remaining <= 0.05:
                break
        return False

    def close(self):
        _winapi.CloseHandle(self.handle)


class NetworkEvents:
    """Single-consumer listener. Keep the stop signal open throughout wait()."""

    def __init__(self, logger: logging.Logger):
        self._logger = logger
        self.generation = 0
        self._changes = deque(maxlen=16)
        self._wake = None
        self._reconnect = threading.Event()
        self._recent = {}
        self._cleanup = ExitStack()

    def __enter__(self):
        if self._wake is not None:
            raise RuntimeError("NetworkEvents is already active")
        self._reconnect.clear()
        if _winapi is None:
            self._logger.warning("Windows 网络与唤醒通知不可用，将仅定时检查")
            return self
        try:
            self._wake = _Wake()
        except (OSError, AttributeError) as error:
            self._logger.warning("无法创建网络通知事件，将仅定时检查：%s", error)
            return self

        self._cleanup.callback(self._wake.close)
        self._context = next(_tokens)
        self._address_subscribed = False
        self._wifi_events_ready = False
        with _lock:
            _listeners[self._context] = self
        sources, missing = [], []
        try:
            for name, subscribe in (
                ("IPv4 地址", partial(self._ip, "NotifyUnicastIpAddressChange", _address_changed)),
                ("IPv4 接口", partial(self._ip, "NotifyIpInterfaceChange", _interface_changed)),
                ("WLAN 连接与断开", self._wlan),
                ("睡眠恢复", self._power),
            ):
                try:
                    subscribe()
                    sources.append(name)
                except (OSError, AttributeError) as error:
                    missing.append(name)
                    self._logger.debug("无法订阅 %s 通知：%s", name, error)
            if sources:
                detail = "，不可用：" + "、".join(missing) if missing else ""
                self._logger.info("已订阅 Windows 通知：%s%s", "、".join(sources), detail)
            else:
                self._close()
                self._logger.warning("Windows 网络与唤醒通知均不可用，将仅定时检查")
            return self
        except BaseException:
            self._close()
            raise

    def _cancel(self, function, *args):
        try:
            _check(function(*args))
        except OSError as error:
            self._logger.debug("取消 Windows 通知失败：%s", error)

    def _ip(self, name, callback):
        dll = ctypes.WinDLL("iphlpapi.dll")
        cancel = _api(dll, "CancelMibChangeNotify2", _HANDLE)
        register = _api(dll, name, ctypes.c_uint16, type(callback), _HANDLE, ctypes.c_ubyte,
                        ctypes.POINTER(_HANDLE))
        handle = _HANDLE()
        _check(register(socket.AF_INET, callback, self._context, False, ctypes.byref(handle)))
        if callback is _address_changed:
            self._address_subscribed = True
        self._cleanup.callback(self._cancel, cancel, handle)

    def _wlan(self):
        dll = ctypes.WinDLL("wlanapi.dll")
        open_client = _api(dll, "WlanOpenHandle", _DWORD, _HANDLE, ctypes.POINTER(_DWORD),
                           ctypes.POINTER(_HANDLE))
        close = _api(dll, "WlanCloseHandle", _HANDLE, _HANDLE)
        register = _api(dll, "WlanRegisterNotification", _HANDLE, _DWORD, ctypes.c_int,
                        type(_wlan_changed), _HANDLE, _HANDLE, ctypes.POINTER(_DWORD))
        handle = _HANDLE()
        _check(open_client(2, None, ctypes.byref(_DWORD()), ctypes.byref(handle)))
        # WlanCloseHandle drains callbacks on our private client.
        try:
            _check(register(handle, _WLAN_ACM, True, _wlan_changed, self._context, None, None))
        except BaseException:
            self._cancel(close, handle, None)
            raise
        self._cleanup.callback(self._cancel, close, handle, None)
        self._wifi_events_ready = self._address_subscribed

    def _power(self):
        dll = ctypes.WinDLL("powrprof.dll")
        cancel = _api(dll, "PowerUnregisterSuspendResumeNotification", _HANDLE)
        register = _api(dll, "PowerRegisterSuspendResumeNotification", _DWORD,
                        ctypes.POINTER(_PowerRecipient), ctypes.POINTER(_HANDLE))
        self._recipient = _PowerRecipient(_power_changed, self._context)
        handle = _HANDLE()
        _check(register(2, ctypes.byref(self._recipient), ctypes.byref(handle)))  # DEVICE_NOTIFY_CALLBACK
        self._cleanup.callback(self._cancel, cancel, handle)

    def _close(self):
        if self._wake is not None:
            with _lock:
                _listeners.pop(self._context, None)
                self._wake = None
                self._recent.clear()
            # Never hold the callback lock while Windows drains callbacks.
            self._cleanup.close()

    def __exit__(self, *exc):
        self._close()

    def consume(self) -> bool:
        """Take one pending notification without waiting."""
        return self._wake is not None and self._wake.consume()

    def take_changes(self):
        # Only the watch thread logs events. Never copy adapter IDs or addresses.
        with _lock:
            changes = tuple(self._changes)
            self._changes.clear()
        return changes

    def request_reconnect(self) -> None:
        """Coalesce tray clicks and wake the single owner of the HTTP session."""
        with _lock:
            self._reconnect.set()
            if self._wake is not None:
                self._wake.set()

    def take_reconnect(self) -> bool:
        with _lock:
            requested = self._reconnect.is_set()
            self._reconnect.clear()
            return requested

    def wait(self, seconds: float, stop_event: StopSignal) -> bool:
        """True for a notification, False for stop (highest priority) or timeout."""
        seconds = max(0, seconds)
        if self._wake is None:
            # Tray commands still work if Windows notification setup failed.
            deadline = time.monotonic() + seconds
            while not stop_event.is_set():
                remaining = max(0, deadline - time.monotonic())
                if self._reconnect.wait(min(remaining, 0.25)):
                    return not stop_event.is_set()
                if remaining <= 0.25:
                    break
            return False
        return self._wake.wait(seconds, stop_event) and not stop_event.is_set()
