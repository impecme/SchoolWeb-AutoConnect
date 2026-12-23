"""Select a campus IPv4 interface and use it for an opener's TCP connections."""

from __future__ import annotations

import ctypes
import ipaddress
import os
import socket
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Callable, Iterator, Optional, Union
from urllib.request import HTTPHandler, HTTPSHandler


@dataclass(frozen=True)
class CampusLink:
    """IPv4 link identity. Index zero identifies explicit loopback or system mode."""

    index: int
    kind: str
    address: str = ""


_WINDOWS = os.name == "nt"
_LINK_KINDS = {6: "以太网", 71: "WLAN"}  # IF_TYPE_ETHERNET_CSMACD, IF_TYPE_IEEE80211
_IP_UNICAST_IF = 31  # Defined in Winsock ws2ipdef.h even when Python omits the constant.
_DNS_SLOTS = threading.BoundedSemaphore(2)


class ForwardingConflict(OSError):
    """A tunnel can intercept even sockets pinned to a forwarding adapter."""


class _IpInterfaceRow(ctypes.Structure):
    # MIB_IPINTERFACE_ROW through ForwardingEnabled. Reserve space for the
    # rest of the row that GetIpInterfaceEntry writes, including ZoneIndices.
    _fields_ = [
        ("family", ctypes.c_uint16), ("luid", ctypes.c_uint64),
        ("index", ctypes.c_uint32), ("max_reassembly_size", ctypes.c_uint32),
        ("identifier", ctypes.c_uint64), ("min_interval", ctypes.c_uint32),
        ("max_interval", ctypes.c_uint32), ("advertising", ctypes.c_ubyte),
        ("forwarding", ctypes.c_ubyte), ("rest", ctypes.c_ubyte * 214),
    ]


def _forwarding(index: int) -> bool:
    query = ctypes.windll.iphlpapi.GetIpInterfaceEntry
    query.argtypes = [ctypes.POINTER(_IpInterfaceRow)]
    query.restype = ctypes.c_uint32
    row = _IpInterfaceRow(family=socket.AF_INET, index=index)
    return query(ctypes.byref(row)) == 0 and bool(row.forwarding)


def _check_forwarding(index, destination):
    try:
        if not _forwarding(index):
            return
        route = _best_interface(ipaddress.IPv4Address(destination))
        if not route or route == index:
            return
        error, row = _interface_row(route)
        if error or row.kind not in (53, 131) or not _forwarding(route):
            return
    except (AttributeError, OSError):
        return  # The regular socket binding still applies on older Windows versions.
    raise ForwardingConflict("TUN 与物理网卡同时启用了 IPv4 转发")


class _SockaddrIn(ctypes.Structure):
    _fields_ = [
        ("family", ctypes.c_uint16), ("port", ctypes.c_uint16),
        ("ip", ctypes.c_ubyte * 4), ("padding", ctypes.c_ubyte * 8),
    ]


class _SocketAddress(ctypes.Structure):
    _fields_ = [("ptr", ctypes.POINTER(_SockaddrIn)), ("length", ctypes.c_int)]


class _Unicast(ctypes.Structure):
    pass


_Unicast._fields_ = [
    ("header", ctypes.c_uint64), ("next", ctypes.POINTER(_Unicast)),
    ("address", _SocketAddress), ("prefix_origin", ctypes.c_int),
    ("suffix_origin", ctypes.c_int), ("dad_state", ctypes.c_int),
]


class _Adapter(ctypes.Structure):
    pass


# IP_ADAPTER_ADDRESSES_LH through OperStatus. Windows owns the linked lists.
_Adapter._fields_ = [
    ("length", ctypes.c_uint32), ("index", ctypes.c_uint32), ("next", ctypes.POINTER(_Adapter)),
    ("name", ctypes.c_void_p), ("unicast", ctypes.POINTER(_Unicast)),
    ("unused_address_and_name_fields", ctypes.c_void_p * 6),
    ("physical_address", ctypes.c_ubyte * 8), ("address_length", ctypes.c_uint32),
    ("flags", ctypes.c_uint32), ("mtu", ctypes.c_uint32),
    ("kind", ctypes.c_uint32), ("oper_status", ctypes.c_int),
]


