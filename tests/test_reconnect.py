import io
import json
import logging
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request
from http.client import RemoteDisconnected
from urllib.parse import parse_qs
from urllib.response import addinfourl

from schoolnet_autoconnect.cli import run_watch
from schoolnet_autoconnect.link import CampusLink
from schoolnet_autoconnect.portal import EPortalClient, LoginResult, LoginState, NetworkState, ProbeResult
from tests.test_portal import LOGIN_HTML


class Campus:
    """Anonymous GETs and form responses as seen on a captive campus network."""

    base = "http://172.16.54.18/eportal/"
    form = base + "index.jsp?wlanuserip=10.0.0.2&wlanacname=test"
    probe = "http://probe.test/connecttest.txt"

    def __init__(self, service="DX"):
        self.client = EPortalClient(dict(portal_base_url=self.base, probe_url=self.probe,
            probe_expected_body="Microsoft Connect Test", service=service, username="student",
            max_retries=3, retry_delay_seconds=0, check_interval_seconds=60), "test-secret")
        self.link = CampusLink(7, "WLAN", "192.0.2.7")
        self.client._select_link = lambda host: self.link
        self.client._read_ssid = lambda index: b"iHBUT"
        self.client.opener.open = self.open
        self.probe_mode = "disconnected"
        self.login_url = self.form
        self.login_html = LOGIN_HTML
        self.auth_reply = {"result": "success"}
        self.after_auth = "online"
        self.services = {"a": {"serviceShowName": "校园网", "serviceName": "default",
                               "serviceDefault": "true"},
                         "b": {"serviceShowName": "电信", "serviceName": "DX"}}
        self.posts = []
        self.gets = []

    def open(self, req, timeout):
        url = req.full_url
        if req.data is None:
            self.gets.append(url)
        if url == self.probe and self.probe_mode == "disconnected":
            raise RemoteDisconnected("peer closed")
        if url == self.probe and self.probe_mode == "online":
            body = "Microsoft Connect Test"
        elif url == self.probe and self.probe_mode == "timeout":
            raise TimeoutError()
        elif url == self.base or url.startswith("http://1.1.1.1"):
            body = "<html>Management</html>"
        elif "method=pageInfo" in url:
            body = json.dumps({"service": self.services, "validCodeUrl": "/captcha.jpg"})
        elif "method=login" in url:
            self.posts.append(parse_qs(req.data.decode("ascii")))
            self.probe_mode = self.after_auth
            body = json.dumps(self.auth_reply)
        else:
            url, body = self.login_url, self.login_html
        return addinfourl(io.BytesIO(body.encode()), {}, url, 200)


