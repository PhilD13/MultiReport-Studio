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
    def save_telemetry(cls, disks: List[DiskTelemetry], pools: List[PoolTelemetry]) -> bool:
        """Saves live disk and pool telemetry to /config/user/cache/telemetry_snapshot.json."""
        try:
            payload = {
                "timestamp": time.time(),
                "disks": [d.model_dump() for d in disks],
                "pools": [p.model_dump() for p in pools],
            }
            ok = _atomic_write_json(TELEMETRY_CACHE_FILE, payload)
            if ok:
                logger.debug(f"Saved telemetry snapshot ({len(disks)} disks, {len(pools)} pools) to cache")
            return ok
        except Exception as e:
            logger.error(f"Error caching telemetry snapshot: {e}")
            return False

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
    ) -> bool:
        """Persists scheduler execution state to /config/user/cache/scheduler_state.json."""
        payload = {
            "last_run_date": date_str,
            "last_run_timestamp": timestamp or time.time(),
            "last_run_status": status,
            "last_run_file": report_file,
        }
        ok = _atomic_write_json(SCHEDULER_STATE_FILE, payload)
        if ok:
            logger.debug(f"Persisted scheduler state (Date: {date_str}, Status: {status}) to disk.")
        return ok

    @classmethod
    def load_scheduler_state(cls) -> Dict[str, Any]:
        """Loads persistent scheduler state from /config/user/cache/scheduler_state.json."""
        data = _read_json_file(SCHEDULER_STATE_FILE)
        if data and isinstance(data, dict):
            return data
        return {}
