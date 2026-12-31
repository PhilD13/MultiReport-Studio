"""
src/ui/views/diagnostics_wizard.py
Disk diagnostics, thermal telemetry charts, protocol-aware failure triage matrix,
full-featured surface testing suite supporting parallel batches up to 8 drives,
5-character serial suffix verification gates, live in-place terminal stream emulation,
one-click in-browser raw SMART exports (JSON and Text formats),
cluster-aware failing LBA auto-detection, targeted zero-write sector remapping,
direct diagnostic report previews, and universal OpenZFS pool maintenance.
Features media-type routine gating, strict prefix-based mode discrimination,
flicker-free terminal streaming, kernel dmesg error extraction, and dynamic tile-click diagnostics.
"""

import os
import re
import shutil
import asyncio
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any, Tuple, Set
from nicegui import ui

from src.config.manager import ConfigManager
from src.core.selftest.coordinator import SelfTestCoordinator
from src.core.selftest.models import DriveTestTarget
from src.process.telemetry import TelemetryEngine
from src.process.supervisor import supervisor, TaskState, DiagnosticDriveTask
from src.process.test_runner import DeviceSafetyChecker, CommandBuilder, DeviceSafetyAssessment
from src.utils.system_dump import SystemDumpGenerator
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry
from src.core.chassis.locator import ChassisLocator, normalize_serial, serials_match
from src.core.chassis.actuator import HardwareActuator
from src.ui.refresh import refresh_view

logger = logging.getLogger("multireport.ui.diagnostics")


