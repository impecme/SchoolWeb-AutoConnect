from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlsplit


DEFAULT_CONFIG: Dict[str, Any] = {
    "portal_base_url": "http://172.16.54.18/eportal/",
    "login_url": "",
    "probe_url": "http://www.msftconnecttest.com/connecttest.txt",
    "probe_expected_body": "Microsoft Connect Test",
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


def validate_config(values: Mapping[str, Any]) -> None:
    for name in STRING_FIELDS:
        if name in values and not isinstance(values[name], str):
            raise ValueError("{} 必须是字符串".format(name))

    for name in ("portal_base_url", "probe_url", "login_url"):
        value = str(values.get(name) or "").strip()
        if name == "login_url" and not value:
            continue
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("{} 必须是有效的 HTTP(S) 地址".format(name))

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


def save_config(path: Path, values: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = merged_config(values)
    validate_config(payload)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temporary.replace(path)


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
