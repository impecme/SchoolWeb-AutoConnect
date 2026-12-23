import ctypes
import ipaddress
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from urllib.error import URLError
from urllib.request import HTTPHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from schoolnet_autoconnect import link
from schoolnet_autoconnect.link import CampusLink, bound_handlers, select_campus_link


WLAN = CampusLink(5, "WLAN", "10.0.0.4")
WIRED = CampusLink(17, "以太网", "192.168.1.9")
PORTAL = "172.16.54.18"


class WifiNameTests(unittest.TestCase):
    def test_association_uses_selected_adapter_and_frees_native_memory(self):
        row = link._IfRow()
        row.kind = 71
        row.guid[0] = 32
        connected = link._Connection(state=1)
        name = "校园网".encode()
        connected.length = len(name)
        connected.ssid[:len(name)] = name
        def query(handle, guid, opcode, reserved, size, data, kind):
            self.assertEqual((guid[0], opcode), (32, 7))
            ctypes.cast(size, ctypes.POINTER(ctypes.c_uint32))[0] = ctypes.sizeof(connected)
            ctypes.cast(data, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(connected)
            return 0
        wlan = Mock()
        wlan.WlanOpenHandle.return_value = 0
        wlan.WlanQueryInterface.side_effect = query
        with patch.object(link, "_WINDOWS", True), patch.object(
            link, "_interface_row", return_value=(0, row)
        ) as get_row, patch.object(ctypes, "WinDLL", return_value=wlan, create=True):
            self.assertEqual(link.current_ssid(5), name)
            get_row.assert_called_once_with(5)
            connected.state = 4
            self.assertIsNone(link.current_ssid(5))
            connected.state = 1
            connected.length = 33
            self.assertIsNone(link.current_ssid(5))
            wlan.WlanQueryInterface.side_effect = None
            wlan.WlanQueryInterface.return_value = 5
            self.assertIsNone(link.current_ssid(5))
        self.assertEqual(wlan.WlanFreeMemory.call_count, 3)
        self.assertEqual(wlan.WlanCloseHandle.call_count, 4)


def adapter(index, kind, addresses, *, up=True, next_adapter=None):
    """Build the Windows linked structures in Python-owned memory."""
    row = link._Adapter()
    row.index, row.kind, row.oper_status = index, kind, 1 if up else 2
    if next_adapter is not None:
        row.next = ctypes.pointer(next_adapter)
    head = ctypes.POINTER(link._Unicast)()
    for ip, dad_state in reversed(addresses):
        addr = link._SockaddrIn()
        addr.family = socket.AF_INET
        addr.ip[:] = socket.inet_aton(ip)
        entry = link._Unicast()
        entry.address = link._SocketAddress(ctypes.pointer(addr), ctypes.sizeof(addr))
        entry.dad_state, entry.next = dad_state, head
        head = ctypes.pointer(entry)
    row.unicast = head
    return row


def a_records(*ips, port=80):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port)) for ip in ips]


