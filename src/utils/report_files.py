"""Ownership helpers for files created under a reports directory."""

import os
import stat
from pathlib import Path
from typing import BinaryIO, TextIO
from uuid import uuid4


def match_reports_owner(fd: int, reports_dir: Path) -> None:
    owner = reports_dir.stat()
    current = os.fstat(fd)
    if (current.st_uid, current.st_gid) != (owner.st_uid, owner.st_gid):
        os.fchown(fd, owner.st_uid, owner.st_gid)


def _open_report_fd(path: Path, reports_dir: Path) -> int:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Report output is not a regular file: {path}")
        match_reports_owner(fd, reports_dir)
        os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_report_text(path: Path, reports_dir: Path) -> TextIO:
    return os.fdopen(_open_report_fd(path, reports_dir), "w", encoding="utf-8")


def open_report_binary(path: Path, reports_dir: Path) -> BinaryIO:
    return os.fdopen(_open_report_fd(path, reports_dir), "wb")


def write_report_text_atomic(path: Path, reports_dir: Path, content: str) -> None:
    temporary = path.parent / f".diag-{uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
    try:
        match_reports_owner(fd, reports_dir)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            fd = -1
            output.write(content)
        os.replace(temporary, path)
    finally:
        if fd != -1:
            os.close(fd)
        temporary.unlink(missing_ok=True)


def delete_report_files(reports_dir: Path, relative_paths: list[str]) -> int:
    """Deletes the listed reports and archives; nothing is removed if any path is unsafe."""
    root = reports_dir.resolve()
    targets = []
    for relative in relative_paths:
        target = reports_dir / relative
        if not target.parent.resolve().is_relative_to(root) or not target.name.endswith(
            (".html", ".tar.gz", ".tgz")
        ):
            raise ValueError(f"Not a report file: {relative}")
        try:
            mode = target.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(mode):
            raise ValueError(f"Not a report file: {relative}")
        targets.append(target)
    for target in targets:
        target.unlink(missing_ok=True)
    return len(targets)


def ensure_report_subdirectory(reports_dir: Path, name: str) -> Path:
    target = reports_dir / name
    try:
        target.mkdir()
    except FileExistsError:
        if not target.is_dir():
            raise
    else:
        try:
            fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                match_reports_owner(fd, reports_dir)
            finally:
                os.close(fd)
        except OSError:
            target.rmdir()
            raise
    return target