def render_diagnostics_view(config_mgr: ConfigManager, hal: StorageHardwareBackend, telemetry: TelemetryEngine):
    config = config_mgr.config
    g_hdd = config.global_drive_settings.hdd

    test_state: Dict[str, Any] = {
        "is_batch_mode": False,
        "selected_device": None,
        "selected_disk": None,
        "safety_assessment": DeviceSafetyAssessment(),
        "batch_selected_devs": set(),           # Set of device paths e.g. {"/dev/sdb", "/dev/sdc"}
        "mode": "Non-Destructive Surface Sweep (badblocks -sv)",
        "lba_start": 0,
        "lba_count": 64,
        "lba_loops": 10,
        "lba_action": "read_slam",              # "read_slam" or "zero_write_remap"
        "badblocks_passes": 1,
        "smart_test_type": "short",
        "nvme_test_type": "short",
        "active_inspect_dev": "",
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

    async def select_drive_for_diagnostics(target_path: str):
        """Switches selection to a specific drive, triggers safety audit, and updates UI."""
        if not target_path:
            return
        disks = telemetry.latest_disks or await hal.get_disks()
        target = next((d for d in disks if d.device_path == target_path), None)
        test_state["selected_device"] = target_path
        test_state["selected_disk"] = target
        test_state["is_batch_mode"] = False

        if target:
            ass = await DeviceSafetyChecker.assess_device(target)
            test_state["safety_assessment"] = ass
        else:
            test_state["safety_assessment"] = DeviceSafetyAssessment()

        render_selector_mode.refresh()
        render_methodology_selector.refresh()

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
                        on_click=lambda: (
                            refresh_view(render_matrix),
                            update_chart(),
                            refresh_view(render_zfs_wizard),
                            refresh_view(render_batch_matrix),
                        )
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
                        on_change=lambda e: (
                            thermal_view_state.update(show_heatmap=e.value is True),
                            heatmap_container.set_visibility(e.value is True),
                        )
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

            # Thermal Density Heatmap Matrix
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
                                asyncio.create_task(select_drive_for_diagnostics(target_path))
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

            # Fullscreen Modal Dialog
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
                    refresh_view(render_heatmap_grid)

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
                        refresh_view(render_matrix)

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

                                pending_color = (
                                    "text-slate-400 italic"
                                    if is_sas
                                    else "text-red-600 font-bold"
                                    if d.current_pending_sectors > 0
                                    else "text-slate-500"
                                )
                                pending_display = "—" if is_sas else str(d.current_pending_sectors)
                                ui.label(pending_display).classes(f"w-20 text-center {pending_color}")

                                udma_color = (
                                    "text-slate-400 italic"
                                    if is_sas
                                    else "text-amber-600 font-semibold"
                                    if d.udma_crc_errors > 0
                                    else "text-slate-500"
                                )
                                udma_display = "—" if is_sas else str(d.udma_crc_errors)
                                ui.label(udma_display).classes(f"w-20 text-center {udma_color}")

                                tler_disp = getattr(d, "tler_status", "N/A")
                                tler_col = "text-green-700 font-semibold" if "ACTIVE" in tler_disp or "SAS" in tler_disp else ("text-amber-600 font-bold" if "DISABLED" in tler_disp else "text-slate-400")
                                ui.label(tler_disp).classes(f"w-32 text-center font-mono text-[10px] truncate {tler_col}")

                            with ui.row().classes("w-24 justify-center"):
                                ui.badge(status_label, color=status_color).props("text-color=white text-[10px]")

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
        # SECTION 3: BATCH TESTING SUITE (UP TO 8 DRIVES)
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm gap-3"):
            with ui.row().classes("justify-between items-center w-full mb-1 flex-wrap gap-2"):
                with ui.column().classes("gap-0"):
                    ui.label("Drive Surface Sweeps, In-Chassis Triage & Burn-In").classes("font-bold text-base text-slate-800")
                    ui.label("Execute single-drive or concurrent multi-drive batch sweeps (capped at 8 drives) with ZFS state awareness").classes("text-xs text-slate-500")

                with ui.row().classes("items-center gap-2"):
                    single_safety_badge_ui = ui.badge("ANALYZING...", color="slate").props("text-xs text-color=white")
                    batch_mode_switch = ui.switch(
                        "Batch Mode (up to 8 drives)",
                        value=test_state["is_batch_mode"],
                        on_change=lambda e: (
                            test_state.update(is_batch_mode=e.value),
                            refresh_view(render_selector_mode),
                            refresh_view(render_methodology_selector),
                        )
                    ).props("dense text-xs color=indigo")

            selector_container = ui.column().classes("w-full")

            @ui.refreshable
            def render_selector_mode():
                selector_container.clear()
                disks = telemetry.latest_disks
                is_batch = test_state["is_batch_mode"]

                with selector_container:
                    if is_batch:
                        # BATCH SELECTION MODE (Up to 8 drives)
                        single_safety_badge_ui.set_visibility(False)
                        with ui.card().classes("w-full p-3 bg-slate-50 border border-slate-200 rounded gap-2"):
                            with ui.row().classes("justify-between items-center w-full"):
                                selected_cnt = len(test_state["batch_selected_devs"])
                                ui.label(f"Select Drives for Batch Sweep ({selected_cnt}/8 selected):").classes("font-bold text-xs text-slate-700")

                                with ui.row().classes("items-center gap-2"):
                                    def select_all_unassigned():
                                        for d in disks:
                                            if len(test_state["batch_selected_devs"]) >= 8:
                                                break
                                            if not d.pool and getattr(d, "is_mounted", True) is False and d.drive_type != "RAM":
                                                test_state["batch_selected_devs"].add(d.device_path)
                                        render_selector_mode.refresh()
                                        render_methodology_selector.refresh()

                                    ui.button("Select Unassigned Drives", icon="done_all", on_click=select_all_unassigned).props("dense flat text-xs color=indigo")
                                    ui.button(
                                        "Clear Selection",
                                        icon="clear",
                                        on_click=lambda: (
                                            test_state["batch_selected_devs"].clear(),
                                            refresh_view(render_selector_mode),
                                            refresh_view(render_methodology_selector),
                                        ),
                                    ).props("dense flat text-xs color=slate")

                            with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-2 mt-1"):
                                for d in disks:
                                    if d.drive_type == "RAM":
                                        continue

                                    dev_path = d.device_path
                                    is_checked = dev_path in test_state["batch_selected_devs"]

                                    is_mounted = getattr(d, "is_mounted", True)
                                    if d.pool:
                                        tag_str = f"Pool: {d.pool}"
                                        tag_col = "text-indigo-800"
                                    elif not is_mounted:
                                        tag_str = "Unassigned (Safe)"
                                        tag_col = "text-green-700 font-bold"
                                    else:
                                        tag_str = "Mounted"
                                        tag_col = "text-slate-600"

                                    def on_cb_change(val, path=dev_path):
                                        if val:
                                            if len(test_state["batch_selected_devs"]) >= 8:
                                                ui.notify("Batch testing is limited to a maximum of 8 drives concurrently.", type="warning")
                                                render_selector_mode.refresh()
                                                return
                                            test_state["batch_selected_devs"].add(path)
                                        else:
                                            test_state["batch_selected_devs"].discard(path)
                                        render_selector_mode.refresh()
                                        render_methodology_selector.refresh()

                                    card_border = "border-indigo-500 bg-indigo-50/50" if is_checked else "border-slate-200 bg-white"
                                    with ui.card().classes(f"p-2 border {card_border} rounded shadow-2xs gap-1"):
                                        with ui.row().classes("justify-between items-center w-full"):
                                            ui.checkbox(
                                                f"/dev/{d.name}",
                                                value=is_checked,
                                                on_change=lambda e, p=dev_path: on_cb_change(e.value, p)
                                            ).props("dense text-xs font-bold")
                                            ui.label(d.capacity_human).classes("text-[10px] text-slate-500")

                                        with ui.row().classes("justify-between items-center w-full text-[10px] font-mono"):
                                            ui.label(d.serial).classes("text-slate-500 truncate max-w-[110px]")
                                            ui.label(tag_str).classes(f"{tag_col} truncate")

                    else:
                        # SINGLE DRIVE SELECTION MODE
                        single_safety_badge_ui.set_visibility(True)
                        ass: DeviceSafetyAssessment = test_state.get("safety_assessment", DeviceSafetyAssessment())
                        single_safety_badge_ui.set_text(ass.status_badge or "ANALYZING...")
                        single_safety_badge_ui.props(f"color={ass.status_color or 'slate'}")

                        with ui.row().classes("w-full gap-4 items-center"):
                            disk_options = {d.device_path: f"/dev/{d.name} ({d.model} - S/N: {d.serial}) [{d.pool or 'No Pool'}]" for d in disks if d.drive_type != "RAM"}
                            if not test_state["selected_device"] and disk_options:
                                test_state["selected_device"] = list(disk_options.keys())[0]

                            single_select = ui.select(
                                options=disk_options,
                                value=test_state["selected_device"],
                                label="Target Block Device",
                                on_change=lambda e: asyncio.create_task(select_drive_for_diagnostics(e.value))
                            ).classes("flex-1 min-w-[320px]").props("dense outlined text-xs")

                            # One-Click Raw SMART Export Buttons
                            with ui.row().classes("items-center gap-1.5"):
                                async def export_single_json():
                                    dp = test_state["selected_device"]
                                    if not dp:
                                        return
                                    d = next((x for x in disks if x.device_path == dp), None)
                                    if not d or d.drive_type in ("RAM", "VIRTUAL"):
                                        ui.notify("S.M.A.R.T. export not applicable to virtual/RAM disks.", type="info")
                                        return
                                    btn_exp_json.props("loading")
                                    ok, msg, payload = await hal.export_raw_smart(dp, "json")
                                    btn_exp_json.props(remove="loading")
                                    if ok and payload:
                                        ui.download(payload, filename=f"smartctl_{d.name}_{d.serial}.json")
                                        ui.notify(f"Downloaded SMART JSON for {d.name}!", type="positive")
                                    else:
                                        ui.notify(f"Export failed: {msg}", type="negative")

                                async def export_single_txt():
                                    dp = test_state["selected_device"]
                                    if not dp:
                                        return
                                    d = next((x for x in disks if x.device_path == dp), None)
                                    if not d or d.drive_type in ("RAM", "VIRTUAL"):
                                        ui.notify("S.M.A.R.T. export not applicable to virtual/RAM disks.", type="info")
                                        return
                                    btn_exp_txt.props("loading")
                                    ok, msg, payload = await hal.export_raw_smart(dp, "text")
                                    btn_exp_txt.props(remove="loading")
                                    if ok and payload:
                                        ui.download(payload, filename=f"smartctl_{d.name}_{d.serial}.txt")
                                        ui.notify(f"Downloaded SMART text for {d.name}!", type="positive")
                                    else:
                                        ui.notify(f"Export failed: {msg}", type="negative")

                                btn_exp_json = ui.button("Export JSON", icon="download", on_click=export_single_json).props("dense flat color=indigo text-xs")
                                btn_exp_txt = ui.button("Export Text", icon="description", on_click=export_single_txt).props("dense flat color=teal text-xs")

            render_selector_mode()

            # Diagnostic Methodology Parameters (Dynamically Gated by Media Type & In-Use State)
            ui.separator().classes("my-1")
            methodology_container = ui.column().classes("w-full gap-2")

            @ui.refreshable
            def render_methodology_selector():
                methodology_container.clear()
                disks = telemetry.latest_disks
                is_batch = test_state["is_batch_mode"]

                is_any_flash = False
                is_nvme_only = False
                is_any_mounted = False
                is_any_online_zfs = False

                if is_batch:
                    selected_disks = [d for d in disks if d.device_path in test_state["batch_selected_devs"]]
                    is_any_flash = any(d.drive_type in ("SSD", "NVME") or "DOM" in d.model.upper() for d in selected_disks)
                    is_any_mounted = any(getattr(d, "is_mounted", False) for d in selected_disks)
                    is_any_online_zfs = any(bool(d.pool) for d in selected_disks)
                else:
                    dp = test_state["selected_device"]
                    target = next((d for d in disks if d.device_path == dp), None)
                    if target:
                        is_any_flash = target.drive_type in ("SSD", "NVME") or "DOM" in target.model.upper()
                        is_nvme_only = target.drive_type == "NVME"
                        ass: DeviceSafetyAssessment = test_state.get("safety_assessment", DeviceSafetyAssessment())
                        is_any_mounted = ass.is_mounted or bool(getattr(target, "is_mounted", False))
                        is_any_online_zfs = ass.is_zfs_online

                options = []
                if is_any_flash:
                    if is_nvme_only:
                        options.append("NVMe Device Self-Test (nvme-cli)")
                    options.append("SMART Self-Test (smartctl)")
                elif is_any_online_zfs:
                    options = [
                        "OpenZFS Pool Scrub (Recommended for Live Vdevs)",
                        "SMART Self-Test (smartctl)",
                        "Focused LBA Slamming (Force Sector Remap)",
                    ]
                elif is_any_mounted:
                    options = [
                        "Non-Destructive Surface Sweep (badblocks -sv)",
                        "SMART Self-Test (smartctl)",
                    ]
                else:
                    options = [
                        "Non-Destructive Surface Sweep (badblocks -sv)",
                        "In-Place Read-Write Triage (badblocks -nsv -f)",
                        "Destructive Multi-Pass Burn-In (badblocks -wsv -f)",
                        "Focused LBA Slamming (Force Sector Remap)",
                        "SMART Self-Test (smartctl)",
                    ]

                if is_batch:
                    options = [o for o in options if not o.startswith("Focused LBA Slamming")]

                if not options:
                    options = ["SMART Self-Test (smartctl)"]

                if test_state["mode"] not in options:
                    test_state["mode"] = options[0]

                with methodology_container:
                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-4"):
                        mode_select = ui.select(
                            options=options,
                            value=test_state["mode"],
                            label="Diagnostic Routine",
                            on_change=lambda e: (test_state.update(mode=e.value), render_params.refresh())
                        ).classes("flex-1 min-w-[340px]").props("outlined dense text-xs")

                        curr_mode = test_state["mode"]
                        if curr_mode.startswith("In-Place Read-Write"):
                            ui.badge("Tier 1: Preserves ZFS Labels & Data", color="amber-9").props("text-color=white text-xs")
                        elif curr_mode.startswith("Destructive"):
                            ui.badge("Tier 2: Wipes All Partitions & Data", color="red").props("text-color=white text-xs")
                        elif curr_mode.startswith("Non-Destructive"):
                            ui.badge("Safe: Read-Only Surface Verification", color="green-8").props("text-color=white text-xs")
                        elif is_any_flash:
                            ui.badge("Solid State: S.M.A.R.T. Routines Only", color="blue-8").props("text-color=white text-xs")

                    params_container = ui.column().classes("w-full mt-2")

                    @ui.refreshable
                    def render_params():
                        params_container.clear()
                        mode = test_state["mode"]

                        with params_container:
                            # 1. IN-PLACE READ-WRITE TRIAGE (badblocks -nsv -f)
                            if mode.startswith("In-Place Read-Write"):
                                with ui.card().classes("w-full p-3 bg-amber-50 border border-amber-300 gap-1 rounded text-xs"):
                                    ui.label("Tier 1 In-Chassis Triage: Non-Destructive Read-Write Verification").classes("font-bold text-amber-950")
                                    ui.label(
                                        "Writes test patterns across all sectors and immediately restores original data. "
                                        "Safe for OFFLINE ZFS pool members (preserves vdev labels for fast incremental resilver). "
                                        "Passes -f flag to allow testing on disks with existing partition tables."
                                    ).classes("text-amber-900 leading-relaxed")

                            # 2. DESTRUCTIVE BURN-IN (badblocks -wsv -f)
                            elif mode.startswith("Destructive"):
                                with ui.card().classes("w-full p-3 bg-red-50 border border-red-300 gap-2 rounded text-xs"):
                                    with ui.row().classes("items-center justify-between w-full"):
                                        ui.label("Tier 2 Deep Burn-In: Multi-Pass Destructive Pattern Sweep").classes("font-bold text-red-900")
                                        with ui.row().classes("items-center gap-2"):
                                            ui.label("Pass Count:").classes("font-bold text-red-900")
                                            ui.select([1, 2, 4], value=test_state["badblocks_passes"]).bind_value(
                                                test_state, "badblocks_passes"
                                            ).classes("w-20 bg-white").props("dense outlined text-xs")

                                    ui.label(
                                        "Overwrites the entire drive with test patterns. Wipes all partition tables, ZFS labels, and data. "
                                        "Requires 5-character serial number confirmation per drive before execution."
                                    ).classes("text-red-800 leading-relaxed")

                            # 3. FOCUSED LBA SLAMMING & TARGETED REMAPPING
                            elif mode.startswith("Focused LBA Slamming"):
                                with ui.card().classes("w-full p-3 bg-slate-50 border border-slate-200 rounded gap-2 text-xs"):
                                    with ui.row().classes("w-full justify-between items-center flex-wrap gap-2"):
                                        ui.label("LBA Defect Action:").classes("font-bold text-slate-800")
                                        ui.radio(
                                            {
                                                "read_slam": "Direct Read Slamming (Unbuffered Read Stress)",
                                                "zero_write_remap": "Force Sector Remap (Targeted Direct Zero-Write)",
                                            },
                                            value=test_state["lba_action"],
                                        ).bind_value(test_state, "lba_action").props("dense inline text-xs")

                                    if test_state["lba_action"] == "zero_write_remap":
                                        ui.label(
                                            "⚠️ Targeted Zero-Write writes unbuffered zeroes to this exact LBA range. "
                                            "This gives drive firmware the required write command to verify and remap weak sectors to spare tracks."
                                        ).classes("text-amber-900 font-semibold")

                                    with ui.row().classes("w-full gap-3 items-center flex-wrap mt-1"):
                                        ui.number("Target Start LBA", value=test_state["lba_start"], min=0).bind_value(
                                            test_state, "lba_start"
                                        ).classes("w-44").props("outlined dense text-xs")

                                        ui.number("Sector Count", value=test_state["lba_count"], min=1, max=1000000).bind_value(
                                            test_state, "lba_count"
                                        ).classes("w-32").props("outlined dense text-xs")

                                        if test_state["lba_action"] == "read_slam":
                                            ui.number("Read Loops", value=test_state["lba_loops"], min=1, max=100).bind_value(
                                                test_state, "lba_loops"
                                            ).classes("w-28").props("outlined dense text-xs")

                                        async def auto_detect_lba_action():
                                            dp = test_state["selected_device"]
                                            if not dp:
                                                return
                                            btn_detect_lba.props("loading")
                                            start_lba, count, all_lbas = await asyncio.to_thread(CommandBuilder.extract_failing_lba_range, dp)
                                            btn_detect_lba.props(remove="loading")
                                            if start_lba is not None:
                                                test_state["lba_start"] = start_lba
                                                test_state["lba_count"] = count
                                                render_params.refresh()
                                                if len(all_lbas) > 1:
                                                    kb_size = round(count * 512 / 1024, 1)
                                                    mb_size = round(kb_size / 1024, 2)
                                                    ui.notify(
                                                        f"Auto-detected {len(all_lbas)} failing sectors! Cluster range: {start_lba} to {start_lba + count} ({mb_size} MB)",
                                                        type="positive",
                                                        persist=True,
                                                    )
                                                else:
                                                    ui.notify(f"Auto-detected failing sector LBA {all_lbas[0]}!", type="positive", persist=True)
                                            else:
                                                ui.notify("No failing LBA found in dmesg or SMART logs; enter target LBA manually.", type="info", persist=True)

                                        btn_detect_lba = ui.button(
                                            "Auto-Detect Failing LBA Cluster",
                                            icon="search",
                                            on_click=auto_detect_lba_action,
                                        ).props("dense flat color=indigo text-xs").tooltip(
                                            "Scans dmesg and SMART error logs for all failing sectors and sets the cluster bounds"
                                        )

                            # 4. SMART SELF-TEST
                            elif mode.startswith("SMART Self-Test"):
                                with ui.row().classes("gap-4 items-center"):
                                    ui.radio(
                                        {"short": "Short Test (Monitored countdown)", "long": "Extended / Long Test", "abort": "Abort Active Test"},
                                        value=test_state["smart_test_type"]
                                    ).bind_value(test_state, "smart_test_type").props("dense inline text-xs")

                            # 5. NVME DEVICE SELF-TEST
                            elif mode.startswith("NVMe Device Self-Test"):
                                with ui.row().classes("gap-4 items-center"):
                                    ui.radio(
                                        {"short": "Short Self-Test", "long": "Extended Self-Test", "abort": "Abort Test"},
                                        value=test_state["nvme_test_type"]
                                    ).bind_value(test_state, "nvme_test_type").props("dense inline text-xs")

                            # 6. OPENZFS POOL SCRUB
                            elif mode.startswith("OpenZFS Pool Scrub"):
                                with ui.card().classes("w-full p-3 bg-blue-50 border border-blue-200 gap-1 rounded text-xs"):
                                    ui.label("Cryptographic End-to-End Pool Verification").classes("font-bold text-blue-900")
                                    ui.label(
                                        "Scrubbing verifies all data blocks against ZFS checksums and repairs silent corruption from parity/mirrors "
                                        "without raw disk contention. Use the ZFS Wizard in Section 5 below to initiate a scrub."
                                    ).classes("text-blue-800 leading-relaxed")

                    render_params()

            render_methodology_selector()

            # Action Controls (Launch Routine & Abort)
            with ui.row().classes("justify-between items-center w-full mt-3 border-t pt-3 flex-wrap gap-2"):
                ui.button("Abort All Tasks", icon="stop", on_click=lambda: supervisor.abort_task()).props("color=red dense text-xs")

                async def prepare_and_launch_routine():
                    disks = telemetry.latest_disks
                    is_batch = test_state["is_batch_mode"]
                    mode = test_state["mode"]

                    is_destructive = mode.startswith("Destructive")
                    is_inplace = mode.startswith("In-Place Read-Write")
                    is_non_destructive = mode.startswith("Non-Destructive")
                    is_lba_tool = mode.startswith("Focused LBA Slamming")
                    is_zero_write = is_lba_tool and test_state.get("lba_action") == "zero_write_remap"

                    targets: List[DiskTelemetry] = []
                    if is_batch:
                        if not test_state["batch_selected_devs"]:
                            ui.notify("No drives selected for batch test.", type="warning")
                            return
                        for dp in test_state["batch_selected_devs"]:
                            d = next((x for x in disks if x.device_path == dp), None)
                            if d:
                                targets.append(d)
                    else:
                        dp = test_state["selected_device"]
                        d = next((x for x in disks if x.device_path == dp), None)
                        if d:
                            targets.append(d)

                    if not targets:
                        ui.notify("No valid target drives found.", type="warning")
                        return

                    # Safety Audit across targets
                    for t in targets:
                        ass = await DeviceSafetyChecker.assess_device(t)
                        if is_destructive and not ass.is_safe_destructive:
                            ui.notify(f"Drive /dev/{t.name} cannot be wiped: {ass.status_badge}", type="negative")
                            return
                        if is_inplace and not ass.is_safe_non_destructive_rw:
                            ui.notify(f"Drive /dev/{t.name} cannot run read-write triage: {ass.status_badge}", type="negative")
                            return
                        if is_zero_write and (ass.is_zfs_online or ass.is_mounted or t.pool):
                            ui.notify(f"Drive /dev/{t.name} is in an active pool or mounted! Zero-writes are blocked.", type="negative")
                            return

                    # Destructive Confirmation Gate (5-Character Serial Number Suffix)
                    if is_destructive:
                        open_batch_destructive_modal(targets)
                        return

                    # Launch Non-Destructive, Triage, LBA, or SMART Tasks
                    tasks_to_run = []
                    for t in targets:
                        if is_non_destructive:
                            cmd = CommandBuilder.build_badblocks_cmd(t.device_path, t.capacity_bytes, mode="read_only", force=True)
                            t_name = f"Read Sweep ({t.name})"
                        elif is_inplace:
                            cmd = CommandBuilder.build_badblocks_cmd(t.device_path, t.capacity_bytes, mode="non_destructive", force=True)
                            t_name = f"R/W Triage ({t.name})"
                        elif is_lba_tool:
                            if is_zero_write:
                                cmd = CommandBuilder.build_lba_repair_cmd(t.device_path, test_state["lba_start"], test_state["lba_count"])
                                t_name = f"LBA Remap ({t.name})"
                            else:
                                cmd = CommandBuilder.build_lba_slam_cmd(t.device_path, test_state["lba_start"], test_state["lba_count"], test_state["lba_loops"])
                                t_name = f"LBA Slam ({t.name})"
                        elif mode.startswith("SMART Self-Test"):
                            cmd = CommandBuilder.build_smartctl_test_cmd(t.device_path, test_state["smart_test_type"])
                            t_name = f"SMART {test_state['smart_test_type'].upper()} ({t.name})"
                        elif mode.startswith("NVMe Device Self-Test"):
                            cmd = CommandBuilder.build_nvme_test_cmd(t.device_path, test_state["nvme_test_type"])
                            t_name = f"NVMe Test ({t.name})"
                        else:
                            continue

                        tasks_to_run.append({
                            "device": t.name,
                            "serial": t.serial,
                            "model": t.model,
                            "capacity": t.capacity_human,
                            "task_name": t_name,
                            "cmd": cmd,
                            "selftest_target": DriveTestTarget(
                                name=t.name,
                                device_path=t.device_path,
                                serial=t.serial,
                                model=t.model,
                                drive_type=t.drive_type,
                                interface_type=t.interface_type,
                                smart_short_duration_min=t.smart_short_duration_min,
                                smart_long_duration_min=t.smart_long_duration_min,
                            ),
                        })

                    started = await supervisor.run_batch_tasks(
                        tasks_to_run,
                        is_simulated=config.system.simulator_mode,
                        report_output_directory=config.system.report_output_directory,
                        selftest_coordinator=(
                            SelfTestCoordinator(hal)
                            if mode.startswith(("SMART Self-Test", "NVMe Device Self-Test"))
                            and not config.system.simulator_mode else None
                        ),
                    )
                    if started > 0:
                        first_started = next(
                            item["device"] for item in tasks_to_run
                            if supervisor.active_tasks.get(item["device"])
                            and supervisor.active_tasks[item["device"]].state == TaskState.RUNNING
                        )
                        test_state["active_inspect_dev"] = first_started
                        ui.notify(f"Launched {started} diagnostic task(s) successfully!", type="positive")
                        render_batch_matrix.refresh()
                        update_drive_tabs()
                        switch_terminal_target(first_started)
                    if started < len(tasks_to_run):
                        ui.notify(
                            f"Started {started} of {len(tasks_to_run)} diagnostic tasks. "
                            "Check the task log for failures; batches are limited to eight drives.",
                            type="warning", persist=True,
                        )

                ui.button("Start Diagnostics Routine", icon="play_arrow", on_click=prepare_and_launch_routine).props("color=primary dense text-xs")

        # =========================================================
        # MODAL: BATCH DESTRUCTIVE 5-CHARACTER SERIAL VERIFICATION
        # =========================================================
        with ui.dialog() as batch_confirm_dialog, ui.card().classes("w-[800px] max-w-full p-6 gap-3 border-2 border-red-500 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2 text-red-700"):
                    ui.icon("warning", size="1.8rem")
                    batch_modal_title = ui.label("Confirm Destructive Burn-In").classes("text-base font-bold")
                ui.button(icon="close", on_click=batch_confirm_dialog.close).props("flat dense round")

            ui.label(
                "All partition tables, filesystem labels, and data on the drives below will be permanently overwritten. "
                "To prevent accidental device node (/dev/sdX) drift mistakes, type the LAST 5 CHARACTERS of each drive's serial number:"
            ).classes("text-xs text-slate-700 leading-relaxed")

            batch_modal_body = ui.column().classes("w-full gap-2 my-2")
            modal_unlock_btn_container = ui.row().classes("justify-end w-full gap-2 border-t pt-3")

            def open_batch_destructive_modal(target_disks: List[DiskTelemetry]):
                batch_modal_body.clear()
                modal_unlock_btn_container.clear()
                batch_modal_title.set_text(f"Confirm Destructive Burn-In ({len(target_disks)} Drives)")

                serial_inputs: Dict[str, str] = {d.name: "" for d in target_disks}
                verification_badges: Dict[str, Any] = {}

                with batch_modal_body:
                    with ui.row().classes("w-full items-center justify-between bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                        ui.label("Device").classes("w-16")
                        ui.label("Model").classes("w-40 truncate")
                        ui.label("Capacity").classes("w-20 text-right")
                        ui.label("Full Serial Number").classes("flex-1 text-center font-mono")
                        ui.label("Last 5 S/N Code").classes("w-44 text-center")

                    for d in target_disks:
                        with ui.row().classes("w-full items-center justify-between py-1.5 px-2 border-b border-slate-100 text-xs"):
                            ui.label(f"/dev/{d.name}").classes("w-16 font-mono font-bold")
                            ui.label(d.model).classes("w-40 truncate text-slate-700")
                            ui.label(d.capacity_human).classes("w-20 text-right")
                            ui.label(d.serial).classes("flex-1 text-center font-mono font-bold text-blue-900")

                            with ui.row().classes("w-44 items-center justify-center gap-1.5"):
                                inp = ui.input(placeholder="5 chars").classes("w-20").props("dense outlined text-xs font-mono uppercase maxlength=5")
                                badge = ui.badge("Waiting", color="slate").props("text-color=white text-[9px]")
                                verification_badges[d.name] = badge

                                def make_on_input(dev_name=d.name, full_sn=d.serial, b=badge):
                                    def on_change(e):
                                        val = (e.value or "").strip().upper()
                                        serial_inputs[dev_name] = val
                                        if CommandBuilder.verify_serial_suffix(full_sn, val):
                                            b.set_text("✓ Verified")
                                            b.props("color=positive")
                                        else:
                                            b.set_text("Invalid" if len(val) >= 5 else "Waiting")
                                            b.props(f"color={'negative' if len(val) >= 5 else 'slate'}")
                                        update_master_unlock_button()
                                    return on_change

                                inp.on_value_change(make_on_input())

                with modal_unlock_btn_container:
                    ui.button("Cancel", on_click=batch_confirm_dialog.close).props("flat dense text-xs")

                    async def execute_verified_batch_wipe():
                        batch_confirm_dialog.close()
                        passes = int(test_state["badblocks_passes"])
                        tasks_to_run = []

                        for d in target_disks:
                            cmd = CommandBuilder.build_badblocks_cmd(
                                d.device_path, d.capacity_bytes, mode="destructive", passes=passes, force=True
                            )
                            tasks_to_run.append({
                                "device": d.name,
                                "serial": d.serial,
                                "model": d.model,
                                "capacity": d.capacity_human,
                                "task_name": f"Burn-In {passes}-Pass ({d.name})",
                                "cmd": cmd,
                            })

                        started = await supervisor.run_batch_tasks(
                            tasks_to_run,
                            is_simulated=config.system.simulator_mode,
                            report_output_directory=config.system.report_output_directory,
                        )
                        if started:
                            first_started = next(
                                item["device"] for item in tasks_to_run
                                if supervisor.active_tasks.get(item["device"])
                                and supervisor.active_tasks[item["device"]].state == TaskState.RUNNING
                            )
                            test_state["active_inspect_dev"] = first_started
                            ui.notify(f"Initiated verified destructive wipe on {started} drive(s)!", type="negative")
                            render_batch_matrix.refresh()
                            update_drive_tabs()
                            switch_terminal_target(first_started)
                        if started < len(tasks_to_run):
                            ui.notify(
                                f"Started {started} of {len(tasks_to_run)} tasks. Check the task log for failures; "
                                "batches are limited to eight drives.",
                                type="warning", persist=True,
                            )

                    master_wipe_btn = ui.button(
                        f"CONFIRM & DESTROY ALL DATA ({len(target_disks)} DRIVES)",
                        color="red",
                        on_click=execute_verified_batch_wipe
                    ).props("dense disabled text-xs")

                    def update_master_unlock_button():
                        all_ok = all(
                            CommandBuilder.verify_serial_suffix(
                                next(d.serial for d in target_disks if d.name == k),
                                serial_inputs[k]
                            )
                            for k in serial_inputs
                        )
                        master_wipe_btn.set_enabled(all_ok)

                batch_confirm_dialog.open()

        # =========================================================
        # MODAL: DIRECT DIAGNOSTIC REPORT VIEWER
        # =========================================================
        with ui.dialog() as diag_preview_dialog, ui.card().classes("w-[92vw] max-w-[1280px] h-[85vh] p-4 gap-2"):
            with ui.row().classes("justify-between items-center w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("description", size="1.6rem").classes("text-blue-700")
                    preview_title = ui.label("Drive Diagnostic Report").classes("text-base font-bold text-slate-800")
                with ui.row().classes("items-center gap-2"):
                    def trigger_preview_print():
                        ui.run_javascript("const f = document.getElementById('diag-report-frame'); if (f) f.contentWindow.print();")

                    def trigger_preview_download():
                        target_p = preview_state.get("path")
                        if target_p and target_p.exists():
                            ui.download(target_p, filename=target_p.name)

                    ui.button("Print", icon="print", on_click=trigger_preview_print).props("flat dense color=primary text-xs")
                    ui.button("Download HTML", icon="download", on_click=trigger_preview_download).props("flat dense color=secondary text-xs")
                    ui.button(icon="close", on_click=diag_preview_dialog.close).props("flat dense round")

            preview_state: Dict[str, Any] = {"path": None}
            preview_frame_container = ui.column().classes("w-full flex-1")

        def open_diagnostic_report_preview(task: DiagnosticDriveTask):
            report_p = task.report_path
            if not report_p or not report_p.exists():
                diag_dir = Path("/reports/diagnostics")
                matches = list(diag_dir.glob(f"diag_*{task.device}*.html")) if diag_dir.exists() else []
                if matches:
                    matches.sort(key=lambda x: x.stat().st_mtime, reverse=True)
                    report_p = matches[0]

            if not report_p or not report_p.exists():
                ui.notify(f"No archived report found for /dev/{task.device}", type="warning")
                return

            preview_state["path"] = report_p
            preview_title.set_text(f"Diagnostic Report: /dev/{task.device} ({task.serial or 'unknown'}) — {report_p.name}")
            preview_frame_container.clear()
            with preview_frame_container:
                ui.element("iframe").props(
                    f'id="diag-report-frame" src="/api/reports/diagnostics/{report_p.name}" '
                    'style="width: 100%; height: 100%; min-height: 580px; border: 1px solid #cbd5e1; border-radius: 6px; background: white;"'
                )
            diag_preview_dialog.open()

        # =========================================================
        # SECTION 4: PARALLEL PROGRESS MATRIX & STEADY TERMINAL
        # =========================================================
        matrix_display_container = ui.column().classes("w-full gap-3")

        @ui.refreshable
        def render_batch_matrix():
            matrix_display_container.clear()

            # Filter out phantom system/default tasks
            all_tasks = [t for t in supervisor.get_all_tasks() if t.device not in ("system", "default")]
            running_tasks = [t for t in all_tasks if t.state == TaskState.RUNNING]

            with matrix_display_container:
                with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm gap-2"):
                    with ui.row().classes("justify-between items-center w-full mb-1 flex-wrap gap-2"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("speed", size="1.4rem").classes("text-indigo-700")
                            ui.label("Batch Execution Status & Progress Matrix").classes("font-bold text-base text-slate-800")

                        with ui.row().classes("items-center gap-2"):
                            ui.badge(f"{len(running_tasks)} Active / {len(all_tasks)} Total Workers", color="indigo-8").props("text-color=white text-xs")

                            if all_tasks and not running_tasks:
                                def clear_finished_action():
                                    count = supervisor.clear_finished_tasks()
                                    test_state["active_inspect_dev"] = ""
                                    render_batch_matrix.refresh()
                                    update_drive_tabs()
                                    switch_terminal_target("")
                                    ui.notify(f"Cleared {count} finished task card(s).", type="info")

                                ui.button("Clear Finished Tasks", icon="delete_sweep", on_click=clear_finished_action).props("dense flat color=slate text-xs")

                    if not all_tasks:
                        ui.label("No active diagnostic workers running. Select drives above and click Start Diagnostics Routine.").classes("text-xs text-slate-400 italic p-2")
                    else:
                        with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-3 mt-1"):
                            for t in all_tasks:
                                is_run = t.state == TaskState.RUNNING
                                is_completed = t.state == TaskState.COMPLETED
                                border_col = "border-indigo-400 bg-indigo-50/40" if is_run else ("border-green-400 bg-green-50/30" if is_completed else "border-slate-200 bg-slate-50")
                                stat_badge_col = (
                                    "indigo-8" if is_run else
                                    "positive" if is_completed else
                                    "negative" if t.state == TaskState.FAILED else
                                    "amber-9" if t.state == TaskState.UNVERIFIED else "slate"
                                )

                                with ui.card().classes(f"p-3 border {border_col} rounded shadow-2xs gap-1.5"):
                                    with ui.row().classes("justify-between items-center w-full"):
                                        ui.label(f"/dev/{t.device}").classes("font-mono font-bold text-xs text-slate-800")
                                        ui.badge(t.state, color=stat_badge_col).props("text-color=white text-[9px]")

                                    prog_val = t.progress_pct / 100.0 if t.progress_pct > 0 else 0.0
                                    ui.linear_progress(value=prog_val, show_value=False).props("rounded").classes("w-full")

                                    with ui.row().classes("justify-between items-center w-full text-[11px] font-mono"):
                                        ui.label(f"{t.progress_pct:.1f}% done").classes("font-bold text-indigo-900")
                                        err_style = "text-red-600 font-bold" if t.error_count > 0 else "text-slate-500"
                                        ui.label(f"{t.error_count} err").classes(err_style)

                                    if t.current_progress:
                                        ui.label(t.current_progress).classes("text-[10px] text-slate-500 font-mono truncate w-full")

                                    # Action Buttons (Inspect Terminal, View Report, Abort)
                                    with ui.row().classes("justify-between items-center w-full mt-1 border-t pt-1 flex-wrap gap-1"):
                                        is_selected = test_state["active_inspect_dev"] == t.device
                                        ui.button(
                                            "Inspect" if not is_selected else "Inspecting",
                                            icon="terminal",
                                            on_click=lambda _, dev=t.device: switch_terminal_target(dev)
                                        ).props(f"dense flat text-[10px] color={'indigo-9' if is_selected else 'slate'}")

                                        if t.report_path:
                                            ui.button(
                                                "View Report",
                                                icon="description",
                                                on_click=lambda _, task_obj=t: open_diagnostic_report_preview(task_obj)
                                            ).props("dense flat text-[10px] color=positive").tooltip("Open formatted HTML diagnostic report")

                                        if is_run:
                                            ui.button(
                                                icon="stop",
                                                on_click=lambda _, dev=t.device: supervisor.abort_drive_task(dev)
                                            ).props("dense flat round text-[10px] color=red").tooltip(f"Abort /dev/{t.device}")

        render_batch_matrix()

        # ---------------------------------------------------------
        # LIVE TERMINAL STREAM (STATIC DOM - FLICKER-FREE & UNFILTERED)
        # ---------------------------------------------------------
        with ui.card().classes("w-full p-4 bg-slate-900 rounded-lg border border-slate-800 shadow-md gap-2"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("terminal", size="1.3rem").classes("text-emerald-400")
                    terminal_title = ui.label("Live Terminal Stream").classes("font-mono font-bold text-xs text-slate-200")

                # Drive Tabs Row
                drive_tabs_row = ui.row().classes("items-center gap-1 flex-wrap")

            # Terminal Box
            with ui.card().classes("w-full bg-slate-950 p-3 rounded-lg border border-slate-800 shadow-inner"):
                log_view = ui.log(max_lines=2000).classes(
                    "w-full h-64 bg-transparent text-emerald-400 font-mono text-xs p-0 border-none"
                )

                # Prompt Line at bottom
                with ui.row().classes("w-full items-center gap-2 text-emerald-300 font-mono text-xs border-t border-slate-800/80 pt-2 mt-2"):
                    active_icon = ui.icon("terminal", size="1rem").classes("text-emerald-500")
                    active_prompt_line = ui.label("Ready").classes("font-mono text-xs truncate flex-1")

        def switch_terminal_target(dev_name: str):
            test_state["active_inspect_dev"] = dev_name
            target = supervisor.get_task(dev_name) if dev_name else None
            if target:
                routine_name = target.routine_type or target.task_name
                terminal_title.set_text(f"Live Terminal Stream: /dev/{target.device} ({routine_name})")
                log_view.clear()
                for line in target.log_buffer:
                    log_view.push(line)
            else:
                terminal_title.set_text("Live Terminal Stream")
                log_view.clear()
            update_drive_tabs()

        def update_drive_tabs():
            drive_tabs_row.clear()
            tasks = [t for t in supervisor.get_all_tasks() if t.device not in ("system", "default")]
            active_dev = test_state.get("active_inspect_dev", "")
            if not active_dev and tasks:
                active_dev = tasks[0].device
                test_state["active_inspect_dev"] = active_dev

            with drive_tabs_row:
                for t in tasks:
                    is_active = (active_dev == t.device)
                    btn_col = "bg-indigo-600 text-white font-bold" if is_active else "bg-slate-800 text-slate-300 hover:bg-slate-700"

                    ui.button(
                        f"/dev/{t.device}",
                        on_click=lambda _, d=t.device: switch_terminal_target(d)
                    ).classes(f"text-[10px] px-2.5 py-0.5 rounded {btn_col}").props("dense flat")

        # Unfiltered, device-targeted log listener
        def on_log_line_arrived(line: str, dev: Optional[str] = None):
            active_dev = test_state.get("active_inspect_dev", "")
            if dev is not None:
                if not active_dev or dev == active_dev:
                    log_view.push(line)
            else:
                log_view.push(line)

        supervisor.register_listener(on_log_line_arrived)

        def update_terminal_prompt():
            active_dev = test_state.get("active_inspect_dev")
            target_task = supervisor.get_task(active_dev) if active_dev else None
            if not target_task:
                all_t = [t for t in supervisor.get_all_tasks() if t.device not in ("system", "default")]
                if all_t:
                    target_task = all_t[0]
                    test_state["active_inspect_dev"] = target_task.device

            if not target_task:
                active_prompt_line.set_text("Idle")
                active_icon.classes(remove="animate-pulse")
                return

            is_run = target_task.state == TaskState.RUNNING
            if is_run:
                active_icon.classes(add="animate-pulse")
                if target_task.active_line:
                    active_prompt_line.set_text(target_task.active_line)
                else:
                    active_prompt_line.set_text("Executing...")
            else:
                active_icon.classes(remove="animate-pulse")
                active_prompt_line.set_text("Idle" if target_task.state == TaskState.IDLE else f"Task {target_task.state}")

        ui.timer(0.5, update_terminal_prompt)

        # Polling for matrix cards only (Terminal DOM is preserved)
        def tick_batch_matrix_polling():
            tasks = [t for t in supervisor.get_all_tasks() if t.device not in ("system", "default")]
            if any(t.state == TaskState.RUNNING for t in tasks):
                render_batch_matrix.refresh()
                update_drive_tabs()

        ui.timer(1.0, tick_batch_matrix_polling)

        # Initial probe on mount
        async def initial_diag_probe():
            disks = telemetry.latest_disks or await hal.get_disks()
            if disks:
                first_dev = next((d.device_path for d in disks if d.drive_type != "RAM"), disks[0].device_path)
                await select_drive_for_diagnostics(first_dev)
            update_drive_tabs()

        ui.timer(0.2, initial_diag_probe, once=True)

        # =========================================================
        # SECTION 5: UNIVERSAL OPENZFS POOL MAINTENANCE WIZARD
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

                            with ui.row().classes("w-full gap-4 text-xs font-mono text-slate-600 mt-1"):
                                ui.label(f"Read Errors: {p.read_errors}").classes("font-bold text-red-700" if p.read_errors > 0 else "")
                                ui.label(f"Write Errors: {p.write_errors}").classes("font-bold text-red-700" if p.write_errors > 0 else "")
                                ui.label(f"Checksum Errors: {p.checksum_errors}").classes("font-bold text-red-700" if p.checksum_errors > 0 else "")
                                ui.label(f"Last Scrub Age: {p.last_scrub_age_days}d ago")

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
                                    async def clear_pool_errors(p_name=p.name):
                                        proc = await asyncio.create_subprocess_exec("zpool", "clear", p_name)
                                        await proc.wait()
                                        ui.notify(f"Cleared transient I/O and checksum error counters for pool '{p_name}'", type="positive")
                                        render_zfs_wizard.refresh()

                                    ui.button("Clear Errors", icon="restart_alt", on_click=lambda _, name=p.name: clear_pool_errors(name)).props(
                                        "dense flat color=teal text-xs"
                                    ).tooltip("Executes 'zpool clear' to reset transient checksum counters after cable replacement")

                                    async def start_scrub(p_name=p.name):
                                        proc = await asyncio.create_subprocess_exec("zpool", "scrub", p_name)
                                        await proc.wait()
                                        ui.notify(f"Initiated pool scrub on '{p_name}'", type="info")
                                        render_zfs_wizard.refresh()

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
        # SECTION 6: ONE-CLICK SANITIZED SUPPORT DUMP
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
                        ui.notify(f"Support bundle generated: {archive_path.name}", type="positive", persist=True)
                        ui.download(f"/api/reports/{archive_path.name}", filename=archive_path.name)
                    except Exception as e:
                        dump_btn.props(remove="loading")
                        ui.notify(f"Dump generation error: {e}", type="negative")

                dump_btn = ui.button("Generate & Download Support Bundle", icon="archive", on_click=generate_support_dump).props("color=primary dense")
