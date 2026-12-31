"""
src/core/cache.py
Persistent hardware topology, telemetry state, and scheduler run history caching
under /config/user/cache/.
Enables cold-boot instant UI mounting (< 50ms) and prevents redundant scheduled runs on reboot.
"""

import os
import json
import time
import shutil
import logging
from pathlib import Path
from typing import List, Tuple, Optional, Dict, Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger("multireport.cache")


def _resolve_cache_dir() -> Path:
    """Resolves persistent cache directory under /config/user/cache/."""
    if Path("/config").exists() and os.access("/config", os.W_OK):
        cache_dir = Path("/config/user/cache")
    else:
        cache_dir = PROJECT_ROOT / "config" / "user" / "cache"

    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


CACHE_DIR = _resolve_cache_dir()
TOPOLOGY_CACHE_FILE = CACHE_DIR / "hardware_topology_snapshot.json"
TELEMETRY_CACHE_FILE = CACHE_DIR / "telemetry_snapshot.json"
SCHEDULER_STATE_FILE = CACHE_DIR / "scheduler_state.json"

from src.core.chassis.models_hardware import HardwareTopologySnapshot
from src.hal.base import DiskTelemetry, PoolTelemetry


def _atomic_write_json(filepath: Path, data: Any) -> bool:
    """Atomically writes JSON payload to disk with safe move fallback on Docker mounts."""
    try:
        filepath.parent.mkdir(parents=True, exist_ok=True)
        temp_file = filepath.with_suffix(".tmp")
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        try:
            temp_file.replace(filepath)
        except OSError:
            shutil.move(str(temp_file), str(filepath))
        return True
    except Exception as e:
        logger.error(f"Failed to atomically write cache file {filepath}: {e}")
        return False


def _read_json_file(filepath: Path) -> Optional[Dict[str, Any]]:
    """Safely reads and parses a JSON cache file."""
    if filepath.exists() and filepath.is_file():
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Error reading cache file {filepath}: {e}")
    return None


def _read_json_object(filepath: Path) -> Dict[str, Any]:
    data = _read_json_file(filepath)
    return data if isinstance(data, dict) else {}


