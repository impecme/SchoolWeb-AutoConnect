import ctypes as C
import tempfile
import threading
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from schoolnet_autoconnect import cli, config, link, recovery, roaming as r, tray
from schoolnet_autoconnect.portal import NetworkState, ProbeResult


WIFI = link.CampusLink(5, "WLAN", "192.0.2.12")
AP = r.Association(b"iHBUT", "Campus profile", bytes.fromhex("020000000001"), False, 36)
TARGET = bytes.fromhex("020000000002")
ROWS = [(TARGET, -56, 5260)]
LOW_BAND = replace(AP, channel=6)
OUTAGE = ProbeResult(NetworkState.UNKNOWN, link=WIFI, unreachable_ssid=AP.ssid)


class RoamingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"
        self.logger = Mock()
        self.roam = r.WifiRoaming(config.DEFAULT_CONFIG, self.path, self.logger)
        self.roam.set_enabled(True)
        direct = patch.object(r, "_portal_timeout", return_value=True)
        self.timeout = direct.start()
        self.addCleanup(direct.stop)
        self.api = Mock()
        self.api.WlanScan.return_value = 0
        self.client = self.api, None, None
        for obj, name, value in (
                (link, "_wlan_client", nullcontext(self.client)),
                (link, "select_campus_link", WIFI), (r, "_saved_profile", True),
                (r, "_candidates", ROWS), (r, "_read", (AP, -81)), (r, "_connect", 0)):
            mock = patch.object(obj, name, return_value=value)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def tick(self, at, wifi=WIFI, stop=lambda: False):
        with patch.object(r.time, "monotonic", return_value=at):
            return self.roam.tick(wifi, stop)

    def weak(self):
        self.assertFalse(self.tick(0))
        self.assertFalse(self.tick(10))

    def test_sustained_weak_signal_and_confirmed_target(self):
        self.weak()
        self.api.WlanScan.assert_called_once()
        self.assertFalse(self.tick(15))
        self.assertTrue(self.tick(20))
        self._connect.assert_called_once_with(self.client, AP, TARGET)
        self.api.WlanDisconnect.assert_not_called()
        self.assertIsNotNone(self.roam.pending)
        self._read.return_value = (replace(AP, ap=TARGET, channel=52), -56)
        self.assertFalse(self.tick(30))
        self.assertIsNone(self.roam.pending)
        self.assertIn("已确认切换", self.logger.info.call_args.args[0])

    def test_strong_or_transient_signal_does_not_roam(self):
        self._read.return_value = (AP, -60)
        self.tick(0)
        self._read.return_value = (AP, -83)
        self.tick(10)
        self._read.return_value = (AP, -72)
        self.tick(20)
        self.api.WlanScan.assert_not_called()
        self._connect.assert_not_called()

    def test_stale_scan_results_retry_after_one_minute(self):
        self._candidates.return_value = []
        for at in range(0, 71, 10):
            self.tick(at)
        self.assertEqual(self.api.WlanScan.call_count, 2)
        self.api.WlanScan.assert_called_with(None, None, None, None, None)
        self._connect.assert_not_called()
        self._candidates.return_value = ROWS
        self.assertTrue(self.tick(80))

    def test_network_change_between_samples_and_connect_aborts(self):
        self.weak()
        self.select_campus_link.return_value = replace(WIFI, address="192.0.2.18")
        self.assertFalse(self.tick(20))
        self._connect.assert_not_called()

    def test_weak_observations_do_not_span_suspend_or_link_change(self):
        self.weak()
        self.tick(60)
        self.tick(70)
        self.tick(80, replace(WIFI, index=9))
        self._connect.assert_not_called()

    def test_user_roamed_or_signal_recovered_during_final_check(self):
        for fresh in (None, (replace(AP, ap=TARGET), -82), (AP, -55)):
            self.roam = r.WifiRoaming(config.DEFAULT_CONFIG, self.path, self.logger)
            self._read.side_effect = [(AP, -81)] * 3 + [fresh]
            self.weak()
            self.assertFalse(self.tick(20))
        self._connect.assert_not_called()
        self.assertFalse(self.roam.stamp.exists())

    def test_cooldown_even_after_restart_and_driver_rejection(self):
        self._connect.return_value = 87
        with patch.object(r.time, "time", return_value=10000) as clock:
            self.weak()
            self.assertFalse(self.tick(20))
            self.roam = r.WifiRoaming(config.DEFAULT_CONFIG, self.path, self.logger)
            clock.return_value = 10899
            for at in (30, 40, 50):
                self.tick(at)
            self.assertEqual(self._connect.call_count, 1)
            clock.return_value = 10901
            for at in (60, 70, 80):
                self.tick(at)
            self.assertEqual(self._connect.call_count, 2)

    def test_does_not_claim_success_when_driver_ignores_request(self):
        self.weak()
        self.assertTrue(self.tick(20))
        self.tick(30)
        self.tick(40)
        self.assertIn("未确认", self.logger.warning.call_args.args[0])
        self._connect.assert_called_once()

    def test_final_stop_and_missing_profile(self):
        self.weak()
        self._saved_profile.return_value = False
        self.tick(20)
        self._saved_profile.return_value = True
        self.tick(30)
        self.tick(40)
        self.tick(50, stop=Mock(side_effect=[False, True]))
        self._connect.assert_not_called()

    def test_unrelated_profile_off_switch_and_invalid_file(self):
        for settings in ({"campus_ssids": ["other"]}, {"auto_reconnect_wifi": False},
                         {"portal_base_url": "https://example.org/"}):
            guard = r.WifiRoaming(config.merged_config(settings), self.path, self.logger)
            self.assertFalse(guard.enabled())
            with self.assertRaises(ValueError):
                guard.set_enabled(True)
        self.tick(0, replace(WIFI, kind="以太网"))
        self.roam.set_enabled(False)
        self.tick(10)
        self.roam.flag.write_bytes(b"invalid")
        self.tick(20)
        self._wlan_client.assert_not_called()

    def test_native_failure_keeps_monitor_alive_and_throttles_warnings(self):
        self._read.side_effect = OSError("sensitive detail")
        self.weak()
        self.logger.warning.assert_called_once()
        self.assertNotIn("sensitive detail", str(self.logger.warning.call_args))

    def test_monitor_does_not_increase_authentication_probe_rate(self):
        client = Mock()
        client.probe.return_value = ProbeResult(NetworkState.ONLINE, link=WIFI)
        self._read.return_value = (AP, -50)
        stop = threading.Event()
        elapsed = 0

        def wait(delay):
            nonlocal elapsed
            elapsed += delay
            if elapsed >= 120:
                stop.set()

        with patch("time.monotonic", side_effect=lambda: elapsed):
            cli.run_watch(config.DEFAULT_CONFIG, self.logger, client, wait=wait,
                          stop_event=stop, roaming=self.roam)
        self.assertEqual(client.probe.call_count, 2)
        self.assertEqual(self._read.call_count, 12)
        client.login.assert_not_called()

    def test_monitor_suspends_roaming_until_online_and_resets_on_interrupt(self):
        self.weak()
        wait = Mock(return_value=True)
        self.assertTrue(self.roam.wait_online(None, 60, wait, None))
        wait.assert_called_once_with(60)
        self.assertEqual(self.roam.count, 0)
        self.tick(20)
        self.assertTrue(self.roam.wait_online(WIFI, 60, wait, None))
        self.assertEqual(self.roam.count, 0)
        self._connect.assert_not_called()

    def test_tunnel_outage_reuses_weak_signal_scan(self):
        ssid = AP.ssid
        outage = ProbeResult(NetworkState.UNKNOWN, link=WIFI, unreachable_ssid=ssid)
        client, stop = Mock(), threading.Event()
        now = 0
        delays = []

        def probe():
            nonlocal now
            now += 12
            return outage

        def wait(delay):
            nonlocal now
            delays.append(delay)
            now += delay
            if self._connect.called or len(delays) >= 5:
                stop.set()

        client.probe.side_effect = probe
        with patch.object(link, "_best_interface", return_value=18), \
                patch("time.monotonic", side_effect=lambda: now), \
                patch("schoolnet_autoconnect.recovery.reassociate") as force:
            cli.run_watch(config.DEFAULT_CONFIG, self.logger, client, wait=wait,
                          stop_event=stop, roaming=self.roam)
        self.assertEqual(client.probe.call_count, 3)
        self.assertEqual(delays, [2, 2, 5])
        self._connect.assert_called_once_with(self.client, AP, TARGET)
        self.api.WlanDisconnect.assert_not_called()
        force.assert_not_called()
        client.login.assert_not_called()

    def test_signal_ticks_alone_or_other_ssid_never_trigger_fault_recovery(self):
        with patch("time.monotonic") as clock:
            for now in (0, 12, 24, 36, 48, 60):
                clock.return_value = now
                self._read.return_value = (AP, -55 if now < 36 else -82)
                ssid = AP.ssid if now < 36 else b"another"
                self.assertFalse(self.roam.tick(WIFI, lambda: False, outage_ssid=ssid))
        self.api.WlanScan.assert_not_called()
        self._connect.assert_not_called()

    def fail_round(self, at, stop=lambda: False, wait=lambda _: False):
        with patch.object(r.time, "monotonic", return_value=at):
            return self.roam.recover(WIFI, AP.ssid, at, stop, wait)

    def start_fault(self):
        self._read.return_value = (LOW_BAND, -48)
        self.assertFalse(self.fail_round(0))
        self.assertFalse(self.fail_round(12))
        self.api.WlanScan.assert_not_called()
        self._connect.assert_not_called()

    def test_strong_but_dead_24ghz_prefers_best_usable_5ghz_even_under_tun(self):
        self._read.return_value = (LOW_BAND, -48)
        self._candidates.return_value = [
            (LOW_BAND.ap, -30, 5180), (TARGET, -63, 5180),
            (b"222222", -32, 2437), (b"444444", -65, 5220)]
        client, stop, elapsed = Mock(), threading.Event(), 0
        def probe():
            nonlocal elapsed
            elapsed += 12
            return OUTAGE
        def wait(delay):
            nonlocal elapsed
            elapsed += delay
            if self._connect.called or elapsed >= 80:
                stop.set()
        client.probe.side_effect = probe
        with patch.object(link, "_best_interface", return_value=18), \
                patch("time.monotonic", side_effect=lambda: elapsed), \
                patch.object(recovery, "reassociate") as force:
            cli.run_watch(config.DEFAULT_CONFIG, self.logger, client, wait=wait,
                          stop_event=stop, roaming=self.roam)
        self.assertEqual(client.probe.call_count, 3)
        self.api.WlanScan.assert_called_once()
        self.timeout.assert_called_once_with(WIFI)
        self._connect.assert_called_once_with(self.client, LOW_BAND, TARGET)
        self.api.WlanDisconnect.assert_not_called()
        force.assert_not_called()
        client.login.assert_not_called()
        self.assertNotIn("网络在线", str(self.logger.info.call_args_list))
        self.assertEqual([self.roam.flag.name, self.roam.stamp.name],
                         sorted(p.name for p in self.path.parent.iterdir()))
        self.assertTrue(self.roam.stamp.read_bytes().isdigit())

    def test_third_round_must_span_twenty_seconds_and_same_ap(self):
        self.start_fault()
        self.assertFalse(self.fail_round(19))
        self._read.return_value = (replace(LOW_BAND, ap=b"444444"), -55)
        self.assertFalse(self.fail_round(31))
        self.assertFalse(self.fail_round(44))
        self.assertFalse(self.fail_round(100))
        self.api.WlanScan.assert_not_called()
        self._connect.assert_not_called()

    def test_portal_recovered_before_switch_does_not_blacklist_or_reconnect(self):
        self.start_fault()
        self.timeout.return_value = False
        self.assertTrue(self.fail_round(25))
        self._connect.assert_not_called()
        self.assertFalse(self.roam.avoid_until)
        self.assertFalse(self.roam.stamp.exists())

    def test_scan_interruption_and_disabled_flag_abort(self):
        self.start_fault()
        self.assertTrue(self.fail_round(25, wait=lambda _: True))
        self.timeout.assert_not_called()
        self.roam.set_enabled(False)
        self.assertFalse(self.fail_round(40))
        self._connect.assert_not_called()

    def test_stop_during_scan_cancels_before_direct_probe(self):
        self.start_fault()
        stopped = threading.Event()
        self.assertTrue(self.fail_round(25, stop=stopped.is_set, wait=lambda _: stopped.set()))
        self._connect.assert_not_called()
        self.timeout.assert_not_called()
        self.assertFalse(self.roam.stamp.exists())

    def test_no_target_falls_back_to_normal_recovery_only_on_physical_routes(self):
        for route in (18, WIFI.index):
            self._read.return_value = (LOW_BAND, -52)
            self._candidates.return_value = []
            client = Mock()
            client.probe.return_value = OUTAGE
            monitor = cli._Monitor(config.DEFAULT_CONFIG, self.logger, client, Mock(), None,
                                   self.roam, wait=lambda _: False)
            with patch.object(link, "_best_interface", return_value=route), \
                    patch.object(recovery, "reassociate", return_value=True) as force, \
                    patch("time.monotonic") as clock:
                for at in (0, 12, 24):
                    clock.return_value = at
                    monitor.step(None, None, True)
                self.assertEqual(force.call_count, int(route == WIFI.index))
                self._connect.assert_not_called()
                monitor.wake()

    def test_pending_auth_or_manual_login_cannot_start_fault_series(self):
        client = Mock()
        client.probe.return_value = OUTAGE
        monitor = cli._Monitor(config.DEFAULT_CONFIG, self.logger, client, Mock(), None,
                               self.roam, wait=lambda _: False)
        monitor.link = WIFI
        self._read.return_value = (LOW_BAND, -50)
        with patch("time.monotonic") as clock:
            for at in (0, 12, 24, 36, 48, 60):
                clock.return_value = at
                monitor.manual = at < 36
                monitor.deadline = 100 if at >= 36 else None
                monitor.step(None, None, True)
                self.assertIsNone(self.roam.fault)
        self.api.WlanScan.assert_not_called()
        self._connect.assert_not_called()
        self.timeout.assert_not_called()

    def test_change_during_direct_probe_aborts_without_cooldown(self):
        self.start_fault()
        def change(wifi):
            self._read.return_value = (AP, -54)
            return True
        self.timeout.side_effect = change
        self.assertTrue(self.fail_round(25))
        self.assertFalse(self.roam.avoid_until)
        self._connect.assert_not_called()
        self.assertFalse(self.roam.stamp.exists())

    def test_fault_avoids_weak_5ghz_and_all_24ghz_and_limits_scans(self):
        self.start_fault()
        self._candidates.return_value = [(TARGET, -68, 5180), (b"222222", -30, 2412)]
        for at in (25, 40, 58, 79):
            self.assertFalse(self.fail_round(at))
        self.api.WlanScan.assert_called_once()
        self._connect.assert_not_called()
        self.assertFalse(self.roam.stamp.exists())

    def test_faulty_ap_excluded_from_both_paths_until_expiry(self):
        self._read.return_value = (AP, -52)
        for at in (0, 12, 25):
            self.fail_round(at)
        self._connect.assert_called_once_with(self.client, AP, TARGET)
        other = replace(AP, ap=TARGET, channel=52)
        self._read.return_value = (other, -81)
        self._candidates.return_value = [(AP.ap, -40, 5180)]
        with patch.object(r.time, "time", return_value=int(self.roam.stamp.read_bytes()) + 901):
            for at in (950, 960, 970):
                self.assertFalse(self.tick(at))
            for at in (1000, 1015, 1030):
                self.assertFalse(self.fail_round(at))
            self.assertEqual(self._connect.call_count, 1)
            for at in (1830, 1845, 1860):
                self.fail_round(at)
            self.assertEqual(self._connect.call_count, 2)
            self._connect.assert_called_with(self.client, other, AP.ap)

    def test_reconnect_and_both_roaming_paths_share_persistent_budget(self):
        self.start_fault()
        self.assertTrue(self.fail_round(25))
        guard = recovery.WifiRecovery(self.logger, self.path.parent)
        with patch.object(recovery, "_routing_warning", return_value=""), \
                patch.object(recovery, "reassociate") as force:
            for now in (40, 55, 70):
                self.assertFalse(guard.observe(OUTAGE, now))
            force.assert_not_called()
        self.roam.stamp.rename(self.path.with_name("wifi-reconnect.timestamp"))
        self.roam = r.WifiRoaming(config.DEFAULT_CONFIG, self.path, self.logger)
        self._read.return_value = (AP, -82)
        for now in (80, 95, 110):
            self.assertFalse(self.fail_round(now))
            self.assertFalse(self.tick(now))
        self.assertEqual(self._connect.call_count, 1)

    def test_intervening_online_partial_failure_or_wake_resets_rounds(self):
        self._read.return_value = (LOW_BAND, -50)
        client = Mock()
        monitor = cli._Monitor(config.DEFAULT_CONFIG, self.logger, client, Mock(), None,
                               self.roam, wait=lambda _: False)
        with patch.object(link, "_best_interface", return_value=18), patch("time.monotonic") as clock:
            for i, result in enumerate([OUTAGE, OUTAGE, ProbeResult(NetworkState.ONLINE, link=WIFI),
                                        OUTAGE, OUTAGE, ProbeResult(NetworkState.UNKNOWN, link=WIFI),
                                        OUTAGE, OUTAGE, OUTAGE, OUTAGE]):
                if i == 8:
                    monitor.wake()
                clock.return_value = i * 12
                client.probe.return_value = result
                monitor.step(None, None, True)
        self._connect.assert_not_called()
        self.timeout.assert_not_called()

    def test_outage_cannot_confirm_internet_by_association_alone(self):
        self.weak()
        self.assertTrue(self.tick(20))
        self._read.return_value = (replace(AP, ap=TARGET), -56)
        with patch("time.monotonic", return_value=32):
            self.roam.tick(WIFI, lambda: False, outage_ssid=AP.ssid)
            text = self.roam.describe(WIFI)
        self.assertIn("信道 36", text)
        self.assertIn("-56 dBm", text)
        self.assertNotIn("iHBUT", text)
        self.assertNotIn(AP.profile, text)
        self.assertIsNotNone(self.roam.pending)
        self.assertNotIn("网络在线", str(self.logger.info.call_args_list))

    def test_network_event_preempts_roaming_request(self):
        self.weak()
        self.assertTrue(self.roam.wait_online(WIFI, 15, Mock(), None,
                                               outage_ssid=AP.ssid, changed=lambda: True))
        self.assertEqual(self.roam.count, 0)
        self._connect.assert_not_called()

    def test_tray_and_commands_persist_without_changing_config(self):
        config.save_config(self.path, {"service": "DX"})
        original = self.path.read_bytes()
        icon = tray.TrayIcon(self.logger, Mock(), self.path, roaming=self.roam)
        icon._taskbar_created = 9000
        icon._window_proc(0, tray._WM_COMMAND, tray.CMD_ROAM, 0)
        self.assertFalse(self.roam.enabled())
        for command in ("roam-on", "roam-status", "roam-off"):
            self.assertEqual(cli.main(["--config", str(self.path), command]), 0)
            self.assertEqual(self.roam.enabled(), command != "roam-off")
        self.assertEqual(original, self.path.read_bytes())


