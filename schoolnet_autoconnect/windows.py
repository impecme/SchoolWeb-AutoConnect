from __future__ import annotations

import ctypes
import filecmp
import os
import shutil
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Optional

from . import __version__


TASK_NAME = "SchoolWebAutoConnect"
STARTUP_SCRIPT_NAME = "SchoolWebAutoConnect.vbs"
STARTUP_SUBDIR = Path("Microsoft") / "Windows" / "Start Menu" / "Programs" / "Startup"
EXECUTABLE_NAME = "SchoolWebAutoConnect.exe"
ERROR_ALREADY_EXISTS = 183
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
STOP_EVENT_NAME = "SchoolWebAutoConnectStop"


class SingleInstance:
    def __init__(self, name: str = TASK_NAME) -> None:
        self.name = name
        self._handle = None

    def acquire(self) -> bool:
        if os.name != "nt":
            return True
        if self._handle is not None:
            return True

        kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        mutex_name = self.name
        if not mutex_name.startswith(("Local\\", "Global\\")):
            mutex_name = "Local\\" + mutex_name
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, mutex_name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def close(self) -> None:
        if self._handle is None or os.name != "nt":
            self._handle = None
            return
        kernel32 = ctypes.WinDLL("kernel32.dll")
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(self._handle)
        self._handle = None


class StopSignal:
    def __init__(self, name: str = STOP_EVENT_NAME) -> None:
        self._fallback = None
        self._handle = None
        if os.name != "nt":
            self._fallback = threading.Event()
            return

        kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        kernel32.CreateEventW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateEventW.restype = wintypes.HANDLE
        event_name = name
        if not event_name.startswith(("Local\\", "Global\\")):
            event_name = "Local\\" + event_name
        handle = kernel32.CreateEventW(None, True, False, event_name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = handle

    def set(self) -> None:
        if self._fallback is not None:
            self._fallback.set()
            return
        kernel32 = ctypes.WinDLL("kernel32.dll")
        kernel32.SetEvent.argtypes = [wintypes.HANDLE]
        kernel32.SetEvent.restype = wintypes.BOOL
        if not kernel32.SetEvent(self._handle):
            raise ctypes.WinError()

    def reset(self) -> None:
        if self._fallback is not None:
            self._fallback.clear()
            return
        kernel32 = ctypes.WinDLL("kernel32.dll")
        kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
        kernel32.ResetEvent.restype = wintypes.BOOL
        if not kernel32.ResetEvent(self._handle):
            raise ctypes.WinError()

    def is_set(self) -> bool:
        return self.wait(0)

    def wait(self, seconds: float) -> bool:
        if self._fallback is not None:
            return self._fallback.wait(max(0, seconds))
        kernel32 = ctypes.WinDLL("kernel32.dll")
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        milliseconds = min(0xFFFFFFFE, max(0, int(seconds * 1000)))
        result = kernel32.WaitForSingleObject(self._handle, milliseconds)
        if result == WAIT_OBJECT_0:
            return True
        if result == WAIT_TIMEOUT:
            return False
        raise ctypes.WinError()

    def close(self) -> None:
        if self._fallback is not None:
            self._fallback = None
            return
        if self._handle is None:
            return
        kernel32 = ctypes.WinDLL("kernel32.dll")
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(self._handle)
        self._handle = None


def installed_executable_path(version: str = __version__) -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("未找到当前用户的 LOCALAPPDATA 路径")
    return (
        Path(local_app_data)
        / "SchoolWebAutoConnect"
        / "app"
        / version
        / EXECUTABLE_NAME
    )


def installed_app_root() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("未找到当前用户的 LOCALAPPDATA 路径")
    application_root = (Path(local_app_data) / "SchoolWebAutoConnect").resolve()
    app_root = (application_root / "app").resolve()
    try:
        app_root.relative_to(application_root)
    except ValueError as error:
        raise RuntimeError("安装目录超出应用数据目录") from error
    return app_root


def _install_frozen_executable() -> Path:
    source = Path(sys.executable).resolve()
    target = installed_executable_path()
    if source == target:
        return target

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and filecmp.cmp(str(source), str(target), shallow=False):
        return target

    temporary = target.with_suffix(target.suffix + ".new")
    try:
        shutil.copy2(source, temporary)
        os.replace(temporary, target)
    except OSError as error:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise RuntimeError("复制程序到稳定安装目录失败: {}".format(error)) from error
    return target


def _task_command(
    config_path: Path,
    executable_path: Optional[Path] = None,
) -> str:
    if executable_path is not None:
        return '"{}" --config "{}" watch'.format(executable_path, config_path)
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable).resolve()
        return '"{}" --config "{}" watch'.format(executable, config_path)

    script = Path(__file__).resolve().parents[1] / "autoconnect.py"
    python = Path(sys.executable).resolve()
    pythonw = python.with_name("pythonw.exe")
    executable = pythonw if pythonw.exists() else python
    return '"{}" "{}" --config "{}" watch'.format(
        executable, script, config_path
    )


