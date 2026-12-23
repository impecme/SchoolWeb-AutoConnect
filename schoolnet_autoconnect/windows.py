from __future__ import annotations

import ctypes
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Iterator, Optional, Tuple

from . import __version__, bundle
from .bundle import EXECUTABLE_NAME
from .config import atomic_write, install_service


TASK_NAME = "SchoolWebAutoConnect"
TASK_RESTART_COUNT = 3
TASK_RESTART_MINUTES = 1
STARTUP_SCRIPT_NAME = "SchoolWebAutoConnect.vbs"
STARTUP_SUBDIR = Path("Microsoft") / "Windows" / "Start Menu" / "Programs" / "Startup"
ERROR_ALREADY_EXISTS = 183
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
STOP_EVENT_NAME = "SchoolWebAutoConnectStop"
STARTUP_TOKEN_ENV = "SCHOOLWEB_AUTOCONNECT_READY_TOKEN"


def notify_manual_login(url: str, reason: str) -> None:
    """Show a verified portal and its local explanation in the user's session."""
    def show() -> None:
        message = reason + "。请在校园网登录页完成处理，监控将自动复核。"
        try:
            os.startfile(url)
        except OSError:
            message = reason + "。请手动打开学校的校园网登录页。"
            logging.getLogger("schoolnet_autoconnect").warning("无法启动默认浏览器")
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
        user32.MessageBoxW(None, message, "SchoolWeb 校园网自动连接", 0x40 | 0x10000)

    if os.name == "nt":
        threading.Thread(target=show, daemon=True, name="portal-notification").start()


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
    def __init__(self, name: str = STOP_EVENT_NAME, *, existing: bool = False) -> None:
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
        if existing:
            kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.OpenEventW.restype = wintypes.HANDLE
            handle = kernel32.OpenEventW(0x0002, False, event_name)  # EVENT_MODIFY_STATE
        else:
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
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("安装版本号无效")
    return installed_app_root() / version / EXECUTABLE_NAME


def _directory_exists(path: Path) -> bool:
    try:
        mode = bundle.plain_mode(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode):
        raise ValueError(f"安装路径不是目录: {path}")
    return True


def installed_app_root() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data or not Path(local_app_data).is_absolute():
        raise RuntimeError("未找到当前用户的 LOCALAPPDATA 路径")
    application_root = Path(local_app_data).resolve() / "SchoolWebAutoConnect"
    app_root = application_root / "app"
    _directory_exists(application_root)
    _directory_exists(app_root)
    return app_root


@contextmanager
def _stage_monitor_runtime(config_path: Path) -> Iterator[Tuple[Optional[Path], Optional[Path]]]:
    if not getattr(sys, "frozen", False):
        yield None, None
        return
    source = Path(sys.executable).parent
    files = bundle.verify_runtime(source)
    target = installed_executable_path()
    directory = target.parent
    present = _directory_exists(directory)
    if present:
        if source.resolve() == directory:
            yield target, None  # The installed runtime itself just passed verification.
            return
        try:
            bundle.verify_runtime(directory, files)
        except (FileNotFoundError, ValueError, NotADirectoryError):
            pass  # Includes legacy onefile installs and damaged onedir installs.
        else:
            yield target, None
            return

    # A custom config (and its sidecars) or the running installer can live in
    # the old version directory. Keep those paths in place during replacement.
    if present and (directory in config_path.resolve().parents or directory in source.resolve().parents):
        directory = directory.with_name(f"{directory.name}-{uuid.uuid4().hex}")
        target = directory / EXECUTABLE_NAME
        present = False

    app_root = installed_app_root()
    app_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".install-", dir=app_root) as work:
        stage = Path(work) / "runtime"
        stage.mkdir()
        for name in (*files, bundle.MANIFEST):
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(bundle.plain_file(source / name), dest)
        if present and (directory / "watch.vbs").exists():
            # The existing task can still address its wrapper until registration commits.
            shutil.copyfile(bundle.plain_file(directory / "watch.vbs"), stage / "watch.vbs")
        bundle.verify_runtime(stage, files)
        yield target, stage


def _rename_runtime(source: Path, destination: Path) -> None:
    app_root = installed_app_root()
    for path in (source, destination):
        resolved = path.resolve()
        if resolved != path or app_root not in resolved.parents:
            raise RuntimeError(f"安装目录超出预期路径: {path}")
    if not _directory_exists(source) or _directory_exists(destination):
        raise RuntimeError(f"无法切换安装目录: {source} -> {destination}")
    # The monitor releases its mutex shortly before Windows unmaps its DLLs.
    deadline = time.monotonic() + 10
    while True:
        try:
            source.rename(destination)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32, 33) or time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


