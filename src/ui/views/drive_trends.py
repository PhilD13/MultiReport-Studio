"""Long-term drive temperature and SMART charts."""

import asyncio
import json
import logging
import sqlite3
import time
from datetime import datetime, timezone

from nicegui import ui

from src.core.trends import chart_data, history_csv
from src.process.telemetry import TelemetryEngine

logger = logging.getLogger("multireport.ui.drive_trends")

METRIC_LABELS = {
    "temperature": "Temperature (°C)",
    "smart_status": "SMART status (1 = passed, 0 = failed)",
    "reallocated_sectors": "Reallocated sectors / grown defects",
    "current_pending_sectors": "Pending sectors",
    "offline_uncorrectable": "Uncorrectable errors",
    "udma_crc_errors": "Interface CRC errors",
    "media_errors": "NVMe media errors",
    "wear_level_remaining": "Wear remaining (%)",
    "power_on_hours": "Power-on hours",
}


def render_drive_trends_view(telemetry: TelemetryEngine) -> None:
    store = telemetry.history_store
    if store is None:
        ui.label("Drive history is unavailable.").classes("text-red-700")
        return

    state = {"drives": {}, "rows": [], "request": 0}
    with ui.column().classes("w-full gap-4"):
        with ui.card().classes("w-full p-5 bg-white border border-slate-300 gap-3"):
            ui.label("Long-Term Drive Trends").classes("text-xl font-bold text-slate-800")
            ui.label(
                "Local hourly and daily summaries in UTC. Gaps indicate missing readings; "
                "unsupported SMART metrics are not treated as zero."
            ).classes("text-xs text-slate-600")
            with ui.row().classes("w-full items-center gap-3 flex-wrap"):
                pool_select = ui.select(
                    options={"all": "All pools"}, value="all", label="Pool",
                    on_change=lambda _: filter_drives(),
                ).classes("w-44").props("dense outlined")
                drive_select = ui.select(
                    options={"": "No history yet"}, value="", label="Drive",
                    on_change=lambda _: update_chart(),
                ).classes("w-96").props("dense outlined")
                metric_select = ui.select(
                    options=METRIC_LABELS, value="temperature", label="Metric",
                    on_change=lambda _: update_chart(),
                ).classes("w-64").props("dense outlined")
                range_select = ui.select(
                    options={1: "24 hours", 7: "7 days", 30: "30 days", 365: "1 year"},
                    value=7, label="Range", on_change=lambda _: update_chart(),
                ).classes("w-36").props("dense outlined")
                ui.button("Refresh", icon="refresh", on_click=lambda: refresh_drives()).props("flat")

            status = ui.label("Loading drive history...").classes("text-sm text-slate-600")
            chart = ui.echart({
                "tooltip": {"trigger": "axis"},
                "legend": {"top": 0},
                "grid": {"left": "8%", "right": "5%", "bottom": "20%", "top": "15%"},
                "dataZoom": [{"type": "inside"}, {"type": "slider", "bottom": 10}],
                "xAxis": {"type": "category", "data": []},
                "yAxis": {"type": "value", "scale": True},
                "series": [],
            }).classes("w-full h-96")

            def filter_drives():
                drives = state["drives"]
                selected_pool = pool_select.value
                available = {
                    key: f"{d['model']} — {d['serial']} ({d['device']})"
                    for key, d in drives.items()
                    if selected_pool == "all" or (d["pool"] or "No Pool") == selected_pool
                }
                previous = drive_select.value
                drive_select.options = available or {"": "No history for this pool"}
                drive_select.value = previous if previous in available else next(iter(available), "")
                drive_select.update()
                asyncio.create_task(update_chart())

            async def refresh_drives():
                try:
                    drives = await asyncio.to_thread(store.drives)
                except (OSError, sqlite3.Error, RuntimeError) as exc:
                    logger.error("Could not load drive history: %s", exc)
                    state["request"] += 1
                    state["drives"] = {}
                    state["rows"] = []
                    chart.options["xAxis"]["data"] = []
                    chart.options["series"] = []
                    chart.update()
                    status.set_text(f"Could not load drive history: {exc}")
                    ui.notify(f"Could not load drive history: {exc}", type="negative")
                    return
                state["drives"] = {
                    json.dumps([d["serial"], d["model"]]): d for d in drives
                }
                pools = sorted({d["pool"] or "No Pool" for d in drives})
                previous = pool_select.value
                pool_select.options = {"all": "All pools", **{pool: pool for pool in pools}}
                pool_select.value = previous if previous in pool_select.options else "all"
                pool_select.update()
                filter_drives()

            async def update_chart():
                state["request"] += 1
                request = state["request"]
                drive = state["drives"].get(drive_select.value)
                if not drive:
                    state["rows"] = []
                    chart.options["xAxis"]["data"] = []
                    chart.options["series"] = []
                    chart.update()
                    if telemetry.history_error:
                        message = f"Drive history collection error: {telemetry.history_error}"
                    elif telemetry.config_mgr and not telemetry.config_mgr.config.system.trend_collection_enabled:
                        message = "Drive history collection is disabled."
                    else:
                        message = "No history yet. Collection starts with new telemetry readings."
                    if telemetry.history_skipped:
                        message += f" {telemetry.history_skipped} sleeping, virtual, or unidentified drive(s) excluded."
                    status.set_text(message)
                    return
                days = int(range_select.value)
                resolution = "day" if days == 365 else "hour"
                end = int(time.time())
                start = end - days * 86400
                step = 86400 if resolution == "day" else 3600
                metric = metric_select.value
                state["rows"] = []
                chart.options["xAxis"]["data"] = []
                chart.options["series"] = []
                chart.update()
                status.set_text("Loading drive history...")
                try:
                    rows = await asyncio.to_thread(
                        store.query, drive["serial"], drive["model"], resolution, start // step * step, end,
                    )
                    data = chart_data(rows, metric, resolution, start, end)
                except (OSError, sqlite3.Error, RuntimeError, TypeError, ValueError) as exc:
                    logger.error("Could not load drive trend: %s", exc)
                    if request == state["request"]:
                        state["rows"] = []
                        status.set_text(f"Could not load drive trend: {exc}")
                        ui.notify(f"Could not load drive trend: {exc}", type="negative")
                    return
                if request != state["request"]:
                    return
                state["rows"] = rows
                chart.options["xAxis"]["data"] = data["timestamps"]
                chart.options["series"] = data["series"]
                chart.options["yAxis"]["name"] = METRIC_LABELS[metric]
                chart.update()
                has_values = any(value is not None for series in data["series"] for value in series["data"])
                label = "hourly" if resolution == "hour" else "daily"
                message = f"{len(rows)} {label} summaries; timestamps in UTC." if has_values else "No readings for this metric and range."
                if telemetry.history_error:
                    message += f" Collection error: {telemetry.history_error}"
                elif telemetry.config_mgr and not telemetry.config_mgr.config.system.trend_collection_enabled:
                    message += " Collection is disabled."
                if telemetry.history_skipped:
                    message += f" {telemetry.history_skipped} sleeping, virtual, or unidentified drive(s) excluded."
                status.set_text(message)

            async def download_csv():
                if not state["rows"]:
                    ui.notify("No history to export for this selection.", type="warning")
                    return
                try:
                    data = await asyncio.to_thread(history_csv, state["rows"])
                except (OSError, TypeError, ValueError) as exc:
                    logger.error("Could not export drive history: %s", exc)
                    ui.notify(f"Could not export drive history: {exc}", type="negative")
                    return
                ui.download(data, filename="drive_history.csv")

            async def download_backup():
                try:
                    data = await asyncio.to_thread(store.backup)
                except (OSError, sqlite3.Error, RuntimeError) as exc:
                    logger.error("Could not back up drive history: %s", exc)
                    ui.notify(f"Could not back up drive history: {exc}", type="negative")
                    return
                timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                ui.download(data, filename=f"drive_history_{timestamp}_utc.sqlite3")

            with ui.row().classes("items-center gap-2"):
                ui.button("Export CSV", icon="download", on_click=download_csv).props("outline color=primary")
                ui.button("Download History Backup", icon="backup", on_click=download_backup).props("outline color=primary")

            ui.timer(0.1, refresh_drives, once=True)
