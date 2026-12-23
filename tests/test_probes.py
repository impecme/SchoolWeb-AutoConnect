import io
import socket
import tempfile
import unittest
from email.message import Message
from http.client import RemoteDisconnected
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request
from urllib.response import addinfourl

from schoolnet_autoconnect.cli import _Monitor
from schoolnet_autoconnect.config import (
    DEFAULT_BACKUP_PROBE_URL, DEFAULT_CONFIG, merged_config, validate_config,
)
from schoolnet_autoconnect.link import CampusLink
from schoolnet_autoconnect.portal import (
    EPortalClient, HttpResponse, LoginState, NetworkState, ProbeResult,
)
from tests.test_portal import LOGIN_HTML


WLAN = CampusLink(5, "WLAN", "192.0.2.5")
BASE = DEFAULT_CONFIG["portal_base_url"]
FORM = BASE + "index.jsp?wlanuserip=192.0.2.5"


def reply(body="", status=200, headers=""):
    return f"HTTP/1.1 {status} Test\r\n{headers}\r\n{body}".encode()


def redirect(url, status=302):
    return reply(status=status, headers=f"Location: {url}\r\n")


UPGRADE = redirect("https://1.1.1.1/", 301)
PRIMARY = reply("Microsoft Connect Test")
BACKUP = reply("Microsoft NCSI")
BARE_PORTAL = (reply("<html>Management</html>"), reply(LOGIN_HTML))


