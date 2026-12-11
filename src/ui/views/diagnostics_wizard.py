"""
src/ui/views/diagnostics_wizard.py
Disk diagnostics, thermal telemetry charts, protocol-aware failure triage matrix,
full-featured surface testing suite (LBA slamming, badblocks, SMART, NVMe self-test),
one-click in-browser raw SMART exports (JSON and Text formats),
serial-number-locked destructive safety verification, and universal OpenZFS pool maintenance.
Features multi-mode outlier filtering, encapsulated tooltip pills, fullscreen dialog,
density heatmap, dedicated safeguards for RAM/virtual disks, and a live in-place terminal progress line.
"""

import os
import re
import shutil
import asyncio
import logging
from typing import Optional, List, Dict, Any, Tuple
from nicegui import ui

from src.config.manager import ConfigManager
from src.process.telemetry import TelemetryEngine
from src.process.supervisor import supervisor, TaskState
from src.process.test_runner import DeviceSafetyChecker, CommandBuilder
from src.utils.system_dump import SystemDumpGenerator
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry
from src.core.chassis.locator import ChassisLocator, normalize_serial, serials_match
from src.core.chassis.actuator import HardwareActuator

logger = logging.getLogger("multireport.ui.diagnostics")


def render_diagnostics_view(config_mgr: ConfigManager, hal: StorageHardwareBackend, telemetry: TelemetryEngine):
    config = config_mgr.config
    g_hdd = config.global_drive_settings.hdd

    test_state = {
        "selected_disk": None,
        "is_safe_destructive": False,
        "safety_badge": "ANALYZING...",
        "safety_color": "slate",
        "mode": "Focused LBA Slamming (Force Sector Remap)",
        "lba_start": 0,
        "lba_count": 64,
        "lba_loops": 10,
        "badblocks_passes": 1,
        "smart_test_type": "short",
        "nvme_test_type": "short",
    }

    thermal_view_state = {
        "mode": "outliers",         # "outliers", "all", "envelope"
        "pool": "all",              # "all" or specific pool name
        "is_expanded": False,       # False = h-96, True = h-[560px]
        "show_heatmap": True,       # Toggle thermal density heatmap
    }

    active_blink_dev = {"name": None, "countdown": 0, "mode": "oob_ses"}
    matrix_filter = {"show_all": False}
    zpool_expanded_views: Dict[str, bool] = {}

    with ui.column().classes("w-full gap-4"):

        # Header Control Bar
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("monitor_heart", size="1.8rem").classes("text-slate-800")
                    ui.label("Disk Diagnostics, Thermals & ZFS Wizard").classes("text-xl font-bold text-slate-800")

                with ui.row().classes("items-center gap-3"):
                    ui.badge("Live Telemetry Active", color="green-8").props("text-color=white")
                    ui.button(
                        "Refresh Metrics",
                        icon="refresh",
                        on_click=lambda: (render_matrix.refresh(), update_chart(), render_zfs_wizard.refresh())
                    ).props("dense flat")

        # =========================================================
        # SECTION 1: REAL-TIME THERMAL TELEMETRY & DENSITY MATRIX
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-2 flex-wrap gap-2"):
                with ui.column().classes("gap-0"):
                    ui.label("Real-Time Drive Thermals (°C)").classes("font-bold text-base text-slate-800")
                    ui.label("Continuous hardware polling with warning (45°C) and critical (50°C) threshold bands").classes("text-xs text-slate-500")

                stats_label = ui.label("Gathering thermal metrics...").classes("text-xs font-semibold text-slate-600 bg-slate-100 px-3 py-1 rounded border")

            # Scope & Canvas Control Toolbar
            with ui.row().classes("w-full items-center justify-between p-2 bg-slate-50 rounded border border-slate-200 flex-wrap gap-2 mb-2"):
                with ui.row().classes("items-center gap-2 flex-wrap"):
                    ui.label("Scope:").classes("text-xs font-bold text-slate-700")

                    mode_select = ui.select(
                        options={
                            "outliers": "🔥 Top Outliers & Alarms (Recommended)",
                            "all": "📈 All Monitored Drives",
                            "envelope": "📊 Fleet Envelope (Min/Avg/Max)",
                        },
                        value=thermal_view_state["mode"],
                        on_change=lambda e: (thermal_view_state.update(mode=e.value), update_chart())
                    ).classes("w-72").props("dense outlined text-xs bg-white")

                    pool_select = ui.select(
                        options={"all": "All Storage Pools"},
                        value=thermal_view_state["pool"],
                        on_change=lambda e: (thermal_view_state.update(pool=e.value), update_chart())
                    ).classes("w-44").props("dense outlined text-xs bg-white")

                    ui.checkbox(
                        "Show Density Heatmap",
                        value=thermal_view_state["show_heatmap"],
                        on_change=lambda e: (thermal_view_state.update(show_heatmap=e.value), heatmap_container.set_visibility(e.value))
                    ).props("dense text-xs")

                with ui.row().classes("items-center gap-1.5"):
                    def toggle_height():
                        is_exp = not thermal_view_state["is_expanded"]
                        thermal_view_state["is_expanded"] = is_exp
                        chart_classes = "w-full h-[560px] transition-all" if is_exp else "w-full h-96 transition-all"
                        chart.classes(replace=chart_classes)
                        btn_expand.props(f"color={'primary' if is_exp else 'slate'}")

                    btn_expand = ui.button(icon="height", on_click=toggle_height).props("dense flat text-xs color=slate").tooltip("Toggle compact (384px) vs expanded (560px) canvas height")

                    def open_fullscreen():
                        fullscreen_chart_dialog.open()
                        ui.timer(0.1, update_modal_chart, once=True)

                    ui.button(icon="fullscreen", on_click=open_fullscreen).props("dense flat text-xs color=primary").tooltip("Open high-resolution fullscreen thermal dialog")

            # Main Line Chart Canvas with Encapsulated Pill Cards Tooltip Formatter
            chart = ui.echart({
                "tooltip": {
                    "trigger": "axis",
                    "axisPointer": {"type": "cross"},
                    "confine": True,
                    ":formatter": """
                        (params) => {
                            if (!params || !params.length) return '';
                            let time = params[0].axisValueLabel || params[0].name || '';
                            let sorted = params.slice().sort((a, b) => {
                                let va = (a.value !== null && a.value !== undefined) ? a.value : -1;
                                let vb = (b.value !== null && b.value !== undefined) ? b.value : -1;
                                return vb - va;
                            });
                            let cols = sorted.length > 18 ? 3 : (sorted.length > 8 ? 2 : 1);
                            let colWidth = sorted.length > 18 ? '138px' : (sorted.length > 8 ? '150px' : '170px');
                            let html = '<div style="font-weight:bold;margin-bottom:6px;border-bottom:1px solid rgba(255,255,255,0.25);padding-bottom:3px;display:flex;justify-content:space-between;align-items:center;">'
                                     + '<span>Time: ' + time + '</span>'
                                     + '<span style="color:#38bdf8;margin-left:12px;font-size:10px;">' + sorted.length + ' Series</span></div>';
                            html += '<div style="display:grid;grid-template-columns:repeat(' + cols + ', ' + colWidth + ');gap:4px 8px;font-size:11px;font-family:monospace;">';
                            for (let p of sorted) {
                                let valStr = (p.value !== null && p.value !== undefined) ? p.value + '°C' : '—';
                                let dotColor = p.color || '#38bdf8';
                                let valColor = (p.value >= 50) ? '#f87171' : ((p.value >= 45) ? '#fbbf24' : '#e2e8f0');
                                let pillBorder = (p.value >= 50) ? 'rgba(239, 68, 68, 0.45)' : ((p.value >= 45) ? 'rgba(245, 158, 11, 0.45)' : 'rgba(255, 255, 255, 0.12)');
                                let pillBg = (p.value >= 50) ? 'rgba(239, 68, 68, 0.15)' : ((p.value >= 45) ? 'rgba(245, 158, 11, 0.12)' : 'rgba(255, 255, 255, 0.05)');
                                html += '<div style="display:flex;justify-content:space-between;align-items:center;background:' + pillBg + ';border:1px solid ' + pillBorder + ';border-radius:4px;padding:2px 6px;">';
                                html += '<span style="display:inline-flex;align-items:center;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:85px;">'
                                     + '<span style="display:inline-block;width:7px;height:7px;border-radius:50%;background:' + dotColor + ';margin-right:5px;flex-shrink:0;"></span>'
                                     + p.seriesName + '</span>';
                                html += '<span style="font-weight:bold;color:' + valColor + ';margin-left:4px;">' + valStr + '</span>';
                                html += '</div>';
                            }
                            html += '</div>';
                            return html;
                        }
                    """,
                    "extraCssText": "box-shadow: 0 4px 18px rgba(0,0,0,0.3); border-radius: 8px; font-size: 11px; padding: 10px 14px; background: rgba(15, 23, 42, 0.95); border: 1px solid #334155; z-index: 1000;",
                },
                "legend": {"bottom": 0, "type": "scroll", "textStyle": {"fontSize": 11}},
                "grid": {"left": "3%", "right": "4%", "bottom": "14%", "top": "10%", "containLabel": True},
                "xAxis": {"type": "category", "boundaryGap": False, "data": [], "axisLabel": {"fontSize": 10}},
                "yAxis": {"type": "value", "min": 20, "max": 65, "axisLabel": {"formatter": "{value} °C", "fontSize": 10}},
                "series": []
            }).classes("w-full h-96")

            # Thermal Density Heatmap Matrix (Scalable for 26, 60, or 200+ Drives)
            heatmap_container = ui.column().classes("w-full mt-3")

            @ui.refreshable
            def render_heatmap_grid():
                heatmap_container.clear()
                tiles = telemetry.get_heatmap_summary()
                if not tiles or not thermal_view_state["show_heatmap"]:
                    return

                with heatmap_container:
                    with ui.row().classes("items-center justify-between w-full border-t pt-2 mb-1"):
                        with ui.row().classes("items-center gap-1.5"):
                            ui.icon("grid_view", size="1.2rem").classes("text-slate-700")
                            ui.label("Fleet Thermal Density Matrix").classes("font-bold text-xs text-slate-800")
                        ui.label(f"{len(tiles)} Total Disks Monitored (Click any tile to inspect)").classes("text-[10px] text-slate-500")

                    with ui.row().classes("w-full gap-2 flex-wrap items-center"):
                        for t in tiles:
                            color_cls = {
                                "green": "bg-green-50 border-green-300 text-green-950",
                                "blue": "bg-blue-50 border-blue-300 text-blue-950",
                                "amber": "bg-amber-50 border-amber-400 text-amber-950 font-bold",
                                "red": "bg-red-50 border-red-500 text-red-950 font-bold",
                                "grey": "bg-slate-100 border-slate-300 text-slate-400 italic",
                            }.get(t["color"], "bg-slate-50 border-slate-200")

                            def on_tile_click(dev_name=t["name"]):
                                target_path = f"/dev/{dev_name}"
                                if target_path in disk_select.options:
                                    disk_select.value = target_path
                                    asyncio.create_task(on_disk_select(target_path))
                                    ui.notify(f"Selected /dev/{dev_name} for diagnostics", type="info")

                            with ui.card().classes(
                                f"p-2 border {color_cls} rounded shadow-2xs cursor-pointer hover:border-blue-600 transition-all min-w-[105px] flex-1 max-w-[130px]"
                            ).on("click", lambda _, name=t["name"]: on_tile_click(name)).tooltip(
                                f"/dev/{t['name']} ({t['model']})\nSerial: {t['serial']}\nPool: {t['pool']}\nStatus: {t['status']}"
                            ):
                                with ui.row().classes("justify-between items-center w-full"):
                                    ui.label(t["name"]).classes("font-mono font-bold text-xs")
                                    temp_str = f"{t['temp']}°C" if t['temp'] > 0 else "—"
                                    ui.label(temp_str).classes("font-bold text-xs")

            render_heatmap_grid()

            # Dedicated Fullscreen Modal Dialog
            with ui.dialog() as fullscreen_chart_dialog, ui.card().classes("w-[96vw] max-w-[1440px] h-[86vh] p-4 gap-2"):
                with ui.row().classes("justify-between items-center w-full border-b pb-2"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("show_chart", size="1.6rem").classes("text-blue-700")
                        ui.label("Real-Time Fleet Thermal Telemetry (High Resolution)").classes("text-base font-bold text-slate-800")
                    ui.button(icon="close", on_click=fullscreen_chart_dialog.close).props("flat dense round")

                modal_chart = ui.echart({
                    "tooltip": chart.options["tooltip"],
                    "legend": {"bottom": 0, "type": "scroll", "textStyle": {"fontSize": 11}},
                    "grid": {"left": "2%", "right": "3%", "bottom": "10%", "top": "6%", "containLabel": True},
                    "xAxis": {"type": "category", "boundaryGap": False, "data": [], "axisLabel": {"fontSize": 11}},
                    "yAxis": {"type": "value", "min": 20, "max": 65, "axisLabel": {"formatter": "{value} °C", "fontSize": 11}},
                    "series": []
                }).classes("w-full flex-1 min-h-[500px]")

            def update_modal_chart():
                if fullscreen_chart_dialog.value:
                    modal_chart.options["xAxis"]["data"] = chart.options["xAxis"]["data"]
                    modal_chart.options["series"] = chart.options["series"]
                    modal_chart.update()

            def update_chart():
                warn_t = g_hdd.temp_warn
                crit_t = g_hdd.temp_crit

                chart_data = telemetry.get_series_data(
                    mode=thermal_view_state["mode"],
                    pool_filter=thermal_view_state["pool"],
                    top_n=10,
                    warn_temp=warn_t,
                    crit_temp=crit_t,
                )

                if not chart_data["timestamps"]:
                    return

                # Update pool options dynamically
                disks = telemetry.latest_disks
                if disks:
                    detected_pools = sorted({d.pool for d in disks if d.pool and d.pool not in ("No Pool", "unassigned")})
                    new_pool_opts = {"all": "All Storage Pools"}
                    for p in detected_pools:
                        new_pool_opts[p] = f"Pool: {p}"
                    if pool_select.options != new_pool_opts:
                        pool_select.options = new_pool_opts
                        pool_select.update()

                st = chart_data.get("stats", {})
                if st:
                    stats_label.set_text(
                        f"Peak: {st.get('peak', 0)}°C | Avg: {st.get('avg', 0.0)}°C | Min: {st.get('min', 0)}°C "
                        f"({st.get('count', 0)} Monitored • {st.get('warning_count', 0)} Warn • {st.get('critical_count', 0)} Crit)"
                    )

                series = chart_data["series"]
                if series:
                    series[0]["markLine"] = {
                        "silent": True,
                        "data": [
                            {"yAxis": warn_t, "name": "Warn", "lineStyle": {"color": "#f59e0b", "type": "dashed"}},
                            {"yAxis": crit_t, "name": "Crit", "lineStyle": {"color": "#ef4444", "type": "solid"}}
                        ]
                    }

                chart.options["xAxis"]["data"] = chart_data["timestamps"]
                chart.options["series"] = series
                chart.update()

                update_modal_chart()

                if thermal_view_state["show_heatmap"]:
                    render_heatmap_grid.refresh()

            ui.timer(3.0, update_chart)

        # =========================================================
        # SECTION 2: SMART HEALTH URGENT FAILURE MATRIX
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-3 flex-wrap gap-2"):
                with ui.column():
                    ui.label("SMART Health Urgent Failure Matrix").classes("font-bold text-base text-slate-800")
                    ui.label("Failure triage prioritizing hardware defects, timeouts, and identify beacons").classes("text-xs text-slate-500")

                with ui.row().classes("items-center gap-4"):
                    def on_toggle_filter(val):
                        matrix_filter["show_all"] = val
                        render_matrix.refresh()

                    ui.checkbox(
                        "Show all drives",
                        value=matrix_filter["show_all"],
                        on_change=lambda e: on_toggle_filter(e.value)
                    ).props("dense text-xs").tooltip("Toggle to view all healthy drives or only suspect drives")

            matrix_container = ui.column().classes("w-full")

            @ui.refreshable
            def render_matrix():
                matrix_container.clear()
                disks = telemetry.latest_disks

                with matrix_container:
                    if not disks:
                        ui.label("Polling disk hardware metrics...").classes("text-sm text-slate-500 italic p-3")
                        return

                    # Filter suspect drives with RAM and Virtual device discrimination
                    suspect_drives: List[Tuple[DiskTelemetry, str, str, int, int, int, bool]] = []
                    healthy_count = 0

                    for d in disks:
                        sn_clean = normalize_serial(d.serial)
                        override_obj = config.custom_drives.get(sn_clean)

                        realloc_offset = getattr(override_obj, "reallocated_sectors_offset", 0) if override_obj else 0
                        pending_offset = getattr(override_obj, "pending_sectors_offset", 0) if override_obj else 0
                        unc_offset = getattr(override_obj, "offline_unc_offset", 0) if override_obj else 0
                        udma_offset = getattr(override_obj, "udma_crc_offset", 0) if override_obj else 0
                        to_offset = getattr(override_obj, "command_timeouts_offset", 0) if override_obj else 0

                        net_realloc = max(0, d.reallocated_sectors - realloc_offset)
                        net_pending = max(0, d.current_pending_sectors - pending_offset)
                        net_unc = max(0, d.offline_uncorrectable - unc_offset)
                        net_udma = max(0, d.udma_crc_errors - udma_offset)
                        net_to = max(0, getattr(d, "command_timeouts", 0) - to_offset)

                        is_ack_realloc = (d.reallocated_sectors > 0 and net_realloc == 0)
                        is_ack_pending = (d.current_pending_sectors > 0 and net_pending == 0)
                        is_ack_unc = (d.offline_uncorrectable > 0 and net_unc == 0)
                        is_ack_udma = (d.udma_crc_errors > 0 and net_udma == 0)
                        is_ack_to = (getattr(d, "command_timeouts", 0) > 0 and net_to == 0)
                        is_ack_any = is_ack_realloc or is_ack_pending or is_ack_unc or is_ack_udma or is_ack_to

                        warn_to = getattr(g_hdd, "cmd_timeout_warn", 5) or 1
                        crit_to = getattr(g_hdd, "cmd_timeout_crit", 10) or 10
                        warn_udma = getattr(g_hdd, "udma_crc_warn", 1) or 1
                        crit_udma = getattr(g_hdd, "udma_crc_crit", 10) or 10

                        is_virtual_or_ram = d.drive_type in ("RAM", "VIRTUAL")

                        has_unack_critical = (
                            not is_virtual_or_ram and (
                                net_realloc > 0
                                or net_pending > 0
                                or net_unc > 0
                                or net_udma >= crit_udma
                                or net_to >= crit_to
                                or (d.media_errors or 0) > 0
                                or d.smart_status not in ("PASSED", "VALID", "VALID (VIRTUAL)")
                            )
                        )
                        has_warning = (
                            not is_virtual_or_ram and not has_unack_critical
                            and (net_udma >= warn_udma or net_to >= warn_to or d.temperature_c >= g_hdd.temp_warn)
                        )

                        if is_virtual_or_ram:
                            status_label = "RAM DISK" if d.drive_type == "RAM" else "VIRTUAL"
                            status_color = "slate" if d.drive_type == "RAM" else "blue-8"
                            healthy_count += 1
                        elif has_unack_critical:
                            status_label, status_color = "FAILING", "negative"
                        elif has_warning:
                            status_label, status_color = "ATTENTION", "warning"
                        elif is_ack_any:
                            status_label, status_color = "BASELINE", "warning"
                        else:
                            status_label, status_color = "HEALTHY", "positive"
                            healthy_count += 1

                        # In filtered view (show_all=False), only include true hardware faults/warnings
                        if matrix_filter["show_all"] or status_label not in ("HEALTHY", "RAM DISK", "VIRTUAL"):
                            suspect_drives.append((d, status_label, status_color, net_realloc, realloc_offset, is_ack_realloc, is_virtual_or_ram))

                    if not suspect_drives and not matrix_filter["show_all"]:
                        with ui.card().classes("w-full p-6 bg-green-50 border border-green-200 text-center"):
                            with ui.row().classes("justify-center items-center gap-3 w-full text-green-900"):
                                ui.icon("check_circle", size="2rem").classes("text-green-600")
                                with ui.column().classes("gap-0 text-left"):
                                    ui.label("All Monitored Drives Healthy").classes("font-bold text-sm")
                                    ui.label(f"Zero defects, pending sectors, or alarms across all {len(disks)} drives.").classes("text-xs text-green-700")
                        return

                    # Table Header
                    with ui.row().classes("w-full items-center justify-between bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                        ui.label("Device").classes("w-16")
                        ui.label("Serial").classes("w-32")
                        ui.label("Model").classes("flex-1 min-w-[140px]")
                        ui.label("Proto").classes("w-14 text-center")
                        ui.label("Temp").classes("w-14 text-center")
                        ui.label("Realloc (05)").classes("w-24 text-center")
                        ui.label("Pending (197)").classes("w-20 text-center")
                        ui.label("UDMA (199)").classes("w-20 text-center")
                        ui.label("TLER / Recovery").classes("w-32 text-center")
                        ui.label("Status").classes("w-24 text-center")
                        ui.label("Identify").classes("w-14 text-center")

                    for (d, status_label, status_color, net_realloc, realloc_offset, is_ack_realloc, is_virtual_or_ram) in suspect_drives:
                        is_sas = getattr(d, "interface_type", "") == "SAS"

                        with ui.row().classes("w-full items-center justify-between py-1.5 px-2 border-b border-slate-100 text-xs hover:bg-slate-50 transition-colors"):
                            ui.label(f"/dev/{d.name}").classes("w-16 font-bold text-slate-800 font-mono")
                            ui.label(d.serial).classes("w-32 font-mono text-slate-600 truncate")
                            ui.label(d.model).classes("flex-1 min-w-[140px] text-slate-700 truncate")
                            proto_color = "indigo-9" if is_sas else ("blue-9" if is_virtual_or_ram else "slate")
                            ui.badge(d.interface_type, color=proto_color).classes("w-14 text-center").props("text-color=white text-[9px]")

                            if is_virtual_or_ram:
                                ui.label("—").classes("w-14 text-center text-slate-400 italic")
                                ui.label("—").classes("w-24 text-center text-slate-400 italic")
                                ui.label("—").classes("w-20 text-center text-slate-400 italic")
                                ui.label("—").classes("w-20 text-center text-slate-400 italic")
                                ui.label("—").classes("w-32 text-center text-slate-400 italic")
                            else:
                                temp_color = "text-red-600 font-bold" if d.temperature_c >= g_hdd.temp_crit else ("text-amber-600 font-semibold" if d.temperature_c >= g_hdd.temp_warn else "text-slate-700")
                                ui.label(f"{d.temperature_c}°C").classes(f"w-14 text-center {temp_color}")

                                if is_ack_realloc:
                                    realloc_str, realloc_style = f"{d.reallocated_sectors} [Ack]", "text-amber-600 font-bold"
                                elif net_realloc > 0:
                                    realloc_str, realloc_style = f"{d.reallocated_sectors} (+{net_realloc})" if realloc_offset > 0 else str(d.reallocated_sectors), "text-red-600 font-bold"
                                else:
                                    realloc_str, realloc_style = "0", "text-slate-500"
                                ui.label(realloc_str).classes(f"w-24 text-center {realloc_style}")

                                if is_sas:
                                    ui.label("—").classes("w-20 text-center text-slate-400 italic")
                                else:
                                    pending_color = "text-red-600 font-bold" if d.current_pending_sectors > 0 else "text-slate-500"
                                    ui.label(str(d.current_pending_sectors)).classes(f"w-20 text-center {pending_color}")

                                if is_sas:
                                    ui.label("—").classes("w-20 text-center text-slate-400 italic")
                                else:
                                    udma_color = "text-amber-600 font-semibold" if d.udma_crc_errors > 0 else "text-slate-500"
                                    ui.label(str(d.udma_crc_errors)).classes(f"w-20 text-center {udma_color}")

                                tler_disp = getattr(d, "tler_status", "N/A")
                                tler_col = "text-green-700 font-semibold" if "ACTIVE" in tler_disp or "SAS" in tler_disp else ("text-amber-600 font-bold" if "DISABLED" in tler_disp else "text-slate-400")
                                ui.label(tler_disp).classes(f"w-32 text-center font-mono text-[10px] truncate {tler_col}")

                            with ui.row().classes("w-24 justify-center"):
                                ui.badge(status_label, color=status_color).props("text-color=white text-[10px]")

                            # Locate LED & Activity Strobe Actions (Disabled for RAM & Virtual Disks)
                            illum_mode = getattr(d, "illumination_mode", "oob_ses" if getattr(d, "has_led", False) else "none")

                            with ui.row().classes("w-14 justify-center"):
                                if is_virtual_or_ram or illum_mode == "none":
                                    ui.label("—").classes("text-slate-300 italic text-center w-full").tooltip("Virtual storage / RAM disk (No physical LED)")
                                elif illum_mode == "oob_ses":
                                    def blink_matrix_ses(disk_name=d.name):
                                        is_active = (active_blink_dev["name"] == disk_name and active_blink_dev["mode"] == "oob_ses")
                                        active_blink_dev["name"] = None if is_active else disk_name
                                        active_blink_dev["countdown"] = 0 if is_active else 60
                                        active_blink_dev["mode"] = "oob_ses"
                                        ok, msg = ChassisLocator.set_slot_led("", 0, not is_active, disk_name)
                                        ui.notify(f"{'Stopped' if is_active else 'Started'} locate beacon for /dev/{disk_name}", type="info" if not is_active else "positive")

                                    is_blinking = (active_blink_dev["name"] == d.name and active_blink_dev["mode"] == "oob_ses")
                                    btn_color = "amber-9" if is_blinking else "slate"
                                    ui.button(icon="lightbulb", on_click=lambda _, name=d.name: blink_matrix_ses(name)).props(
                                        f"dense flat round text-xs color={btn_color}"
                                    ).tooltip("Blink physical drive locate beacon (60s)")

                                elif illum_mode == "inband_pin11":
                                    def strobe_matrix_pin11(disk_name=d.name):
                                        is_active = (active_blink_dev["name"] == disk_name and active_blink_dev["mode"] == "inband_pin11")
                                        active_blink_dev["name"] = None if is_active else disk_name
                                        active_blink_dev["countdown"] = 0 if is_active else 30
                                        active_blink_dev["mode"] = "inband_pin11"
                                        ok, msg = HardwareActuator.pulse_pin11_heartbeat(disk_name, not is_active, 30)
                                        ui.notify(f"{'Stopped' if is_active else 'Started'} Pin 11 pulse on /dev/{disk_name}", type="info" if not is_active else "positive")

                                    is_strobing = (active_blink_dev["name"] == d.name and active_blink_dev["mode"] == "inband_pin11")
                                    btn_color = "amber-9" if is_strobing else "teal-7"
                                    ui.button(icon="flash_on", on_click=lambda _, name=d.name: strobe_matrix_pin11(name)).props(
                                        f"dense flat round text-xs color={btn_color}"
                                    ).tooltip("Strobe Pin 11 activity heartbeat pulse (30s)")

            render_matrix()
            ui.timer(5.0, render_matrix.refresh)

            def tick_matrix_timer():
                if active_blink_dev["name"] and active_blink_dev["countdown"] > 0:
                    active_blink_dev["countdown"] -= 1
                    if active_blink_dev["countdown"] <= 0:
                        dev = active_blink_dev["name"]
                        if active_blink_dev["mode"] == "inband_pin11":
                            HardwareActuator.pulse_pin11_heartbeat(dev, False)
                        else:
                            ChassisLocator.set_slot_led("", 0, False, dev)
                        active_blink_dev["name"] = None

            ui.timer(1.0, tick_matrix_timer)

        # =========================================================
        # SECTION 3: TESTING ENGINE & HARDWARE SURFACE SWEEPS
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-3"):
                with ui.column():
                    ui.label("Drive Surface Sweeps, LBA Slamming & Burn-In").classes("font-bold text-base text-slate-800")
                    ui.label("Execute hardware remapping or burn-in with multi-tier ZFS partition protection").classes("text-xs text-slate-500")

                safety_badge_ui = ui.badge("ANALYZING...", color="slate").props("text-sm text-color=white")

            with ui.row().classes("w-full gap-6 items-start flex-wrap lg:flex-nowrap"):

                # Column 1: Target Drive Selection & Export Actions
                with ui.card().classes("w-full lg:w-96 p-4 bg-slate-50 border border-slate-200 gap-3"):
                    ui.label("1. Select Target Block Device").classes("font-bold text-sm text-slate-800")

                    async def on_disk_select(dev_path):
                        if not dev_path:
                            return
                        disks = telemetry.latest_disks or await hal.get_disks()
                        target = next((d for d in disks if d.device_path == dev_path), None)
                        test_state["selected_disk"] = target
                        if target:
                            is_safe, badge_text, badge_color = await DeviceSafetyChecker.analyze_device(target)
                            test_state["is_safe_destructive"] = is_safe
                            test_state["safety_badge"] = badge_text
                            test_state["safety_color"] = badge_color
                            safety_badge_ui.set_text(badge_text)
                            safety_badge_ui.props(f"color={badge_color}")
                            render_methodology_selector.refresh()

                    disk_select = ui.select(
                        options={},
                        value=None,
                        label="Target Drive",
                        on_change=lambda e: on_disk_select(e.value) if e.value else None
                    ).classes("w-full").props("outlined dense")

                    # One-Click In-Browser Raw SMART Export Buttons (Safeguarded for Virtual/RAM Disks)
                    with ui.row().classes("w-full gap-2 items-center"):
                        async def download_smart_json():
                            d = test_state["selected_disk"]
                            if not d:
                                ui.notify("Please select a target drive first.", type="warning")
                                return
                            if d.drive_type in ("RAM", "VIRTUAL"):
                                ui.notify("S.M.A.R.T. telemetry is not applicable to virtual/RAM disks.", type="info")
                                return
                            btn_export_json.props("loading")
                            if hasattr(hal, "export_raw_smart"):
                                ok, msg, payload = await hal.export_raw_smart(d.device_path, "json")
                            else:
                                ok, msg, payload = False, "Export not supported on this backend", b""
                            btn_export_json.props(remove="loading")
                            if ok and payload:
                                ui.download(payload, filename=f"smartctl_{d.name}_{d.serial}.json")
                                ui.notify(f"Downloaded raw SMART JSON for /dev/{d.name} ({d.serial})!", type="positive")
                            else:
                                ui.notify(f"Export failed: {msg}", type="negative")

                        async def download_smart_text():
                            d = test_state["selected_disk"]
                            if not d:
                                ui.notify("Please select a target drive first.", type="warning")
                                return
                            if d.drive_type in ("RAM", "VIRTUAL"):
                                ui.notify("S.M.A.R.T. telemetry is not applicable to virtual/RAM disks.", type="info")
                                return
                            btn_export_txt.props("loading")
                            if hasattr(hal, "export_raw_smart"):
                                ok, msg, payload = await hal.export_raw_smart(d.device_path, "text")
                            else:
                                ok, msg, payload = False, "Export not supported on this backend", b""
                            btn_export_txt.props(remove="loading")
                            if ok and payload:
                                ui.download(payload, filename=f"smartctl_{d.name}_{d.serial}.txt")
                                ui.notify(f"Downloaded human-readable SMART text for /dev/{d.name} ({d.serial})!", type="positive")
                            else:
                                ui.notify(f"Export failed: {msg}", type="negative")

                        btn_export_json = ui.button(
                            "Export SMART (.json)",
                            icon="download",
                            on_click=download_smart_json
                        ).props("dense flat color=indigo text-xs").tooltip("Downloads raw smartctl -x --json machine-readable telemetry")

                        btn_export_txt = ui.button(
                            "Export SMART (.txt)",
                            icon="description",
                            on_click=download_smart_text
                        ).props("dense flat color=teal text-xs").tooltip("Downloads full smartctl -x human-readable text diagnostics")

                    async def refresh_disk_options():
                        disks = telemetry.latest_disks or await hal.get_disks()
                        if disks:
                            opts = {d.device_path: f"{d.name} ({d.model} - {d.serial})" for d in disks}
                            disk_select.options = opts
                            if not disk_select.value or disk_select.value not in opts:
                                first_dev = list(opts.keys())[0]
                                disk_select.value = first_dev
                                await on_disk_select(first_dev)
                            disk_select.update()

                    ui.timer(0.2, refresh_disk_options, once=True)
                    ui.timer(5.0, refresh_disk_options)

                    ui.separator()
                    ui.label("Hardware Safety Verification").classes("text-xs font-bold text-slate-700")
                    ui.label("Multi-tier check auditing GPT PartUUIDs, ZFS pool allocations, OS mountpoints, and virtual storage.").classes("text-[11px] text-slate-500 leading-tight")

                # Column 2: Test Methodology Parameters
                with ui.card().classes("flex-1 p-4 bg-slate-50 border border-slate-200 gap-3"):
                    ui.label("2. Select Test Methodology").classes("font-bold text-sm text-slate-800")

                    methodology_container = ui.column().classes("w-full gap-2")

                    @ui.refreshable
                    def render_methodology_selector():
                        methodology_container.clear()
                        target: Optional[DiskTelemetry] = test_state["selected_disk"]
                        is_ram = target and target.drive_type == "RAM"
                        is_virtual = target and target.drive_type == "VIRTUAL"
                        is_flash = target and (target.drive_type in ("SSD", "NVME") or "DOM" in target.model.upper())
                        is_nvme = target and target.drive_type == "NVME"

                        # Methodology list adapts to storage media
                        if is_ram:
                            options = ["RAM Disk: Diagnostics Not Applicable"]
                        elif is_virtual:
                            options = ["Non-Destructive Surface Sweep (badblocks -sv)", "Virtual Disk: S.M.A.R.T. Not Supported"]
                        elif is_flash:
                            options = ["SMART Self-Test (smartctl)"]
                            if is_nvme:
                                options.append("NVMe Device Self-Test (nvme-cli)")
                        else:
                            options = [
                                "Focused LBA Slamming (Force Sector Remap)",
                                "Non-Destructive Surface Sweep (badblocks -sv)",
                                "SMART Self-Test (smartctl)",
                                "Destructive Multi-Pass Burn-In (badblocks -wsv)",
                            ]

                        if test_state["mode"] not in options:
                            test_state["mode"] = options[0]

                        with methodology_container:
                            mode_select = ui.select(
                                options=options,
                                value=test_state["mode"],
                                label="Diagnostic Method",
                                on_change=lambda e: (test_state.update(mode=e.value), render_params.refresh())
                            ).classes("w-full").props("outlined dense")

                            params_container = ui.column().classes("w-full mt-2")

                            @ui.refreshable
                            def render_params():
                                params_container.clear()
                                mode = test_state["mode"]

                                with params_container:
                                    # RAM DISK GUARD
                                    if "RAM Disk" in mode:
                                        with ui.card().classes("w-full p-3 bg-slate-100 border border-slate-300 gap-1"):
                                            ui.label("Kernel Virtual Memory / Swap (/dev/zram)").classes("font-bold text-xs text-slate-800")
                                            ui.label("Hardware sector sweeps and S.M.A.R.T. self-tests are not applicable to volatile RAM disks.").classes("text-[11px] text-slate-600")

                                    # VIRTUAL DISK NOTICE
                                    elif "Virtual Disk" in mode:
                                        with ui.card().classes("w-full p-3 bg-blue-50 border border-blue-200 gap-1"):
                                            ui.label("Hypervisor-Backed Virtual Storage").classes("font-bold text-xs text-blue-900")
                                            ui.label("Underlying physical storage must be monitored and tested from the hypervisor host.").classes("text-[11px] text-blue-700")

                                    # LBA SLAMMING
                                    elif "LBA Slamming" in mode:
                                        with ui.row().classes("w-full gap-3 items-center flex-wrap"):
                                            ui.number("Target LBA", value=test_state["lba_start"], min=0).bind_value(
                                                test_state, "lba_start"
                                            ).classes("w-48").props("outlined dense text-xs")
                                            ui.number("Block Count", value=test_state["lba_count"], min=1, max=2048).bind_value(
                                                test_state, "lba_count"
                                            ).classes("w-28").props("outlined dense text-xs")
                                            ui.number("Iterations", value=test_state["lba_loops"], min=1, max=100).bind_value(
                                                test_state, "lba_loops"
                                            ).classes("w-28").props("outlined dense text-xs")

                                            async def auto_detect_lba_action():
                                                d = test_state["selected_disk"]
                                                if not d:
                                                    return
                                                btn_detect_lba.props("loading")
                                                lba = await asyncio.to_thread(CommandBuilder.extract_failing_lba, d.device_path)
                                                btn_detect_lba.props(remove="loading")
                                                if lba is not None:
                                                    test_state["lba_start"] = lba
                                                    test_state["lba_count"] = 64
                                                    render_params.refresh()
                                                    ui.notify(f"Found failing LBA {lba} from S.M.A.R.T. error logs!", type="positive")
                                                else:
                                                    ui.notify("No failing LBA found in SMART logs; enter target LBA manually.", type="info")

                                            btn_detect_lba = ui.button(
                                                "Auto-Detect Failing LBA",
                                                icon="search",
                                                on_click=auto_detect_lba_action,
                                            ).props("dense flat color=indigo text-xs")

                                        ui.label("Direct unbuffered IO reads force drive microcode to evaluate weak pending sectors.").classes("text-[11px] text-slate-500 italic mt-1")

                                    # NON-DESTRUCTIVE BADBLOCKS
                                    elif "Non-Destructive" in mode:
                                        d = test_state["selected_disk"]
                                        sz = d.capacity_bytes if d else 0
                                        b_sz = "8192" if sz >= 16 * (1024**4) else "4096"
                                        ui.label(f"Runs non-destructive surface read verification: badblocks -sv -b {b_sz} {d.device_path if d else ''}").classes("text-xs text-slate-700")

                                    # SMART SELF-TEST
                                    elif "SMART Self-Test" in mode:
                                        with ui.row().classes("gap-4 items-center"):
                                            ui.radio(
                                                {"short": "Short Test (2 mins)", "long": "Extended / Long Test", "abort": "Abort Active Test"},
                                                value=test_state["smart_test_type"]
                                            ).bind_value(test_state, "smart_test_type").props("dense inline text-xs")

                                    # NVME DEVICE SELF-TEST
                                    elif "NVMe Device Self-Test" in mode:
                                        with ui.row().classes("gap-4 items-center"):
                                            ui.radio(
                                                {"short": "Short Self-Test", "long": "Extended Self-Test", "abort": "Abort Test"},
                                                value=test_state["nvme_test_type"]
                                            ).bind_value(test_state, "nvme_test_type").props("dense inline text-xs")

                                    # DESTRUCTIVE BURN-IN
                                    elif "Destructive" in mode:
                                        with ui.card().classes("w-full p-3 bg-red-50 border border-red-300 gap-1"):
                                            ui.label("DANGER: IRREVERSIBLE DATA LOSS").classes("font-bold text-xs text-red-800")
                                            ui.label("All partitions and data on this drive will be overwritten with 4-pass write test patterns.").classes("text-[11px] text-red-700")
                                            with ui.row().classes("items-center gap-3 mt-1"):
                                                ui.label("Passes:").classes("text-xs font-semibold text-red-900")
                                                ui.select([1, 2, 4], value=test_state["badblocks_passes"]).bind_value(
                                                    test_state, "badblocks_passes"
                                                ).classes("w-20").props("dense outlined text-xs bg-white")

                            render_params()

                    render_methodology_selector()

                    # Action Buttons Row
                    with ui.row().classes("justify-between items-center w-full mt-4 border-t pt-3"):
                        ui.button("Abort Active Task", icon="stop", on_click=lambda: supervisor.abort_task()).props("color=red dense text-xs")

                        async def trigger_test():
                            d = test_state["selected_disk"]
                            if not d:
                                ui.notify("No disk selected.", type="warning")
                                return

                            if d.drive_type == "RAM":
                                ui.notify("Diagnostics routines cannot be executed on volatile RAM disks.", type="warning")
                                return

                            mode = test_state["mode"]

                            if "LBA Slamming" in mode:
                                cmd = CommandBuilder.build_lba_slam_cmd(
                                    d.device_path, test_state["lba_start"], test_state["lba_count"], test_state["lba_loops"]
                                )
                                await supervisor.run_task(f"LBA Slam ({d.name})", cmd, is_simulated=config.system.simulator_mode)
                                ui.notify(f"Started LBA Slamming on /dev/{d.name}", type="positive")

                            elif "Non-Destructive" in mode:
                                cmd = CommandBuilder.build_badblocks_cmd(d.device_path, d.capacity_bytes, destructive=False)
                                await supervisor.run_task(f"Badblocks Read Sweep ({d.name})", cmd, is_simulated=config.system.simulator_mode)
                                ui.notify(f"Started Surface Sweep on /dev/{d.name}", type="positive")

                            elif "SMART Self-Test" in mode:
                                cmd = CommandBuilder.build_smartctl_test_cmd(d.device_path, test_state["smart_test_type"])
                                await supervisor.run_task(f"SMART {test_state['smart_test_type'].upper()} ({d.name})", cmd, is_simulated=config.system.simulator_mode)
                                ui.notify(f"Dispatched SMART {test_state['smart_test_type']} on /dev/{d.name}", type="positive")

                            elif "NVMe Device Self-Test" in mode:
                                cmd = CommandBuilder.build_nvme_test_cmd(d.device_path, test_state["nvme_test_type"])
                                await supervisor.run_task(f"NVMe Self-Test ({d.name})", cmd, is_simulated=config.system.simulator_mode)
                                ui.notify(f"Dispatched NVMe test on /dev/{d.name}", type="positive")

                            elif "Destructive" in mode:
                                if not test_state["is_safe_destructive"]:
                                    ui.notify("Cannot execute destructive test: Drive is locked or part of an active ZFS pool!", type="negative")
                                    return
                                confirm_dialog.open()

                        ui.button("Start Diagnostics Routine", icon="play_arrow", on_click=trigger_test).props("color=primary dense text-xs")

            # Destructive Wipe Serial Confirmation Modal
            with ui.dialog() as confirm_dialog, ui.card().classes("w-[520px] p-6 gap-3 border-2 border-red-500 shadow-2xl"):
                with ui.row().classes("items-center gap-2 text-red-700"):
                    ui.icon("warning", size="1.8rem")
                    ui.label("CONFIRM DESTRUCTIVE BURN-IN").classes("text-base font-bold")

                ui.label(
                    "This test will overwrite all data with 4-pass write patterns (0xaa, 0x55, 0xff, 0x00). "
                    "Type the EXACT SERIAL NUMBER of this drive below to confirm:"
                ).classes("text-xs text-slate-700 leading-relaxed")

                target_sn = (test_state["selected_disk"].serial if test_state["selected_disk"] else "").strip()
                ui.label(f"Target Drive Serial: {target_sn} (/dev/{test_state['selected_disk'].name if test_state['selected_disk'] else ''})").classes(
                    "font-mono font-bold text-xs bg-slate-100 p-2 rounded w-full border"
                )

                serial_confirm_input = ui.input(placeholder="Enter serial number exactly...").classes("w-full").props("outlined dense text-xs")

                with ui.row().classes("justify-end w-full gap-2 mt-3"):
                    ui.button("Cancel", on_click=confirm_dialog.close).props("flat dense")

                    async def execute_destructive_wipe():
                        d = test_state["selected_disk"]
                        if not d:
                            return
                        confirm_dialog.close()
                        cmd = CommandBuilder.build_badblocks_cmd(
                            d.device_path, d.capacity_bytes, destructive=True, passes=int(test_state["badblocks_passes"])
                        )
                        await supervisor.run_task(f"Destructive Burn-In ({d.name})", cmd, is_simulated=config.system.simulator_mode)
                        ui.notify(f"Initiated Destructive Wipe on /dev/{d.name}", type="negative")

                    modal_execute_btn = ui.button("CONFIRM & DESTROY ALL DATA", color="red", on_click=execute_destructive_wipe).props("dense disabled text-xs")
                    serial_confirm_input.on_value_change(
                        lambda e: modal_execute_btn.set_enabled(
                            bool(test_state["selected_disk"] and (e.value or "").strip().upper() == test_state["selected_disk"].serial.strip().upper())
                        )
                    )

            # Live Diagnostics Routine Execution Output with In-Place Active Line Prompt
            ui.separator().classes("my-2")
            with ui.row().classes("justify-between items-center w-full"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("terminal", size="1.2rem").classes("text-slate-700")
                    ui.label("Live Diagnostic Routine Execution Output").classes("text-xs font-bold text-slate-700")

                progress_label = ui.label("Progress: 0%").classes("font-mono text-xs font-semibold text-slate-600")

            with ui.card().classes("w-full bg-slate-950 p-3 rounded-lg border border-slate-800 shadow-inner"):
                test_log_view = ui.log(max_lines=2000).classes(
                    "w-full h-64 bg-transparent text-emerald-400 font-mono text-xs p-0 border-none"
                )

                with ui.row().classes("w-full items-center gap-2 text-emerald-300 font-mono text-xs border-t border-slate-800/80 pt-2 mt-2"):
                    active_diag_icon = ui.icon("terminal", size="1rem").classes("text-emerald-500")
                    diag_active_line = ui.label("Ready").classes("font-mono text-xs truncate flex-1")

            supervisor.register_listener(test_log_view.push)

            # Populate log buffer on mount
            for line in supervisor.log_buffer:
                test_log_view.push(line)

            def tick_supervisor_progress():
                is_running = supervisor.state == TaskState.RUNNING

                if supervisor.current_progress:
                    progress_label.set_text(f"Progress: {supervisor.current_progress}")

                if is_running:
                    active_diag_icon.classes(add="animate-pulse")
                    if supervisor.active_line:
                        diag_active_line.set_text(supervisor.active_line)
                    else:
                        diag_active_line.set_text("Executing...")
                else:
                    active_diag_icon.classes(remove="animate-pulse")
                    diag_active_line.set_text("Idle" if supervisor.state == TaskState.IDLE else f"Task {supervisor.state}")

            ui.timer(0.5, tick_supervisor_progress)

        # =========================================================
        # SECTION 4: UNIVERSAL OPENZFS POOL MAINTENANCE WIZARD
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-3"):
                with ui.column():
                    ui.label("ZFS Pool Health & Fault Isolation Wizard").classes("font-bold text-base text-slate-800")
                    ui.label("Universal OpenZFS maintenance: live scrub telemetry, pause/resume, and checksum fault clearing").classes("text-xs text-slate-500")

            zfs_wizard_container = ui.column().classes("w-full gap-3")

            @ui.refreshable
            async def render_zfs_wizard():
                zfs_wizard_container.clear()
                pools = await hal.get_zpools()

                with zfs_wizard_container:
                    if not pools:
                        ui.label("No active ZFS pools detected.").classes("text-sm text-slate-500 italic p-2")
                        return

                    for p in pools:
                        is_healthy = p.health == "ONLINE" and (p.read_errors == 0 and p.write_errors == 0 and p.checksum_errors == 0)
                        card_theme = "bg-red-50 border-red-300" if not is_healthy else "bg-slate-50 border-slate-200"

                        with ui.card().classes(f"w-full p-4 {card_theme} border shadow-2xs gap-2"):
                            with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                                with ui.row().classes("items-center gap-2"):
                                    ui.icon("dns", size="1.3rem").classes("text-blue-700")
                                    ui.label(f"Pool: {p.name}").classes("font-bold text-base text-slate-800")
                                    ui.badge(p.health, color="positive" if p.health == "ONLINE" else "negative").props("text-color=white text-xs")

                                ui.label(f"Allocated: {p.used_human} / {p.size_human} ({p.used_percent}%) | Frag: {p.frag_percent}%").classes(
                                    "text-xs text-slate-600 font-semibold font-mono"
                                )

                            # Error Counters Line
                            with ui.row().classes("w-full gap-4 text-xs font-mono text-slate-600 mt-1"):
                                ui.label(f"Read Errors: {p.read_errors}").classes("font-bold text-red-700" if p.read_errors > 0 else "")
                                ui.label(f"Write Errors: {p.write_errors}").classes("font-bold text-red-700" if p.write_errors > 0 else "")
                                ui.label(f"Checksum Errors: {p.checksum_errors}").classes("font-bold text-red-700" if p.checksum_errors > 0 else "")
                                ui.label(f"Last Scrub Age: {p.last_scrub_age_days}d ago")

                            # Action Buttons Row (Universal OpenZFS CLI)
                            with ui.row().classes("justify-between items-center w-full mt-2 border-t pt-2 flex-wrap gap-2"):
                                async def toggle_vdev_tree(p_name=p.name):
                                    zpool_expanded_views[p_name] = not zpool_expanded_views.get(p_name, False)
                                    render_zfs_wizard.refresh()

                                is_expanded = zpool_expanded_views.get(p.name, False)
                                ui.button(
                                    "Hide Vdev Topology" if is_expanded else "View Vdev Topology",
                                    icon="account_tree",
                                    on_click=lambda _, name=p.name: toggle_vdev_tree(name),
                                ).props("dense flat color=slate text-xs")

                                with ui.row().classes("gap-2 items-center"):
                                    # Clear Error Counters
                                    async def clear_pool_errors(p_name=p.name):
                                        proc = await asyncio.create_subprocess_exec("zpool", "clear", p_name)
                                        await proc.wait()
                                        ui.notify(f"Cleared transient I/O and checksum error counters for pool '{p_name}'", type="positive")
                                        render_zfs_wizard.refresh()

                                    ui.button("Clear Errors", icon="restart_alt", on_click=lambda _, name=p.name: clear_pool_errors(name)).props(
                                        "dense flat color=teal text-xs"
                                    ).tooltip("Executes 'zpool clear' to reset transient checksum counters after cable replacement")

                                    # Start Scrub
                                    async def start_scrub(p_name=p.name):
                                        proc = await asyncio.create_subprocess_exec("zpool", "scrub", p_name)
                                        await proc.wait()
                                        ui.notify(f"Initiated pool scrub on '{p_name}'", type="info")
                                        render_zfs_wizard.refresh()

                                    # Stop / Pause Scrub
                                    async def stop_scrub(p_name=p.name):
                                        proc = await asyncio.create_subprocess_exec("zpool", "scrub", "-s", p_name)
                                        await proc.wait()
                                        ui.notify(f"Stopped active scrub on '{p_name}'", type="warning")
                                        render_zfs_wizard.refresh()

                                    ui.button("Start Scrub", icon="play_arrow", on_click=lambda _, name=p.name: start_scrub(name)).props(
                                        "dense color=primary text-xs"
                                    )
                                    ui.button("Stop Scrub", icon="stop", on_click=lambda _, name=p.name: stop_scrub(name)).props(
                                        "dense flat color=red text-xs"
                                    )

                            # Collapsible Vdev Topology View
                            if is_expanded:
                                with ui.column().classes("w-full mt-2"):
                                    proc_v = await asyncio.create_subprocess_exec(
                                        "zpool", "status", p.name,
                                        stdout=asyncio.subprocess.PIPE,
                                        stderr=asyncio.subprocess.PIPE
                                    )
                                    out_v, _ = await proc_v.communicate()
                                    vdev_text = out_v.decode("utf-8", errors="replace")
                                    ui.html(f'<pre style="background: #0f172a; color: #38bdf8; padding: 10px; border-radius: 6px; font-size: 10px; font-family: monospace; overflow-x: auto;">{vdev_text}</pre>')

            ui.timer(0.2, render_zfs_wizard, once=True)

        # =========================================================
        # SECTION 5: ONE-CLICK SANITIZED SUPPORT DUMP
        # =========================================================
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.column():
                    ui.label("One-Click Sanitized Diagnostic Support Dump").classes("font-bold text-base text-slate-800")
                    ui.label("Aggregates zpool status, smartctl, and kernel dmesg logs into a forum-ready .tar.gz bundle.").classes("text-xs text-slate-600")

                async def generate_support_dump():
                    dump_btn.props("loading")
                    try:
                        archive_path = await SystemDumpGenerator.create_dump(config_mgr, hal)
                        dump_btn.props(remove="loading")
                        ui.notify(f"Support bundle generated: {archive_path.name}", type="positive")
                        ui.download(f"/api/reports/{archive_path.name}", filename=archive_path.name)
                    except Exception as e:
                        dump_btn.props(remove="loading")
                        ui.notify(f"Dump generation error: {e}", type="negative")

                dump_btn = ui.button("Generate & Download Support Bundle", icon="archive", on_click=generate_support_dump).props("color=primary dense")