class NativeTests(unittest.TestCase):
    def test_fault_recheck_bound_to_physical_ip_and_only_timeout_counts(self):
        with patch.object(link, "select_campus_link", return_value=WIFI) as selected, \
                patch.object(link, "_forwarding", return_value=False) as forwarding, \
                patch.object(link, "_connect", return_value=nullcontext()) as dial:
            self.assertFalse(r._portal_timeout(WIFI))
            getter, address, timeout, source = dial.call_args.args
            self.assertEqual((getter(), address, timeout, source),
                             (WIFI, (r._HOST, 80), 1.5, (WIFI.address, 0)))
            for err in (ConnectionRefusedError(), PermissionError(), link.ForwardingConflict()):
                dial.side_effect = err
                self.assertFalse(r._portal_timeout(WIFI))
            dial.side_effect = TimeoutError()
            self.assertTrue(r._portal_timeout(WIFI))
            dial.reset_mock()
            forwarding.return_value = True
            self.assertFalse(r._portal_timeout(WIFI))
            selected.return_value = None
            self.assertFalse(r._portal_timeout(WIFI))
            dial.assert_not_called()

    def test_read_rejects_wrong_ssid_non_profile_and_invalid_rssi(self):
        info = r._Association(state=1, mode=4, length=5, bss_type=1)
        info.ssid[:5] = AP.ssid
        info.ap[:] = AP.ap
        info.profile[0] = ord("P")
        allowed = {AP.ssid}

        def read():
            with patch.object(link, "_wlan_query", side_effect=[
                info, C.c_uint32(52), C.c_int32(signal),
            ]):
                return r._read(None, allowed)

        signal = -80
        self.assertEqual(read(), (replace(AP, profile="P", channel=52), -80))
        info.ssid[:5] = b"other"
        self.assertIsNone(read())
        info.ssid[:5] = AP.ssid
        info.mode = 1
        self.assertIsNone(read())
        info.mode = 0
        signal = 0
        self.assertIsNone(read())

    def test_tray_check_mark_is_derived_from_saved_preference(self):
        guard = Mock(allowed={AP.ssid})
        icon = tray.TrayIcon(Mock(), Mock(), Path("test.log"), roaming=guard)
        icon._api = Mock()
        icon._api.CreatePopupMenu.return_value = 99
        for on in (True, False):
            guard.enabled.return_value = on
            icon._api.AppendMenuW.reset_mock()
            icon._menu(1)
            icon._api.AppendMenuW.assert_any_call(
                99, 8 if on else 0, tray.CMD_ROAM, "弱信号或故障时自动切换接入点")

    def test_invalid_scan_cache_is_treated_as_empty(self):
        wlan = Mock()
        wlan.WlanGetNetworkBssList.return_value = 13
        self.assertEqual(r._candidates((wlan, None, None), AP), [])
        wlan.WlanGetNetworkBssList.return_value = 5
        with self.assertRaises(OSError):
            r._candidates((wlan, None, None), AP)

    def test_target_selection(self):
        self.assertIsNone(r._choose(AP, -76, [
            (AP.ap, -50, 5260), (TARGET, -66, 5260), (TARGET, -50, 2432),
            (b"\x00" * 6, -45, 5260), (b"\xff" * 6, -42, 5200), (TARGET, 0, 5260)]))
        self.assertEqual(r._choose(AP, -79, [(TARGET, -67, 5260)])[0], TARGET)
        self.assertIsNone(r._choose(AP, -84, [(TARGET, -69, 5260)]))

    def test_connection_parameters_use_only_existing_profile_and_target(self):
        wlan = Mock()

        def connect(h, g, p, unused):
            params = C.cast(p, C.POINTER(r._Parameters)).contents
            self.assertEqual((params.mode, params.profile, params.bss_type, params.flags),
                             (0, AP.profile, 1, 0))
            self.assertEqual(C.string_at(params.ssid, 9), b"\x05\0\0\0iHBUT")
            desired = C.cast(params.bssids, C.POINTER(r._Desired)).contents
            self.assertEqual((desired.type, desired.revision, desired.size, desired.count, desired.total),
                             (128, 1, 20, 1, 1))
            self.assertEqual(bytes(desired.ap), TARGET)
            return 0

        wlan.WlanConnect.side_effect = connect
        self.assertEqual(r._connect((wlan, None, None), AP, TARGET), 0)
        wlan.WlanDisconnect.assert_not_called()

    def test_bss_list_filters_other_ssids_stale_and_incompatible_entries(self):
        wlan = Mock()
        size = 8 + 5 * C.sizeof(r._Bss)
        buf = C.create_string_buffer(size)
        header = (C.c_uint32 * 2).from_buffer(buf)
        header[:] = size, 5
        data = (r._Bss * 5).from_buffer(buf, 8)
        for row in data:
            row.bss_type, row.length = 1, 5
            row.ssid[:5] = b"iHBUT"
            row.host = (r._FILETIME_EPOCH + 999) * 10**7
            row.rssi, row.frequency = -56, 5260000
            row.ap[:] = TARGET
        data[1].ssid[:5] = b"other"
        data[2].capability = 16
        data[3].host -= 25 * 10**7
        data[4].host += 25 * 10**7

        def get(*args):
            C.cast(args[-1], C.POINTER(C.c_void_p))[0] = C.addressof(buf)
            return 0

        wlan.WlanGetNetworkBssList.side_effect = get
        with patch.object(r.time, "time", return_value=1000):
            self.assertEqual(r._candidates((wlan, None, None), AP), ROWS)
            header[0] -= 1
            with self.assertRaises(OSError):
                r._candidates((wlan, None, None), AP)
        self.assertEqual(wlan.WlanFreeMemory.call_count, 2)
