from __future__ import annotations

import argparse
import ctypes
import getpass
import logging
import sys
import time
import traceback
from ctypes import wintypes
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from . import __version__
from .config import default_config_path, get_password, load_config, save_config
from .dpapi import protect
from .events import NetworkEvents
from .portal import AUTH_VERIFIED_MESSAGE, EPortalClient, LoginState, NetworkState, PortalError
from .recovery import WifiRecovery
from .roaming import WifiRoaming
from .services import SERVICES, known_service, service_code, service_label
from .tray import TrayIcon
from .windows import (SingleInstance, StopSignal, acknowledge_monitor_start, install_and_start,
                      notify_manual_login, stop_monitor, uninstall_task)


WATCH_ERROR_INITIAL_DELAY_SECONDS = 10
WATCH_ERROR_MAX_DELAY_SECONDS = 300
CONFIRMATION_TIMEOUT_SECONDS = 30


def _command_hint(command: str) -> str:
    if getattr(sys, "frozen", False):
        return '"{}" {}'.format(Path(sys.executable).name, command)
    return "python autoconnect.py {}".format(command)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="校园网 ePortal 自动连接工具")
    parser.add_argument(
        "--config",
        type=Path,
        default=default_config_path(),
        help="配置文件路径（默认保存在当前 Windows 用户的 LocalAppData）",
    )
    parser.add_argument("--verbose", action="store_true", help="输出更详细的日志")
    service = parser.add_mutually_exclusive_group()
    service.add_argument("--service", help="安装时指定移动、电信、联通、校园网、auto 或门户服务值")
    service.add_argument("--choose-service", action="store_true", help="安装时选择线路，沿用已保存的账号和密码")
    parser.add_argument(
        "command",
        nargs="?",
        choices=("setup", "check", "login", "watch", "install", "stop", "disable", "uninstall",
                 "roam-on", "roam-off", "roam-status"),
        default="check",
    )
    return parser


def _log_file(config: Dict[str, Any]) -> Path:
    path = str(config.get("log_path") or "").strip()
    if path:
        return Path(path).expanduser().resolve()
    return default_config_path().with_name("schoolnet_autoconnect.log")


def configure_logging(config: Dict[str, Any], verbose: bool) -> logging.Logger:
    logger = logging.getLogger("schoolnet_autoconnect")
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    # pythonw.exe has no console stream. The file handler below remains the
    # source of truth for scheduled-task diagnostics in that mode.
    if sys.stderr is not None:
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        console.setLevel(logging.DEBUG if verbose else logging.INFO)
        logger.addHandler(console)

    file_path = _log_file(config)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        file_path,
        maxBytes=1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.addHandler(file_handler)
    return logger