class SelectionTests(unittest.TestCase):
    def test_native_filter_requires_up_hardware_and_a_preferred_ipv4(self):
        good = [("192.168.1.9", 4)]
        rows = adapter(17, 6, good)
        rows = adapter(5, 71, [("10.0.0.21", 4), ("10.0.0.1", 1), ("10.0.0.4", 4)], next_adapter=rows)
        rows = adapter(23, 6, good, next_adapter=rows)  # virtual Ethernet, connector flag only
        rows = adapter(38, 53, good, next_adapter=rows)  # software tunnel
        rows = adapter(11, 6, good, up=False, next_adapter=rows)
        rows = adapter(0, 71, good, next_adapter=rows)
        rows = adapter(29, 71, [], next_adapter=rows)
        rows = adapter(30, 6, [("0.0.0.0", 4), ("169.254.1.1", 4), ("127.0.0.1", 4),
                               ("10.8.1.2", 2)], next_adapter=rows)
        rows = adapter(41, 6, good, next_adapter=rows)  # adapter has disappeared
        rows = adapter(42, 6, good, next_adapter=rows)  # hardware flag is unavailable

        def enumerate_rows(family, flags, reserved, buffer, size):
            self.assertEqual(family, socket.AF_INET)
            ctypes.memmove(buffer, ctypes.byref(rows), ctypes.sizeof(rows))
            return 0

        def interface_info(pointer):
            row = ctypes.cast(pointer, ctypes.POINTER(link._IfRow)).contents
            row.status_flags = 0x04 if row.index == 23 else 0x05
            return {41: 2, 42: 5}.get(row.index, 0)

        api = SimpleNamespace(GetAdaptersAddresses=Mock(side_effect=enumerate_rows),
                              GetIfEntry2=Mock(side_effect=interface_info))
        with patch.object(ctypes, "windll", SimpleNamespace(iphlpapi=api), create=True):
            self.assertEqual(link._link_candidates(), {5: WLAN, 17: WIRED, 42: None})

    def test_incomplete_enumeration_never_marks_link_ready(self):
        for result, attempts in [(5, 1), (232, 1), (111, 3)]:
            with self.subTest(result=result):
                query = Mock(return_value=result)
                dll = SimpleNamespace(iphlpapi=SimpleNamespace(GetAdaptersAddresses=query))
                with patch.object(ctypes, "windll", dll, create=True), patch.object(link, "_WINDOWS", True):
                    self.assertIsNone(select_campus_link(PORTAL))
                self.assertEqual(query.call_count, attempts)

    def test_route_uses_current_portal_and_only_eligible_interfaces(self):
        destination = "10.99.3.42"
        chosen = ctypes.c_uint32(WIRED.index)

        def best_interface(address, index):
            self.assertEqual(ctypes.string_at(ctypes.byref(address), 4), socket.inet_aton(destination))
            ctypes.cast(index, ctypes.POINTER(ctypes.c_uint32))[0] = chosen.value
            return 0

        lookup = Mock(side_effect=best_interface)
        dll = SimpleNamespace(iphlpapi=SimpleNamespace(GetBestInterface=lookup))
        physical = {5: WLAN, 17: WIRED}
        with patch.object(link, "_WINDOWS", True), patch.object(link, "_link_candidates", return_value=physical), \
                patch.object(ctypes, "windll", dll, create=True):
            self.assertEqual(select_campus_link(destination), WIRED)
            chosen.value = 23  # VPN owns the route, two physical interfaces are eligible.
            self.assertIsNone(select_campus_link(destination))
            lookup.side_effect = None
            lookup.return_value = 5  # GetBestInterface failed.
            self.assertIsNone(select_campus_link(destination))
            del physical[17]
            physical[42] = None  # Failed classification leaves the fallback ambiguous.
            self.assertIsNone(select_campus_link(destination))
            del physical[42]
            self.assertEqual(select_campus_link(destination), WLAN)
            physical.clear()
            self.assertIsNone(select_campus_link(destination))

    def test_named_portal_requires_agreement_between_ipv4_routes(self):
        candidates = {5: WLAN, 17: WIRED}
        with patch.object(link, "_WINDOWS", True), patch.object(link, "_link_candidates", return_value=candidates), \
                patch.object(socket, "getaddrinfo", return_value=a_records("192.0.2.3", "192.0.2.4")) as resolve, \
                patch.object(link, "_best_interface", side_effect=[5, 5, 17, 5]):
            self.assertEqual(select_campus_link("portal.test"), WLAN)
            self.assertIsNone(select_campus_link("portal.test"))
            resolve.side_effect = socket.gaierror()
            self.assertIsNone(select_campus_link("portal.test"))

    def test_loopback_and_system_identity(self):
        with patch.object(link, "_link_candidates", side_effect=AssertionError("unexpected adapter lookup")):
            with patch.object(link, "_WINDOWS", True):
                for host in ("localhost", "LOCALHOST.", "127.0.0.1", "127.0.0.2"):
                    expected = "127.0.0.2" if host == "127.0.0.2" else "127.0.0.1"
                    self.assertEqual(select_campus_link(host), CampusLink(0, "回环", expected))
            with patch.object(link, "_WINDOWS", False):
                self.assertEqual(select_campus_link(PORTAL), CampusLink(0, "系统"))
        self.assertNotEqual(WLAN, CampusLink(WLAN.index, WLAN.kind, "10.0.0.5"))
        with self.assertRaises(FrozenInstanceError):
            WLAN.index = 0