class ReconnectTests(unittest.TestCase):
    def test_unknown_and_other_wifi_block_all_http_until_campus_returns(self):
        campus = Campus()
        for name, state in ((b"iHBUT-guest", NetworkState.OTHER_WIFI),
                            (b"Personal hotspot", NetworkState.OTHER_WIFI),
                            (None, NetworkState.WIFI_UNKNOWN)):
            with self.subTest(name=name):
                campus.client._read_ssid = Mock(return_value=name)
                self.assertEqual(campus.client.probe().state, state)
                self.assertFalse(campus.client.login().success)
                self.assertFalse(campus.gets or campus.posts)
        campus.client._read_ssid = Mock(return_value=b"iHBUT")
        self.assertTrue(campus.client.login().success)
        self.assertEqual(len(campus.posts), 1)

    def test_wifi_change_during_authentication_prevents_credential_submission(self):
        campus = Campus()
        campus.client._read_ssid = Mock(side_effect=[b"iHBUT", b"iHBUT", b"other"])
        status = campus.client.probe()
        with self.assertLogs("wifi-switch", level="DEBUG") as logs:
            campus.client.logger = logging.getLogger("wifi-switch")
            result = campus.client.login(status)
        self.assertEqual(result.state, LoginState.RETRY)
        self.assertFalse(campus.posts)
        self.assertNotIn("提交认证", "\n".join(logs.output))

    def test_custom_portal_override_and_wired_networks(self):
        campus = Campus()
        for portal, names, kind, allowed in [
            ("http://custom.test/", None, "WLAN", True),
            (campus.base, [], "WLAN", True),
            (campus.base, ["Lab"], "WLAN", True),
            (campus.base, ["LAB"], "WLAN", False),
            (campus.base, None, "以太网", True),
        ]:
            with self.subTest(portal=portal, names=names, kind=kind):
                cfg = dict(campus.client.config, portal_base_url=portal, campus_ssids=names)
                client = EPortalClient(cfg, "test")
                client._select_link = lambda host: CampusLink(7, kind)
                client._read_ssid = Mock(return_value=b"Lab")
                client.opener.open = campus.open
                campus.probe_mode = "online"
                self.assertEqual(client.probe().online, allowed)
                if kind != "WLAN" or not names:
                    client._read_ssid.assert_not_called()

    def test_tray_reconnect_ignores_offsite_and_already_online_then_logs_in(self):
        campus = Campus()
        stop = threading.Event()
        tray = Mock()
        events = Mock()
        events.take_reconnect.side_effect = [False, True, True]
        events.consume.return_value = False
        campus.client._read_ssid = Mock(return_value=b"Guest")
        updates = []
        def wait(delay):
            updates.append((tray.update.call_args.args[1], len(campus.posts)))
            if len(updates) == 1:
                self.assertFalse(campus.gets)
                campus.client._read_ssid.return_value = b"iHBUT"
                campus.probe_mode = "online"
            elif len(updates) == 2:
                campus.probe_mode = "form"
            else:
                stop.set()
            return True
        run_watch(campus.client.config, Mock(), campus.client, stop_event=stop,
                  wait=wait, events=events, tray=tray)
        self.assertEqual(updates, [("offline", 0), ("online", 0), ("online", 1)])

    def test_tray_failure_does_not_abort_login_or_the_next_check(self):
        campus = Campus()
        campus.probe_mode = "form"
        stop = threading.Event()
        tray, logger = Mock(), Mock()
        tray.update.side_effect = OSError("Explorer unavailable")
        delays = []

        def wait(delay):
            delays.append(delay)
            if len(delays) == 2:
                stop.set()

        run_watch(campus.client.config, logger, campus.client, stop_event=stop,
                  wait=wait, tray=tray)
        self.assertEqual(delays, [60, 60])
        self.assertEqual(len(campus.posts), 1)
        self.assertEqual(tray.update.call_count, 1)
        logger.warning.assert_called_once()

    def test_tray_reconnect_does_not_resubmit_when_manual_challenge_is_pending(self):
        campus = Campus()
        campus.probe_mode = campus.after_auth = "form"
        campus.auth_reply = {"result": "fail", "message": "验证码错误"}
        events, tray, notify = Mock(), Mock(), Mock()
        events.take_reconnect.side_effect = [False, True]
        events.consume.return_value = False
        stop = threading.Event()
        def wait(seconds):
            if events.take_reconnect.call_count >= 2:
                stop.set()
            return True
        run_watch(campus.client.config, Mock(), campus.client, stop_event=stop,
                  wait=wait, events=events, tray=tray, notify=notify)
        self.assertEqual(len(campus.posts), 1)
        self.assertEqual(notify.call_count, 2)
        self.assertEqual(tray.update.call_args.args[1], "manual")

    def test_logon_authenticates_before_first_sleep_with_legacy_settings(self):
        from schoolnet_autoconnect.cli import _watch
        campus = Campus()
        campus.client.config["startup_delay_seconds"] = 20
        done = threading.Event()
        delays = []
        def wait(seconds):
            delays.append(seconds)
            done.set()
            return True
        with patch("schoolnet_autoconnect.cli.SingleInstance"), patch(
            "schoolnet_autoconnect.cli.StopSignal"
        ) as stop, patch("schoolnet_autoconnect.cli.TrayIcon"), patch(
            "schoolnet_autoconnect.cli.NetworkEvents"
        ) as events, patch(
            "schoolnet_autoconnect.cli.get_password", return_value="test"
        ), patch(
            "schoolnet_autoconnect.cli.EPortalClient", return_value=campus.client
        ):
            stop.return_value.is_set.side_effect = done.is_set
            listener = events.return_value.__enter__.return_value
            listener.wait.side_effect = lambda seconds, signal: wait(seconds)
            listener.consume.return_value = False
            self.assertEqual(_watch(campus.client.config, logging.getLogger("startup-test")), 0)
        self.assertEqual([form["service"] for form in campus.posts], [["DX"]])
        self.assertEqual(delays, [60])
        listener.wait.assert_called_once_with(60, stop.return_value)

    def test_wifi_becoming_ready_during_startup_is_checked_within_a_second(self):
        campus = Campus()
        campus.client.config["startup_delay_seconds"] = 20
        delays = []
        campus.client._select_link = lambda host: campus.link if delays else None
        self._watch(campus, delays, [], cycles=2)
        self.assertEqual(delays, [1, 60])
        self.assertEqual(len(campus.posts), 1)

    def test_school_landing_page_can_discover_a_fresh_form(self):
        campus = Campus()
        campus.probe_mode = "timeout"
        original = campus.open

        def transport(req, timeout):
            if req.full_url == "http://1.1.1.1/" and not campus.posts:
                html = ('<script>top.location.href="' + campus.form + '"</script>').encode()
                return addinfourl(io.BytesIO(html), {}, req.full_url, 200)
            return original(req, timeout)

        campus.client.opener.open = transport
        self.assertTrue(campus.client.login().success)
        self.assertIn(campus.form, campus.gets)

    def test_management_page_and_error_body_never_trigger_auth(self):
        campus = Campus()
        campus.probe_mode = "form"
        campus.login_url = campus.base + "admin/index.jsp?wlanuserip=10.0.0.2"
        self.assertFalse(campus.client.login().success)
        self.assertFalse(campus.posts)

    def test_unknown_encryption_mode_does_not_send_a_password(self):
        campus = Campus()
        campus.probe_mode = "form"
        campus.login_html = LOGIN_HTML.replace('id="passwordEncrypt"', 'id="unrelated"')
        self.assertFalse(campus.client.login().success)
        self.assertFalse(campus.posts)

    def test_campus_form_wins_even_if_public_probe_is_already_open(self):
        campus = Campus()
        campus.probe_mode = "online"
        def transport(req, timeout):
            if req.full_url == "http://1.1.1.1/" and not campus.posts:
                return addinfourl(io.BytesIO(campus.login_html.encode()), {}, campus.form, 200)
            return campus.open(req, timeout)
        campus.client.opener.open = transport
        self.assertTrue(campus.client.login().success)
        self.assertEqual(len(campus.posts), 1)

    def test_empty_204_does_not_satisfy_a_text_probe(self):
        campus = Campus()
        def transport(req, timeout):
            status = 204 if req.full_url == campus.probe else 200
            return addinfourl(io.BytesIO(b""), {}, req.full_url, status)
        campus.client.opener.open = transport
        self.assertFalse(campus.client.probe().online)
        campus.client.config["probe_expected_body"] = ""
        self.assertTrue(campus.client.probe().online)
        campus.probe = campus.client.config["probe_url"] = "http://www.msftconnecttest.com/connecttest.txt"
        self.assertFalse(campus.client.probe().online)

    def test_portal_success_without_working_internet_stays_pending(self):
        campus = Campus()
        def transport(req, timeout):
            if campus.posts:
                success = campus.base + "success.jsp?userIndex=mock-session"
                return addinfourl(io.BytesIO(b"login success"), {}, success, 200)
            return campus.open(req, timeout)
        campus.client.opener.open = transport
        with self.assertLogs("watch-test", level="INFO") as logs:
            self._watch(campus, [], [], cycles=3)
        self.assertEqual(len(campus.posts), 1)
        self.assertEqual(campus.client.probe().state, NetworkState.PORTAL_ONLINE)
        self.assertNotIn("自动认证成功", "\n".join(logs.output))

    def test_other_online_interface_cannot_verify_previous_submission(self):
        campus = Campus()
        wired = CampusLink(8, "以太网", "192.0.2.8")
        campus.client._select_link = lambda host: wired if campus.posts else campus.link
        with self.assertLogs("watch-test", level="INFO") as logs:
            self._watch(campus, [], [], cycles=3)
        self.assertEqual(len(campus.posts), 1)
        self.assertNotIn("自动认证成功", "\n".join(logs.output))
        self.assertIn("本轮未提交认证", "\n".join(logs.output))

    def test_post_redirect_is_stopped_before_another_request(self):
        from schoolnet_autoconnect.portal import PortalError
        campus = Campus()
        req = Request(campus.base + "InterFace.do", data=b"form")
        # Exercise urllib's installed redirect handler without a network server.
        from urllib.request import HTTPRedirectHandler
        handler = next(h for h in campus.client.opener.handlers if isinstance(h, HTTPRedirectHandler))
        with self.assertRaises(PortalError):
            handler.redirect_request(req, None, 302, "", {}, "http://different.test/")

    def test_check_output_hides_portal_query(self):
        from contextlib import redirect_stdout
        from schoolnet_autoconnect.cli import _check
        campus = Campus()
        campus.probe_mode = "form"
        output = io.StringIO()
        with patch("schoolnet_autoconnect.cli.EPortalClient", return_value=campus.client), redirect_stdout(output):
            self.assertEqual(_check(campus.client.config, logging.getLogger()), 1)
        self.assertNotIn("wlanuserip", output.getvalue())
        self.assertIn("门户要求认证", output.getvalue())

    def test_remote_close_discovers_portal_and_selects_dx(self):
        campus = Campus()
        result = campus.client.login()
        self.assertTrue(result.success)
        self.assertEqual([p["service"] for p in campus.posts], [["DX"]])
        self.assertEqual(campus.gets.count(campus.probe), 2)  # initial read + verification

    def test_timeout_discovers_portal(self):
        campus = Campus()
        campus.probe_mode = "timeout"
        self.assertTrue(campus.client.login().success)

    def test_missing_explicit_service_never_submits_default(self):
        campus = Campus()
        campus.probe_mode = "form"
        del campus.services["b"]
        result = campus.client.login()
        self.assertFalse(result.success)
        self.assertEqual(campus.posts, [])
        self.assertIn("服务", result.message)

    def test_untrusted_or_contextless_form_cannot_authorize(self):
        for url in ["http://other.test/index.jsp?mac=abcd",
                    Campus.form.replace("54.18/", "54.18:8080/"),
                    Campus.form.replace("http:", "https:"),
                    Campus.base + "index.jsp?lang=zh"]:
            with self.subTest(url=url):
                campus = Campus()
                campus.probe_mode = "form"
                campus.login_url = url
                result = campus.client.login()
                self.assertFalse(result.success)
                self.assertEqual(campus.posts, [])

    def test_link_down_skips_http(self):
        campus = Campus()
        campus.client._select_link = lambda host: None
        self.assertFalse(campus.client.probe().online)
        self.assertEqual(campus.gets, [])

    def _watch(self, campus, waits, notifications, cycles=3, on_wait=None):
        stop = threading.Event()
        def wait(seconds):
            waits.append(seconds)
            if on_wait:
                on_wait(len(waits))
            if len(waits) >= cycles:
                stop.set()
        return run_watch(campus.client.config, logging.getLogger("watch-test"), campus.client,
                         wait=wait, stop_event=stop,
                         notify=lambda url, why: notifications.append((url, why)))

    def test_manual_fault_opens_once_and_resumes_after_manual_login(self):
        for reply in ["验证码错误.", "您的账户已欠费", "用户名或密码错误", "未绑定服务对应的运营商"]:
            with self.subTest(reply=reply):
                campus = Campus()
                campus.probe_mode = campus.after_auth = "form"
                campus.auth_reply = {"result": "fail", "message": reply}
                notes = []
                def change(n):
                    if n == 2:
                        campus.probe_mode = "online"
                    if n == 3:
                        campus.probe_mode = "form"
                        campus.auth_reply = {"result": "success"}
                        campus.after_auth = "online"
                self._watch(campus, [], notes, 4, change)
                self.assertEqual(len(notes), 1)
                self.assertEqual(notes[0][0], campus.form)
                self.assertEqual(len(campus.posts), 2)

    def test_accepted_but_unverified_only_rechecks(self):
        campus = Campus()
        campus.probe_mode = "form"
        campus.after_auth = "timeout"
        notes = []
        self._watch(campus, [], notes)
        self.assertEqual(len(campus.posts), 1)
        self.assertEqual(notes, [])

    def test_login_rejection_distinguishes_ambiguous_messages_and_captcha(self):
        ambiguous = "门户未通过认证，请在官方登录页核对账号并按页面提示操作"
        cases = [
            ("用户名或密码或验证码错误", ambiguous),
            ("Invalid password or verification code", ambiguous),
            ("密码错误或需要验证码", ambiguous),
            ("验证码图片加载失败", ambiguous),
            ("验证码已过期", "门户要求手动完成验证码"),
            ("需要验证码", "门户要求手动完成验证码"),
            ("Verification code is invalid", "门户要求手动完成验证码"),
            ("密码错误次数过多，请输入验证码", "门户要求手动完成验证码"),
            ("用户名或密码错误，请填写正确的图形验证码", "门户要求手动完成验证码"),
            ("密码错误，再次输错将需要验证码", "门户提示账号或密码有误"),
        ]
        for message, expected in cases:
            with self.subTest(message=message):
                campus = Campus()
                campus.probe_mode = campus.after_auth = "form"
                campus.auth_reply = {"result": "fail", "message": message}
                notes = []
                self._watch(campus, [], notes)
                self.assertEqual(notes, [(campus.form, expected)])
                self.assertEqual(len(campus.posts), 1)

    def test_explicit_captcha_requirement_opens_portal_before_post(self):
        campus = Campus()
        campus.probe_mode = "form"
        with patch.object(campus.client, "_fetch_page_info", return_value={"isNeedValidCode": True}):
            notes = []
            self._watch(campus, [], notes)
        self.assertEqual(notes, [(campus.form, "门户要求输入验证码")])
        self.assertEqual(campus.posts, [])

    def test_temporary_failure_verifying_an_accepted_request_does_not_resubmit(self):
        campus = Campus()
        campus.probe_mode = campus.after_auth = "form"
        probe = campus.client.probe
        verification_failed = False
        def intermittent_probe():
            nonlocal verification_failed
            if campus.posts and not verification_failed:
                verification_failed = True
                raise TimeoutError("test timeout")
            return probe()
        def recover(n):
            if n == 2:
                campus.probe_mode = "online"
        with patch.object(campus.client, "probe", side_effect=intermittent_probe):
            with self.assertLogs("watch-test", level="INFO") as logs:
                self._watch(campus, [], [], on_wait=recover)
        self.assertEqual(len(campus.posts), 1)
        self.assertIn("自动认证成功，联网复核通过", "\n".join(logs.output))

    def test_logs_distinguish_accepted_authentication_from_manual_recovery(self):
        for reply, expected in [
            ({"result": "success"}, "自动认证成功，联网复核通过"),
            ({"result": "fail", "message": "密码错误"}, "等待人工处理期间检测到网络已在线"),
        ]:
            with self.subTest(reply=reply):
                campus = Campus()
                campus.client.logger = logging.getLogger("watch-test")
                campus.probe_mode = campus.after_auth = "form"
                campus.auth_reply = reply
                def recover(n):
                    if n == 1:
                        campus.probe_mode = "online"
                with self.assertLogs("watch-test", level="INFO") as logs:
                    self._watch(campus, [], [], cycles=2, on_wait=recover)
                messages = "\n".join(logs.output)
                self.assertIn(expected, messages)
                self.assertEqual("门户已受理认证" in messages, reply["result"] == "success")
                self.assertEqual("自动认证成功" in messages, reply["result"] == "success")
                self.assertEqual(len(campus.posts), 1)

    def test_link_down_rechecked_after_five_seconds(self):
        campus = Campus()
        campus.client._select_link = lambda host: None
        waits = []
        self._watch(campus, waits, [])
        self.assertEqual(waits, [5, 5, 5])
        self.assertEqual(campus.gets, [])


