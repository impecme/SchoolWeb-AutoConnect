import ctypes
import os
import queue
import threading
import unittest
import uuid
from ctypes import wintypes as w
from pathlib import Path
from unittest.mock import Mock, call, patch

from schoolnet_autoconnect import __version__, tray


def icon_data(pointer):
    return ctypes.cast(pointer, ctypes.POINTER(tray._NotifyIconData)).contents


class TrayTests(unittest.TestCase):
    def setUp(self):
        self.logger = Mock()
        self.reconnect = Mock()
        self.log = Path("校园网络 & 测试") / "连接 (1).log"
        self.icon = tray.TrayIcon(self.logger, self.reconnect, self.log)
        self.api = self.icon._api = Mock()
        self.api.GetModuleHandleW.return_value = 10
        self.api.RegisterWindowMessageW.return_value = 0xC001
        self.api.GetMessageW.return_value = 0
        self.api.GetSystemMetrics.return_value = 16
        self.api.CreateIconFromResourceEx.return_value = 123
        self.icon._taskbar_created = 0xC001

    def test_six_colors_and_utf16_tooltip(self):
        text = "等待\0网络\n就绪" + "📶" * 100
        for state in ("online", "waiting", "checking", "manual", "error", "offline"):
            self.icon.update(text, state)
            self.icon._refresh(42)
            data = icon_data(self.api.Shell_NotifyIconW.call_args.args[1])
            self.assertTrue(data.szTip.startswith(f"SchoolWeb AutoConnect v{__version__}\n等待 网络 就绪"))
            self.assertLessEqual(len(data.szTip.encode("utf-16-le")), 254)
            self.assertEqual((data.hWnd, data.hIcon, data.uCallbackMessage), (42, 123, tray._WM_TRAY))
        resources = {args.args[0] for args in self.api.CreateIconFromResourceEx.call_args_list}
        self.assertEqual(len(resources), 6)
        self.assertEqual(self.api.DestroyIcon.call_args_list, [call(123)] * 6)

    def test_coalesce_updates_skip_successful_polls_and_restore_after_explorer_restart(self):
        self.icon._hwnd = 42
        self.icon.update("检查中", "checking")
        self.icon.update("已连接", "online")
        self.api.PostMessageW.assert_called_once_with(42, tray._WM_UPDATE, 0, 0)
        self.icon._window_proc(42, tray._WM_UPDATE, 0, 0)
        self.icon.update("已连接", "online")
        self.api.PostMessageW.assert_called_once()
        self.icon._window_proc(42, self.icon._taskbar_created, 0, 0)
        calls = self.api.Shell_NotifyIconW.call_args_list
        self.assertEqual([c.args[0] for c in calls], [tray._NIM_MODIFY, tray._NIM_ADD])
        self.assertTrue(all(icon_data(c.args[1]).szTip.endswith("已连接") for c in calls))

    def test_failed_registration_retries_even_when_status_is_unchanged(self):
        self.api.Shell_NotifyIconW.side_effect = [False, False, False, True]
        self.icon._hwnd = 42
        self.icon._refresh(42, add=True)
        self.icon.update("正在检查网络", "checking")
        self.api.PostMessageW.assert_called_once()
        self.icon._refresh(42)
        self.icon.update("正在检查网络", "checking")
        self.api.PostMessageW.assert_called_once()
        self.assertEqual(self.api.Shell_NotifyIconW.call_args.args[0], tray._NIM_ADD)

    def test_update_during_shell_call_is_not_lost(self):
        self.icon._hwnd = 42
        self.api.Shell_NotifyIconW.side_effect = lambda *_: self.icon.update("未连接", "offline") or True
        self.icon._refresh(42, add=True)
        self.api.Shell_NotifyIconW.side_effect = None
        self.icon._window_proc(42, tray._WM_UPDATE, 0, 0)
        self.api.PostMessageW.assert_called_once()
        self.assertTrue(icon_data(self.api.Shell_NotifyIconW.call_args.args[1]).szTip.endswith("未连接"))

    def test_native_menu_offers_exit_and_disable_separately(self):
        self.icon.update("等待 Wi-Fi & DHCP", "waiting")
        self.api.CreatePopupMenu.return_value = 77
        self.icon._window_proc(42, tray._WM_TRAY, 1, tray._WM_RBUTTONUP)
        self.assertEqual(self.api.AppendMenuW.call_args_list, [
            call(77, 1, 0, "状态：等待 Wi-Fi && DHCP"), call(77, 0x800, 0, None),
            call(77, 0, tray.CMD_RECONNECT, "立即重连"), call(77, 0, tray.CMD_LOG, "查看日志"),
            call(77, 0x800, 0, None),
            call(77, 0, tray.CMD_EXIT, "退出监控（下次登录恢复）"),
            call(77, 0, tray.CMD_DISABLE, "停用并取消开机启动"),
        ])
        self.api.TrackPopupMenu.assert_called_once()
        self.api.DestroyMenu.assert_called_once_with(77)
        self.reconnect.assert_not_called()

    def test_exit_and_disable_only_signal_the_monitor(self):
        stop = Mock()
        self.icon._on_stop = stop
        self.icon._window_proc(42, tray._WM_COMMAND, tray.CMD_EXIT, 0)
        self.icon._window_proc(42, tray._WM_COMMAND, tray.CMD_DISABLE, 0)
        self.assertEqual(stop.call_args_list, [call(False), call(True)])
        self.reconnect.assert_not_called()

    @patch.object(tray.subprocess, "Popen")
    def test_commands_only_signal_or_open_a_single_literal_path(self, launch):
        def system_directory(buffer, size):
            buffer.value = str(Path.cwd() / "System32")
            return len(buffer.value)

        self.api.GetSystemDirectoryW.side_effect = system_directory
        for command in (999, tray.CMD_LOG, tray.CMD_RECONNECT):
            self.icon._window_proc(42, tray._WM_COMMAND, command, 0)
        self.reconnect.assert_called_once_with()
        launch.assert_called_once_with(
            [str(Path.cwd() / "System32" / "notepad.exe"), str(self.log.absolute())], shell=False
        )
        self.api.PostQuitMessage.assert_not_called()

    def test_callback_error_is_contained_and_menu_is_freed_on_error(self):
        self.reconnect.side_effect = RuntimeError("unavailable")
        self.api.TrackPopupMenu.side_effect = OSError("no desktop")
        self.icon._window_proc(42, tray._WM_COMMAND, tray.CMD_RECONNECT, 0)
        self.icon._window_proc(42, tray._WM_TRAY, 1, tray._WM_RBUTTONUP)
        self.assertEqual(self.logger.warning.call_count, 2)
        self.api.DestroyMenu.assert_called_once()

    def test_unavailable_ui_does_not_interrupt_watch(self):
        with patch.object(tray, "_Win32", side_effect=OSError("no desktop")), self.icon as icon:
            icon.update("已连接", "online")
        self.assertFalse(icon._thread.is_alive())
        self.logger.warning.assert_called_once()

    def test_shutdown_before_window_creation_leaves_no_icon_or_pending_action(self):
        self.api.CreateWindowExW.return_value = 42
        # Delay the worker until the watch loop has already left the context.
        with patch.object(self.icon._thread, "start"), self.icon as icon:
            icon.update("检查中", "checking")
        with patch.object(tray, "_Win32", return_value=self.api):
            icon._run()
        icon._window_proc(42, tray._WM_COMMAND, tray.CMD_RECONNECT, 0)
        self.reconnect.assert_not_called()
        self.api.Shell_NotifyIconW.assert_not_called()
        self.api.DestroyWindow.assert_called_once_with(42)
        self.logger.warning.assert_not_called()

    def test_nonblocking_start_preserves_early_update_and_cleans_up(self):
        ready = threading.Event()
        self.api.CreateWindowExW.side_effect = lambda *_: 42 if ready.wait(2) else 0
        with patch.object(tray, "_Win32", return_value=self.api), self.icon as icon:
            icon.update("尚未连接", "offline")
            ready.set()
            icon._thread.join(timeout=3)
        self.logger.warning.assert_not_called()
        added, removed = self.api.Shell_NotifyIconW.call_args_list
        self.assertEqual((added.args[0], removed.args[0]), (tray._NIM_ADD, tray._NIM_DELETE))
        self.assertTrue(icon_data(added.args[1]).szTip.endswith("尚未连接"))
        self.api.DestroyWindow.assert_called_once_with(42)
        self.api.UnregisterClassW.assert_called_once_with(tray.WINDOW_CLASS, 10)


