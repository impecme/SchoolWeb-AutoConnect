import ctypes
import os
import socket
import threading
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from schoolnet_autoconnect import events
from schoolnet_autoconnect.windows import StopSignal


def inject_resume(listener):
    """Invoke this process's power callback without broadcasting a system event."""
    recipient = listener._recipient
    return recipient.callback(recipient.context, 0x12, None)


def registration(handle):
    def register(*args):
        ctypes.cast(args[-1], ctypes.POINTER(ctypes.c_void_p))[0] = handle
        return 0

    return Mock(side_effect=register)


class NetworkEventTests(unittest.TestCase):
    def setUp(self):
        self.logger = Mock()
        self.listener = events.NetworkEvents(self.logger)
        self.ip = SimpleNamespace(
            NotifyUnicastIpAddressChange=registration(11),
            NotifyIpInterfaceChange=registration(12),
            CancelMibChangeNotify2=Mock(return_value=0),
        )
        self.wlan = SimpleNamespace(
            WlanOpenHandle=registration(13),
            WlanRegisterNotification=Mock(return_value=0),
            WlanCloseHandle=Mock(return_value=0),
        )
        self.power = SimpleNamespace(
            PowerRegisterSuspendResumeNotification=registration(14),
            PowerUnregisterSuspendResumeNotification=Mock(return_value=0),
        )
        libraries = {"iphlpapi.dll": self.ip, "wlanapi.dll": self.wlan, "powrprof.dll": self.power}
        real_dll = getattr(ctypes, "WinDLL", None)

        def load(name, **kwargs):
            if name == "kernel32.dll" and real_dll:
                return real_dll(name, **kwargs)
            return libraries[name]

        # Real, private kernel events on Windows. Never register with a system
        # notification service or open the production monitor's stop event.
        if os.name != "nt":
            wake = threading.Event()

            def wait_one(handle, milliseconds):
                if handle.wait(milliseconds / 1000):
                    handle.clear()
                    return 0
                return 258

            libraries["kernel32.dll"] = SimpleNamespace(
                CreateEventW=Mock(return_value=wake), SetEvent=Mock(side_effect=lambda handle: handle.set()))
            self.replace(events, "_winapi", SimpleNamespace(
                WaitForSingleObject=wait_one, WAIT_OBJECT_0=0, CloseHandle=Mock()))
        self.replace(ctypes, "WinDLL", load)
        self.hardware = self.replace(events.link, "_is_hardware", Mock(return_value=True))
        self.stop = StopSignal("SchoolWeb-Events-Test-" + uuid.uuid4().hex)
        self.addCleanup(self.stop.close)

    def replace(self, target, name, value):
        replacement = patch.object(target, name, value, create=True)
        self.addCleanup(replacement.stop)
        return replacement.start()

    def ip_change(self, change=0, *, kind=71, index=5, address=None, family=socket.AF_INET):
        if address is None:
            register = self.ip.NotifyIpInterfaceChange
            row = events._Interface()
        else:
            register = self.ip.NotifyUnicastIpAddressChange
            row = events._Unicast()
            row.ip[:] = socket.inet_aton(address)
        row.family, row.luid, row.index = family, (kind << 48) | (index << 24), index
        _, callback, context, _, _ = register.call_args.args
        callback(context, ctypes.byref(row), change)

    def wlan_change(self, code, source=8):
        _, _, _, callback, context, _, _ = self.wlan.WlanRegisterNotification.call_args.args
        data = events._WlanNotification(source, code)
        callback(ctypes.byref(data), context)

    def test_registers_ipv4_wlan_power_and_cleans_up_once(self):
        with self.listener as listener:
            for register in (self.ip.NotifyUnicastIpAddressChange, self.ip.NotifyIpInterfaceChange):
                family, callback, context, initial, _ = register.call_args.args
                self.assertEqual(family, socket.AF_INET)
                self.assertFalse(initial)
                callback(context, None, 3)
            self.assertEqual(self.wlan.WlanRegisterNotification.call_args.args[1:3], (8, True))
            self.assertEqual(self.power.PowerRegisterSuspendResumeNotification.call_args.args[0], 2)
            self.assertFalse(listener.consume())
            self.logger.info.assert_called_once()
            self.logger.warning.assert_not_called()
        self.assertEqual([c.args[0].value for c in self.ip.CancelMibChangeNotify2.call_args_list], [12, 11])
        self.wlan.WlanCloseHandle.assert_called_once()
        self.assertEqual(self.wlan.WlanCloseHandle.call_args.args[0].value, 13)
        self.power.PowerUnregisterSuspendResumeNotification.assert_called_once()
        self.assertEqual(self.power.PowerUnregisterSuspendResumeNotification.call_args.args[0].value, 14)
        self.assertNotIn(context, events._listeners)

    def test_ip_keys_and_filtering(self):
        self.assertEqual((events._Interface.luid.offset, events._Interface.index.offset), (8, 16))
        self.assertEqual((events._Unicast.luid.offset, events._Unicast.index.offset), (32, 40))
        with self.listener as listener:
            for kind in (24, 53, 131):  # ignore loopback and tunnel parameter noise
                self.ip_change(kind=kind)
                self.ip_change(0, kind=kind, address="10.1.2.3")
            self.ip_change(1, kind=24, address="127.0.0.1")
            self.ip_change(3)
            self.ip_change(index=0)
            self.ip_change(family=socket.AF_INET6)
            self.hardware.assert_not_called()
            self.hardware.return_value = False
            self.ip_change(kind=6)
            self.ip_change(2, kind=6, address="10.1.2.3")
            self.assertFalse(listener.consume())
            self.hardware.return_value = True
            self.ip_change(kind=6)
            self.assertTrue(listener.consume())
            self.ip_change(1, address="10.1.2.3")
            self.assertTrue(listener.wait(0, self.stop))
            self.ip_change(2, address="10.1.2.3")
            self.assertTrue(listener.consume())
            self.assertFalse(listener.consume())

    def test_tunnel_appearance_and_removal_wake_physical_probe_only(self):
        with self.listener as listener:
            for kind in (53, 131):
                self.ip_change(1, kind=kind, index=17, address="198.18.0.1")
                self.assertTrue(listener.wait(0, self.stop))
                self.ip_change(2, kind=kind, index=17)
                self.assertTrue(listener.wait(0, self.stop))
                self.ip_change(2, kind=kind, index=17)
                self.assertFalse(listener.consume())
            self.hardware.assert_not_called()
            self.assertFalse(listener.take_reconnect())

    def test_event_generation_coalesces_duplicates_and_retains_only_safe_labels(self):
        with self.listener as listener:
            self.assertEqual(listener.generation, 0)
            self.wlan_change(21)
            self.wlan_change(21)
            self.ip_change(1, kind=53, index=17, address="198.18.0.1")
            self.wlan_change(10)
            self.assertEqual(listener.generation, 3)
            notices = listener.take_changes()
            self.assertEqual([kind for _, kind in notices], ["无线断开", "隧道接口新增", "无线连接完成"])
            self.assertNotIn("198.18", str(notices))
            self.assertFalse(listener.take_changes())
            self.assertTrue(listener.consume())  # The wake-up is independent of diagnostics.
            listener.request_reconnect()
            self.assertEqual(listener.generation, 3)
            for _ in range(20):
                self.wlan_change(21)
                self.wlan_change(10)
            self.assertEqual(len(listener.take_changes()), 16)

    def test_debounce_preserves_changes_and_expires(self):
        with self.listener as listener, patch.object(events.time, "monotonic", return_value=100) as clock:
            self.ip_change(kind=6)
            self.ip_change(1, address="10.1.2.3")
            self.assertTrue(listener.consume())
            for _ in range(10):
                self.ip_change(kind=6)
                self.ip_change(1, address="10.1.2.3")
            self.assertFalse(listener.consume())
            self.ip_change(1, address="10.1.2.4")
            self.assertTrue(listener.consume())
            clock.return_value += 2
            self.ip_change(kind=6)
            self.assertTrue(listener.consume())

    def test_wlan_parameter_noise_does_not_interrupt_polling(self):
        with self.listener as listener:
            for _ in range(4):
                self.ip_change(kind=71)
                self.assertFalse(listener.consume())
            self.wlan_change(10)
            self.assertTrue(listener.consume())
            self.ip_change(0, address="192.0.2.8")
            self.assertTrue(listener.consume())
            self.ip_change(2, kind=71)
            self.assertTrue(listener.consume())

    def test_wlan_parameter_updates_remain_a_fallback_without_wlan_notifications(self):
        self.wlan.WlanRegisterNotification.return_value = 5
        with self.listener as listener:
            self.ip_change(kind=71)
            self.assertTrue(listener.consume())

    def test_wlan_reconnect_is_not_lost_in_burst(self):
        with self.listener as listener:
            self.wlan_change(7)  # scan complete
            self.wlan_change(10, source=16)
            self.wlan_change(9)  # connection starting
            self.assertFalse(listener.consume())
            for code in (10, 21, 10):
                self.wlan_change(code)
                self.assertTrue(listener.consume())
                self.wlan_change(code)
                self.assertFalse(listener.consume())

    def test_resume_only_and_stop_takes_priority_over_pending_wake(self):
        with self.listener as listener:
            recipient = listener._recipient
            self.assertEqual(recipient.callback(recipient.context, 4, None), 0)  # suspend
            self.assertFalse(listener.consume())
            self.assertEqual(inject_resume(listener), 0)
            self.stop.set()
            self.assertFalse(listener.wait(5, self.stop))
            self.stop.reset()
            self.assertTrue(listener.wait(0, self.stop))
            recipient.callback(recipient.context, 7, None)  # same resume, interactive notification
            self.assertFalse(listener.consume())

    def test_partial_registration_keeps_remaining_sources_and_reports_missing(self):
        self.wlan.WlanRegisterNotification.return_value = 5
        del self.ip.NotifyIpInterfaceChange
        with self.listener as listener:
            self.wlan.WlanCloseHandle.assert_called_once()
            self.logger.info.assert_called_once()
            message, *args = self.logger.info.call_args.args
            self.assertIn("睡眠恢复", message % tuple(args))
            self.assertIn("不可用：IPv4 接口、WLAN", message % tuple(args))
            inject_resume(listener)
            self.assertTrue(listener.wait(0, self.stop))
        self.wlan.WlanCloseHandle.assert_called_once()
        self.ip.CancelMibChangeNotify2.assert_called_once()
        self.power.PowerUnregisterSuspendResumeNotification.assert_called_once()

    def test_unavailable_sources_still_accept_stop_and_manual_reconnect(self):
        for register in (self.ip.NotifyUnicastIpAddressChange, self.ip.NotifyIpInterfaceChange,
                         self.wlan.WlanOpenHandle, self.power.PowerRegisterSuspendResumeNotification):
            register.side_effect = OSError("unavailable")
        with self.listener as listener:
            self.logger.warning.assert_called_once()
            self.logger.info.assert_not_called()
            self.assertFalse(listener.consume())
            self.assert_prompt_wait(self.stop, listener.request_reconnect, True)
            self.assertTrue(listener.take_reconnect())
            self.assertFalse(listener.wait(0.01, self.stop))
            self.assert_prompt_wait(self.stop, self.stop.set, False)
        self.ip.CancelMibChangeNotify2.assert_not_called()
        self.wlan.WlanCloseHandle.assert_not_called()
        self.power.PowerUnregisterSuspendResumeNotification.assert_not_called()

    def test_unavailable_wake_handle_has_interruptible_polling_fallback(self):
        with patch.object(events, "_Wake", side_effect=OSError("unavailable")), self.listener:
            self.logger.warning.assert_called_once()
            self.assert_prompt_wait(self.stop, self.stop.set, False)
            self.ip.NotifyIpInterfaceChange.assert_not_called()
            self.wlan.WlanOpenHandle.assert_not_called()
            self.power.PowerRegisterSuspendResumeNotification.assert_not_called()

    def test_setup_exception_unwinds_earlier_registrations(self):
        self.wlan.WlanRegisterNotification.side_effect = RuntimeError("interrupted")
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with self.listener:
                self.fail("Unexpected setup success")
        self.assertNotIn(self.listener._context, events._listeners)
        self.assertEqual(self.ip.CancelMibChangeNotify2.call_count, 2)
        self.wlan.WlanCloseHandle.assert_called_once()
        self.assertFalse(self.listener.consume())

    def test_shutdown_retires_callbacks_even_on_error_and_reentry(self):
        def unregister(handle):
            inject_resume(self.listener)  # callback in flight during deregistration
            return 5

        self.power.PowerUnregisterSuspendResumeNotification.side_effect = unregister
        with self.assertRaisesRegex(ValueError, "watch failed"):
            with self.listener as listener:
                old = listener._recipient
                raise ValueError("watch failed")
        self.assertFalse(listener.consume())
        self.assertEqual(self.ip.CancelMibChangeNotify2.call_count, 2)
        self.wlan.WlanCloseHandle.assert_called_once()
        with self.listener as listener:
            old.callback(old.context, 0x12, None)
            self.assertFalse(listener.consume())
            inject_resume(listener)
            self.assertTrue(listener.consume())

    def assert_prompt_wait(self, stop, trigger, expected):
        timer = threading.Timer(0.05, trigger)
        timer.start()
        try:
            start = time.monotonic()
            result = self.listener.wait(4, stop)
            elapsed = time.monotonic() - start
            self.assertIs(result, expected)
            self.assertLess(elapsed, 1.0)
            self.assertTrue(stop.is_set() or result)
        finally:
            timer.join()

    def test_blocked_wait_wakes_for_local_callback_and_stop(self):
        with self.listener as listener:
            self.assertFalse(listener.wait(0.01, self.stop))
            self.assert_prompt_wait(self.stop, lambda: inject_resume(listener), True)
            self.assertFalse(listener.consume())
            self.assert_prompt_wait(self.stop, self.stop.set, False)

    def test_tray_clicks_wake_only_one_monitor_cycle_and_stop_takes_priority(self):
        with self.listener as listener:
            self.assert_prompt_wait(self.stop, listener.request_reconnect, True)
            self.assertTrue(listener.take_reconnect())
            self.assertFalse(listener.take_reconnect())
            for _ in range(4):
                listener.request_reconnect()
            self.assertTrue(listener.wait(0, self.stop))
            self.assertTrue(listener.take_reconnect())
            self.assertFalse(listener.wait(0, self.stop))
            self.stop.set()
            listener.request_reconnect()
            self.assertFalse(listener.wait(0, self.stop))

    def test_wait_only_signal_and_timeout(self):
        stop = threading.Event()
        with self.listener as listener:
            self.assertFalse(listener.wait(-1, stop))
            start = time.monotonic()
            self.assertFalse(listener.wait(0.03, stop))
            self.assertGreaterEqual(time.monotonic() - start, 0.02)
            self.assert_prompt_wait(stop, lambda: self.wlan_change(10), True)
            self.assert_prompt_wait(stop, stop.set, False)
