"""Opt-in roaming on a connected campus WLAN. Never tear down a connection."""

from __future__ import annotations

import ctypes as C
import socket
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import link
from .config import DEFAULT_CONFIG, HBUT_SSIDS, atomic_write
from .recovery import _MIN_OUTAGE, _Parameters, _name, _saved_profile, cooling


_HOST = urlsplit(DEFAULT_CONFIG["portal_base_url"]).hostname
_WEAK = -75
_STRONG = -67
_GAIN = 12
_INTERVAL = 10
_AVOID_SECONDS = 30 * 60
_FILETIME_EPOCH = 11644473600


class _Association(link._Connection):
    # Remaining WLAN_ASSOCIATION_ATTRIBUTES followed by WLAN_SECURITY_ATTRIBUTES.
    _fields_ = [
        ("bss_type", C.c_uint32), ("ap", C.c_ubyte * 6), ("phy", C.c_uint32),
        ("phy_index", C.c_uint32), ("quality", C.c_uint32), ("rx", C.c_uint32),
        ("tx", C.c_uint32), ("secure", C.c_int32), ("one_x", C.c_int32),
        ("auth", C.c_uint32), ("cipher", C.c_uint32),
    ]


class _Bss(C.Structure):
    # Fixed-size WLAN_BSS_ENTRY. Do not follow the variable IE offsets.
    _fields_ = [
        ("length", C.c_uint32), ("ssid", C.c_ubyte * 32), ("phy_index", C.c_uint32),
        ("ap", C.c_ubyte * 6), ("bss_type", C.c_uint32), ("phy", C.c_uint32),
        ("rssi", C.c_int32), ("quality", C.c_uint32), ("reg", C.c_ubyte),
        ("beacon", C.c_uint16), ("timestamp", C.c_uint64), ("host", C.c_uint64),
        ("capability", C.c_uint16), ("frequency", C.c_uint32),
        ("rates_length", C.c_uint32), ("rates", C.c_uint16 * 126),
        ("offset", C.c_uint32), ("size", C.c_uint32),
    ]


class _Desired(C.Structure):
    # DOT11_BSSID_LIST, including its NDIS_OBJECT_HEADER, with exactly one entry.
    _fields_ = [("type", C.c_ubyte), ("revision", C.c_ubyte), ("size", C.c_uint16),
                ("count", C.c_uint32), ("total", C.c_uint32), ("ap", C.c_ubyte * 6)]


@dataclass(frozen=True)
class Association:
    ssid: bytes
    profile: str
    ap: bytes
    secure: bool
    channel: int


@dataclass
class _Fault:
    wifi: link.CampusLink
    association: Association
    first: float
    last: float
    rounds: int = 1


def _valid_ap(ap):
    return len(ap) == 6 and any(ap) and not ap[0] & 1


def _read(client, allowed):
    info = link._wlan_query(client, 7, _Association)
    ssid = bytes(info.ssid[:info.length])
    if (info.state != 1 or info.mode not in (0, 4) or info.bss_type != 1
            or info.length > 32 or ssid not in allowed or not _valid_ap(bytes(info.ap))):
        return None
    profile = _name(info.profile)
    channel = link._wlan_query(client, 8, C.c_uint32).value
    signal = link._wlan_query(client, 0x10000102, C.c_int32).value
    if not profile or not channel or not -100 <= signal <= -10:
        return None
    return Association(ssid, profile, bytes(info.ap), bool(info.secure), channel), signal


def _ssid(value):
    return C.create_string_buffer(len(value).to_bytes(4, "little") + value, 36)


