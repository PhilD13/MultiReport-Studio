"""
src/process/telemetry.py
Continuously polls drive thermals and health metrics into rolling ring buffers.
Supports multi-mode ECharts series generation:
  - 'outliers': Focuses on top N hottest drives and any drive exceeding warning thresholds.
  - 'all': Raw series for every drive on the system.
  - 'envelope': Fleet Min, Average, and Max boundary curves.
Provides pool-scoped filtering, cold-boot disk cache preloading, and instantaneous heatmap density telemetry.
"""

import asyncio
import logging
import sqlite3
import time
from datetime import datetime
from typing import Dict, List, Deque, Any, Optional
from collections import deque, defaultdict

from src.hal.base import StorageHardwareBackend, DiskTelemetry
from src.core.cache import StateCacheManager
from src.core.trends import DriveSample, TrendStore, collect_samples
from src.config.manager import ConfigManager
from src.hal.simulator import SimulatorBackend

logger = logging.getLogger("multireport.telemetry")


class TelemetryEngine:
    """Continuously polls drive thermals and health metrics into rolling ring buffers."""

    def __init__(self, hal: StorageHardwareBackend, max_history_points: int = 60,
                 config_mgr: Optional[ConfigManager] = None):
        self.hal = hal
        self.max_history_points = max_history_points
        # History format: { dev_name: deque([{"time": "15:30:05", "temp": 38, "serial": "...", "pool": "..."}, ...]) }
        self.thermal_history: Dict[str, Deque[Dict[str, Any]]] = defaultdict(lambda: deque(maxlen=max_history_points))

        # Cold-boot initialization: Preload latest_disks from persistent cache immediately
        cached_disks, _, _ = StateCacheManager.load_telemetry()
        self.latest_disks: List[DiskTelemetry] = cached_disks
        self._running: bool = False
        self.config_mgr = config_mgr
        self.history_store = (
            TrendStore(config_mgr.user_file.parent / (
                "drive_history_simulated.sqlite3" if isinstance(hal, SimulatorBackend) else "drive_history.sqlite3"
            ))
            if config_mgr else None
        )
        self.history_error = ""
        self.history_skipped = 0
        self._history_pending: Dict[tuple[str, str, int], DriveSample] = {}
        self._history_last_flush = float("-inf")

    async def start(self, poll_interval_seconds: int = 3):
        """Starts the persistent background telemetry loop."""
        if self._running:
            return
        self._running = True
        logger.info(f"Thermal Telemetry Engine started (polling every {poll_interval_seconds}s).")

        while self._running:
            try:
                disks = await self.hal.get_disks()
                pools = await self.hal.get_zpools()
                self.latest_disks = disks
                now_str = datetime.now().strftime("%H:%M:%S")

                for d in disks:
                    if d.temperature_c > 0:
                        self.thermal_history[d.name].append({
                            "time": now_str,
                            "temp": d.temperature_c,
                            "serial": d.serial,
                            "pool": d.pool or "No Pool",
                        })

                await self._record_history(disks)

                # Persist updated telemetry to disk cache for future instant cold-boots
                if disks or pools:
                    StateCacheManager.save_telemetry(disks, pools)

            except Exception as e:
                logger.error(f"Error scraping telemetry: {e}")

            await asyncio.sleep(poll_interval_seconds)

    async def _record_history(self, disks: List[DiskTelemetry]) -> None:
        if self.config_mgr is None or self.history_store is None:
            return
        settings = self.config_mgr.config.system
        now = int(time.time())
        if settings.trend_collection_enabled:
            self.history_skipped = collect_samples(self._history_pending, disks, now)
        else:
            self.history_skipped = 0
        if not self._history_pending or time.monotonic() - self._history_last_flush < 60:
            return
        try:
            await asyncio.to_thread(
                self.history_store.write, list(self._history_pending.values()),
                int(settings.trend_hourly_retention_days), int(settings.trend_daily_retention_days), now,
            )
        except (OSError, sqlite3.Error, RuntimeError, TypeError, ValueError) as exc:
            self.history_error = str(exc)
            logger.error("Could not save drive history: %s", exc)
            if len(self._history_pending) > 50000:
                logger.error("Dropping unsaved drive history because the pending buffer is full.")
                self._history_pending.clear()
        else:
            self._history_pending.clear()
            self._history_last_flush = time.monotonic()
            self.history_error = ""

    def get_series_data(
        self,
        mode: str = "outliers",         # "outliers", "all", "envelope"
        pool_filter: str = "all",       # "all" or specific pool name
        top_n: int = 10,
        warn_temp: int = 45,
        crit_temp: int = 50,
    ) -> Dict[str, Any]:
        """
        Formats rolling telemetry history for Apache ECharts with dynamic filtering.
        Eliminates 500-drive spaghetti graphs by prioritizing active alarms and outlier curves.
        """
        if not self.thermal_history:
            return {"timestamps": [], "series": [], "stats": {}}

        # Collect sorted timestamps across all drives
        all_times: List[str] = []
        for dev, history in self.thermal_history.items():
            for pt in history:
                if pt["time"] not in all_times:
                    all_times.append(pt["time"])
        all_times = sorted(all_times)[-self.max_history_points:]

        if not all_times:
            return {"timestamps": [], "series": [], "stats": {}}

        # 1. Pool Filtering
        eligible_devs: Dict[str, Deque[Dict[str, Any]]] = {}
        for dev, history in self.thermal_history.items():
            if not history:
                continue
            latest_pt = history[-1]
            if pool_filter == "all" or latest_pt.get("pool") == pool_filter:
                eligible_devs[dev] = history

        # Calculate fleet statistics
        current_temps = [hist[-1]["temp"] for hist in eligible_devs.values() if hist]
        stats = {
            "count": len(current_temps),
            "peak": max(current_temps) if current_temps else 0,
            "min": min(current_temps) if current_temps else 0,
            "avg": round(sum(current_temps) / len(current_temps), 1) if current_temps else 0.0,
            "warning_count": sum(1 for t in current_temps if t >= warn_temp),
            "critical_count": sum(1 for t in current_temps if t >= crit_temp),
        }

        # 2. Mode-Based Series Selection
        selected_devs: List[str] = []
        if mode == "all":
            selected_devs = sorted(eligible_devs.keys())
        elif mode == "outliers":
            # Rank drives by latest temperature descending
            ranked = sorted(
                eligible_devs.keys(),
                key=lambda d: eligible_devs[d][-1]["temp"] if eligible_devs[d] else 0,
                reverse=True
            )
            # Pick top N hottest + any drive meeting/exceeding warning threshold
            for d in ranked:
                latest_t = eligible_devs[d][-1]["temp"]
                if latest_t >= warn_temp or len(selected_devs) < top_n:
                    selected_devs.append(d)
        elif mode == "envelope":
            # In envelope mode, we construct Min, Max, and Avg aggregate curves
            min_curve: List[Optional[int]] = []
            max_curve: List[Optional[int]] = []
            avg_curve: List[Optional[float]] = []

            for t in all_times:
                t_vals = [
                    hist_map[t]
                    for hist in eligible_devs.values()
                    if (hist_map := {pt["time"]: pt["temp"] for pt in hist}) and t in hist_map
                ]
                if t_vals:
                    min_curve.append(min(t_vals))
                    max_curve.append(max(t_vals))
                    avg_curve.append(round(sum(t_vals) / len(t_vals), 1))
                else:
                    min_curve.append(None)
                    max_curve.append(None)
                    avg_curve.append(None)

            series = [
                {
                    "name": "Fleet Max",
                    "type": "line",
                    "smooth": True,
                    "data": max_curve,
                    "lineStyle": {"width": 2, "color": "#f87171"},
                    "showSymbol": False,
                },
                {
                    "name": "Fleet Average",
                    "type": "line",
                    "smooth": True,
                    "data": avg_curve,
                    "lineStyle": {"width": 3, "type": "dashed", "color": "#38bdf8"},
                    "showSymbol": False,
                },
                {
                    "name": "Fleet Min",
                    "type": "line",
                    "smooth": True,
                    "data": min_curve,
                    "lineStyle": {"width": 2, "color": "#4ade80"},
                    "showSymbol": False,
                },
            ]
            # Overlay any individual drive exceeding warning threshold
            for dev, history in eligible_devs.items():
                if history and history[-1]["temp"] >= warn_temp:
                    time_map = {pt["time"]: pt["temp"] for pt in history}
                    temps = [time_map.get(t, None) for t in all_times]
                    series.append({
                        "name": f"/dev/{dev} (Hot)",
                        "type": "line",
                        "smooth": True,
                        "data": temps,
                        "lineStyle": {"width": 2, "color": "#ef4444"},
                        "showSymbol": False,
                    })

            return {"timestamps": all_times, "series": series, "stats": stats}

        # Format individual lines for selected drives
        series = []
        for dev in sorted(selected_devs):
            history = eligible_devs[dev]
            time_map = {pt["time"]: pt["temp"] for pt in history}
            temps = [time_map.get(t, None) for t in all_times]
            series.append({
                "name": f"/dev/{dev}",
                "type": "line",
                "smooth": True,
                "data": temps,
                "lineStyle": {"width": 2},
                "showSymbol": False,
            })

        return {
            "timestamps": all_times,
            "series": series,
            "stats": stats,
        }

    def get_heatmap_summary(self) -> List[Dict[str, Any]]:
        """
        Returns ranked instantaneous drive tiles for high-density matrix visualization.
        Enables 200–500 drive installations to spot cooling anomalies in a compact grid.
        """
        tiles: List[Dict[str, Any]] = []
        for d in self.latest_disks:
            temp = d.temperature_c
            if temp <= 0:
                color = "grey"
                status = "STANDBY"
            elif temp >= 50:
                color = "red"
                status = "CRITICAL"
            elif temp >= 45:
                color = "amber"
                status = "WARNING"
            elif temp >= 38:
                color = "blue"
                status = "NORMAL"
            else:
                color = "green"
                status = "OPTIMAL"

            tiles.append({
                "name": d.name,
                "serial": d.serial,
                "model": d.model,
                "pool": d.pool or "No Pool",
                "temp": temp,
                "color": color,
                "status": status,
            })

        # Sort hottest to coolest
        tiles.sort(key=lambda x: x["temp"], reverse=True)
        return tiles
