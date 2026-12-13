"""Conservative retention of old, installed Windows runtimes."""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import stat
import sys
import uuid
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import __version__, bundle, windows
from .config import default_config_path, load_config


@dataclass
class CleanupPlan:
    active: Path
    rollback: Path | None = None
    candidates: list[Path] = field(default_factory=list)
    skipped: dict[Path, str] = field(default_factory=dict)


def _legacy_image_matches(exe: Path, version: str) -> bool:
    # The four onefile releases use the same English/Unicode string table.
    api = ctypes.WinDLL("version.dll")
    size = api.GetFileVersionInfoSizeW(str(exe), None)
    if not 0 < size <= 65536:
        return False
    data = ctypes.create_string_buffer(size)
    if not api.GetFileVersionInfoW(str(exe), 0, size, data):
        return False
    fields = {"ProductName": "SchoolWeb AutoConnect", "OriginalFilename": bundle.EXECUTABLE_NAME,
              "CompanyName": "impecme", "FileDescription": "Campus network automatic connector",
              "FileVersion": version, "ProductVersion": version}
    for key, expected in fields.items():
        value, length = ctypes.c_wchar_p(), wintypes.UINT()
        if not api.VerQueryValueW(data, "\\StringFileInfo\\040904B0\\" + key,
                                 ctypes.byref(value), ctypes.byref(length)):
            return False
        if key == "CompanyName" and version == "0.2.0" and value.value == "SchoolWeb AutoConnect":
            continue
        if value.value != expected:
            return False
    return True