class MonitorTimingTests(unittest.TestCase):
    wlan = CampusLink(5, "WLAN", "192.0.2.5")
    other = CampusLink(5, "WLAN", "192.0.2.6")

    def run_steps(self, states, *, events=(), result=LoginState.PENDING):
        """Drive real monitor decisions, advancing a fake clock only while asleep."""
        self.now = 0
        self.delays = []
        self.submitted = []
        self.notify = Mock()
        stop = threading.Event()
        client = Mock()
        client.probe.side_effect = [
            ProbeResult(state, link=link, source="学校发现入口", url=Campus.form)
            for state, link in states
        ]
        def submit(status):
            self.submitted.append(self.now)
            return LoginResult(result, "test")
        client.login.side_effect = submit
        def wait(delay):
            self.delays.append(delay)
            count = len(self.delays)
            if count == len(states):
                stop.set()
            if count in events:
                return True
            self.now += delay
            return False
        self.logger = Mock()
        with patch("schoolnet_autoconnect.cli.time.monotonic", side_effect=lambda: self.now):
            run_watch({"check_interval_seconds": 60, "startup_delay_seconds": 20},
                      self.logger, client, wait=wait, stop_event=stop, notify=self.notify)
        self.assertEqual(client.probe.call_count, len(states))

    def test_address_change_and_resume_each_reset_long_backoff(self):
        unknown = NetworkState.UNKNOWN
        self.run_steps([(unknown, self.wlan)] * 7 + [(unknown, self.other)] * 3, events={9})
        self.assertEqual(self.delays, [2, 5, 10, 15, 15, 15, 15, 2, 5, 2])
        self.assertEqual(self.submitted, [])

    def test_resume_interrupts_online_wait_and_restarts_fast_link_checks(self):
        self.run_steps([(NetworkState.ONLINE, self.wlan)] * 2 + [
            (NetworkState.LINK_DOWN, None), (NetworkState.AUTH_REQUIRED, self.other)
        ], events={2}, result=LoginState.VERIFIED)
        self.assertEqual(self.delays, [60, 60, 1, 5])  # Verify recovery after losing the address.
        self.assertEqual(self.submitted, [61])

    def test_wakeup_is_not_reported_as_a_timer_expiring(self):
        online = (NetworkState.ONLINE, self.wlan)
        self.run_steps([online, online], events={1})
        self.assertFalse(any("首次定时复查完成" in c.args[0] for c in self.logger.info.call_args_list))
        self.run_steps([online, online, online], events={1})
        self.assertEqual(sum("首次定时复查完成" in c.args[0] for c in self.logger.info.call_args_list), 1)

    def test_single_inconclusive_probe_recovers_quietly(self):
        self.run_steps([(s, self.wlan) for s in
                        (NetworkState.ONLINE, NetworkState.UNKNOWN, NetworkState.ONLINE)])
        self.assertEqual(self.delays, [60, 2, 60])
        self.assertFalse(self.submitted)
        self.assertFalse(any(c.args[0] == logging.WARNING for c in self.logger.log.call_args_list))

    def test_pending_expires_then_rechecks_before_one_bounded_resubmission(self):
        self.run_steps([(NetworkState.AUTH_REQUIRED, self.wlan)] * 25)
        self.assertEqual(len(self.submitted), 2)
        self.assertGreater(self.submitted[1], 30)
        self.assertLessEqual(self.submitted[1], 35)
        self.notify.assert_called_once()

    def test_confirmation_deadline_starts_at_acceptance_including_slow_first_probe(self):
        campus = Campus()
        campus.probe_mode = "form"
        now = [0]
        stop = threading.Event()
        waits = []
        probe = campus.client.probe
        def slow_verify():
            if campus.posts:
                now[0] += 29
            return probe()
        def wait(seconds):
            waits.append(seconds)
            stop.set()
        campus.after_auth = "form"
        with patch("time.monotonic", side_effect=lambda: now[0]), patch.object(
            campus.client, "probe", side_effect=slow_verify
        ):
            run_watch(campus.client.config, Mock(), campus.client, wait=wait, stop_event=stop)
        self.assertEqual(waits, [1])
        self.assertEqual(len(campus.posts), 1)

    def test_changed_network_at_submit_discards_old_login_form(self):
        campus = Campus()
        campus.probe_mode = "form"
        events = Mock()
        events.consume.side_effect = [True, False]
        stop = threading.Event()
        copies = []
        def wait(seconds):
            copies.append((seconds, len(campus.posts)))
            if len(copies) == 2:
                stop.set()
        run_watch(campus.client.config, Mock(), campus.client, events=events, wait=wait, stop_event=stop)
        self.assertEqual(copies, [(0, 0), (60, 1)])

    def test_pending_timeout_without_login_evidence_never_resubmits(self):
        for state in (NetworkState.UNKNOWN, NetworkState.PORTAL_ONLINE):
            with self.subTest(state=state):
                self.run_steps([(NetworkState.AUTH_REQUIRED, self.wlan)] + [(state, self.wlan)] * 20)
                self.assertEqual(self.submitted, [0])
                self.notify.assert_not_called()
                self.assertGreater(self.delays[-1], 5)

    def test_event_does_not_replay_credentials_while_manual_action_is_needed(self):
        self.run_steps([(NetworkState.AUTH_REQUIRED, self.wlan)] * 6,
                       events={1, 3}, result=LoginState.MANUAL)
        self.assertEqual(self.submitted, [0])
        self.notify.assert_called_once()