@unittest.skipUnless(os.name == "nt" and os.environ.get("SCHOOLWEB_TEST_TRAY") == "1",
                     "opt in to a temporary Explorer icon with SCHOOLWEB_TEST_TRAY=1")
class WindowsTrayTests(unittest.TestCase):
    def test_hidden_window_and_real_shell(self):
        # Own window and icon only. Intercept the popup before it takes focus or needs any input.
        name = "SchoolWebAutoConnect.Tray.Test." + uuid.uuid4().hex
        api = tray._Win32()
        user = ctypes.WinDLL("user32")
        user.FindWindowW.argtypes = [w.LPCWSTR, w.LPCWSTR]
        user.FindWindowW.restype = w.HWND
        user.IsWindowVisible.argtypes = [w.HWND]
        user.GetMenuItemID.argtypes = [w.HMENU, ctypes.c_int]
        notifications = queue.Queue()
        commands = queue.Queue()
        reconnect = threading.Event()
        logger = Mock()
        notify = api.Shell_NotifyIconW

        def observe(action, pointer):
            ok = notify(action, pointer)
            data = icon_data(pointer)
            notifications.put((action, bool(ok), data.hWnd, data.szTip))
            return ok

        def inspect_menu(menu, *args):
            commands.put((user.GetMenuItemID(menu, 2), user.GetMenuItemID(menu, 3)))
            return True

        api.Shell_NotifyIconW = observe
        api.SetForegroundWindow = Mock()
        api.TrackPopupMenu = inspect_menu
        with patch.object(tray, "WINDOW_CLASS", name), patch.object(tray, "_Win32", return_value=api), \
                patch.object(tray.subprocess, "Popen") as launch:
            with tray.TrayIcon(logger, reconnect.set, Path("测试 & 日志.log")) as icon:
                action, ok, hwnd, tip = notifications.get(timeout=5)
                self.assertEqual((action, ok), (tray._NIM_ADD, True))
                self.assertEqual(user.FindWindowW(name, tip), hwnd)
                self.assertFalse(user.IsWindowVisible(hwnd))
                icon.update("测试已连接", "online")
                tip = f"SchoolWeb AutoConnect v{__version__}\n测试已连接"
                self.assertEqual(notifications.get(timeout=5), (tray._NIM_MODIFY, True, hwnd, tip))
                self.assertEqual(user.FindWindowW(name, tip), hwnd)
                self.assertTrue(api.PostMessageW(hwnd, tray._WM_TRAY, 1, tray._WM_RBUTTONUP))
                connect_id, log_id = commands.get(timeout=5)
                self.assertEqual((connect_id, log_id), (tray.CMD_RECONNECT, tray.CMD_LOG))
                self.assertTrue(api.PostMessageW(hwnd, tray._WM_COMMAND, log_id, 0))
                self.assertTrue(api.PostMessageW(hwnd, tray._WM_COMMAND, connect_id, 0))
                self.assertTrue(reconnect.wait(5))
                launch.assert_called_once()
                # Simulate Explorer losing just our test icon, never broadcast to other windows.
                data = tray._NotifyIconData(ctypes.sizeof(tray._NotifyIconData), hwnd, 1)
                self.assertTrue(notify(tray._NIM_DELETE, ctypes.byref(data)))
                self.assertTrue(api.PostMessageW(hwnd, icon._taskbar_created, 0, 0))
                self.assertEqual(notifications.get(timeout=5), (tray._NIM_ADD, True, hwnd, tip))
            self.assertFalse(icon._thread.is_alive())
            self.assertEqual(notifications.get(timeout=2)[:3], (tray._NIM_DELETE, True, hwnd))
            self.assertFalse(user.FindWindowW(name, None))
            logger.warning.assert_not_called()
