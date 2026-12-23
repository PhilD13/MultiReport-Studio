"""Preview and apply retention to generated storage reports."""

import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from src.config.manager import ConfigManager
from src.config.models import SystemConfig


_REPORT_NAME = re.compile(r"multi_report_(\d{4}-\d{2}-\d{2}_\d{6})\.html")


@dataclass(frozen=True)
class ReportCandidate:
    name: str
    device: int
    inode: int
    size: int
    modified_ns: int


def _candidate(name: str, info: os.stat_result) -> ReportCandidate:
    return ReportCandidate(name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def preview_report_pruning(
    reports_dir: Path, keep_count: int, preserve: Optional[Path] = None,
) -> list[ReportCandidate]:
    if keep_count < 0:
        raise ValueError("Report retention count cannot be negative")
    if keep_count == 0:
        return []

    reports = []
    with os.scandir(reports_dir) as entries:
        for entry in entries:
            match = _REPORT_NAME.fullmatch(entry.name)
            if not match or not entry.is_file(follow_symlinks=False):
                continue
            try:
                datetime.strptime(match.group(1), "%Y-%m-%d_%H%M%S")
            except ValueError:
                continue
            reports.append(_candidate(entry.name, entry.stat(follow_symlinks=False)))

    reports.sort(key=lambda report: report.name, reverse=True)
    if preserve is not None and preserve.parent == reports_dir:
        preserved = [report for report in reports if report.name == preserve.name]
        if preserved:
            reports = preserved + [report for report in reports if report.name != preserve.name]
    return reports[keep_count:]


def _delete_candidates(reports_dir: Path, candidates: list[ReportCandidate]) -> int:
    for candidate in candidates:
        info = (reports_dir / candidate.name).lstat()
        if not stat.S_ISREG(info.st_mode) or _candidate(candidate.name, info) != candidate:
            raise RuntimeError(f"Report changed since preview: {candidate.name}")
    for candidate in candidates:
        (reports_dir / candidate.name).unlink()
    return len(candidates)


def retention_is_approved(config: SystemConfig, reports_dir: Path) -> bool:
    return (
        config.report_retention_count > 0
        and config.report_retention_count == config.report_retention_approved_count
        and str(reports_dir.resolve()) == config.report_retention_approved_directory
    )


def approve_report_retention(
    config_mgr: ConfigManager,
    reports_dir: Path,
    keep_count: int,
    preview: list[ReportCandidate],
) -> int:
    config = config_mgr.config.system
    if keep_count <= 0 or config.report_retention_count != keep_count:
        raise ValueError("Report retention setting changed; preview again")
    if preview_report_pruning(reports_dir, keep_count) != preview:
        raise RuntimeError("Reports changed since preview; preview again")

    previous = (config.report_retention_approved_directory, config.report_retention_approved_count)
    config.report_retention_approved_directory = str(reports_dir.resolve())
    config.report_retention_approved_count = keep_count
    if not config_mgr.save():
        config.report_retention_approved_directory, config.report_retention_approved_count = previous
        raise RuntimeError("Could not save report retention approval")

    return _delete_candidates(reports_dir, preview)


def disable_report_retention(config_mgr: ConfigManager) -> None:
    config = config_mgr.config.system
    previous = (
        config.report_retention_count,
        config.report_retention_approved_directory,
        config.report_retention_approved_count,
    )
    config.report_retention_count = 0
    config.report_retention_approved_directory = ""
    config.report_retention_approved_count = -1
    if not config_mgr.save():
        (
            config.report_retention_count,
            config.report_retention_approved_directory,
            config.report_retention_approved_count,
        ) = previous
        raise RuntimeError("Could not save disabled report retention")


def prune_approved_reports(config: SystemConfig, reports_dir: Path, new_report: Path) -> Optional[int]:
    if not retention_is_approved(config, reports_dir):
        return None
    candidates = preview_report_pruning(reports_dir, config.report_retention_count, preserve=new_report)
    return _delete_candidates(reports_dir, candidates)