class _IfRow(ctypes.Structure):
    # GetIfEntry2 writes a full MIB_IF_ROW2, including both speeds and all counters.
    _fields_ = [
        ("luid", ctypes.c_uint64), ("index", ctypes.c_uint32), ("guid", ctypes.c_ubyte * 16),
        ("alias", ctypes.c_uint16 * 257), ("description", ctypes.c_uint16 * 257),
        ("address_length", ctypes.c_uint32), ("physical_address", ctypes.c_ubyte * 32),
        ("permanent_address", ctypes.c_ubyte * 32), ("mtu", ctypes.c_uint32),
        ("kind", ctypes.c_uint32), ("tunnel", ctypes.c_uint32), ("media", ctypes.c_uint32),
        ("physical_medium", ctypes.c_uint32), ("access", ctypes.c_uint32),
        ("direction", ctypes.c_uint32), ("status_flags", ctypes.c_ubyte),
        ("oper_status", ctypes.c_uint32), ("admin_status", ctypes.c_uint32),
        ("media_connect_state", ctypes.c_uint32), ("network_guid", ctypes.c_ubyte * 16),
        ("connection_type", ctypes.c_uint32), ("speeds_and_counters", ctypes.c_uint64 * 20),
    ]


def _interface_row(index: int) -> tuple[int, _IfRow]:
    query = ctypes.windll.iphlpapi.GetIfEntry2
    query.argtypes = [ctypes.POINTER(_IfRow)]
    query.restype = ctypes.c_uint32
    row = _IfRow()
    row.index = index
    return query(ctypes.byref(row)), row


def _is_hardware(index: int) -> Optional[bool]:
    result, row = _interface_row(index)
    if result == 2:  # ERROR_FILE_NOT_FOUND: the adapter disappeared between the two snapshots.
        return False
    if result:
        return None
    return bool(row.status_flags & 1)  # HardwareInterface


class _Connection(ctypes.Structure):
    # WLAN_CONNECTION_ATTRIBUTES through wlanAssociationAttributes.dot11Ssid.
    # The profile's display name can differ from the actual SSID.
    _fields_ = [
        ("state", ctypes.c_uint32), ("mode", ctypes.c_uint32),
        ("profile", ctypes.c_uint16 * 256),
        ("length", ctypes.c_uint32), ("ssid", ctypes.c_ubyte * 32),
    ]


@contextmanager
def _wlan_client(index: int):
    if not _WINDOWS:
        raise OSError("Windows WLAN unavailable")
    result, row = _interface_row(index)
    if result or row.kind != 71:
        raise OSError("WLAN adapter unavailable")
    wlan = ctypes.WinDLL("wlanapi.dll")
    handle = ctypes.c_void_p()
    open_client = wlan.WlanOpenHandle
    open_client.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
                            ctypes.POINTER(ctypes.c_void_p)]
    if open_client(2, None, ctypes.byref(ctypes.c_uint32()), ctypes.byref(handle)):
        raise OSError("WLAN unavailable")
    try:
        yield wlan, handle, row.guid
    finally:
        wlan.WlanCloseHandle(handle, None)


def _wlan_query(client, opcode, structure):
    wlan, handle, guid = client
    data = ctypes.c_void_p()
    size = ctypes.c_uint32()
    query = wlan.WlanQueryInterface
    query.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                      ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    try:
        if (query(handle, guid, opcode, None, ctypes.byref(size), ctypes.byref(data), None)
                or not data.value or size.value < ctypes.sizeof(structure)):
            raise OSError("WLAN query failed")
        return structure.from_buffer_copy(ctypes.string_at(data, ctypes.sizeof(structure)))
    finally:
        if data.value:
            wlan.WlanFreeMemory(data)