def _running_images() -> set[Path]:
    """Fail closed if an identically named process cannot be located."""
    class Process(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("name", wintypes.WCHAR * wintypes.MAX_PATH)]

    api = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    api.CreateToolhelp32Snapshot.restype = api.OpenProcess.restype = wintypes.HANDLE
    snapshot = wintypes.HANDLE(api.CreateToolhelp32Snapshot(2, 0))  # TH32CS_SNAPPROCESS
    if snapshot.value == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    images = {Path(sys.executable).resolve()}
    try:
        entry = Process(ctypes.sizeof(Process))
        more = api.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            if entry.name.casefold() == bundle.EXECUTABLE_NAME.casefold():
                handle = wintypes.HANDLE(api.OpenProcess(0x1000, False, entry.pid))
                if not handle:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    path = ctypes.create_unicode_buffer(32768)
                    length = wintypes.DWORD(len(path))
                    if not api.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length)):
                        raise ctypes.WinError(ctypes.get_last_error())
                    images.add(Path(path.value).resolve())
                finally:
                    api.CloseHandle(handle)
            more = api.Process32NextW(snapshot, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        api.CloseHandle(snapshot)
    return images


def _protected_paths(config: Path, active: Path) -> set[Path]:
    default = default_config_path()
    paths = _running_images() | {active, Path.cwd(), default.with_name("schoolnet_autoconnect.log")}
    for path in {config, default}:
        paths.add(path)
        if path != config and not path.exists():
            continue
        log = load_config(path)["log_path"].strip()
        if log:
            # The acknowledged child and installer can have different working directories.
            log_path = Path(log).expanduser()
            paths.update((log_path, active / log_path, path.parent / log_path))
    return {p.resolve() for p in paths}


def _known_wrapper(script: Path, version: str, config: Path) -> bool:
    if script.stat().st_size > 65536:
        return False
    content = script.read_bytes()
    # A renamed .previous-* still references its original version directory.
    exe = script.parent.parent / version / bundle.EXECUTABLE_NAME
    for path in {config, default_config_path().resolve()}:
        plain = windows._startup_script_content(path, exe)
        wait = plain.replace("shell.Run ", "WScript.Quit shell.Run(").replace(", 0, False", ", 0, True)")
        if any(content == text.encode("utf-16") for text in
               (plain, wait, windows._startup_script_content(path, exe, wait=True))):
            return True
    return False


def _plain_tree(directory: Path) -> None:
    if not stat.S_ISDIR(bundle.plain_mode(directory)):
        raise ValueError("不是安装目录")
    entries = list(directory.iterdir())
    if not entries:
        raise ValueError("存在空目录")
    for entry in entries:
        if stat.S_ISDIR(bundle.plain_mode(entry)):
            _plain_tree(entry)
        elif entry.lstat().st_nlink != 1:
            raise ValueError("存在硬链接")


def _version(value: str) -> tuple[int, ...]:
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", value):
        raise ValueError("未知版本目录")
    return tuple(map(int, value.split(".")))


def _verify(directory: Path, config: Path, active: Path) -> tuple[int, ...]:
    backup = re.fullmatch(r"\.previous-([0-9.]+)-[0-9a-fA-F]{32}", directory.name)
    version = backup[1] if backup else directory.name
    number, current = _version(version), _version(__version__)
    if number > current or (number == current and not backup) or number < (0, 2, 0):
        raise ValueError("未知或非旧版本目录")
    if not stat.S_ISDIR(bundle.plain_mode(directory)) or directory.resolve(strict=True) != directory:
        raise ValueError("安装目录路径异常")
    names = {entry.name for entry in directory.iterdir()}
    expected = {bundle.EXECUTABLE_NAME}
    if number >= (0, 2, 4):
        expected.update((bundle.MANIFEST, bundle.INTERNAL))
    if names - {"watch.vbs"} != expected:
        raise ValueError("文件缺失或存在额外内容")
    _plain_tree(directory)
    if "watch.vbs" in names and not _known_wrapper(bundle.plain_file(directory / "watch.vbs"), version, config):
        raise ValueError("无法确认启动脚本")
    if number < (0, 2, 4):
        if not _legacy_image_matches(bundle.plain_file(directory / bundle.EXECUTABLE_NAME), version):
            raise ValueError("无法确认旧版程序标识")
    else:
        # bundle.verify_runtime binds to the *current* version. Use the same
        # filesystem-derived hashes and canonical manifest for an older release.
        files = bundle.runtime_hashes(directory)
        manifest = json.dumps({"version": version, "sha256": files}, sort_keys=True, indent=2) + "\n"
        if bundle.plain_file(directory / bundle.MANIFEST).read_bytes() != manifest.encode():
            raise ValueError("版本或运行文件与清单不符")
        if number == current and (active.name != version or bundle.verify_runtime(active) != files):
            raise ValueError("同版本备份与当前程序不一致")
    return number


def _check_root(root: Path) -> None:
    local = Path(os.environ["LOCALAPPDATA"])
    if (root != local / "SchoolWebAutoConnect" / "app" or root != windows.installed_app_root()
            or root.resolve(strict=True) != root or root.drive.startswith("\\\\")):
        raise ValueError("安装根目录异常")


def preview_app_cleanup(config_path: Path | None = None) -> CleanupPlan:
    """Read-only projection for this release, even before its directory exists."""
    return _plan(config_path or default_config_path(), windows.installed_executable_path(__version__).parent)


def _plan(config: Path, active: Path) -> CleanupPlan:
    root = active.parent
    plan = CleanupPlan(active)
    if not root.exists():
        return plan
    _check_root(root)
    protected = _protected_paths(config, active)
    valid = []
    for path in sorted(root.iterdir()):
        if path == active:
            continue
        try:
            number = _verify(path, config, active)
            valid.append((number, path))
        except (OSError, ValueError) as error:
            plan.skipped[path] = str(error)
    # Only a normal, complete prior installation qualifies as the rollback.
    ordered = sorted(valid, reverse=True)
    plan.rollback = next((path for _, path in ordered if not path.name.startswith(".")), None)
    for number, path in ordered:
        if path == plan.rollback:
            continue
        if plan.rollback is None or _version(plan.rollback.name) < number < _version(__version__):
            plan.skipped[path] = "没有对应的有效回退版本"
        elif any(p == path or path in p.parents for p in protected):
            plan.skipped[path] = "正在使用或含受保护路径"
        else:
            plan.candidates.append(path)
    return plan


def _cleanup_after_install(config: Path, executable: Path) -> None:
    logger = logging.getLogger("schoolnet_autoconnect")
    active = executable.parent
    root = active.parent
    _check_root(root)
    original = root.stat()
    bundle.verify_runtime(active)
    plan = _plan(config, active)
    for path, reason in plan.skipped.items():
        logger.warning("跳过旧版本清理 %s: %s", path.name, reason)
    identities = {path: path.lstat() for path in plan.candidates}

    def check(path: Path) -> None:
        _check_root(root)
        if (path.parent != root or path not in identities or path in (active, plan.rollback) or plan.rollback is None
                or not os.path.samestat(root.stat(), original)):
            raise ValueError("安装路径已变化")
        _verify(plan.rollback, config, active)
        _verify(path, config, active)
        if any(p == path or path in p.parents for p in _protected_paths(config, active)):
            raise ValueError("正在使用或含受保护路径")
        if path.resolve(strict=True) != path or not os.path.samestat(path.lstat(), identities[path]):
            raise ValueError("待回收目录已变化")

    for path in plan.candidates:
        try:
            check(path)
            _recycle(path, check)
        except Exception as error:
            logger.warning("跳过旧版本清理 %s: %s", path.name, error)


def _method(index: int, name: str, *types):
    return ctypes.WINFUNCTYPE(ctypes.HRESULT, *types)(index, name)


def _recycle_sink(check: Callable[[], None]):
    """One synchronous IFileOperationProgressSink, owned by the caller."""
    ptr = ctypes.c_void_p
    abort = -2147467260  # E_ABORT

    def query(this, iid, out):
        if ctypes.string_at(iid, 16) not in (uuid.UUID("00000000-0000-0000-c000-000000000046").bytes_le,
                                            uuid.UUID("04b0f1a7-9490-44bc-96e1-4296a31252e2").bytes_le):
            out[0] = None
            return -2147467262  # E_NOINTERFACE
        out[0] = this
        return 0

    def before(this, flags, item):
        if not flags & 0x80:  # TSF_DELETE_RECYCLE_IF_POSSIBLE
            return abort
        try:
            check()
        except BaseException:
            return abort  # Exceptions must never escape a ctypes callback.
        return 0

    # Slots and argument counts from shobjidl_core.h, including IUnknown.
    # Keep all callbacks alive until the Shell releases the operation.
    def stub(n, result=0):
        return ctypes.WINFUNCTYPE(ctypes.c_long, *([ptr] * n))(lambda *_: result)

    callbacks = [
        ctypes.WINFUNCTYPE(ctypes.c_long, ptr, ptr, ctypes.POINTER(ptr))(query),
        stub(1, 2), stub(1, 1), stub(1), stub(2),  # AddRef, Release, Start, Finish
        stub(4), stub(6), stub(5), stub(7), stub(5), stub(7),  # rename, move, copy
        ctypes.WINFUNCTYPE(ctypes.c_long, ptr, wintypes.DWORD, ptr)(before),
        stub(5), stub(5), stub(8), stub(3), stub(1), stub(1), stub(1),
    ]
    table = (ptr * len(callbacks))(*(ctypes.cast(f, ptr) for f in callbacks))
    return ctypes.pointer(ctypes.cast(table, ptr))


def _recycle(path: Path, check: Callable[[Path], None]) -> None:
    """One UI-free Shell operation. Never retry with a delete or a legacy API."""
    class RecycleBinInfo(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("bytes", ctypes.c_int64), ("items", ctypes.c_int64)]

    if sys.getwindowsversion()[:2] < (6, 2) or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3:
        raise OSError("此系统或驱动器不支持安全回收")
    ptr = ctypes.c_void_p
    ole = ctypes.OleDLL("ole32.dll")
    shell = ctypes.OleDLL("shell32.dll")
    operation, item = ptr(), ptr()
    sink = _recycle_sink(lambda: check(path))
    ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
    try:
        info = RecycleBinInfo(ctypes.sizeof(RecycleBinInfo))
        if shell.SHQueryRecycleBinW(path.anchor, ctypes.byref(info)) != 0:
            raise OSError("回收站不可用")
        ole.CoCreateInstance(uuid.UUID("3ad05575-8857-4850-9277-11b85bdb8e09").bytes_le, None, 1,
                             uuid.UUID("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8").bytes_le, ctypes.byref(operation))
        shell.SHCreateItemFromParsingName(str(path), None, uuid.UUID("43826d1e-e718-42ee-bc55-a1e261c37bfe").bytes_le,
                                          ctypes.byref(item))
        # FOF_NO_UI | FOFX_RECYCLEONDELETE | FOFX_EARLYFAILURE | FOFX_NOCOPYHOOKS
        flags = 0x0614 | 0x00080000 | 0x00100000 | 0x00800000
        _method(5, "SetOperationFlags", wintypes.DWORD)(operation, flags)
        _method(18, "DeleteItem", ptr, ptr)(operation, item, sink)
        _method(21, "PerformOperations")(operation)
        aborted = wintypes.BOOL()
        _method(22, "GetAnyOperationsAborted", ptr)(operation, ctypes.byref(aborted))
        if aborted.value or path.exists():
            raise OSError("未能移入回收站")
    finally:
        for interface in (operation, item):
            if interface:
                _method(2, "Release")(interface)
        ctypes.windll.ole32.CoUninitialize()
