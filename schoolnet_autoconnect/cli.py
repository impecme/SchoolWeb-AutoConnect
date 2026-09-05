from __future__ import annotations

import argparse
import getpass
import logging
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .config import default_config_path, get_password, load_config, save_config
from .dpapi import protect
from .portal import EPortalClient, PortalError
from .windows import SingleInstance, StopSignal, install_task, uninstall_task


WATCH_ERROR_INITIAL_DELAY_SECONDS = 10
WATCH_ERROR_MAX_DELAY_SECONDS = 300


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
    parser.add_argument(
        "command",
        nargs="?",
        choices=("setup", "check", "login", "watch", "install", "uninstall"),
        default="check",
    )
    return parser


def configure_logging(config: Dict[str, Any], verbose: bool) -> logging.Logger:
    logger = logging.getLogger("schoolnet_autoconnect")
    logger.handlers.clear()
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    # pythonw.exe has no console stream. The file handler below remains the
    # source of truth for scheduled-task diagnostics in that mode.
    if sys.stderr is not None:
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        console.setLevel(logging.DEBUG if verbose else logging.INFO)
        logger.addHandler(console)

    log_path = str(config.get("log_path") or "").strip()
    if not log_path:
        log_path = str(default_config_path().with_name("schoolnet_autoconnect.log"))
    file_path = Path(log_path).expanduser()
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


def _setup(path: Path) -> int:
    print("校园网自动连接配置（密码不会以明文写入配置文件）")
    portal = input("门户地址 [http://172.16.54.18/eportal/]: ").strip()
    portal = portal or "http://172.16.54.18/eportal/"
    service = input("服务显示名或内部值 [自动读取登录页]: ").strip() or "auto"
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
    detail = status.error or "门户认证未通过"
    print("未在线: {}".format(detail))
    if status.url:
        print("探测结果地址: {}".format(status.url))
    return 1


def _login(config: Dict[str, Any], logger: logging.Logger) -> int:
    password = get_password(config)
    client = EPortalClient(config, password, logger)
    result = client.login()
    if result.success:
        print("认证成功: {}".format(result.message))
        return 0
    print("认证失败: {}".format(result.message), file=sys.stderr)
    return 1


def run_watch(
    config: Dict[str, Any],
    logger: logging.Logger,
    client: EPortalClient,
    *,
    wait: Callable[[float], None] = time.sleep,
    stop_event: Any = None,
) -> int:
    interval = max(10, int(config.get("check_interval_seconds", 60)))
    initial_error_delay = WATCH_ERROR_INITIAL_DELAY_SECONDS
    error_delay = initial_error_delay

    while stop_event is None or not stop_event.is_set():
        delay = interval
        try:
            status = client.probe()
            if status.online:
                logger.debug("网络在线，下次检查将在 %s 秒后进行", interval)
            else:
                logger.info("检测到未联网，开始认证")
                result = client.login()
                if result.success:
                    logger.info("认证完成: %s", result.message)
                else:
                    logger.warning("认证未完成: %s", result.message)
            error_delay = initial_error_delay
        except Exception as error:
            delay = error_delay
            logger.exception("监测循环异常，将在 %s 秒后重试: %s", delay, error)
            error_delay = min(error_delay * 2, WATCH_ERROR_MAX_DELAY_SECONDS)

        if stop_event is not None and stop_event.is_set():
            break
        wait(delay)
    return 0


def _watch(config: Dict[str, Any], logger: logging.Logger) -> int:
    instance = SingleInstance()
    if not instance.acquire():
        logger.info("校园网监控已经在运行，本次启动直接退出")
        return 0
    stop_signal = StopSignal()
    try:
        stop_signal.reset()
        password = get_password(config)
        client = EPortalClient(config, password, logger)
        startup_delay = max(0, int(config.get("startup_delay_seconds", 20)))
        if startup_delay:
            logger.info("等待网络初始化 %s 秒", startup_delay)
            if stop_signal.wait(startup_delay):
                logger.info("收到停止信号，监控退出")
                return 0
        logger.info("开始监测校园网")
        return run_watch(
            config,
            logger,
            client,
            wait=stop_signal.wait,
            stop_event=stop_signal,
        )
    finally:
        stop_signal.close()
        instance.close()


def main(argv: Optional[list[str]] = None) -> int:
    args = _parser().parse_args(argv)
    path = args.config.expanduser().resolve()
    if args.command == "setup":
        try:
            return _setup(path)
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
            install_mode = install_task(path)
        except (OSError, RuntimeError) as error:
            print("安装开机任务失败: {}".format(error), file=sys.stderr)
            return 1
        print("已安装自动连接: {}".format(install_mode))
        return 0
    if args.command == "uninstall":
        try:
            uninstall_task()
        except (OSError, RuntimeError) as error:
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
            return _watch(config, logger)
    except (OSError, PortalError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0