def current_ssid(index: int) -> Optional[bytes]:
    """Read only the current association on the selected adapter, without scanning."""
    try:
        with _wlan_client(index) as client:
            info = _wlan_query(client, 7, _Connection)
            if info.state == 1 and 0 < info.length <= 32:
                return bytes(info.ssid[:info.length])
    except (AttributeError, OSError):
        return None
    return None


def _preferred_addresses(node) -> Iterator[ipaddress.IPv4Address]:
    while node:
        entry = node.contents
        node = entry.next
        address = entry.address
        if entry.dad_state != 4 or not address.ptr or address.length < ctypes.sizeof(_SockaddrIn):
            continue  # IpDadStatePreferred excludes tentative and duplicate DHCP addresses.
        addr = address.ptr.contents
        if addr.family == socket.AF_INET:
            ip = ipaddress.IPv4Address(bytes(addr.ip))
            if not (ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved):
                yield ip


def _link_candidates() -> dict[int, Optional[CampusLink]]:
    query = ctypes.windll.iphlpapi.GetAdaptersAddresses
    query.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                      ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    query.restype = ctypes.c_uint32
    size = ctypes.c_uint32(15 * 1024)
    for _ in range(3):
        buffer = ctypes.create_string_buffer(size.value)
        result = query(socket.AF_INET, 0, None, buffer, ctypes.byref(size))
        if result == 0:
            break
        if result != 111:  # ERROR_BUFFER_OVERFLOW supplies the size for the next attempt.
            return {}
    else:
        return {}

    links = {}
    node = ctypes.cast(buffer, ctypes.POINTER(_Adapter))
    while node:
        adapter = node.contents
        node = adapter.next
        if not adapter.index or adapter.oper_status != 1 or adapter.kind not in _LINK_KINDS:
            continue
        # Enumeration order may change between polls on an adapter with IPv4 aliases.
        address = min(_preferred_addresses(adapter.unicast), default=None)
        if address is None:
            continue
        hardware = _is_hardware(adapter.index)
        if hardware is None:
            # An unclassified adapter also prevents treating another one as the sole candidate.
            links[adapter.index] = None
        elif hardware:
            links[adapter.index] = CampusLink(adapter.index, _LINK_KINDS[adapter.kind], str(address))
    return links


def _best_interface(ip: ipaddress.IPv4Address) -> int:
    query = ctypes.windll.iphlpapi.GetBestInterface
    query.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
    query.restype = ctypes.c_uint32
    index = ctypes.c_uint32()
    destination = ctypes.c_uint32.from_buffer_copy(ip.packed)
    return index.value if query(destination, ctypes.byref(index)) == 0 else 0


def _literal_ipv4(host: str) -> Optional[ipaddress.IPv4Address]:
    host = host.strip().rstrip(".").lower()
    try:
        return ipaddress.IPv4Address("127.0.0.1" if host == "localhost" else host)
    except ipaddress.AddressValueError:
        return None


def _resolve(host, port, timeout):
    # Winsock's synchronous resolver does not observe a socket timeout.
    # Never queue late work or let a worker open a socket after a network change.
    ip = _literal_ipv4(host)
    if ip is not None:
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (str(ip), port))]
    if timeout is None:
        return socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    done = threading.Event()
    result = []

    def lookup():
        try:
            result.extend(socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM))
        except OSError:
            pass
        finally:
            _DNS_SLOTS.release()
            done.set()

    if not _DNS_SLOTS.acquire(blocking=False):
        raise socket.gaierror(socket.EAI_AGAIN, "DNS 查询仍在等待")
    try:
        threading.Thread(target=lookup, name="campus-dns", daemon=True).start()
    except BaseException:
        _DNS_SLOTS.release()
        raise
    if not done.wait(timeout) or not result:
        raise socket.gaierror(socket.EAI_AGAIN, "DNS 查询超时或失败")
    return result


