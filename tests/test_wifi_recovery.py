import ctypes
import logging
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from schoolnet_autoconnect import link, recovery
from schoolnet_autoconnect.cli import run_watch
from schoolnet_autoconnect.portal import NetworkState, ProbeResult


WIFI = link.CampusLink(5, "WLAN", "192.0.2.5")
SSID = b"iHBUT"
OUTAGE = ProbeResult(NetworkState.UNKNOWN, link=WIFI, unreachable_ssid=SSID)
DNS = ProbeResult(NetworkState.UNKNOWN, link=WIFI, error="DNS 解析失败")
ONLINE = ProbeResult(NetworkState.ONLINE, link=WIFI)


class WatchRecoveryTests(unittest.TestCase):
    def setUp(self):
        routes = patch.object(link, "_best_interface", return_value=WIFI.index)
        self.route = routes.start()
        self.addCleanup(routes.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "config.json"
        replace = patch.object(recovery, "default_config_path", return_value=path)
        replace.start()
        self.addCleanup(replace.stop)
        replace = patch.object(recovery, "reassociate", return_value=True)
        self.repair = replace.start()
        self.addCleanup(replace.stop)

    def drive(self, states, *, enabled=True, pending_change=False):
        client, events = Mock(), Mock()
        events.consume.return_value = pending_change
        events.take_reconnect.return_value = False
        stop = threading.Event()
        elapsed, repairs = 0, []
        def probe():
            nonlocal elapsed
            elapsed += 7
            return states.pop(0)
        def wait(delay):
            nonlocal elapsed
            if not states:
                stop.set()
            elapsed += delay
        client.probe.side_effect = probe
        self.repair.side_effect = lambda *args: repairs.append(elapsed) or True
        with patch("schoolnet_autoconnect.cli.time.monotonic", side_effect=lambda: elapsed):
            run_watch({"auto_reconnect_wifi": enabled}, Mock(), client, wait=wait, stop_event=stop, events=events)
        client.login.assert_not_called()
        return repairs

    def test_repair_after_three_confirmed_rounds_only_once_until_online(self):
        repairs = self.drive([OUTAGE] * 60 + [ONLINE])
        self.assertEqual(repairs, [28])
        self.repair.assert_called_once_with(WIFI, SSID, ANY)

    def test_tunnel_or_ambiguous_route_never_disconnects_wifi_or_burns_cooldown(self):
        for routes in ((37, 37), (5, 37), (37, 5), (0, 5)):
            self.route.side_effect = lambda ip: routes[int(str(ip) == "1.1.1.1")]
            self.assertFalse(self.drive([OUTAGE] * 6))
        self.repair.assert_not_called()
        self.route.side_effect = None
        self.assertEqual(self.drive([OUTAGE] * 4), [28])

    def test_routed_failure_resets_count_and_explains_why_wifi_is_preserved(self):
        guard = recovery.WifiRecovery(Mock())
        for at in (0, 11):
            self.assertFalse(guard.observe(OUTAGE, at))
        self.route.return_value = 37
        self.assertFalse(guard.observe(OUTAGE, 23))
        self.assertIn("TUN", guard.route_warning)
        self.route.return_value = WIFI.index
        for at in (31, 45):
            self.assertFalse(guard.observe(OUTAGE, at))
        self.assertFalse(guard.route_warning)
        self.assertTrue(guard.observe(OUTAGE, 53))

    def test_route_lookup_failure_is_safe(self):
        self.route.side_effect = OSError()
        guard = recovery.WifiRecovery(Mock())
        for at in (0, 10, 20, 30):
            self.assertFalse(guard.observe(OUTAGE, at))
        self.repair.assert_not_called()

    def test_cooldown_persists_across_monitor_restarts(self):
        with patch.object(recovery.time, "time", return_value=5000) as clock:
            self.assertEqual(self.drive([OUTAGE] * 4 + [ONLINE]), [28])
            clock.return_value = 5899
            self.assertFalse(self.drive([OUTAGE] * 6))
            clock.return_value = 5901
            self.assertEqual(self.drive([OUTAGE] * 4), [28])

    def test_partial_failure_link_change_and_pending_events_prevent_disconnect(self):
        for state in (DNS, ONLINE, ProbeResult(NetworkState.LINK_DOWN),
                      ProbeResult(NetworkState.OTHER_WIFI), ProbeResult(NetworkState.PORTAL_ONLINE, link=WIFI)):
            self.assertFalse(self.drive([OUTAGE, OUTAGE, state, OUTAGE, OUTAGE]))
        self.assertFalse(self.drive([OUTAGE] * 4, enabled=False))
        self.assertFalse(self.drive([OUTAGE] * 4, pending_change=True))
        self.repair.assert_not_called()

    def test_elapsed_time_manual_challenge_and_pending_confirmation(self):
        guard = recovery.WifiRecovery(logging.getLogger("test"))
        for t in (0, 1, 19):
            self.assertFalse(guard.observe(OUTAGE, t))
        self.assertFalse(guard.observe(OUTAGE, 20, blocked=True))
        self.assertFalse(guard.observe(OUTAGE, 30))
        self.repair.assert_not_called()


class NativeRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.wlan = Mock()
        self.wlan.WlanDisconnect.return_value = self.wlan.WlanConnect.return_value = 0
        self.info = link._Connection(state=1, mode=0, length=len(SSID))
        self.info.ssid[:len(SSID)] = SSID
        self.profile = "I HBUT"
        self.info.profile[:len(self.profile)] = list(map(ord, self.profile))
        self.row = link._IfRow(kind=71)
        self.row.guid[0] = 7
        self.queries = [self.info, ctypes.c_uint32(1), self.info, ctypes.c_uint32(4),
                        ctypes.c_uint32(1), self.info]
        for target, key, options in [
            (link, "_WINDOWS", {"new": True}),
            (link, "_best_interface", {"return_value": WIFI.index}),
            (link, "select_campus_link", {"return_value": WIFI}),
            (link, "_interface_row", {"return_value": (0, self.row)}),
            (ctypes, "WinDLL", {"return_value": self.wlan, "create": True}),
            (link, "_wlan_query", {"side_effect": self.queries}),
            (recovery, "_saved_profile", {"return_value": True}),
            (recovery.time, "sleep", {}),
        ]:
            p = patch.object(target, key, **options)
            p.start()
            self.addCleanup(p.stop)
        self.wlan.WlanOpenHandle.return_value = 0

    def test_connect_uses_actual_windows_profile_and_same_guid(self):
        def connect(handle, guid, params, reserved):
            options = ctypes.cast(params, ctypes.POINTER(recovery._Parameters)).contents
            self.assertEqual((guid[0], options.profile, options.mode), (7, self.profile, 0))
            return 0
        self.wlan.WlanConnect.side_effect = connect
        self.assertTrue(recovery.reassociate(WIFI, SSID))
        self.wlan.WlanDisconnect.assert_called_once()
        self.wlan.WlanConnect.assert_called_once()
        self.wlan.WlanCloseHandle.assert_called_once()

    def test_roam_or_missing_profile_aborts_before_disconnect(self):
        self.queries[2] = link._Connection(state=1)
        self.assertFalse(recovery.reassociate(WIFI, SSID))
        self.wlan.WlanDisconnect.assert_not_called()

    def test_route_change_between_confirmation_and_disconnect_aborts(self):
        link._best_interface.return_value = 37
        self.assertFalse(recovery.reassociate(WIFI, SSID))
        self.wlan.WlanDisconnect.assert_not_called()

    def test_stop_during_last_profile_check_prevents_disconnect(self):
        stop = threading.Event()
        stop.set()
        self.assertFalse(recovery.reassociate(WIFI, SSID, stop))
        self.wlan.WlanDisconnect.assert_not_called()

    def test_transient_query_failure_and_rejected_connect_do_not_repeat_disconnect(self):
        self.queries[3:] = [OSError(), ctypes.c_uint32(4), ctypes.c_uint32(4)]
        self.wlan.WlanConnect.side_effect = [123, 0]
        self.assertTrue(recovery.reassociate(WIFI, SSID))
        self.wlan.WlanDisconnect.assert_called_once()
        self.assertEqual(self.wlan.WlanConnect.call_count, 2)

    def test_failed_first_association_gets_one_connect_retry_only(self):
        self.queries[4:] = [ctypes.c_uint32(4), ctypes.c_uint32(4)]
        self.wlan.WlanConnect.side_effect = [0, 5]
        self.assertFalse(recovery.reassociate(WIFI, SSID))
        self.wlan.WlanDisconnect.assert_called_once()
        self.assertEqual(self.wlan.WlanConnect.call_count, 2)

    def test_absent_saved_profile_never_disconnects(self):
        recovery._saved_profile.return_value = False
        self.assertFalse(recovery.reassociate(WIFI, SSID))
        self.wlan.WlanDisconnect.assert_not_called()

    def test_reject_other_networks_and_wired_connections(self):
        self.assertFalse(recovery.reassociate(WIFI, b"Public"))
        self.assertFalse(recovery.reassociate(link.CampusLink(9, "以太网"), SSID))
        self.wlan.WlanOpenHandle.assert_not_called()