class StateCacheManager:
    """Manages persistent disk caching of hardware topologies, live telemetry, and scheduler state."""

    @classmethod
    def save_topology(cls, snapshot: HardwareTopologySnapshot) -> bool:
        """Saves HardwareTopologySnapshot to /config/user/cache/hardware_topology_snapshot.json."""
        try:
            payload = snapshot.model_dump()
            ok = _atomic_write_json(TOPOLOGY_CACHE_FILE, payload)
            if ok:
                logger.debug(f"Saved hardware topology snapshot to {TOPOLOGY_CACHE_FILE}")
            return ok
        except Exception as e:
            logger.error(f"Error caching topology snapshot: {e}")
            return False

    @classmethod
    def load_topology(cls) -> Optional[HardwareTopologySnapshot]:
        """Loads cached HardwareTopologySnapshot from disk if present."""
        data = _read_json_file(TOPOLOGY_CACHE_FILE)
        if data:
            try:
                snapshot = HardwareTopologySnapshot.model_validate(data)
                logger.info(f"Loaded cached hardware topology ({len(snapshot.drives)} drives, {len(snapshot.controllers)} controllers) from {TOPOLOGY_CACHE_FILE.name}")
                return snapshot
            except Exception as e:
                logger.warning(f"Could not validate cached topology snapshot: {e}")
        return None

    @classmethod
    def save_telemetry(
        cls,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry],
        scrub_schedules: Optional[Dict[str, Dict[str, Any]]] = None,
        scrub_schedule_status: Optional[str] = None,
    ) -> bool:
        """Saves live disk and pool telemetry to /config/user/cache/telemetry_snapshot.json."""
        try:
            previous = _read_json_object(TELEMETRY_CACHE_FILE)
            previous_disks = {
                str(disk.get("serial")): disk
                for disk in previous.get("disks", [])
                if isinstance(disk, dict) and disk.get("serial")
            }
            metadata_fields = (
                "smart_short_duration_min",
                "smart_long_duration_min",
                "smart_duration_source",
                "smart_short_duration_source",
                "scheduled_long_test_day",
                "scheduled_long_test_date",
            )
            disk_payloads = []
            for disk in disks:
                payload = disk.model_dump()
                old_payload = previous_disks.get(str(disk.serial), {})
                for field in metadata_fields:
                    value = payload.get(field)
                    if value is None or value == "unknown":
                        if field in old_payload:
                            payload[field] = old_payload[field]
                disk_payloads.append(payload)

            payload = {
                "timestamp": time.time(),
                "disks": disk_payloads,
                "pools": [p.model_dump() for p in pools],
                "scrub_schedules": (
                    scrub_schedules
                    if scrub_schedules is not None
                    else previous.get("scrub_schedules", {})
                ),
                "scrub_schedule_status": (
                    scrub_schedule_status
                    if scrub_schedule_status is not None
                    else previous.get("scrub_schedule_status", "unavailable")
                ),
                "scrub_schedule_timestamp": (
                    time.time()
                    if scrub_schedules is not None
                    else previous.get("scrub_schedule_timestamp")
                ),
            }
            ok = _atomic_write_json(TELEMETRY_CACHE_FILE, payload)
            if ok:
                logger.debug(f"Saved telemetry snapshot ({len(disks)} disks, {len(pools)} pools) to cache")
            return ok
        except Exception as e:
            logger.error(f"Error caching telemetry snapshot: {e}")
            return False

    @classmethod
    def save_scrub_schedules(
        cls,
        schedules: Dict[str, Dict[str, Any]],
        status: str,
    ) -> bool:
        """Updates scrub schedule metadata without replacing the live telemetry snapshot."""
        try:
            payload = _read_json_object(TELEMETRY_CACHE_FILE)
            payload["scrub_schedules"] = schedules
            payload["scrub_schedule_status"] = status
            payload["scrub_schedule_timestamp"] = time.time()
            return _atomic_write_json(TELEMETRY_CACHE_FILE, payload)
        except Exception as e:
            logger.error("Error caching scrub schedules: %s", e)
            return False

    @classmethod
    def save_drive_schedule_metadata(
        cls,
        metadata_by_serial: Dict[str, Dict[str, Any]],
    ) -> bool:
        """Updates per-drive test-duration and weekday metadata by stable serial number."""
        try:
            payload = _read_json_file(TELEMETRY_CACHE_FILE)
            if not isinstance(payload, dict):
                logger.warning("Cannot update drive schedule metadata without a telemetry snapshot.")
                return False

            updated = False
            for disk in payload.get("disks", []):
                if not isinstance(disk, dict):
                    continue
                metadata = metadata_by_serial.get(str(disk.get("serial", "")))
                if metadata is None:
                    continue
                disk.update(metadata)
                updated = True

            if not updated and metadata_by_serial:
                logger.warning("No cached drive matched schedule metadata by serial number.")
                return False
            return _atomic_write_json(TELEMETRY_CACHE_FILE, payload)
        except Exception as e:
            logger.error("Error updating drive schedule metadata: %s", e)
            return False

    @classmethod
    def load_drive_schedule_metadata(cls) -> Dict[str, Dict[str, Any]]:
        """Loads cached scheduling fields keyed by stable disk serial."""
        payload = _read_json_object(TELEMETRY_CACHE_FILE)
        fields = {
            "smart_short_duration_min",
            "smart_long_duration_min",
            "smart_duration_source",
            "smart_short_duration_source",
            "scheduled_long_test_day",
            "scheduled_long_test_date",
        }
        return {
            str(disk["serial"]): {
                key: value for key, value in disk.items() if key in fields
            }
            for disk in payload.get("disks", [])
            if isinstance(disk, dict) and disk.get("serial")
        }

    @classmethod
    def apply_drive_schedule_metadata(cls, disks: List[DiskTelemetry]) -> None:
        """Applies persisted schedule metadata to newly collected telemetry objects."""
        metadata_by_serial = cls.load_drive_schedule_metadata()
        for disk in disks:
            metadata = metadata_by_serial.get(disk.serial)
            if metadata:
                for key, value in metadata.items():
                    setattr(disk, key, value)

    @classmethod
    def load_scrub_schedule_state(
        cls,
    ) -> Tuple[Dict[str, Dict[str, Any]], str, Optional[float]]:
        """Loads cached scrub schedules, query status, and last refresh timestamp."""
        payload = _read_json_object(TELEMETRY_CACHE_FILE)
        schedules = payload.get("scrub_schedules", {})
        if not isinstance(schedules, dict):
            schedules = {}
        status = payload.get("scrub_schedule_status", "unavailable")
        timestamp = payload.get("scrub_schedule_timestamp")
        return schedules, str(status), float(timestamp) if timestamp is not None else None

    @classmethod
    def load_telemetry(cls) -> Tuple[List[DiskTelemetry], List[PoolTelemetry], Optional[float]]:
        """
        Loads cached disk and pool telemetry from disk.
        Returns: (disks: List[DiskTelemetry], pools: List[PoolTelemetry], timestamp: Optional[float])
        """
        data = _read_json_file(TELEMETRY_CACHE_FILE)
        if data and isinstance(data, dict):
            try:
                cached_time = data.get("timestamp")
                raw_disks = data.get("disks", [])
                raw_pools = data.get("pools", [])

                disks = [DiskTelemetry.model_validate(d) for d in raw_disks]
                pools = [PoolTelemetry.model_validate(p) for p in raw_pools]

                if cached_time is not None:
                    if disks or pools:
                        logger.info(f"Loaded cached telemetry ({len(disks)} disks, {len(pools)} pools) from {TELEMETRY_CACHE_FILE.name}")
                    return disks, pools, float(cached_time)
            except Exception as e:
                logger.warning(f"Could not validate cached telemetry snapshot: {e}")

        return [], [], None

    @classmethod
    def get_cache_status_string(cls) -> str:
        """Returns a human-readable age string for the telemetry cache."""
        _, _, ts = cls.load_telemetry()
        if not ts:
            return "No Cache"
        elapsed = time.time() - ts
        if elapsed < 60:
            return "Cached (< 1m ago)"
        mins = int(elapsed // 60)
        return f"Cached ({mins}m ago)"

    @classmethod
    def save_scheduler_state(
        cls,
        date_str: str,
        timestamp: Optional[float] = None,
        status: str = "",
        report_file: str = "",
        automatic_run_date: Optional[str] = None,
    ) -> bool:
        """Persists scheduler execution state to /config/user/cache/scheduler_state.json."""
        payload = _read_json_object(SCHEDULER_STATE_FILE)
        payload.update({
            "last_run_date": date_str,
            "last_run_timestamp": timestamp or time.time(),
            "last_run_status": status,
            "last_run_file": report_file,
        })
        if automatic_run_date is not None:
            payload["last_automatic_run_date"] = automatic_run_date
        ok = _atomic_write_json(SCHEDULER_STATE_FILE, payload)
        if ok:
            logger.debug(f"Persisted scheduler state (Date: {date_str}, Status: {status}) to disk.")
        return ok

    @classmethod
    def save_schedule_metadata(cls, metadata: Dict[str, Any]) -> bool:
        """Merges calculated scheduling metadata into persistent scheduler state."""
        payload = _read_json_object(SCHEDULER_STATE_FILE)
        current = payload.get("schedule_metadata")
        if not isinstance(current, dict):
            current = {}
        current.update(metadata)
        payload["schedule_metadata"] = current
        return _atomic_write_json(SCHEDULER_STATE_FILE, payload)

    @classmethod
    def record_short_test_duration(cls, serial: str, duration_seconds: float) -> bool:
        """Records a confirmed short-test runtime, retaining the ten newest samples."""
        if not serial or duration_seconds <= 0:
            return False
        payload = _read_json_object(SCHEDULER_STATE_FILE)
        metadata = payload.get("schedule_metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        history = metadata.get("short_test_duration_history")
        if not isinstance(history, dict):
            history = {}
        samples = history.get(serial)
        if not isinstance(samples, list):
            samples = []
        samples.append({"duration_seconds": round(duration_seconds, 1), "timestamp": time.time()})
        history[serial] = samples[-10:]
        metadata["short_test_duration_history"] = history
        payload["schedule_metadata"] = metadata
        return _atomic_write_json(SCHEDULER_STATE_FILE, payload)

    @classmethod
    def get_short_test_duration_history(cls, serial: str) -> List[float]:
        """Returns valid persisted successful-run durations for one drive."""
        state = cls.load_scheduler_state()
        metadata = state.get("schedule_metadata", {})
        history = metadata.get("short_test_duration_history", {}) if isinstance(metadata, dict) else {}
        samples = history.get(serial, []) if isinstance(history, dict) else []
        cutoff = time.time() - 90 * 86400
        return [
            float(sample["duration_seconds"])
            for sample in samples
            if isinstance(sample, dict)
            and isinstance(sample.get("duration_seconds"), (int, float))
            and sample["duration_seconds"] > 0
            and isinstance(sample.get("timestamp"), (int, float))
            and sample["timestamp"] >= cutoff
        ]

    @classmethod
    def load_scheduler_state(cls) -> Dict[str, Any]:
        """Loads persistent scheduler state from /config/user/cache/scheduler_state.json."""
        data = _read_json_file(SCHEDULER_STATE_FILE)
        if data and isinstance(data, dict):
            return data
        return {}