@contextmanager
def _switch_monitor_runtime(executable: Optional[Path], stage: Optional[Path]) -> Iterator[None]:
    if stage is None or executable is None:
        yield
        return
    target = executable.parent
    previous = None
    if _directory_exists(target):
        previous = target.with_name(f".previous-{target.name}-{uuid.uuid4().hex}")
        _rename_runtime(target, previous)
    switched = False
    try:
        _rename_runtime(stage, target)
        switched = True
        yield
    except BaseException:
        if switched:
            _rename_runtime(target, stage)
        if previous is not None:
            _rename_runtime(previous, target)
        raise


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
    *,
    wait: bool = False,
) -> str:
    command = _vbscript_string(_task_command(config_path, executable_path))
    working_directory = executable_path.parent if executable_path else config_path.parent
    directory = _vbscript_string(str(working_directory))
    if not wait:
        return (
            "Option Explicit\r\n"
            "Dim shell\r\n"
            'Set shell = CreateObject("WScript.Shell")\r\n'
            f"shell.CurrentDirectory = {directory}\r\n"
            f"shell.Run {command}, 0, False\r\n"
        )

    # RestartOnFailure covers failures to start the action. Once WScript
    # launches, it must retry child failures itself. Release the working
    # directory while waiting so an uninstall or upgrade can remove it.
    return fr"""Option Explicit
Dim shell, attempt, exitCode
On Error Resume Next
Set shell = CreateObject("WScript.Shell")
If Err.Number <> 0 Then WScript.Quit 1
For attempt = 0 To {TASK_RESTART_COUNT}
    If attempt > 0 Then
        If WScript.Arguments.Count = 0 Then Exit For
        shell.CurrentDirectory = shell.ExpandEnvironmentStrings("%SystemRoot%")
        WScript.Sleep {TASK_RESTART_MINUTES * 60000}
        If Not StillRegistered(WScript.Arguments(0)) Then Exit For
    End If
    Err.Clear
    shell.CurrentDirectory = {directory}
    If Err.Number = 0 Then exitCode = shell.Run({command}, 0, True)
    If Err.Number <> 0 Then exitCode = 1
    If exitCode = 0 Or exitCode = &HC000013A Then Exit For
Next
WScript.Quit exitCode

Function StillRegistered(token)
    Dim scheduler, task
    On Error Resume Next
    StillRegistered = False
    Set scheduler = CreateObject("Schedule.Service")
    scheduler.Connect
    Set task = scheduler.GetFolder("\").GetTask({_vbscript_string(TASK_NAME)})
    If Err.Number <> 0 Then Exit Function
    StillRegistered = task.Enabled And Right(task.Definition.Actions.Item(1).Arguments, Len(token)) = token
End Function
""".replace("\n", "\r\n")


def _install_startup_script(
    config_path: Path,
    executable_path: Optional[Path] = None,
) -> Path:
    path = _startup_script_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Windows Script Host reliably recognizes UTF-16 VBS files, including
    # non-ASCII profile or project paths.
    atomic_write(path, _startup_script_content(config_path, executable_path).encode("utf-16"))
    return path


def _remove_startup_script() -> None:
    path = _startup_script_path()
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def _monitor_running() -> bool:
    instance = SingleInstance()
    try:
        return not instance.acquire()
    finally:
        instance.close()


