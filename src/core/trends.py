"""Persistent, bounded drive history built from existing telemetry samples."""

import csv
import io
import os
import sqlite3
import stat
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.hal.base import DiskTelemetry


METRICS = (
    "reallocated_sectors", "current_pending_sectors", "offline_uncorrectable",
    "udma_crc_errors", "media_errors", "wear_level_remaining", "power_on_hours",
    "smart_status",
)


@dataclass
class DriveSample:
    serial: str
    model: str
    device: str
    pool: str
    bucket: int
    timestamp: int
    temperature_min: Optional[int] = None
    temperature_max: Optional[int] = None
    temperature_sum: int = 0
    temperature_count: int = 0
    metrics: dict[str, int | str] = field(default_factory=dict)

    def add(self, disk: DiskTelemetry, timestamp: int) -> None:
        self.timestamp = max(self.timestamp, timestamp)
        self.device = disk.device_path
        self.pool = disk.pool
        if disk.temperature_c > 0:
            temp = disk.temperature_c
            self.temperature_min = temp if self.temperature_min is None else min(self.temperature_min, temp)
            self.temperature_max = temp if self.temperature_max is None else max(self.temperature_max, temp)
            self.temperature_sum += temp
            self.temperature_count += 1
        for metric in METRICS:
            if metric in disk.available_smart_metrics:
                value = getattr(disk, metric)
                if value is not None:
                    self.metrics[metric] = value


def collect_samples(
    pending: dict[tuple[str, str, int], DriveSample],
    disks: list[DiskTelemetry],
    timestamp: int,
) -> int:
    """Accumulate samples; reject sleeping, unidentified and duplicate-serial drives."""
    counts = Counter(d.serial.strip().upper() for d in disks if d.serial.strip())
    skipped = 0
    for disk in disks:
        serial = disk.serial.strip().upper()
        model = disk.model.strip()
        if (
            disk.is_standby or disk.drive_type.upper() in ("VIRTUAL", "RAM")
            or serial in ("", "UNKNOWN", "UNKNOWN_SERIAL", "NONE", "N/A")
            or counts[serial] != 1 or not model
        ):
            skipped += 1
            continue
        if disk.temperature_c <= 0 and not disk.available_smart_metrics:
            continue
        bucket = timestamp // 3600 * 3600
        key = (serial, model, bucket)
        if key not in pending:
            pending[key] = DriveSample(serial, model, disk.device_path, disk.pool, bucket, timestamp)
        pending[key].add(disk, timestamp)
    return skipped


