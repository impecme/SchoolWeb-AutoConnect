from __future__ import annotations

import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Optional, Tuple
from urllib.parse import urlsplit


DEFAULT_BACKUP_PROBE_URL = "http://www.msftncsi.com/ncsi.txt"
HBUT_SSIDS = ("iHBUT", "I HBUT", "IHBUT")

DEFAULT_CONFIG: Dict[str, Any] = {
    "portal_base_url": "http://172.16.54.18/eportal/",
    "campus_ssids": None,
    "auto_reconnect_wifi": True,
    "login_url": "",
    "probe_url": "http://www.msftconnecttest.com/connecttest.txt",
    "probe_expected_body": "Microsoft Connect Test",
    "backup_probe_url": DEFAULT_BACKUP_PROBE_URL,
    "service": "auto",
    "username": "",
    "password_encrypt": "auto",
    "mac": "",
    "query_string": "",
    "username_prefix": "",
    "operator_user_id": "",
    "operator_password": "",
    "check_interval_seconds": 60,
    "startup_delay_seconds": 20,
    "retry_delay_seconds": 10,
    "max_retries": 3,
    "timeout_seconds": 8,
    "log_path": "",
}

INTEGER_RANGES = {
    "check_interval_seconds": (10, 86400),
    "startup_delay_seconds": (0, 600),
    "retry_delay_seconds": (0, 300),
    "max_retries": (1, 20),
    "timeout_seconds": (1, 120),
}

STRING_FIELDS = {
    "portal_base_url",
    "login_url",
    "probe_url",
    "probe_expected_body",
    "backup_probe_url",
    "service",
    "username",
    "mac",
    "username_prefix",
    "operator_user_id",
    "operator_password",
    "log_path",
}


def default_config_path() -> Path:
    """Return a per-user location that is not part of the repository."""

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        root = Path(local_app_data)
    else:
        root = Path.home() / "AppData" / "Local"
    return root / "SchoolWebAutoConnect" / "config.json"


def merged_config(values: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    result = dict(DEFAULT_CONFIG)
    if values:
        result.update(values)
    return result


def http_origin(url: str) -> Tuple[str, str, int]:
    try:
        parts = urlsplit(url)
        if (parts.scheme in ("http", "https") and parts.hostname and
                parts.username is None and parts.password is None and
                "\\" not in url and not any(c.isspace() or ord(c) < 32 for c in url)):
            port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
            if port > 0:
                return parts.scheme, parts.hostname.lower(), port
    except ValueError:
        pass
    raise ValueError("无效的 HTTP(S) 地址")


def validate_config(values: Mapping[str, Any]) -> None:
    if not isinstance(values.get("auto_reconnect_wifi", True), bool):
        raise ValueError("auto_reconnect_wifi 必须为 true 或 false")
    names = values.get("campus_ssids")
    if names is not None:
        if not isinstance(names, list):
            raise ValueError("campus_ssids 必须是 Wi-Fi 名称列表或 null")
        for name in names:
            if (not isinstance(name, str) or not name.strip() or "\x00" in name
                    or len(name.encode("utf-8")) > 32):
                raise ValueError("campus_ssids 中的每个名称应为 1 至 32 字节的有效 Wi-Fi 名称")
    for name in STRING_FIELDS:
        if name in values and not isinstance(values[name], str):
            raise ValueError("{} 必须是字符串".format(name))

    if values.get("backup_probe_url", DEFAULT_BACKUP_PROBE_URL) not in ("", DEFAULT_BACKUP_PROBE_URL):
        raise ValueError("backup_probe_url 只允许使用默认地址或空字符串")

    for name in ("portal_base_url", "probe_url", "login_url"):
        value = str(values.get(name) or "").strip()
        if name == "login_url" and not value:
            continue
        try:
            origin = http_origin(value)
        except ValueError:
            raise ValueError("{} 必须是没有内嵌凭据的有效 HTTP(S) 地址".format(name)) from None
        if name == "login_url" and origin != http_origin(values["portal_base_url"]):
            raise ValueError("login_url 与 portal_base_url 的协议、主机和端口必须相同")

    for name, bounds in INTEGER_RANGES.items():
        value = values.get(name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("{} 必须是整数".format(name))
        minimum, maximum = bounds
        if not minimum <= value <= maximum:
            raise ValueError(
                "{} 必须在 {} 到 {} 之间".format(name, minimum, maximum)
            )

    password_encrypt = values.get("password_encrypt", "auto")
    if isinstance(password_encrypt, str):
        valid_password_setting = password_encrypt.strip().lower() in {
            "auto",
            "true",
            "false",
        }
    else:
        valid_password_setting = isinstance(password_encrypt, bool)
    if not valid_password_setting:
        raise ValueError("password_encrypt 必须是 auto、true 或 false")


def load_config(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        loaded = json.load(handle)
    if not isinstance(loaded, dict):
        raise ValueError("配置文件必须是 JSON 对象")
    result = merged_config(loaded)
    validate_config(result)
    return result


def atomic_write(path: Path, data: bytes, *, replace_timeout: float = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".",
                                         suffix=".tmp", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(data)
        deadline = time.monotonic() + replace_timeout
        while True:
            try:
                temporary.replace(path)
                break
            except PermissionError as error:
                # A Windows one-file bootloader can briefly hold a just-stopped EXE.
                if getattr(error, "winerror", None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
    finally:
        temporary.unlink(missing_ok=True)


def _json_bytes(values: Mapping[str, Any]) -> bytes:
    return (json.dumps(values, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def save_config(path: Path, values: Mapping[str, Any]) -> None:
    payload = merged_config(values)
    validate_config(payload)
    atomic_write(path, _json_bytes(payload))


@contextmanager
def install_service(path: Path, service: Optional[str]) -> Iterator[None]:
    """Update just the requested field, restoring the exact old file on failure."""
    if service is None:
        yield
        return
    service = service.strip()
    if not service:
        raise ValueError("服务名不能为空")
    original = path.read_bytes()
    values = json.loads(original)
    if not isinstance(values, dict):
        raise ValueError("配置文件必须是 JSON 对象")
    if values.get("service") == service:
        yield
        return
    values["service"] = service
    validate_config(merged_config(values))
    updated = _json_bytes(values)
    atomic_write(path, updated)
    try:
        yield
    except BaseException:
        if path.read_bytes() == updated:
            atomic_write(path, original)
        else:
            raise RuntimeError("配置在安装期间被另行修改，请检查当前服务选择")
        raise


def get_password(values: Mapping[str, Any]) -> str:
    """Read a password protected by Windows DPAPI.

    A raw ``password`` key is accepted only for tests and migration. The setup
    command never writes it.
    """

    protected = values.get("password_protected")
    if protected:
        from .dpapi import unprotect

        return unprotect(str(protected))

    raw = values.get("password")
    if raw is not None:
        return str(raw)
    return ""