class SocketTests(unittest.TestCase):
    def test_forwarded_tun_route_stops_before_public_probe_or_portal_post(self):
        tunnel = link._IfRow(kind=53)
        with patch.object(link, "_forwarding", create=True, return_value=True), \
                patch.object(link, "_best_interface", return_value=37), \
                patch.object(link, "_interface_row", return_value=(0, tunnel)), \
                patch.object(socket, "getaddrinfo", return_value=a_records("192.0.2.20")), \
                patch.object(socket, "socket") as create:
            for host in ("www.msftconnecttest.com", PORTAL):
                with self.assertRaisesRegex(OSError, "TUN"):
                    link._connect(lambda: WLAN, (host, 80), 2, None)
            create.assert_not_called()

    def test_physical_route_or_tun_without_forwarding_keeps_bound_socket(self):
        for route, kind, forwarded in ((5, 71, [5]), (37, 53, []), (37, 53, [5]), (10, 6, [5, 10])):
            with self.subTest(route=route, forwarded=forwarded), \
                    patch.object(link, "_forwarding", create=True, side_effect=forwarded.__contains__), \
                    patch.object(link, "_best_interface", return_value=route), \
                    patch.object(link, "_interface_row", return_value=(0, link._IfRow(kind=kind))), \
                    patch.object(socket, "socket") as create:
                self.assertIs(link._connect(lambda: WLAN, (PORTAL, 80), 2, None), create.return_value)
                create.return_value.connect.assert_called_once_with((PORTAL, 80))

    def test_slow_dns_obeys_socket_deadline_and_abandoned_work_is_bounded(self):
        gate = threading.Event()
        workers = []

        def stall(*args):
            workers.append(threading.current_thread())
            gate.wait(0.6)
            raise socket.gaierror("DNS failure")

        with patch.object(socket, "getaddrinfo", side_effect=stall), patch.object(socket, "socket") as create:
            start = time.monotonic()
            try:
                for _ in range(5):
                    with self.assertRaises(socket.gaierror):
                        link._connect(lambda: WLAN, ("probe.test", 80), 0.05, None)
                    self.assertLess(time.monotonic() - start, 0.45)
                self.assertLessEqual(len(workers), 2)
                self.assertTrue(workers)
            finally:
                gate.set()
                for thread in workers:
                    if thread is not threading.current_thread():
                        thread.join(1)
            create.assert_not_called()

    def setUp(self):
        windows = patch.object(link, "_WINDOWS", True)
        windows.start()
        self.addCleanup(windows.stop)
        # Test adapter 5 can also be a live, forwarding WLAN on the host.
        # Only the dedicated routing cases above opt into forwarding.
        forwarding = patch.object(link, "_forwarding", return_value=False)
        forwarding.start()
        self.addCleanup(forwarding.stop)
        default = patch.object(socket, "create_connection", side_effect=AssertionError("unbound socket"))
        default.start()
        self.addCleanup(default.stop)

    def test_retries_bind_each_socket_and_share_one_deadline(self):
        first, second = Mock(), Mock()
        first.connect.side_effect = ConnectionRefusedError()
        current = CampusLink(0x12345678, "WLAN")
        source = ("10.0.0.4", 0)
        with patch.object(socket, "getaddrinfo", return_value=a_records("192.0.2.1", "192.0.2.2")) as resolve, \
                patch.object(socket, "socket", side_effect=[first, second]) as create, \
                patch.object(link.time, "monotonic", side_effect=[10, 10.5, 12.5]):
            result = link._connect(lambda: current, ("probe.test", 80), 3, source)
        self.assertIs(result, second)
        resolve.assert_called_once_with("probe.test", 80, socket.AF_INET, socket.SOCK_STREAM)
        self.assertEqual(create.call_args_list, [call(socket.AF_INET, socket.SOCK_STREAM)] * 2)
        bind_if = call.setsockopt(socket.IPPROTO_IP, 31, b"\x12\x34\x56\x78")
        self.assertEqual(first.method_calls, [call.settimeout(2.5), bind_if, call.bind(source),
                                             call.connect(("192.0.2.1", 80)), call.close()])
        self.assertEqual(second.method_calls, [call.settimeout(0.5), bind_if, call.bind(source),
                                              call.connect(("192.0.2.2", 80)), call.settimeout(3)])

    def test_exhausted_default_timeout_stops_before_next_socket(self):
        sock = Mock()
        sock.connect.side_effect = TimeoutError()
        with patch.object(socket, "getdefaulttimeout", return_value=3), \
                patch.object(socket, "getaddrinfo", return_value=a_records("192.0.2.1", "192.0.2.2")), \
                patch.object(socket, "socket", return_value=sock) as create, \
                patch.object(link.time, "monotonic", side_effect=[100, 100, 103]):
            with self.assertRaises(TimeoutError):
                link._connect(lambda: WLAN, ("probe.test", 80), socket._GLOBAL_DEFAULT_TIMEOUT, None)
        create.assert_called_once()
        sock.connect.assert_called_once()
        sock.close.assert_called_once()

    def test_bind_failure_closes_socket_before_any_connect(self):
        sock = Mock()
        sock.setsockopt.side_effect = OSError("interface disappeared")
        with patch.object(socket, "getaddrinfo", return_value=a_records("192.0.2.1", "192.0.2.2")), \
                patch.object(socket, "socket", return_value=sock) as create:
            with self.assertRaisesRegex(OSError, "interface disappeared"):
                link._connect(lambda: WIRED, ("probe.test", 80), None, None)
        create.assert_called_once()
        sock.settimeout.assert_called_once_with(None)
        sock.connect.assert_not_called()
        sock.close.assert_called_once()

    def test_missing_or_invalid_link_fails_before_resolution_for_both_schemes(self):
        for current in (None, CampusLink(0, "WLAN"), CampusLink(0, "系统"), CampusLink(-1, "WLAN"),
                        CampusLink(2**32, "WLAN"), CampusLink(0, "回环")):
            with self.subTest(current=current), patch.object(socket, "getaddrinfo") as resolve:
                opener = build_opener(ProxyHandler({}), *bound_handlers(lambda: current))
                for scheme in ("http", "https"):
                    with self.assertRaises(URLError):
                        opener.open(Request(scheme + "://portal.test/", data=b"synthetic"), timeout=1)
                resolve.assert_not_called()