def _candidates(client, current):
    wlan, handle, guid = client
    buf = C.c_void_p()
    try:
        status = wlan.WlanGetNetworkBssList(handle, guid, _ssid(current.ssid), 1,
                                            int(current.secure), None, C.byref(buf))
        if status == 13:  # ERROR_INVALID_DATA can occur while the BSS cache changes.
            return []
        if status or not buf.value:
            raise OSError("无法读取无线接入点")
        size, count = (C.c_uint32 * 2).from_address(buf.value)
        if count > 1024 or size < 8 + count * C.sizeof(_Bss):
            raise OSError("无线接入点列表长度异常")
        records = (_Bss * count).from_address(buf.value + 8)
        now = time.time()
        rows = []
        for entry in records:
            if (entry.bss_type != 1 or entry.length != len(current.ssid)
                    or bytes(entry.ssid[:entry.length]) != current.ssid
                    or bool(entry.capability & 0x10) != current.secure):
                continue
            age = now + _FILETIME_EPOCH - entry.host / 1e7
            if 0 <= age <= 15:
                rows.append((bytes(entry.ap), entry.rssi, entry.frequency // 1000))
        return rows
    finally:
        if buf.value:
            wlan.WlanFreeMemory(buf)


def _choose(current, signal, rows, *, fault=False, only_5g=False):
    # Keep the existing 5 GHz preference. Do not jump to 2.4 GHz from 5 GHz.
    choices = [(ap, dbm, mhz) for ap, dbm, mhz in rows
               if _valid_ap(ap) and ap != current.ap and _STRONG <= dbm <= -10
               and (fault or dbm - signal >= _GAIN)
               and (5000 <= mhz < 5900 or (not fault and not only_5g
                                           and current.channel <= 14 and 2400 <= mhz <= 2500))]
    return max(choices, key=lambda row: (row[2] >= 5000, row[1]), default=None)


def _portal_timeout(wifi):
    """A fresh numeric TCP check via the physical link, without proxy, DNS or credentials."""
    if (not wifi.address or link.select_campus_link(_HOST) != wifi
            or link._forwarding(wifi.index)):
        return False
    try:
        with link._connect(lambda: wifi, (_HOST, 80), 1.5, (wifi.address, 0)):
            return False
    except (TimeoutError, socket.timeout):
        return True
    except OSError:
        # Refusal, route ambiguity and local errors do not confirm a radio fault.
        return False


def _connect(client, current, target):
    wlan, handle, guid = client
    desired = _Desired(0x80, 1, C.sizeof(_Desired), 1, 1)
    desired.ap[:] = target
    ssid = _ssid(current.ssid)
    params = _Parameters(mode=0, profile=current.profile, ssid=C.addressof(ssid),
                         bssids=C.addressof(desired), bss_type=1)
    return wlan.WlanConnect(handle, guid, C.byref(params), None)


class WifiRoaming:
    """Sample on the watch thread without making an HTTP request or logging an AP ID."""

    def __init__(self, config, config_path, logger):
        self.logger = logger
        self.flag = config_path.with_name(config_path.name + ".roaming")
        self.stamp = config_path.with_name("wifi-roaming.timestamp")
        self.directory = config_path.parent
        self.avoid_until = {}
        self.clear_fault()
        names = config.get("campus_ssids")
        self.allowed = {s.encode() for s in HBUT_SSIDS if names is None or s in names}
        if (urlsplit(config.get("portal_base_url", "")).hostname != _HOST
                or not config.get("auto_reconnect_wifi", True)):
            self.allowed.clear()
        self.next_scan = self.next_sample = 0
        self.pending = None
        self.warned = False
        self.last_radio = None
        self.next_weak_report = 0
        self.reset()

    def enabled(self):
        try:
            return bool(self.allowed) and self.flag.read_bytes() == b"1"
        except OSError:
            return False

    def set_enabled(self, value):
        if value and not self.allowed:
            raise ValueError("请先确认已启用校园 Wi-Fi 和 auto_reconnect_wifi")
        atomic_write(self.flag, b"1" if value else b"0")
        self.logger.info("校园 Wi-Fi 弱信号与故障切换已%s", "开启" if value else "关闭")

    def reset(self):
        self.identity = None
        self.since = self.last = 0
        self.count = 0

    def clear_fault(self):
        self.fault = None

    def describe(self, wifi=None):
        """Read-only fault snapshot. A time-stamped prior sample survives link loss."""
        if not self.enabled():
            return ""
        parts = []
        if self.last_radio:
            when, channel, dbm = self.last_radio
            parts.append("{:.1f} 秒前信道 {}，{} dBm".format(time.monotonic() - when, channel, dbm))
        if wifi and wifi.kind == "WLAN":
            try:
                with link._wlan_client(wifi.index) as client:
                    sample = _read(client, self.allowed)
                if sample:
                    parts.append("当前信道 {}，{} dBm".format(sample[0].channel, sample[1]))
            except (OSError, AttributeError, ValueError):
                parts.append("当前信号不可读")
        return "，".join(parts)

    def _available(self, client, current, now):
        self.avoid_until = {ap: until for ap, until in self.avoid_until.items() if until > now}
        return [row for row in _candidates(client, current) if row[0] not in self.avoid_until]

    def recover(self, wifi, ssid, now, stop, wait):
        """Count completed probe rounds, never radio ticks. True means recheck before any fallback."""
        if not self.enabled() or not wifi or wifi.kind != "WLAN" or ssid not in self.allowed or stop():
            self.fault = None
            return False
        try:
            with link._wlan_client(wifi.index) as client:
                sample = _read(client, self.allowed)
                if not sample or sample[0].ssid != ssid:
                    self.fault = None
                    return False
                current, signal = sample
                fault = self.fault
                if (fault is None or fault.wifi != wifi or fault.association != current
                        or now - fault.last > 45):
                    self.fault = _Fault(wifi, current, now, now)
                    return False
                fault.last = now
                fault.rounds += 1
                if fault.rounds < 3 or now - fault.first < _MIN_OUTAGE or cooling(self.directory):
                    return False
                if now >= self.next_scan:
                    self.next_scan = now + 60
                    wlan, handle, guid = client
                    rc = wlan.WlanScan(handle, guid, None, None, None)
                    self.logger.info("连续 %d 轮校内外不可达，信道 %d，%d dBm，寻找 5 GHz 接入点，扫描返回码 %d",
                                     fault.rounds, current.channel, signal, rc)
                    if not rc and wait(3):
                        return True
                if stop() or not self.enabled():
                    return True
                fresh = _read(client, self.allowed)
                if not fresh or fresh[0] != current:
                    return True
                if not _portal_timeout(wifi):
                    self.logger.info("物理 WLAN 门户复核未确认超时，保留连接")
                    return True
                if stop() or not self.enabled():
                    return True
                now = time.monotonic()
                fresh = _read(client, self.allowed)
                if not fresh or fresh[0] != current or link.select_campus_link(_HOST) != wifi:
                    return True
                self.avoid_until[current.ap] = now + _AVOID_SECONDS
                rows = self._available(client, current, now)
                choice = _choose(current, signal, rows, fault=True)
                if not choice:
                    self.logger.info("门户直连复核超时，暂无符合条件的 5 GHz 接入点")
                    return False
                self._request(client, wifi, current, choice, now, stop, fault=True)
                return True
        except (AttributeError, OSError, ValueError) as error:
            self.fault = None
            self.logger.warning("故障切换不可用（%s），继续监测", type(error).__name__)
            return False

    def _verify(self, wifi, current, signal, now):
        if self.pending is None:
            return
        previous, old, target, started = self.pending
        if wifi.index != previous.index or current.ssid != old.ssid or now - started > 60:
            self.logger.info("接入点切换后网络已变化或超过复核时限，无法确认结果")
        elif current.ap == target:
            self.logger.info("已确认切换至目标接入点，信道 %d，信号 %d dBm，网络在线",
                             current.channel, signal)
        elif current.ap != old.ap:
            self.logger.info("Windows 选择了其他接入点，信道 %d，信号 %d dBm", current.channel, signal)
        elif now - started < 20:
            return
        else:
            self.logger.warning("未确认切换至目标接入点，保留现有连接，冷却期间不重试")
        self.pending = None

    def _observe(self, client, wifi, current, signal, now, stop, outage_ssid):
        self.last_radio = now, current.channel, signal
        if outage_ssid is None:
            self._verify(wifi, current, signal, now)
        elif current.ssid != outage_ssid:
            self.reset()
            return False
        if signal > _WEAK or cooling(self.directory):
            self.reset()
            return False
        identity = wifi, current
        if identity != self.identity or now - self.last > 2 * _INTERVAL:
            self.identity, self.since, self.count = identity, now, 0
        self.last = now
        self.count += 1
        if self.count >= 2 and now >= self.next_scan:
            self.next_scan = now + 60
            wlan, handle, guid = client
            if not stop() and self.enabled():
                # Use a normal Windows scan, then read only this SSID's BSS records.
                # A directed scan can leave an invalid cache on the 8852BE.
                rc = wlan.WlanScan(handle, guid, None, None, None)
                self.logger.info("持续弱信号，信道 %d，%d dBm，Windows 扫描返回码 %d",
                                 current.channel, signal, rc)
            return False
        if self.count < 3 or now - self.since < 20:
            return False
        rows = self._available(client, current, now)
        choice = _choose(current, signal, rows, only_5g=outage_ssid is not None)
        if not choice:
            if now >= self.next_weak_report:
                self.next_weak_report = now + 60
                self.logger.info("弱信号未切换，信道 %d，%d dBm，%d 条近期记录中无合适目标",
                                 current.channel, signal, len(rows))
            return False
        return self._request(client, wifi, current, choice, now, stop)

    def _request(self, client, wifi, current, choice, now, stop, *, fault=False):
        target, strength, mhz = choice
        if not _saved_profile(client, current.profile) or link.select_campus_link(_HOST) != wifi:
            self.reset()
            return False
        fresh = _read(client, self.allowed)
        if (not fresh or fresh[0] != current
                or (not fault and (fresh[1] > _WEAK or strength - fresh[1] < _GAIN))
                or stop() or not self.enabled() or cooling(self.directory)):
            self.reset()
            return False
        atomic_write(self.stamp, str(int(time.time())).encode("ascii"))
        self.reset()
        if stop() or not self.enabled():
            return False
        code = _connect(client, current, target)
        if code:
            self.logger.warning("Windows 拒绝接入点切换请求（%d），保留原连接", code)
            return False
        self.pending = wifi, current, target, now
        self.logger.info("%s，已请求切换同名校园 Wi-Fi 接入点，原信道 %d，%d dBm，目标 %d MHz，%d dBm",
                         "故障复核超时" if fault else "持续弱信号", current.channel, fresh[1], mhz, strength)
        return True

    def wait_online(self, wifi, delay, wait, stop_event, *, outage_ssid=None, changed=None):
        """Keep the usual HTTP deadline and let stop/network events preempt sampling."""
        if not wifi or wifi.kind != "WLAN" or not self.enabled():
            self.reset()
            return wait(delay)
        def stop():
            return ((stop_event is not None and stop_event.is_set())
                    or (changed is not None and changed()))

        end = time.monotonic() + delay
        while not stop():
            if self.tick(wifi, stop, outage_ssid=outage_ssid):
                # WlanConnect only accepts a request. Probe even without a WLAN notification.
                return wait(min(5, max(0, end - time.monotonic())))
            if outage_ssid and self.count and time.monotonic() - self.since < 60:
                # A full timeout round already consumed up to 12 s. Do not
                # sleep through the fresh scan window on a weak association.
                end = min(end, time.monotonic() + 2)
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            if wait(min(_INTERVAL, remaining)):
                self.reset()
                return True
            if remaining <= _INTERVAL:
                break
        if changed is not None and changed():
            self.reset()
            return True
        return False

    def tick(self, wifi, stop, *, outage_ssid=None):
        now = time.monotonic()
        if stop() or not self.enabled() or not wifi or wifi.kind != "WLAN":
            self.reset()
            return False
        if now < self.next_sample:
            return False
        self.next_sample = now + _INTERVAL - 0.1
        try:
            with link._wlan_client(wifi.index) as client:
                sample = _read(client, self.allowed)
                if not sample:
                    self.reset()
                    return False
                result = self._observe(client, wifi, *sample, now, stop, outage_ssid)
                if self.warned:
                    self.logger.info("接入点检查已恢复，信道 %d，%d dBm", sample[0].channel, sample[1])
                self.warned = False
                return result
        except Exception as exc:
            self.reset()
            if not self.warned:
                self.logger.warning("接入点检查不可用（%s），保留网络并继续监测", type(exc).__name__)
                self.warned = True
            return False