def _load_or_exit(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise RuntimeError("未找到配置文件，请先运行: {}".format(_command_hint("setup")))
    try:
        return load_config(path)
    except (OSError, ValueError) as error:
        raise RuntimeError("读取配置失败: {}".format(error)) from error


def _choose_service(current: Optional[str] = None) -> Optional[str]:
    print("请选择账号已开通的上网线路")
    if current is not None:
        print("当前设置为" + service_label(current))
    for number, row in enumerate(SERVICES, 1):
        print(f"  {number}. {service_label(row[0])}")
    print("  0. 自动（使用网页预选或默认服务）")
    print("  5. 其他门户的自定义服务")
    prompt = "输入编号、名称或代码，回车" + ("取消切换" if current is not None else "选择自动") + "："
    while True:
        value = input(prompt).strip()
        if not value:
            return None if current is not None else "auto"
        if value == "0" or service_code(value) == "auto":
            return "auto"
        if value in ("1", "2", "3", "4"):
            return SERVICES[int(value) - 1][0]
        if known_service(value):
            return service_code(value)
        if value == "5":
            custom = input("请输入登录页显示的服务名或内部值：").strip()
            if custom:
                return custom
        print("未识别该线路，请重新选择。其他服务请先输入 5。")


def _setup(path: Path) -> int:
    print("校园网自动连接配置（密码不会以明文写入配置文件）")
    portal = input("门户地址 [http://172.16.54.18/eportal/]: ").strip()
    portal = portal or "http://172.16.54.18/eportal/"
    service = _choose_service()
    username = input("校园网账号: ").strip()
    if not username:
        print("账号不能为空", file=sys.stderr)
        return 2
    password = getpass.getpass("校园网密码: ")
    if not password:
        print("密码不能为空", file=sys.stderr)
        return 2

    values: Dict[str, Any] = {
        "portal_base_url": portal,
        "service": service,
        "username": username,
        "password_protected": protect(password),
    }
    save_config(path, values)
    print("配置已保存到: {}".format(path))
    print("下一步可运行: {}".format(_command_hint("login")))
    return 0


def _check(config: Dict[str, Any], logger: logging.Logger) -> int:
    client = EPortalClient(config, "", logger)
    status = client.probe()
    if status.online:
        print("在线")
        return 0
    print(status.state.value + ("：" + status.error if status.error else ""))
    return 1


def _login(config: Dict[str, Any], logger: logging.Logger) -> int:
    password = get_password(config)
    client = EPortalClient(config, password, logger)
    result = client.login()
    if result.state is LoginState.ONLINE:
        logger.info("网络在线（本轮未提交认证）")
        print("网络已在线，本次无需提交认证")
        return 0
    logger.log(logging.INFO if result.success else logging.WARNING, "%s", result.message)
    if result.success:
        print("认证成功: {}".format(result.message))
        return 0
    print(result.message, file=sys.stderr)
    return 1


class _Monitor:
    """State for one running watcher. Only this thread may submit credentials."""

    def __init__(self, config, logger, client, notify, tray, roaming=None, wait=time.sleep):
        self.client = client
        self.logger = logger
        self.notify = notify
        self.tray = tray
        self.interval = max(10, int(config.get("check_interval_seconds", 60)))
        self.warmup = int(config.get("startup_delay_seconds", 0))
        self.started = time.monotonic()
        self.fast_until = self.started + self.warmup
        self.link = None
        self.previous = ""
        self.first_check = True
        self.timer_reported = False
        self.manual = False
        self.wifi = (WifiRecovery(logger, roaming.directory if roaming else None)
                     if config.get("auto_reconnect_wifi", True) else None)
        self.roaming = roaming
        self.wait = wait
        self.loss_since = None
        self.next_detail = 0
        self.followups = []
        self._clear_confirmation()
        self._reset_backoff()

    def _clear_confirmation(self):
        self.deadline = None
        self.expired = False
        self.recovery_used = False

    def _reset_backoff(self):
        self.error_delay = WATCH_ERROR_INITIAL_DELAY_SECONDS
        self.inconclusive = 0

    def wake(self):
        # A notification may be a lease renewal on the same network, so it
        # must not by itself lift a manual challenge or permit a second POST.
        self.fast_until = time.monotonic() + self.warmup
        if self.wifi:
            self.wifi.reset()
        if self.roaming:
            self.roaming.clear_fault()
            self.roaming.reset()
        self._reset_backoff()
        if self.deadline is None:
            self.client.clear_session_cookies()
        self.logger.debug("网络状态变化或系统唤醒，立即复查")

    def _backoff(self):
        delay = self.error_delay
        self.error_delay = min(2 * delay, WATCH_ERROR_MAX_DELAY_SECONDS)
        return delay

    def _report(self, message, level=logging.INFO):
        if message == self.previous:
            self.logger.debug("%s", message)
        else:
            self.logger.log(level, "%s", message)
            self.previous = message

    def _status(self, text, state):
        if self.tray is not None:
            try:
                self.tray.update(text, state)
            except Exception as error:
                self.tray = None
                self.logger.warning("托盘状态更新失败，继续后台监控（%s）", type(error).__name__)

    def _online(self, now):
        self._status("网络已连接", "online")
        if self.manual:
            self._report("等待人工处理期间检测到网络已在线")
        elif self.deadline is not None and now <= self.deadline:
            self._report(AUTH_VERIFIED_MESSAGE)
        else:
            self._report("网络在线（本轮未提交认证）")
        self.manual = False
        self._clear_confirmation()
        self._reset_backoff()
        return self._confirmed_delay(now)

    def _confirmed_delay(self, now):
        if self.loss_since is not None:
            self.logger.info("自首轮异常探测开始 %.1f 秒后确认联网，安排短期复查",
                             now - self.loss_since)
            self.loss_since = None
            self.followups = [5, 15, 30]
        return min(self.interval, self.followups.pop(0)) if self.followups else self.interval

    def _record_changes(self, events):
        changes = getattr(events, "take_changes", lambda: ())()
        if not isinstance(changes, tuple) or not changes:
            return
        now = time.monotonic()
        labels = "，".join("{}（{:.1f} 秒前）".format(kind, now - at) for at, kind in changes)
        radio = self.roaming.describe() if self.roaming else ""
        self.logger.info("网络事件：%s%s", labels, "，" + radio if radio else "")
        if any(kind == "无线断开" for _, kind in changes):
            self.followups = [5, 15, 30]

    def _diagnose(self, status, started, now):
        if status.state in (NetworkState.OTHER_WIFI, NetworkState.WIFI_UNKNOWN):
            self.loss_since = None
            self.followups.clear()
            return
        if status.unreachable_ssid or (status.state is NetworkState.LINK_DOWN and self.link):
            if self.loss_since is None:
                self.loss_since = started
                self.next_detail = 0
        if status.online and self.loss_since is not None:
            self.logger.info("联网复核依据 %s，耗时 %.1f 秒，%s", status.source or "链路",
                             now - started, status.timings)
        if (status.state in (NetworkState.UNKNOWN, NetworkState.LINK_DOWN)
                and now >= self.next_detail):
            self.next_detail = now + 30
            radio = self.roaming.describe(status.link) if self.roaming else ""
            self.logger.info("异常探测耗时 %.1f 秒，%s，%s%s", now - started,
                             "校内外均不可达" if status.unreachable_ssid else status.state.value,
                             status.timings or "未发出网络请求", "，" + radio if radio else "")

    def _wait_for_confirmation(self, now):
        self._status("门户已受理，等待联网", "waiting")
        remaining = self.deadline - now
        if remaining > 0:
            return min(5, remaining)
        # Discard any form observed before the deadline. A further login
        # requires a new probe, not a replay of a previously accepted request.
        self.deadline = None
        self.expired = True
        self.client.clear_session_cookies()
        self._report("联网确认超时，重新检查门户状态", logging.WARNING)
        return 1

    def _login(self, status, requested):
        if self.manual:
            self._status("请在校园网登录页完成认证", "manual")
            self._report("等待人工完成认证")
            if requested:
                self.notify(status.url, "请在校园网登录页完成认证")
            return self.interval
        if self.expired:
            if self.recovery_used or status.source not in ("学校发现入口", "外网探测"):
                self.manual = True
                reason = "门户受理后仍要求登录，请在校园网登录页确认"
                self._report(reason, logging.WARNING)
                self._status(reason, "manual")
                self.notify(status.url, reason)
                return self.interval
            self.recovery_used = True
            self.logger.info("重新发现校园网登录页，进行一次补充认证")

        self.logger.info("发现校园网登录页%s", "（" + status.error + "）" if status.error else "")
        self._status("正在登录校园网", "checking")
        result = self.client.login(status)
        self._report(result.message, logging.INFO if result.success else logging.WARNING)
        if result.state is LoginState.RETRY:
            self._status("认证暂未成功，稍后重试", "error")
            return self._backoff()
        self._reset_backoff()
        if result.state is LoginState.PENDING:
            now = time.monotonic()
            accepted = result.accepted_at if result.accepted_at is not None else now
            self.deadline = accepted + CONFIRMATION_TIMEOUT_SECONDS
            return self._wait_for_confirmation(now)
        if result.state is LoginState.MANUAL:
            self.manual = True
            self._status(result.message, "manual")
            self.notify(status.url, result.message)
        else:
            self._status("网络已连接", "online")
            if self.wifi:
                self.wifi.online(time.monotonic())
            self._clear_confirmation()
            return self._confirmed_delay(time.monotonic())
        return self.interval

    def _check(self, events, stop_event):
        generation = getattr(events, "generation", None)
        self._record_changes(events)
        requested = events is not None and events.take_reconnect() is True
        if requested:
            self.logger.info("收到托盘重连请求，立即检查连接")
            self._status("正在检查网络", "checking")
        started = time.monotonic()
        status = self.client.probe()
        if stop_event is not None and stop_event.is_set():
            return 0
        if requested:
            self.logger.info("托盘重连检查结果：%s", status.state.value)
        now = time.monotonic()
        if status.interrupted:
            if events is not None:
                events.consume()
            self.logger.info("网络变化，中止旧探测并立即复查，耗时 %.1f 秒，%s",
                             now - started, status.timings)
            self.wake()
            return 0
        self._diagnose(status, started, now)
        if self.first_check:
            self.logger.info("首轮检查完成，耗时 %.3f 秒，结果 %s，依据 %s",
                             now - self.started, status.state.value,
                             status.source or status.error or "链路状态")
            self.first_check = False

        if self.link != status.link:
            self.link = status.link
            self._clear_confirmation()
            self._reset_backoff()
        if self.wifi:
            blocked = (self.manual or self.deadline is not None or self.expired
                       or (stop_event is not None and stop_event.is_set()))
            if status.unreachable_ssid and events is not None and events.consume():
                self.wake()
                return 0
            if self.roaming:
                def interrupted():
                    return ((stop_event is not None and stop_event.is_set())
                            or generation != getattr(events, "generation", None))

                if (blocked or self.wifi.attempted or status.state is not NetworkState.UNKNOWN
                        or not status.unreachable_ssid):
                    self.roaming.clear_fault()
                elif self.roaming.recover(status.link, status.unreachable_ssid, now, interrupted, self.wait):
                    self.wake()
                    if interrupted():
                        return 0
                    if self.roaming.pending:
                        self._status("正在复核校园 Wi-Fi 接入点切换", "waiting")
                        return 5
                    return 1
                if interrupted():
                    self.wake()
                    return 0
            if self.wifi.observe(status, now, blocked=blocked, stop_event=stop_event):
                self._status("正在重连校园 Wi-Fi", "waiting")
                self.wake()
                return 1
            if (not blocked and not self.wifi.attempted and status.state is NetworkState.UNKNOWN
                    and status.unreachable_ssid and status.link and status.link.kind == "WLAN"):
                # A TUN prevents forced disconnects. Independent radio evidence can
                # still justify an opt-in BSSID request on this same physical link.
                self.outage_ssid = status.unreachable_ssid
        if status.online:
            self.online_link = status.link
            return self._online(now)
        if status.state is NetworkState.LINK_DOWN:
            self._reset_backoff()
            self._status("等待连接 Wi-Fi 或有线网络", "offline")
            self._report(status.error)
            return 1 if now < self.fast_until else 5
        if status.state in (NetworkState.OTHER_WIFI, NetworkState.WIFI_UNKNOWN):
            self._reset_backoff()
            self._report(status.state.value)
            if status.state is NetworkState.WIFI_UNKNOWN:
                self._status(status.state.value, "error")
                return min(5, self.interval)
            self._status("非校园 Wi-Fi，已暂停认证", "offline")
            return self.interval
        if self.deadline is not None:
            return self._wait_for_confirmation(now)
        if status.state is NetworkState.UNKNOWN:
            self.inconclusive += 1
            if self.inconclusive == 1:
                self._status("正在复查网络", "checking")
                self.logger.debug("本轮探测无结论，2 秒后复查：%s", status.error)
                return 2
            warning = self.wifi.route_warning if self.wifi else ""
            if "IPv4 转发" in status.error:
                self._status("请检查 TUN 与网卡 IPv4 转发，已跳过冲突请求", "error")
            elif warning:
                self._status("校内外均不可达，" + warning, "error")
            elif status.unreachable_ssid:
                self._status("校内外均不可达，正在复查校园 Wi-Fi", "error")
            elif "DNS 解析失败" in status.error:
                self._status("DNS 解析失败，正在复查网络", "error")
            else:
                self._status("网络状态未知，稍后重试", "error")
            detail = warning + "。" if warning else ""
            self._report(detail + "暂时无法判断：" + status.error, logging.WARNING)
            # Passive network checks may recover without a new WLAN event.
            # Keep their cadence separate from failed credential submissions.
            if status.unreachable_ssid and self.loss_since is not None and now - self.loss_since < 90:
                return min(self.interval, 5)
            return min(self.interval, 15, 5 * (self.inconclusive - 1))

        self.inconclusive = 0
        if status.state is NetworkState.PORTAL_ONLINE:
            self._status(status.state.value, "waiting")
            self._report(status.state.value)
            return self._backoff()
        if stop_event is not None and stop_event.is_set():
            return 0
        if events is not None and events.consume():
            # The transient form could refer to the old connection.
            self.wake()
            return 0
        return self._login(status, requested)

    def step(self, events, stop_event, timed):
        self.online_link = None
        self.outage_ssid = None
        try:
            delay = self._check(events, stop_event)
            if timed and not self.timer_reported and delay > 0:
                detail = "正在复查网络" if self.inconclusive else self.previous
                self.logger.info("首次定时复查完成，%s", detail)
                self.timer_reported = True
            return delay
        except Exception as error:
            self.online_link = self.outage_ssid = None
            if self.roaming:
                self.roaming.clear_fault()
            if self.wifi:
                self.wifi.reset()
            delay = self._backoff()
            self._status("检查连接时出错，稍后重试", "error")
            if self.deadline is not None:
                delay = min(delay, 5)
            frames = " > ".join("{}:{}".format(frame.name, frame.lineno)
                                for frame in traceback.extract_tb(error.__traceback__))
            self.logger.error("监测循环异常 %s（%s），将在 %s 秒后重试",
                              type(error).__name__, frames, delay)
            return delay


def run_watch(
    config: Dict[str, Any],
    logger: logging.Logger,
    client: EPortalClient,
    *,
    wait: Callable[[float], Any] = time.sleep,
    stop_event: Any = None,
    notify: Callable[[str, str], None] = notify_manual_login,
    events: Optional[NetworkEvents] = None,
    tray: Optional[TrayIcon] = None,
    roaming: Optional[WifiRoaming] = None,
) -> int:
    monitor = _Monitor(config, logger, client, notify, tray, roaming, wait)
    timed = False
    while stop_event is None or not stop_event.is_set():
        generation = getattr(events, "generation", None)
        delay = monitor.step(events, stop_event, timed)
        if stop_event is not None and stop_event.is_set():
            break
        if roaming is not None:
            wifi = monitor.link if monitor.outage_ssid else monitor.online_link
            interrupted = roaming.wait_online(
                wifi, delay, wait, stop_event, outage_ssid=monitor.outage_ssid,
                changed=lambda: generation != getattr(events, "generation", None),
            )
        else:
            interrupted = wait(delay)
        timed = delay > 0 and not interrupted
        if interrupted and (stop_event is None or not stop_event.is_set()):
            monitor.wake()
    return 0


def _process_age_seconds() -> Optional[float]:
    """Include the native bootloader and interpreter in Windows startup timing."""
    if sys.platform != "win32":
        return None
    process_times = ctypes.windll.kernel32.GetProcessTimes
    filetime_ptr = ctypes.POINTER(wintypes.FILETIME)
    process_times.argtypes = [wintypes.HANDLE] + [filetime_ptr] * 4
    process_times.restype = wintypes.BOOL
    created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
    if not process_times(wintypes.HANDLE(-1), ctypes.byref(created), ctypes.byref(exited),
                         ctypes.byref(kernel), ctypes.byref(user)):
        return None
    ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
    return max(0.0, time.time() - (ticks / 10_000_000 - 11_644_473_600))


def _watch(config: Dict[str, Any], logger: logging.Logger, path: Optional[Path] = None) -> int:
    instance = SingleInstance()
    if not instance.acquire():
        logger.info("校园网监控已经在运行，本次启动直接退出")
        return 0
    stop_signal = StopSignal()
    try:
        stop_signal.reset()
        password = get_password(config)
        client = EPortalClient(config, password, logger)
        client.stop_requested = stop_signal.is_set
        disable_requested = False

        def request_stop(disable):
            nonlocal disable_requested
            disable_requested = disable_requested or disable
            stop_signal.set()

        roaming = WifiRoaming(config, path or default_config_path(), logger)
        with NetworkEvents(logger) as events, TrayIcon(
                logger, events.request_reconnect, _log_file(config), request_stop, roaming) as tray:
            client.network_generation = lambda: events.generation
            acknowledge_monitor_start()
            age = _process_age_seconds()
            detail = "，进程启动耗时 {:.3f} 秒".format(age) if age is not None else ""
            logger.info("开始监测校园网 v%s，检查间隔 %s 秒%s", __version__, config["check_interval_seconds"], detail)
            if roaming.enabled():
                logger.info("校园 Wi-Fi 弱信号与故障切换已开启")
            result = run_watch(
                config, logger, client, stop_event=stop_signal, events=events, tray=tray, roaming=roaming,
                wait=lambda delay: events.wait(delay, stop_signal),
            )
        logger.info("监控已停止")
        if disable_requested:
            try:
                stop_monitor(disable=True, from_watch=True)
                logger.info("已取消开机启动，程序和配置已保留")
            except (OSError, RuntimeError, ValueError) as error:
                message = "监控已停止，但取消开机启动失败，请运行停用脚本检查。{}".format(error)
                logger.error("%s", message)
                if sys.platform == "win32":
                    ctypes.windll.user32.MessageBoxW(None, message, "SchoolWeb AutoConnect", 0x30)
        return result
    finally:
        stop_signal.close()
        instance.close()


def main(argv: Optional[list[str]] = None) -> int:
    args = _parser().parse_args(argv)
    path = args.config.expanduser().resolve()
    if (args.service is not None or args.choose_service) and args.command != "install":
        print("--service 和 --choose-service 仅用于 install", file=sys.stderr)
        return 2
    if args.command in ("stop", "disable"):
        disable = args.command == "disable"
        try:
            stop_monitor(disable=disable)
        except (OSError, RuntimeError, ValueError) as error:
            print("未能完成操作: {}".format(error), file=sys.stderr)
            return 1
        print("监控已停止，已取消开机启动。程序、配置和日志均已保留。" if disable
              else "监控已停止，开机启动设置保持不变。")
        return 0
    if args.command in ("roam-on", "roam-off", "roam-status"):
        try:
            config = _load_or_exit(path) if args.command != "roam-off" else {}
            roaming = WifiRoaming(config, path, logging.getLogger(__name__))
            if args.command != "roam-status":
                roaming.set_enabled(args.command == "roam-on")
            print("校园 Wi-Fi 弱信号与故障切换已" + ("开启" if roaming.enabled() else "关闭"))
            return 0
        except (OSError, ValueError) as error:
            print("操作失败：{}".format(error), file=sys.stderr)
            return 1
    if args.command == "setup":
        try:
            return _setup(path)
        except (EOFError, KeyboardInterrupt):
            print("已取消配置")
            return 2
        except (OSError, RuntimeError, ValueError) as error:
            print("配置失败: {}".format(error), file=sys.stderr)
            return 1
    if args.command == "install":
        if not path.exists():
            print(
                "未找到配置文件，请先运行: {}".format(_command_hint("setup")),
                file=sys.stderr,
            )
            return 1
        try:
            config = _load_or_exit(path)
            if not config.get("username") or not get_password(config):
                raise ValueError("缺少账号或密码，请先运行 setup")
            service = args.service
            if args.choose_service:
                try:
                    service = _choose_service(config.get("service") or "auto")
                except (KeyboardInterrupt, EOFError):
                    service = None
                if service is None:
                    print("已取消切换，原配置保持不变。")
                    return 0
            elif service is not None:
                service = service_code(service)
                if not service:
                    raise ValueError("服务名不能为空")
            install_mode = install_and_start(path, service)
        except (OSError, RuntimeError, ValueError) as error:
            print("安装开机任务失败: {}".format(error), file=sys.stderr)
            return 1
        print("后台监控已启动，已安装自动连接: {}".format(install_mode))
        print("上网线路为" + service_label(service or config.get("service") or "auto"))
        if service is not None:
            print("已联网时不会强制下线，下次需要登录时使用新线路。")
        return 0
    if args.command == "uninstall":
        try:
            uninstall_task()
        except (OSError, RuntimeError, ValueError) as error:
            print("卸载自动连接失败: {}".format(error), file=sys.stderr)
            return 1
        print("已卸载自动连接（配置与日志已保留）")
        return 0

    try:
        if args.command == "check" and not path.exists():
            from .config import merged_config

            config = merged_config()
        else:
            config = _load_or_exit(path)
        logger = configure_logging(config, args.verbose)
        if args.command == "check":
            return _check(config, logger)
        if args.command == "login":
            return _login(config, logger)
        if args.command == "watch":
            return _watch(config, logger, path)
    except (OSError, PortalError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0