class ProbeTests(unittest.TestCase):
    def setUp(self):
        # Exercise urllib (including cookies and redirects) without opening a
        # socket. Each response belongs to exactly one bound connection.
        connector = patch("schoolnet_autoconnect.link._connect", side_effect=self.connect)
        connector.start()
        self.addCleanup(connector.stop)
        self.client = EPortalClient(merged_config(), "")
        self.client._select_link = lambda host: WLAN
        self.client._read_ssid = lambda index: b"iHBUT"

    def connect(self, get_link, address, timeout, source_address):
        self.assertIs(get_link(), self.client.link)
        self.hosts.append(address[0])
        self.timeouts.append(timeout)
        self.assertTrue(self.responses, f"Unexpected request to {address}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(response)
        sock.sendall.side_effect = self.requests.append
        return sock

    def probe(self, *responses):
        self.responses = list(responses)
        self.requests, self.hosts, self.timeouts = [], [], []
        result = self.client.probe()
        self.assertFalse(self.responses, "Expected further probe requests")
        return result

    def test_wifi_repair_requires_every_destination_to_be_unreachable(self):
        dns = socket.gaierror("temporary failure")
        failure = TimeoutError()
        down = self.probe(failure, dns, failure, failure, dns)
        self.assertEqual(down.unreachable_ssid, b"iHBUT")
        for attempts in (
            (failure, dns, *BARE_PORTAL, dns),
            (UPGRADE, dns, failure, failure, dns),
            (failure, dns, failure, failure, reply(status=503)),
            (failure, dns, failure, PermissionError(), dns),
            (failure, redirect(FORM), failure, failure, failure),
        ):
            self.assertIsNone(self.probe(*attempts).unreachable_ssid)
        self.client._select_link = lambda host: CampusLink(9, "以太网", "192.0.2.8")
        self.assertIsNone(self.probe(failure, dns, failure, failure, dns).unreachable_ssid)

    @patch("schoolnet_autoconnect.link._best_interface", return_value=WLAN.index)
    def test_replay_dns_failure_then_portal_disconnect_then_recovery_without_tray(self, route):
        # Replay the observed paths through urllib, the portal and the real watch decisions.
        dns, failure = socket.gaierror("DNS"), TimeoutError()
        partial = (failure, dns, *BARE_PORTAL, dns)
        total = (failure, dns, RemoteDisconnected(), RemoteDisconnected(), dns)
        with tempfile.TemporaryDirectory() as tmp, patch(
            "schoolnet_autoconnect.recovery.default_config_path", return_value=Path(tmp) / "config.json"
        ), patch("schoolnet_autoconnect.recovery.reassociate", return_value=True) as repair, \
                patch("schoolnet_autoconnect.cli.time.monotonic") as clock, patch.object(self.client, "login") as submit:
            clock.return_value = 0
            monitor = _Monitor(self.client.config, Mock(), self.client, Mock(), Mock())
            for at, replies, count, expected_wait in ((0, partial, 0, 2), (12, total, 0, 5),
                                                      (24, total, 0, 5), (36, total, 1, 1),
                                                      (41, (UPGRADE, PRIMARY), 1, 5),
                                                      (46, (UPGRADE, PRIMARY), 1, 15),
                                                      (61, (UPGRADE, PRIMARY), 1, 30),
                                                      (91, (UPGRADE, PRIMARY), 1, 60)):
                self.responses = list(replies)
                self.requests, self.hosts, self.timeouts = [], [], []
                clock.return_value = at
                delay = monitor.step(None, None, False)
                self.assertFalse(self.responses)
                self.assertEqual(repair.call_count, count)
                self.assertEqual(delay, expected_wait)
            monitor.logger.error.assert_not_called()
            submit.assert_not_called()
            repair.assert_called_once_with(WLAN, b"iHBUT", None)

    def test_stop_requested_during_discovery_skips_following_requests(self):
        self.client.stop_requested = lambda: bool(self.requests)
        self.assertEqual(self.probe(UPGRADE).state, NetworkState.UNKNOWN)
        self.assertEqual(len(self.requests), 1)

    def test_change_mid_timeout_abandons_remaining_gets_without_repair(self):
        self.client.network_generation = lambda: len(self.hosts)
        result = self.probe(TimeoutError("do not log"))
        self.assertTrue(result.interrupted)
        self.assertIsNone(result.unreachable_ssid)
        self.assertEqual(len(self.hosts), 1)
        self.assertIn("学校发现入口", result.timings)
        self.assertNotIn("do not log", result.timings)

    def test_change_with_valid_form_discards_credentials_and_rechecks(self):
        self.client.network_generation = lambda: int(bool(self.requests))
        self.hosts, self.requests, self.timeouts = [], [], []
        self.responses = [redirect(FORM), reply(LOGIN_HTML)]
        monitor = _Monitor(self.client.config, Mock(), self.client, Mock(), Mock())
        with patch.object(self.client, "login") as submit:
            self.assertEqual(monitor.step(None, None, False), 0)
            self.assertFalse(self.responses)
            self.assertIsNone(monitor.outage_ssid)
            self.assertIsNone(monitor.online_link)
            self.assertEqual(monitor.inconclusive, 0)
            submit.assert_not_called()

    def test_timeout_diagnostics_only_contain_stage_names_and_durations(self):
        result = self.probe(*[TimeoutError("do not log")] * 5)
        for stage in ("学校发现入口", "外网探测", "门户首页", "门户登录页", "备用外网探测"):
            self.assertIn(stage, result.timings)
        self.assertEqual(result.timings.count("ms"), 5)
        for private in ("http", "172.", "iHBUT", "do not log"):
            self.assertNotIn(private, result.timings)

    @patch("schoolnet_autoconnect.link._best_interface", return_value=37)
    def test_proxy_outage_keeps_wlan_and_resumes_verification(self, route):
        monitor = _Monitor(self.client.config, Mock(), self.client, Mock(), Mock())
        with patch("schoolnet_autoconnect.recovery.reassociate") as repair, \
                patch.object(self.client, "login") as submit, \
                patch("schoolnet_autoconnect.cli.time.monotonic") as clock:
            for at in (0, 9, 18, 27, 42):
                clock.return_value = at
                self.responses = [TimeoutError(), socket.gaierror(), RemoteDisconnected(),
                                  RemoteDisconnected(), socket.gaierror()]
                self.requests, self.hosts, self.timeouts = [], [], []
                monitor.step(None, None, False)
                self.assertFalse(self.responses)
            self.assertIn("TUN", monitor.tray.update.call_args.args[0])
            self.assertIn("TUN", monitor.previous)
            for expected in (5, 15, 30, 60):
                self.responses = [UPGRADE, PRIMARY]
                self.assertEqual(monitor.step(None, None, False), expected)
                self.assertFalse(self.responses)
            monitor.tray.update.assert_called_with("网络已连接", "online")
            monitor.logger.error.assert_not_called()
            repair.assert_not_called()
            submit.assert_not_called()

    def test_legacy_hbut_timeout_uses_anonymous_backup_on_same_link(self):
        del self.client.config["backup_probe_url"]
        self.client.link = WLAN
        self.client._ssid = b"iHBUT"
        headers = Message()
        headers["Set-Cookie"] = "stale=private; Path=/"
        self.client.cookies.extract_cookies(
            addinfourl(io.BytesIO(), headers, DEFAULT_BACKUP_PROBE_URL), Request(DEFAULT_BACKUP_PROBE_URL)
        )
        self.client.opener.addheaders.append(("Referer", FORM))
        self.assertEqual(len(self.client.cookies), 1)
        backup = reply("Microsoft NCSI", headers="Set-Cookie: new=ignored; Path=/\r\n")
        result = self.probe(UPGRADE, TimeoutError(), *BARE_PORTAL, backup)
        self.assertTrue(result.online)
        self.assertEqual((result.source, result.link), ("备用外网探测", WLAN))
        self.assertEqual(self.hosts, ["1.1.1.1", "www.msftconnecttest.com", "172.16.54.18",
                                      "172.16.54.18", "www.msftncsi.com"])
        self.assertLessEqual(self.timeouts[1] + self.timeouts[-1], 3)
        request = self.requests[-1].lower()
        self.assertTrue(request.startswith(b"get /ncsi.txt http/1.1\r\n"))
        for header in (b"cookie:", b"referer:", b"authorization:", b"user-agent:"):
            self.assertNotIn(header, request)
        self.assertEqual([c.name for c in self.client.cookies], ["stale"])
        self.client.clear_session_cookies()
        self.assertEqual(len(self.client.cookies), 0)
        self.assertIs(self.client.link, WLAN)

    def test_first_trusted_form_and_primary_success_short_circuit(self):
        for landing in (redirect(FORM), reply(f'<script>location.href="{FORM}"</script>')):
            with self.subTest(landing=landing):
                result = self.probe(landing, reply(LOGIN_HTML))
                self.assertEqual(result.state, NetworkState.AUTH_REQUIRED)
                self.assertEqual(result.source, "学校发现入口")
                self.assertEqual(self.hosts, ["1.1.1.1", "172.16.54.18"])
        self.assertEqual(self.probe(UPGRADE, PRIMARY).source, "外网探测")

    def test_fresh_form_on_later_portal_page_beats_backup(self):
        form = LOGIN_HTML + '<input id="queryString" value="wlanuserip=192.0.2.5">'
        result = self.probe(UPGRADE, ConnectionResetError(), reply(), reply(form))
        self.assertEqual((result.state, result.source), (NetworkState.AUTH_REQUIRED, "门户登录页"))

    def test_retry_direct_transient_failures_only(self):
        for failure in (ConnectionResetError(), reply("Bad Gateway", 502), reply(status=503)):
            with self.subTest(failure=failure):
                self.assertTrue(self.probe(reply(), failure, *BARE_PORTAL, BACKUP).online)
        for failure in (reply("unexpected"), reply(status=204), reply(status=511),
                        reply(LOGIN_HTML, 503), redirect("http://other.test/"),
                        reply(status=503, headers="Refresh: 0;url=/login\r\n")):
            with self.subTest(failure=failure):
                result = self.probe(UPGRADE, failure, *BARE_PORTAL)
                self.assertEqual(result.state, NetworkState.UNKNOWN)

    def test_timeout_reading_direct_response_body_still_allows_backup(self):
        primary = addinfourl(io.BytesIO(), {}, DEFAULT_CONFIG["probe_url"], 200)
        primary.read = Mock(side_effect=TimeoutError())
        with patch.object(self.client.opener, "open", side_effect=[
            addinfourl(io.BytesIO(), {}, "http://1.1.1.1/", 200), primary,
            addinfourl(io.BytesIO(), {}, BASE, 200), addinfourl(io.BytesIO(), {}, BASE + "index.jsp", 200),
        ]):
            self.assertTrue(self.probe(BACKUP).online)
        self.assertEqual(self.hosts, ["www.msftncsi.com"])

    def test_intercepted_probe_cannot_be_rescued_by_backup(self):
        for attempts in (
            (redirect("http://other.test/"), TimeoutError()),
            (reply(LOGIN_HTML), TimeoutError()),
            (reply("Login required"), TimeoutError()),
            (reply(f'<script>location.replace("{FORM}")</script>'), TimeoutError(), TimeoutError()),
            (UPGRADE, redirect(FORM), TimeoutError()),
            (UPGRADE, redirect(BASE), reply(LOGIN_HTML)),
            (UPGRADE, redirect("/login"), redirect("/connecttest.txt"), reply(status=503)),
        ):
            with self.subTest(attempts=attempts):
                self.assertEqual(self.probe(*attempts, *BARE_PORTAL).state, NetworkState.UNKNOWN)
        self.assertFalse(self.probe(UPGRADE, TimeoutError(), reply(status=511), reply()).online)

    def test_backup_requires_exact_body_and_never_follows_redirects(self):
        for response in (
            reply(status=204), reply("Microsoft NCSI\n"), reply("Microsoft NCSI", 503),
            reply("Microsoft NCSI", headers="Content-Length: 30\r\n"),
            reply("Microsoft NCSI", headers="Location: /other\r\n"),
            redirect("/ncsi.txt"), redirect(FORM), redirect("http://other.test/"),
            reply(f'<script>location="{FORM}"</script>'), TimeoutError(),
        ):
            with self.subTest(response=response):
                result = self.probe(UPGRADE, TimeoutError(), *BARE_PORTAL, response)
                self.assertEqual(result.state, NetworkState.UNKNOWN)
                self.assertIn("备用外网探测", result.error)

    def test_backup_disabled_for_custom_probes_custom_portal_and_loopback(self):
        for overrides in ({"backup_probe_url": ""}, {"probe_url": "http://probe.test/"},
                          {"probe_expected_body": ""}, {"probe_expected_body": "something else"},
                          {"portal_base_url": "http://172.16.54.18/another/"}):
            with self.subTest(overrides=overrides):
                self.client = EPortalClient(merged_config(overrides), "")
                self.client._select_link = lambda host: WLAN
                self.client._read_ssid = lambda index: b"iHBUT"
                self.assertFalse(self.probe(UPGRADE, TimeoutError(), *BARE_PORTAL).online)
                self.assertEqual(self.timeouts[1], 3)
        self.client = EPortalClient(merged_config({"portal_base_url": "http://localhost/"}), "")
        self.client._select_link = lambda host: CampusLink(0, "回环", "127.0.0.1")
        self.assertFalse(self.probe(TimeoutError(), *BARE_PORTAL).online)
        self.assertNotIn("www.msftncsi.com", self.hosts)

    def test_custom_empty_204_requires_direct_empty_response(self):
        url = "http://probe.test/generate_204"
        self.client.config.update(probe_url=url, probe_expected_body="")
        self.assertTrue(self.probe(UPGRADE, reply(status=204)).online)
        for attempts in ((reply(),), (reply("X", 204, "Content-Length: 1\r\n"),),
                         (reply(status=204, headers="Location: /login\r\n"),),
                         (redirect("?login"), reply(status=204)),
                         (redirect("/login"), redirect(url), reply(status=204))):
            with self.subTest(attempts=attempts):
                self.assertFalse(self.probe(UPGRADE, *attempts, *BARE_PORTAL).online)
        self.assertFalse(self.client._classify(HttpResponse(204, url, b" "), url, "外网探测").online)

    def test_backup_config_is_fixed_or_disabled(self):
        self.assertEqual(merged_config()["backup_probe_url"], DEFAULT_BACKUP_PROBE_URL)
        for value in ("", DEFAULT_BACKUP_PROBE_URL):
            validate_config(merged_config({"backup_probe_url": value}))
        for value in (None, 1, False, " ", "http://other.test/", DEFAULT_BACKUP_PROBE_URL + "?q=1"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "backup_probe_url"):
                validate_config(merged_config({"backup_probe_url": value}))

    def test_pending_uses_acceptance_time_even_when_verification_times_out(self):
        form = ProbeResult(NetworkState.AUTH_REQUIRED, url=FORM, link=WLAN)
        accepted = HttpResponse(200, BASE, b'{"result":"success","userIndex":"example"}')
        with patch.object(self.client, "_build_login_payload", return_value=b""), patch.object(
            self.client, "_request", return_value=accepted
        ), patch("schoolnet_autoconnect.portal.time.monotonic", return_value=42.0) as clock:
            def verify():
                clock.return_value = 72.0
                raise TimeoutError()

            with patch.object(self.client, "probe", side_effect=verify):
                result = self.client.login(form)
        self.assertEqual((result.state, result.user_index, result.accepted_at),
                         (LoginState.PENDING, "example", 42.0))