def _startup_script_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise RuntimeError("未找到当前用户的 APPDATA 路径")
    return Path(appdata) / STARTUP_SUBDIR / STARTUP_SCRIPT_NAME


def _vbscript_string(value: str) -> str:
    return '"{}"'.format(value.replace('"', '""'))


def _startup_script_content(
    config_path: Path,
    executable_path: Optional[Path] = None,
) -> str:
    command = _task_command(config_path, executable_path)
    return (
        "Option Explicit\r\n"
        "Dim shell\r\n"
        "Set shell = CreateObject(\"WScript.Shell\")\r\n"
        "shell.Run {}, 0, False\r\n"
    ).format(_vbscript_string(command))


def _install_startup_script(
    config_path: Path,
    executable_path: Optional[Path] = None,
) -> Path:
    path = _startup_script_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Windows Script Host reliably recognizes UTF-16 VBS files, including
    # non-ASCII profile or project paths.
    path.write_text(
        _startup_script_content(config_path, executable_path),
        encoding="utf-16",
    )
    return path


def _remove_startup_script() -> None:
    path = _startup_script_path()
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _request_monitor_stop(timeout_seconds: float = 5.0) -> bool:
    signal = StopSignal()
    try:
        signal.set()
    finally:
        signal.close()

    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        instance = SingleInstance()
        if instance.acquire():
            instance.close()
            return True
        instance.close()
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _schedule_app_cleanup(app_root: Path) -> Path:
    cleanup_path = app_root.parent / "cleanup-{}.vbs".format(os.getpid())
    folder_literal = _vbscript_string(str(app_root))
    cleanup_path.write_text(
        (
            "Option Explicit\r\n"
            "Dim fso, attempt\r\n"
            "Set fso = CreateObject(\"Scripting.FileSystemObject\")\r\n"
            "For attempt = 1 To 30\r\n"
            "    On Error Resume Next\r\n"
            "    Err.Clear\r\n"
            "    fso.DeleteFolder {}, True\r\n"
            "    If Not fso.FolderExists({}) Then Exit For\r\n"
            "    On Error GoTo 0\r\n"
            "    WScript.Sleep 1000\r\n"
            "Next\r\n"
            "On Error Resume Next\r\n"
            "fso.DeleteFile WScript.ScriptFullName, True\r\n"
        ).format(folder_literal, folder_literal),
        encoding="utf-16",
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        ["wscript.exe", "//B", "//NoLogo", str(cleanup_path)],
        close_fds=True,
        creationflags=creation_flags,
    )
    return cleanup_path


def _remove_installed_application() -> None:
    app_root = installed_app_root()
    if not app_root.exists():
        return
    current = Path(sys.executable).resolve()
    try:
        current.relative_to(app_root)
    except ValueError:
        shutil.rmtree(app_root)
        return
    _schedule_app_cleanup(app_root)


def _is_access_denied(message: str) -> bool:
    lowered = message.lower()
    return "access is denied" in lowered or "拒绝访问" in message


def _is_task_not_found(message: str) -> bool:
    lowered = message.lower()
    return (
        "cannot find the file specified" in lowered
        or "cannot find the task" in lowered
        or "找不到指定的文件" in message
        or "找不到该任务" in message
    )


def install_task(config_path: Path) -> str:
    if os.name != "nt":
        raise RuntimeError("开机任务安装仅支持 Windows")
    executable_path = None
    if getattr(sys, "frozen", False):
        executable_path = _install_frozen_executable()
    command = _task_command(config_path, executable_path)
    completed = subprocess.run(
        [
            "schtasks.exe",
            "/Create",
            "/SC",
            "ONLOGON",
            "/TN",
            TASK_NAME,
            "/TR",
            command,
            "/F",
        ],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
        check=False,
    )
    if completed.returncode == 0:
        _remove_startup_script()
        return "Windows 任务计划"

    detail = (completed.stderr or completed.stdout).strip() or "schtasks 安装失败"
    if not _is_access_denied(detail):
        raise RuntimeError(detail)

    try:
        _install_startup_script(config_path, executable_path)
    except OSError as error:
        raise RuntimeError(
            "任务计划权限不足，且当前用户启动文件夹安装失败: {}".format(error)
        ) from error
    return "当前用户启动文件夹（任务计划权限不足时自动回退）"


def uninstall_task() -> None:
    if os.name != "nt":
        raise RuntimeError("开机任务卸载仅支持 Windows")
    completed = subprocess.run(
        ["schtasks.exe", "/Delete", "/TN", TASK_NAME, "/F"],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
        check=False,
    )
    detail = (completed.stderr or completed.stdout).strip()
    errors = []
    if not _request_monitor_stop():
        errors.append("后台监控未能在 5 秒内停止")
    if completed.returncode != 0 and not _is_task_not_found(detail):
        errors.append(detail or "schtasks 卸载失败")
    try:
        _remove_startup_script()
    except OSError as error:
        errors.append("删除当前用户启动项失败: {}".format(error))
    try:
        _remove_installed_application()
    except (OSError, RuntimeError) as error:
        errors.append("删除已安装程序失败: {}".format(error))
    if errors:
        raise RuntimeError("；".join(errors))