def select_campus_link(portal_host: str) -> Optional[CampusLink]:
    """Prefer the portal's route when physical, or the sole eligible physical link."""
    ip = _literal_ipv4(portal_host)
    if ip is not None and ip.is_loopback:
        return CampusLink(0, "回环", str(ip))
    if not _WINDOWS:
        return CampusLink(0, "系统")

    links = _link_candidates()
    if len(links) <= 1:
        return next(iter(links.values()), None)
    if ip is not None:
        return links.get(_best_interface(ip))
    try:
        answers = _resolve(portal_host, None, 3)
    except OSError:
        return None
    destinations = {ipaddress.IPv4Address(answer[4][0]) for answer in answers}
    routes = {_best_interface(destination) for destination in destinations}
    return links.get(routes.pop()) if len(routes) == 1 else None


def ipv4_link_ready() -> bool:
    """Compatibility check for callers that only need to know if a link is up."""
    return not _WINDOWS or any(_link_candidates().values())


def _connect(get_link, address, timeout, source_address):
    link = get_link()
    if link is None:
        raise OSError("校园网接口未就绪")
    host, port = address
    if link.index == 0 and link.kind == "回环":
        ip = _literal_ipv4(host)
        if ip is None or not ip.is_loopback:
            raise OSError("回环接口只能访问本机")
        return socket.create_connection((str(ip), port), timeout, source_address)
    if link.index == 0 and link.kind == "系统" and not _WINDOWS:
        return socket.create_connection(address, timeout, source_address)
    if not _WINDOWS or not 0 < link.index <= 0xffffffff:
        raise OSError("校园网接口索引无效")

    # Winsock expects the ifIndex as a network-order DWORD, not a native Python int.
    option = link.index.to_bytes(4, "big")
    io_timeout = socket.getdefaulttimeout() if timeout is socket._GLOBAL_DEFAULT_TIMEOUT else timeout
    deadline = time.monotonic() + io_timeout if io_timeout is not None and io_timeout > 0 else None
    last_error = OSError("目标没有可用的 IPv4 地址")
    for _, _, _, _, target in _resolve(host, port, io_timeout):
        _check_forwarding(link.index, target[0])
        attempt_timeout = io_timeout
        if deadline is not None:
            attempt_timeout = deadline - time.monotonic()
            if attempt_timeout <= 0:
                raise TimeoutError("校园网连接超时")
        with ExitStack() as cleanup:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            cleanup.callback(sock.close)
            sock.settimeout(attempt_timeout)
            sock.setsockopt(socket.IPPROTO_IP, _IP_UNICAST_IF, option)
            if source_address:
                sock.bind(source_address)
            try:
                sock.connect(target)
            except OSError as exc:
                last_error = exc
                continue
            if deadline is not None:
                sock.settimeout(io_timeout)  # TLS and response reads retain the caller's timeout.
            cleanup.pop_all()  # http.client takes ownership after connect succeeds.
            return sock
    raise last_error


class _BoundHandler:
    def __init__(self, get_link, **options):
        super().__init__(**options)
        self._open_socket = partial(_connect, get_link)

    def do_open(self, http_class, req, **kwargs):
        def connection(host, **options):
            conn = http_class(host, **options)
            # Keep http.client's CONNECT, TLS context, SNI and hostname verification.
            conn._create_connection = self._open_socket
            return conn

        return super().do_open(connection, req, **kwargs)


class _BoundHTTPHandler(_BoundHandler, HTTPHandler):
    pass


class _BoundHTTPSHandler(_BoundHandler, HTTPSHandler):
    def __init__(self, get_link):
        # Python 3.13's HTTPSHandler normally reads the Windows trust store
        # even when the portal and both discovery endpoints use plain HTTP.
        self._get_link = get_link
        self._context = None
        self._initialized = False

    def https_open(self, req):
        if not self._initialized:
            super().__init__(self._get_link, context=self._context)
            self._initialized = True
        return super().https_open(req)


def bound_handlers(get_link: Callable[[], Optional[CampusLink]]) -> list[Union[HTTPHandler, HTTPSHandler]]:
    """Return build_opener handlers that consult the current link on each connection."""
    return [_BoundHTTPHandler(get_link), _BoundHTTPSHandler(get_link)]
