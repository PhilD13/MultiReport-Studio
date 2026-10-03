import asyncio
import logging
from datetime import datetime
from typing import Dict, List, Deque, Any
from collections import deque, defaultdict

from src.hal.base import StorageHardwareBackend, DiskTelemetry

logger = logging.getLogger("multireport.telemetry")


class TelemetryEngine:
    """Continuously polls drive thermals and health metrics into rolling ring buffers."""

    def __init__(self, hal: StorageHardwareBackend, max_history_points: int = 60):
        self.hal = hal
        self.max_history_points = max_history_points
        # History format: { dev_name: deque([{"time": "15:30:05", "temp": 38, "serial": "..."}, ...]) }
        self.thermal_history: Dict[str, Deque[Dict[str, Any]]] = defaultdict(lambda: deque(maxlen=max_history_points))
        self.latest_disks: List[DiskTelemetry] = []
        self._running: bool = False

    async def start(self, poll_interval_seconds: int = 3):
        """Starts the persistent background telemetry loop."""
        if self._running:
            return
        self._running = True
        logger.info(f"Thermal Telemetry Engine started (polling every {poll_interval_seconds}s).")

        while self._running:
            try:
                disks = await self.hal.get_disks()
                self.latest_disks = disks
                now_str = datetime.now().strftime("%H:%M:%S")

                for d in disks:
                    if d.temperature_c > 0:
                        self.thermal_history[d.name].append({
                            "time": now_str,
                            "temp": d.temperature_c,
                            "serial": d.serial
                        })
            except Exception as e:
                logger.error(f"Error scraping telemetry: {e}")

            await asyncio.sleep(poll_interval_seconds)

    def get_series_data(self) -> Dict[str, Any]:
        """Formats the rolling history for Apache ECharts."""
        if not self.thermal_history:
            return {"timestamps": [], "series": []}

        # Collect sorted timestamps across all drives
        all_times = []
        for dev, history in self.thermal_history.items():
            for pt in history:
                if pt["time"] not in all_times:
                    all_times.append(pt["time"])
        all_times = sorted(all_times)[-self.max_history_points:]

        series = []
        for dev, history in sorted(self.thermal_history.items()):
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
            "series": series
        }