def loopback_tls_context():
    """Create a test-only localhost certificate using the OpenSSL CLI."""
    openssl = shutil.which("openssl")
    if not openssl:
        raise unittest.SkipTest("The loopback TLS tests require the OpenSSL CLI")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "test.cnf").write_text(
            "[req]\ndistinguished_name=dn\nx509_extensions=server\n[dn]\n"
            "[server]\nsubjectAltName=DNS:localhost\nbasicConstraints=critical,CA:FALSE\n"
            "extendedKeyUsage=serverAuth\n", encoding="ascii")
        subprocess.run(
            [openssl, "req", "-new", "-x509", "-nodes", "-days", "1",
             "-config", "test.cnf", "-subj", "/CN=localhost", "-newkey", "ec",
             "-pkeyopt", "ec_paramgen_curve:prime256v1", "-keyout", "key.pem", "-out", "cert.pem"],
            cwd=directory, check=True, capture_output=True, timeout=15)
        context.load_cert_chain(root / "cert.pem", root / "key.pem")
        return context, (root / "cert.pem").read_text("ascii")


class LocalHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/probe":
            self.send_response(302)
            self.send_header("Location", self.server.redirect_to)
        else:
            self.send_response(204)
        self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@contextmanager
def local_site(*, https=False):
    with HTTPServer(("127.0.0.1", 0), LocalHandler) as server:
        if https:
            context, server.test_cert = loopback_tls_context()
            server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class HandlerTests(unittest.TestCase):
    def test_http_only_monitor_does_not_load_system_certificates(self):
        with patch.object(ssl.SSLContext, "load_default_certs") as load_certs:
            opener = build_opener(ProxyHandler({}), *bound_handlers(lambda: select_campus_link("localhost")))
            with local_site() as server:
                with opener.open(f"http://127.0.0.1:{server.server_port}/", timeout=3) as reply:
                    self.assertEqual(reply.status, 204)
            load_certs.assert_not_called()

    @unittest.skipUnless(link._WINDOWS, "Windows IP_UNICAST_IF")
    def test_winsock_reports_bound_index_on_connected_loopback_socket(self):
        index = link._best_interface(ipaddress.IPv4Address("127.0.0.1"))
        self.assertGreater(index, 0)
        current = CampusLink(index, "回环", "127.0.0.1")
        with local_site() as server:
            with link._connect(lambda: current, server.server_address, 3, None) as sock:
                self.assertEqual(sock.getsockopt(socket.IPPROTO_IP, 31), index)

    def test_probe_redirect_and_post_each_bind_the_current_interface(self):
        # Intercept just the Winsock option so all three real requests stay on loopback on any OS.
        indices = []
        setsockopt = socket.socket.setsockopt

        def record_option(sock, level, option, value):
            if level == socket.IPPROTO_IP and option == 31:
                self.assertEqual(sock.family, socket.AF_INET)
                indices.append(int.from_bytes(value, "big"))
                return
            return setsockopt(sock, level, option, value)

        current = Mock(side_effect=[WLAN, WIRED, WLAN])
        http, https = bound_handlers(current)
        self.assertIsInstance(http, HTTPHandler)
        self.assertIsInstance(https, HTTPSHandler)
        opener = build_opener(ProxyHandler({}), http, https)
        with local_site() as probe, local_site(https=True) as portal, patch.object(link, "_WINDOWS", True), \
                patch.object(socket.socket, "setsockopt", record_option):
            https._context = ssl.create_default_context(cadata=portal.test_cert)
            probe.redirect_to = f"https://localhost:{portal.server_port}/portal"
            with opener.open(f"http://127.0.0.1:{probe.server_port}/probe", timeout=3) as response:
                self.assertEqual((response.status, response.geturl()), (204, probe.redirect_to))
            with opener.open(probe.redirect_to, data=b"synthetic form", timeout=3) as response:
                self.assertEqual(response.read(), b"synthetic form")
        self.assertEqual(indices, [5, 17, 5])
        self.assertEqual(current.call_count, 3)

    def test_loopback_tls_rejects_unknown_certificate_and_wrong_hostname(self):
        http, https = bound_handlers(lambda: select_campus_link("localhost"))
        opener = build_opener(ProxyHandler({}), http, https)
        with local_site(https=True) as portal:
            with self.assertRaises(URLError) as untrusted:
                opener.open(f"https://localhost:{portal.server_port}/", timeout=3)
            self.assertIsInstance(untrusted.exception.reason, ssl.SSLCertVerificationError)
            https._context = ssl.create_default_context(cadata=portal.test_cert)
            with opener.open(f"https://localhost:{portal.server_port}/", timeout=3) as response:
                self.assertEqual(response.status, 204)
            with self.assertRaises(URLError) as mismatch:
                opener.open(f"https://127.0.0.1:{portal.server_port}/", timeout=3)
            self.assertIsInstance(mismatch.exception.reason, ssl.SSLCertVerificationError)

    def test_non_windows_system_default_roundtrip(self):
        with local_site() as server, patch.object(link, "_WINDOWS", False):
            opener = build_opener(ProxyHandler({}), *bound_handlers(lambda: select_campus_link(PORTAL)))
            with opener.open(f"http://127.0.0.1:{server.server_port}/", timeout=3) as response:
                self.assertEqual(response.status, 204)


if __name__ == "__main__":
    unittest.main()