def _request_monitor_stop(timeout_seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    signal = StopSignal()
    try:
        while _monitor_running():
            signal.set()
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
        return True
    finally:
        signal.close()


def acknowledge_monitor_start() -> None:
    token = os.environ.pop(STARTUP_TOKEN_ENV, "")
    if token:
        if len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
            raise RuntimeError("启动确认标识无效")
        ready = StopSignal(TASK_NAME + "-Ready-" + token, existing=True)
        try:
            ready.set()
        finally:
            ready.close()


def _terminate_child(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("安装程序启动的监控进程未退出") from error


def _launch_monitor(config_path: Path, executable: Optional[Path]) -> subprocess.Popen:
    token = uuid.uuid4().hex
    ready = StopSignal(TASK_NAME + "-Ready-" + token)
    try:
        process = subprocess.Popen(
            _task_command(config_path, executable),
            cwd=executable.parent if executable else config_path.parent,
            env={**os.environ, STARTUP_TOKEN_ENV: token, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            deadline = time.monotonic() + 45
            while not ready.wait(0.15):
                if process.poll() is not None:
                    raise RuntimeError("新监控启动失败，请检查本机配置和运行日志")
                if time.monotonic() >= deadline:
                    raise RuntimeError("等待新监控启动确认超时")
            return process
        except BaseException:
            # A timed-out child may still be loading Python, before it owns the mutex.
            _terminate_child(process)
            raise
    finally:
        ready.close()


def _resume_previous_monitor() -> None:
    startup = _startup_script_path()
    use_scheduler = not startup.is_file()
    if not use_scheduler:
        subprocess.Popen(["wscript.exe", "//B", "//NoLogo", str(startup)],
                         cwd=startup.parent,
                         env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
                         creationflags=subprocess.CREATE_NO_WINDOW)
    deadline = time.monotonic() + 45
    next_run = 0.0
    detail = ""
    while not _monitor_running():
        now = time.monotonic()
        if now >= deadline:
            raise RuntimeError("旧监控未重新启动" + (f": {detail}" if detail else ""))
        if use_scheduler and now >= next_run:
            # IgnoreNew may acknowledge /Run while the previous wscript is still
            # exiting. Retry until a watch process actually owns the mutex.
            result = _task_result("/Run", "/TN", TASK_NAME)
            detail = (result.stderr or result.stdout).strip() if result.returncode else ""
            if _is_access_denied(detail) or _is_task_not_found(detail):
                raise RuntimeError(f"无法从已有计划任务重新启动旧监控: {detail}")
            next_run = now + 1
        time.sleep(0.15)


@contextmanager
def _installation_lock() -> Iterator[None]:
    installer = SingleInstance(TASK_NAME + "-Install")
    if not installer.acquire():
        raise RuntimeError("另一个安装或卸载操作正在进行")
    try:
        yield
    finally:
        installer.close()


def _stop_activated_child(process: subprocess.Popen) -> None:
    try:
        if _request_monitor_stop(120):
            process.wait(timeout=10)
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    _terminate_child(process)


def install_and_start(config_path: Path, service: Optional[str] = None) -> str:
    if os.name != "nt":
        raise RuntimeError("开机自动连接安装仅支持 Windows")
    with _installation_lock():
        mode, executable = _activate_monitor(config_path, service)
        # Staging, service and startup publication are committed. Retention must
        # never enter the rollback path or race another installer/uninstaller.
        if executable is not None and getattr(sys, "frozen", False):
            try:
                from .cleanup import _cleanup_after_install

                _cleanup_after_install(config_path, executable)
            except Exception as error:
                logging.getLogger("schoolnet_autoconnect").warning("已跳过旧版本清理: %s", error)
        return mode


def _activate_monitor(config_path: Path, service: Optional[str]) -> tuple[str, Optional[Path]]:
    with _stage_monitor_runtime(config_path) as (executable, stage):
        was_running = _monitor_running()
        if was_running and not _request_monitor_stop(120):
            raise RuntimeError("旧监控尚未停止，未切换启动入口")
        try:
            with _switch_monitor_runtime(executable, stage), install_service(config_path, service):
                process = _launch_monitor(config_path, executable)
                try:
                    # Only the acknowledged child may become the logon entry.
                    return install_task(config_path, executable), executable
                except BaseException:
                    _stop_activated_child(process)
                    raise
        except BaseException:
            if was_running:
                _resume_previous_monitor()
            raise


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


def _checked_uninstall_root() -> Path:
    def check_children(directory: Path) -> None:
        for child in directory.iterdir():
            if stat.S_ISDIR(bundle.plain_mode(child)):
                check_children(child)
            elif directory == app_root:
                raise ValueError(f"安装路径不是版本目录: {child}")

    try:
        app_root = installed_app_root()
        if _directory_exists(app_root):
            check_children(app_root)
    except ValueError as error:
        raise ValueError(f"拒绝卸载，安装目录检查失败: {error}") from error
    return app_root


def _remove_installed_application() -> None:
    app_root = _checked_uninstall_root()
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


def _task_result(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["schtasks.exe", *arguments], capture_output=True, text=True,
        encoding="mbcs", errors="replace", check=False,
    )


def _current_user_sid() -> str:
    whoami = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
    result = subprocess.run([str(whoami), "/user", "/fo", "csv", "/nh"], capture_output=True)
    match = re.search(rb'"(S-1-(?:\d+-)+\d+)"\s*$', result.stdout)
    if result.returncode or not match:
        raise RuntimeError("无法获取用于注册登录任务的当前 Windows 用户 SID")
    return match.group(1).decode("ascii")


def _register_logon_task(launcher: Path) -> subprocess.CompletedProcess:
    from xml.sax.saxutils import escape

    sid = _current_user_sid()
    wscript = Path(os.environ["SystemRoot"]) / "System32" / "wscript.exe"
    # A sleeping launcher must not restart a removed or superseded monitor.
    registration_id = uuid.uuid4().hex
    xml = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers><LogonTrigger><UserId>{sid}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="User"><UserId>{sid}</UserId><LogonType>InteractiveToken</LogonType>
    <RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
    <RestartOnFailure>
      <Interval>PT{minutes}M</Interval>
      <Count>{count}</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="User"><Exec><Command>{host}</Command><Arguments>//B //NoLogo "{launcher}" {registration_id}</Arguments>
    <WorkingDirectory>{directory}</WorkingDirectory></Exec></Actions>
</Task>""".format(sid=sid, host=escape(str(wscript)), launcher=escape(str(launcher)),
                 directory=escape(str(launcher.parent)), registration_id=registration_id,
                 minutes=TASK_RESTART_MINUTES, count=TASK_RESTART_COUNT)
    with tempfile.TemporaryDirectory(prefix="SchoolWeb-logon-") as folder:
        definition = Path(folder) / "task.xml"
        definition.write_text(xml, encoding="utf-16")
        return _task_result("/Create", "/TN", TASK_NAME, "/XML", str(definition), "/F")


def _install_logon_task(config_path: Path, executable: Optional[Path]) -> None:
    directory = executable.parent if executable else installed_app_root() / "source"
    launcher = directory / "watch.vbs"
    previous = launcher.read_bytes() if launcher.is_file() else None
    atomic_write(launcher, _startup_script_content(config_path, executable, wait=True).encode("utf-16"))
    try:
        result = _register_logon_task(launcher)
        if result.returncode:
            message = (result.stderr or result.stdout).strip()
            if _is_access_denied(message):
                raise PermissionError(message)
            raise RuntimeError(message or "无法注册当前用户的登录任务")
    except BaseException:
        if previous is None:
            launcher.unlink(missing_ok=True)
        else:
            atomic_write(launcher, previous)
        raise


def install_task(config_path: Path, executable_path: Optional[Path] = None) -> str:
    if os.name != "nt":
        raise RuntimeError("开机任务安装仅支持 Windows")
    if executable_path is None and getattr(sys, "frozen", False):
        return install_and_start(config_path)
    startup = _startup_script_path()
    previous = startup.read_bytes() if startup.is_file() else None
    if previous is not None:
        # Keep the fallback usable until the scheduler accepts the new entry.
        _install_startup_script(config_path, executable_path)
    try:
        try:
            _install_logon_task(config_path, executable_path)
        except PermissionError:
            query = _task_result("/Query", "/TN", TASK_NAME)
            if not query.returncode or not _is_task_not_found(query.stderr or query.stdout):
                raise RuntimeError("无权更新或核实已有任务，保留原启动入口") from None
            _install_startup_script(config_path, executable_path)
            return "当前用户启动文件夹（Windows 拒绝注册登录任务，启动时间由资源管理器决定）"
    except BaseException:
        if previous is not None:
            atomic_write(startup, previous)
        raise
    if previous is not None:
        try:
            _remove_startup_script()
        except OSError:
            return "Windows 任务计划和当前用户启动文件夹（单实例运行）"
    return "Windows 任务计划（当前用户登录时立即启动）"


def uninstall_task() -> None:
    if os.name != "nt":
        raise RuntimeError("开机任务卸载仅支持 Windows")
    with _installation_lock():
        # Reject unsafe paths before deleting an entry or stopping its monitor.
        _checked_uninstall_root()
        _uninstall_task_and_files()


def _remove_startup_entries() -> list[str]:
    errors = []
    try:
        completed = _task_result("/Delete", "/TN", TASK_NAME, "/F")
        detail = (completed.stderr or completed.stdout).strip()
        if completed.returncode != 0 and not _is_task_not_found(detail):
            errors.append(detail or "删除计划任务失败")
    except OSError as error:
        errors.append("无法删除计划任务: {}".format(error))
    try:
        _remove_startup_script()
    except OSError as error:
        errors.append("删除当前用户启动项失败: {}".format(error))
    return errors


def stop_monitor(*, disable=False, from_watch=False) -> None:
    """Cooperatively exit. Never uninstall the application or modify network settings."""
    if os.name != "nt":
        raise RuntimeError("此操作仅支持 Windows")
    with _installation_lock():
        errors = []
        if not from_watch and not _request_monitor_stop(30):
            errors.append("后台监控未能在 30 秒内停止")
        if disable:
            errors.extend(_remove_startup_entries())
        if errors:
            raise RuntimeError("；".join(errors))


def _uninstall_task_and_files() -> None:
    errors = _remove_startup_entries()
    if not _request_monitor_stop():
        errors.append("后台监控未能在 5 秒内停止")
    try:
        _remove_installed_application()
    except (OSError, RuntimeError, ValueError) as error:
        errors.append("删除已安装程序失败: {}".format(error))
    if errors:
        raise RuntimeError("；".join(errors))
