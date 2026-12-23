"""The onedir runtime shared by the Windows packager and installer."""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path
from typing import BinaryIO, Optional

from . import __version__


EXECUTABLE_NAME = "SchoolWebAutoConnect.exe"
INTERNAL = "_internal"
MANIFEST = "runtime-manifest.json"
RELEASE_ASSETS = (
    "install_one_click.cmd", "configure_one_click.cmd", "switch_service_one_click.cmd",
    "stop_one_click.cmd", "disable_one_click.cmd", "uninstall_one_click.cmd",
    "README.md", "LICENSE", "SECURITY.md",
)


def plain_mode(path: Path) -> int:
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
        raise ValueError(f"不支持链接或特殊文件: {path}")
    return info.st_mode


def plain_file(path: Path) -> Path:
    if not stat.S_ISREG(plain_mode(path)):
        raise ValueError(f"需要普通文件: {path}")
    return path


def _digest(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def _file_hash(path: Path) -> str:
    with plain_file(path).open("rb") as stream:
        return _digest(stream)


def runtime_hashes(root: Path) -> dict[str, str]:
    files = {}

    def collect(directory: Path) -> None:
        if not stat.S_ISDIR(plain_mode(directory)):
            raise ValueError(f"需要运行库目录: {directory}")
        for entry in directory.iterdir():
            if stat.S_ISDIR(plain_mode(entry)):
                collect(entry)
            else:
                files[entry.relative_to(root).as_posix()] = _file_hash(entry)

    plain_mode(root)
    files[EXECUTABLE_NAME] = _file_hash(root / EXECUTABLE_NAME)
    collect(root / INTERNAL)
    for name in ("python313.dll", "base_library.zip"):
        if f"{INTERNAL}/{name}" not in files:
            raise ValueError(f"运行库缺少 {name}")
    return files


def _manifest_bytes(files: dict[str, str]) -> bytes:
    return (json.dumps({"version": __version__, "sha256": files}, sort_keys=True, indent=2)
            + "\n").encode("utf-8")


def verify_runtime(root: Path, expected: Optional[dict[str, str]] = None) -> dict[str, str]:
    # Only filesystem-enumerated runtime paths can become copy or archive inputs.
    files = runtime_hashes(root)
    if (plain_file(root / MANIFEST).read_bytes() != _manifest_bytes(files)
            or (expected is not None and files != expected)):
        raise ValueError(f"运行文件与发布清单不匹配: {root}")
    return files


def package_release(project: Path, root: Path, archive: Path) -> None:
    """Package a fresh PyInstaller COLLECT directory, then read back every member."""
    from zipfile import ZIP_DEFLATED, ZipFile

    if {p.name for p in root.iterdir()} != {EXECUTABLE_NAME, INTERNAL}:
        raise ValueError(f"Unexpected PyInstaller output in {root}")
    files = runtime_hashes(root)
    (root / MANIFEST).write_bytes(_manifest_bytes(files))
    for name in RELEASE_ASSETS:
        data = plain_file(project / name).read_bytes()
        if name.endswith(".cmd"):
            data = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
        (root / name).write_bytes(data)
    members = {**files, **{name: _file_hash(root / name) for name in (MANIFEST, *RELEASE_ASSETS)}}
    with ZipFile(archive, "x", compression=ZIP_DEFLATED) as output:
        for name in sorted(members):
            output.write(root / name, arcname=name)
    with ZipFile(archive) as saved:
        if sorted(saved.namelist()) != sorted(members):
            raise ValueError("ZIP entries do not match the release allowlist")
        for name, expected in members.items():
            with saved.open(name) as stream:
                if _digest(stream) != expected:
                    raise ValueError(f"ZIP hash mismatch: {name}")


if __name__ == "__main__":
    import sys

    package_release(*(Path(arg) for arg in sys.argv[1:]))
