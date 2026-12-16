"""Reassociate a saved campus WLAN profile only after sustained total loss."""

from __future__ import annotations

import ctypes
import time
from urllib.parse import urlsplit

from . import link
from .config import DEFAULT_CONFIG, HBUT_SSIDS, atomic_write, default_config_path
from .portal import NetworkState


_COOLDOWN = 15 * 60
_MIN_OUTAGE = 20
_CONNECTED = 1
_DISCONNECTED = 4


class _Parameters(ctypes.Structure):
    # WLAN_CONNECTION_PARAMETERS with a saved profile and infrastructure BSS.
    _fields_ = [("mode", ctypes.c_uint32), ("profile", ctypes.c_wchar_p),
                ("ssid", ctypes.c_void_p), ("bssids", ctypes.c_void_p),
                ("bss_type", ctypes.c_uint32), ("flags", ctypes.c_uint32)]


class _Profile(ctypes.Structure):
    _fields_ = [("name", ctypes.c_uint16 * 256), ("flags", ctypes.c_uint32)]


def _name(units):
    return bytes(units).decode("utf-16-le").partition("\0")[0]


def _saved_profile(client, profile):
    # Check names only. No need to read profile XML or wireless keys.
    wlan, handle, guid = client
    data = ctypes.c_void_p()
    try:
        if wlan.WlanGetProfileList(handle, guid, None, ctypes.byref(data)) or not data.value:
            return False
        count = ctypes.c_uint32.from_address(data.value).value
        if not 0 < count <= 512:
            return False
        profiles = (_Profile * count).from_address(data.value + 8)
        return any(_name(item.name) == profile for item in profiles)
    finally:
        if data.value:
            wlan.WlanFreeMemory(data)


def _profile(client, ssid):
    info = link._wlan_query(client, 7, link._Connection)
    if (info.state != _CONNECTED or info.mode not in (0, 4) or info.length != len(ssid)
            or bytes(info.ssid[:info.length]) != ssid):
        return ""
    return _name(info.profile)


def _state(client):
    return link._wlan_query(client, 6, ctypes.c_uint32).value


def reassociate(previous, ssid):
    """Request the existing profile on this adapter. Only a subsequent probe confirms recovery."""
    if previous.kind != "WLAN" or ssid not in (s.encode() for s in HBUT_SSIDS):
        return False
    host = urlsplit(DEFAULT_CONFIG["portal_base_url"]).hostname
    if link.select_campus_link(host) != previous:
        return False
    with link._wlan_client(previous.index) as client:
        wlan, handle, guid = client
        profile = _profile(client, ssid)
        if not profile or not _saved_profile(client, profile) or _state(client) != _CONNECTED:
            return False
        connect = wlan.WlanConnect
        params = _Parameters(mode=0, profile=profile, bss_type=1)
        if _profile(client, ssid) != profile or wlan.WlanDisconnect(handle, guid, None):
            return False
        # Disconnect is asynchronous. Do not override another association.
        accepted = False
        for _ in range(40):
            try:
                state = _state(client)
                if state == _CONNECTED:
                    if _profile(client, ssid) != profile:
                        return False
                    if accepted:
                        return True
            except OSError:
                state = None  # The driver may still be changing state.
            if state == _DISCONNECTED:
                if accepted:
                    break
                accepted = not connect(handle, guid, ctypes.byref(params), None)
                if not accepted:
                    break
                time.sleep(1)
            time.sleep(0.1)
        # Retry only the connect request and only if the interface is idle.
        if _state(client) == _DISCONNECTED:
            return not connect(handle, guid, ctypes.byref(params), None)
        return accepted


class WifiRecovery:
    def __init__(self, logger):
        self.logger = logger
        self.attempted = False
        self.repair_started = None
        self.reset()

    def reset(self):
        self.identity = None
        self.first = 0
        self.count = 0

    def online(self, now):
        if self.repair_started is not None:
            self.logger.info("Wi-Fi 重连操作后 %.1f 秒确认网络在线", now - self.repair_started)
            self.repair_started = None
        self.attempted = False

    def observe(self, status, now, *, blocked=False):
        if status.online:
            self.online(now)
        if (blocked or self.attempted or status.state is not NetworkState.UNKNOWN
                or not status.unreachable_ssid or not status.link or status.link.kind != "WLAN"):
            self.reset()
            return False
        identity = status.link, status.unreachable_ssid
        if self.identity != identity:
            self.identity = identity
            self.first, self.count = now, 0
        self.count += 1
        if self.count < 3 or now - self.first < _MIN_OUTAGE:
            return False

        # Persist only the timestamp. A monitor restart must not defeat the cooldown.
        stamp = default_config_path().with_name("wifi-reconnect.timestamp")
        try:
            wall = int(time.time())
            if stamp.exists() and wall - int(stamp.read_bytes()) < _COOLDOWN:
                return False
            atomic_write(stamp, str(wall).encode("ascii"))
            self.attempted = True
            self.logger.warning("校园 Wi-Fi 连续 %d 轮校内外均不可达，尝试重连原网络", self.count)
            if reassociate(*identity):
                self.repair_started = now
                self.logger.info("已请求 Windows 重连原校园 Wi-Fi，等待联网复核")
                return True
            self.logger.warning("未发出校园 Wi-Fi 重连请求，请检查无线连接及保存的配置")
        except (AttributeError, OSError, ValueError) as error:
            self.logger.warning("校园 Wi-Fi 重连未完成（%s），继续探测", type(error).__name__)
        return False
