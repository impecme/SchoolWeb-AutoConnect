"""Names used in the HBUT service picker and the ePortal service list."""

from __future__ import annotations


# Menu order is part of the user interface. Numbers are never sent to ePortal.
SERVICES = (
    ("YD", "移动", "中国移动", "CMCC"),
    ("DX", "电信", "中国电信", "CTCC"),
    ("LT", "联通", "中国联通", "CUCC"),
    ("default", "校园网"),
)
_CODES = {alias.casefold(): row[0] for row in SERVICES for alias in row}
_LABELS = {row[0]: f"{row[1]}（{row[0]}）" for row in SERVICES}


def service_code(value: str) -> str:
    """Normalize known aliases, keeping custom portal identifiers intact."""
    value = value.strip()
    if value.casefold() in ("auto", "自动"):
        return "auto"
    return _CODES.get(value.casefold(), value)


def service_label(value: str) -> str:
    code = service_code(value)
    if code == "auto":
        return "自动（使用网页预选或默认服务）"
    return _LABELS.get(code, "自定义服务")


def known_service(value: str) -> bool:
    return service_code(value) in _LABELS