class TrendStore:
    """SQLite history using short transactions and no persistent connection."""

    def __init__(self, path: Path):
        self.path = path

    def _create_file(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o660)
        except FileExistsError:
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise OSError(f"History database is not a regular file: {self.path}")
            return
        try:
            owner = self.path.parent.stat()
            current = os.fstat(fd)
            if (owner.st_uid, owner.st_gid) != (current.st_uid, current.st_gid):
                os.fchown(fd, owner.st_uid, owner.st_gid)
        except OSError:
            os.close(fd)
            self.path.unlink()
            raise
        os.close(fd)

    def _connect(self, *, write: bool) -> sqlite3.Connection:
        if write:
            self._create_file()
            connection = sqlite3.connect(self.path, timeout=5)
        else:
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise OSError(f"History database is not a regular file: {self.path}")
            connection = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _initialize(db: sqlite3.Connection) -> None:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            raise RuntimeError(f"Unsupported history database version: {version}")
        db.execute("""
            CREATE TABLE IF NOT EXISTS samples (
                resolution TEXT NOT NULL, bucket INTEGER NOT NULL,
                serial TEXT NOT NULL, model TEXT NOT NULL, device TEXT NOT NULL, pool TEXT NOT NULL,
                last_sample INTEGER NOT NULL, temperature_min INTEGER, temperature_max INTEGER,
                temperature_sum INTEGER NOT NULL, temperature_count INTEGER NOT NULL,
                reallocated_sectors INTEGER, current_pending_sectors INTEGER, offline_uncorrectable INTEGER,
                udma_crc_errors INTEGER, media_errors INTEGER, wear_level_remaining INTEGER,
                power_on_hours INTEGER, smart_status TEXT,
                PRIMARY KEY (resolution, bucket, serial, model)
            ) WITHOUT ROWID
        """)
        db.execute("CREATE INDEX IF NOT EXISTS samples_drive ON samples (serial, model, resolution, bucket)")
        db.execute("PRAGMA user_version = 1")

    def write(self, samples: list[DriveSample], hourly_days: int, daily_days: int, now: int) -> None:
        if hourly_days < 1 or daily_days < 1:
            raise ValueError("History retention must be at least one day")
        if not samples and not self.path.exists():
            return
        db = self._connect(write=True)
        try:
            with db:
                self._initialize(db)
                columns = ", ".join(METRICS)
                placeholders = ", ".join("?" for _ in METRICS)
                updates = ", ".join(
                    f"{metric} = CASE WHEN excluded.last_sample >= samples.last_sample "
                    f"THEN COALESCE(excluded.{metric}, samples.{metric}) ELSE samples.{metric} END"
                    for metric in METRICS
                )
                sql = f"""
                    INSERT INTO samples (
                        resolution, bucket, serial, model, device, pool, last_sample,
                        temperature_min, temperature_max, temperature_sum, temperature_count, {columns}
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, {placeholders})
                    ON CONFLICT (resolution, bucket, serial, model) DO UPDATE SET
                        device = CASE WHEN excluded.last_sample >= samples.last_sample THEN excluded.device ELSE samples.device END,
                        pool = CASE WHEN excluded.last_sample >= samples.last_sample THEN excluded.pool ELSE samples.pool END,
                        temperature_min = CASE WHEN samples.temperature_min IS NULL THEN excluded.temperature_min
                            WHEN excluded.temperature_min IS NULL THEN samples.temperature_min
                            ELSE MIN(samples.temperature_min, excluded.temperature_min) END,
                        temperature_max = CASE WHEN samples.temperature_max IS NULL THEN excluded.temperature_max
                            WHEN excluded.temperature_max IS NULL THEN samples.temperature_max
                            ELSE MAX(samples.temperature_max, excluded.temperature_max) END,
                        temperature_sum = samples.temperature_sum + excluded.temperature_sum,
                        temperature_count = samples.temperature_count + excluded.temperature_count,
                        {updates},
                        last_sample = MAX(samples.last_sample, excluded.last_sample)
                """
                for sample in samples:
                    for resolution, bucket in (("hour", sample.bucket), ("day", sample.bucket // 86400 * 86400)):
                        db.execute(sql, (
                            resolution, bucket, sample.serial, sample.model, sample.device, sample.pool,
                            sample.timestamp, sample.temperature_min, sample.temperature_max,
                            sample.temperature_sum, sample.temperature_count,
                            *(sample.metrics.get(metric) for metric in METRICS),
                        ))
                hourly_cutoff = (now - hourly_days * 86400) // 3600 * 3600
                daily_cutoff = (now - daily_days * 86400) // 86400 * 86400
                db.execute("DELETE FROM samples WHERE resolution = 'hour' AND bucket < ?", (hourly_cutoff,))
                db.execute("DELETE FROM samples WHERE resolution = 'day' AND bucket < ?", (daily_cutoff,))
        finally:
            db.close()

    def drives(self) -> list[dict]:
        if not self.path.exists() and not self.path.is_symlink():
            return []
        db = self._connect(write=False)
        try:
            rows = db.execute("""
                SELECT serial, model, device, pool, last_sample AS last_seen FROM (
                    SELECT serial, model, device, pool, last_sample,
                        ROW_NUMBER() OVER (
                            PARTITION BY serial, model ORDER BY last_sample DESC, bucket DESC
                        ) AS position
                    FROM samples
                ) WHERE position = 1 ORDER BY model, serial
            """).fetchall()
            return [dict(row) for row in rows]
        finally:
            db.close()

    def query(self, serial: str, model: str, resolution: str, start: int, end: int) -> list[dict]:
        if resolution not in ("hour", "day") or start > end:
            raise ValueError("Invalid history range")
        if not self.path.exists() and not self.path.is_symlink():
            return []
        db = self._connect(write=False)
        try:
            rows = db.execute("""
                SELECT * FROM samples
                WHERE serial = ? AND model = ? AND resolution = ? AND bucket BETWEEN ? AND ?
                ORDER BY bucket
            """, (serial, model, resolution, start, end)).fetchall()
            return [dict(row) for row in rows]
        finally:
            db.close()

    def backup(self) -> bytes:
        if not self.path.exists() and not self.path.is_symlink():
            raise FileNotFoundError("No drive history has been recorded yet")
        source = self._connect(write=False)
        try:
            with tempfile.TemporaryDirectory(prefix="multireport-history-") as directory:
                target_path = Path(directory) / "drive_history.sqlite3"
                target = sqlite3.connect(target_path)
                try:
                    source.backup(target)
                finally:
                    target.close()
                return target_path.read_bytes()
        finally:
            source.close()


def history_csv(rows: list[dict]) -> bytes:
    output = io.StringIO(newline="")
    columns = [
        "timestamp_utc", "serial", "model", "device", "pool", "resolution",
        "temperature_min", "temperature_avg", "temperature_max", "temperature_count", *METRICS,
    ]
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    for row in rows:
        count = row["temperature_count"]
        record = {key: row.get(key) for key in columns}
        record["timestamp_utc"] = datetime.fromtimestamp(row["bucket"], timezone.utc).isoformat()
        record["temperature_avg"] = round(row["temperature_sum"] / count, 2) if count else None
        for key in ("serial", "model", "device", "pool"):
            value = record[key]
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")):
                record[key] = "'" + value
        writer.writerow(record)
    return output.getvalue().encode("utf-8-sig")


def chart_data(rows: list[dict], metric: str, resolution: str, start: int, end: int) -> dict:
    if metric != "temperature" and metric not in METRICS:
        raise ValueError("Unknown drive metric")
    if resolution not in ("hour", "day") or start > end:
        raise ValueError("Invalid history range")
    step = 3600 if resolution == "hour" else 86400
    first = start // step * step
    last = end // step * step
    if (last - first) // step > 1000:
        raise ValueError("History range is too large")
    by_bucket = {row["bucket"]: row for row in rows}
    timestamps = [
        datetime.fromtimestamp(bucket, timezone.utc).strftime("%Y-%m-%d %H:%M")
        for bucket in range(first, last + 1, step)
    ]

    def values(kind: str) -> list:
        result = []
        for bucket in range(first, last + 1, step):
            row = by_bucket.get(bucket)
            if not row:
                result.append(None)
            elif kind == "temperature_avg":
                count = row["temperature_count"]
                result.append(round(row["temperature_sum"] / count, 1) if count else None)
            elif kind == "smart_status":
                status = row.get(kind)
                result.append(1 if status == "PASSED" else 0 if status == "FAILED" else None)
            else:
                result.append(row.get(kind))
        return result

    names = (
        [("Minimum", "temperature_min"), ("Average", "temperature_avg"), ("Maximum", "temperature_max")]
        if metric == "temperature" else [(metric.replace("_", " ").title(), metric)]
    )
    return {
        "timestamps": timestamps,
        "series": [
            {"name": name, "type": "line", "showSymbol": False, "connectNulls": False, "data": values(key)}
            for name, key in names
        ],
    }
