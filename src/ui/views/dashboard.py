"""
src/ui/views/dashboard.py
Main storage overview dashboard displaying ZFS pools, live visual chassis layout,
physical bay inspection with 4-tier illumination actions (Locate, Strobe, Location Guide),
unmounted filesystem indicators, and one-click in-browser raw SMART exports.
Features instantaneous cold-boot loading (< 20ms) directly from persistent telemetry cache.
"""

import asyncio
from typing import List, Optional, Dict, Any, Tuple
from nicegui import ui
from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry
from src.core.cache import StateCacheManager
from src.core.smr import SMREngine
from src.core.chassis import ChassisEngine, ChassisRenderer, BaySlot
from src.core.chassis.models import IlluminationMode, SlotType
from src.core.chassis.locator import serials_match
from src.core.chassis.actuator import HardwareActuator


def render_dashboard_view(
    config_mgr: ConfigManager,
    hal: StorageHardwareBackend,
    chassis_engine: ChassisEngine,
):
    config = config_mgr.config
    bay_action_tracker = {"slot": None, "countdown": 0, "mode": None}

    # Cold-boot initialization: check if persistent cache exists
    cached_disks, cached_pools, cache_ts = StateCacheManager.load_telemetry()
    has_cache = bool(cached_disks or cached_pools)
    is_initial_loading = {"active": not has_cache}

    with ui.column().classes("w-full gap-4"):

        # Dynamic Status Banner
        banner_container = ui.row().classes("w-full")

        def render_banner(is_sim: bool):
            banner_container.clear()
            mode_text = "SIMULATOR (MOCK HARDWARE)" if is_sim else "LIVE PRODUCTION HARDWARE"
            badge_color = "amber-9" if is_sim else "green-8"
            card_bg = "bg-amber-50 border-amber-300" if is_sim else "bg-slate-50 border-slate-300"
            icon_name = "science" if is_sim else "dns"
            icon_color = "text-amber-800" if is_sim else "text-green-800"
            text_color = "text-amber-900" if is_sim else "text-slate-800"

            with banner_container:
                with ui.card().classes(f"w-full p-3 {card_bg} border shadow-sm transition-all"):
                    with ui.row().classes("justify-between items-center w-full"):
                        with ui.row().classes("items-center gap-3"):
                            ui.icon(icon_name, size="1.6rem").classes(icon_color)
                            ui.label(f"Active Hardware Layer: {mode_text}").classes(f"font-bold {text_color} text-sm md:text-base")
                        ui.badge(mode_text, color=badge_color).props("text-color=white text-sm")

        render_banner(config.system.simulator_mode)

        ui.label("Automatic long SMART tests are disabled.").classes(
            "w-full bg-amber-50 border border-amber-300 text-amber-900 rounded p-3 text-sm"
        ).bind_visibility_from(
            config.smart_selftest, "long_test_mode", backward=lambda mode: mode == 3,
        )
        ui.label(
            "Automatic SMART testing is off. Review the test days in S.M.A.R.T. & MultiReport to enable it."
        ).classes(
            "w-full bg-amber-50 border border-amber-300 text-amber-900 rounded p-3 text-sm"
        ).bind_visibility_from(
            config.system, "automatic_tests_enabled", backward=lambda enabled: not enabled,
        )

        # Loading Spinner (Only displayed if no persistent cache exists on cold boot)
        loading_banner = ui.column().classes("w-full")

        @ui.refreshable
        def render_loading():
            loading_banner.clear()
            if is_initial_loading["active"]:
                with loading_banner:
                    with ui.card().classes("w-full p-6 bg-slate-50 border border-slate-200 text-center"):
                        with ui.row().classes("justify-center items-center gap-3 w-full py-2"):
                            ui.spinner("dots", size="2rem", color="primary")
                            ui.label("Loading storage pools and physical chassis telemetry...").classes("text-xs text-slate-600 font-semibold animate-pulse")

        render_loading()

        # ZFS Storage Pools Overview
        ui.label("ZFS Storage Pools").classes("text-lg font-bold text-slate-800 mt-2")
        zpool_container = ui.row().classes("w-full gap-4")

        # Visual Chassis Layout
        ui.label("Physical Chassis & Drive Bay Layout").classes("text-lg font-bold text-slate-800 mt-2")
        chassis_container = ui.column().classes("w-full")

        # =========================================================
        # BAY INSPECTION MODAL (CALIBRATED ILLUMINATION ACTIONS + EXPORT)
        # =========================================================
        with ui.dialog() as bay_dialog, ui.card().classes("w-[560px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("hard_drive", size="1.6rem").classes("text-blue-700")
                    bay_dialog_title = ui.label("Bay Details").classes("text-lg font-bold text-slate-800")
                ui.button(icon="close", on_click=bay_dialog.close).props("flat dense round")

            bay_dialog_body = ui.column().classes("w-full gap-1.5 text-xs text-slate-700")

            with ui.row().classes("justify-between items-center w-full border-t pt-3 mt-2 flex-wrap gap-2"):
                ui.button("Close", on_click=bay_dialog.close).props("dense flat")

                # One-Click SMART Export Buttons for this specific bay
                with ui.row().classes("items-center gap-1.5"):
                    async def export_bay_json():
                        active_s: BaySlot = bay_action_tracker["slot"]
                        if not active_s or not active_s.device_path:
                            ui.notify("Cannot export: Bay has no active device attached.", type="warning")
                            return
                        btn_bay_json.props("loading")
                        if hasattr(hal, "export_raw_smart"):
                            ok, msg, payload = await hal.export_raw_smart(active_s.device_path, "json")
                        else:
                            ok, msg, payload = False, "Export not supported on this backend", b""
                        btn_bay_json.props(remove="loading")
                        if ok and payload:
                            dev_c = active_s.device_path.replace("/dev/", "").strip()
                            ui.download(payload, filename=f"smartctl_{dev_c}_{active_s.serial or 'unknown'}.json")
                            ui.notify(f"Downloaded SMART JSON for {active_s.slot_id}!", type="positive")
                        else:
                            ui.notify(f"Export failed: {msg}", type="negative")

                    async def export_bay_txt():
                        active_s: BaySlot = bay_action_tracker["slot"]
                        if not active_s or not active_s.device_path:
                            ui.notify("Cannot export: Bay has no active device attached.", type="warning")
                            return
                        btn_bay_txt.props("loading")
                        if hasattr(hal, "export_raw_smart"):
                            ok, msg, payload = await hal.export_raw_smart(active_s.device_path, "text")
                        else:
                            ok, msg, payload = False, "Export not supported on this backend", b""
                        btn_bay_txt.props(remove="loading")
                        if ok and payload:
                            dev_c = active_s.device_path.replace("/dev/", "").strip()
                            ui.download(payload, filename=f"smartctl_{dev_c}_{active_s.serial or 'unknown'}.txt")
                            ui.notify(f"Downloaded SMART text for {active_s.slot_id}!", type="positive")
                        else:
                            ui.notify(f"Export failed: {msg}", type="negative")

                    btn_bay_json = ui.button(
                        "Export JSON",
                        icon="download",
                        on_click=export_bay_json,
                    ).props("dense flat color=indigo text-xs").tooltip("Download raw smartctl -x --json machine-readable telemetry")

                    btn_bay_txt = ui.button(
                        "Export Text",
                        icon="description",
                        on_click=export_bay_txt,
                    ).props("dense flat color=teal text-xs").tooltip("Download full smartctl -x human-readable text diagnostics")

                async def toggle_bay_action():
                    active_s: BaySlot = bay_action_tracker["slot"]
                    if not active_s:
                        return

                    mode = bay_action_tracker["mode"]
                    is_active = bay_action_tracker["countdown"] > 0
                    new_state = not is_active

                    ok, msg = chassis_engine.blink_slot(active_s, new_state)
                    if ok:
                        if new_state:
                            duration = 30 if mode == IlluminationMode.INBAND_PIN11 else 60
                            bay_action_tracker["countdown"] = duration
                            label_prefix = "Pulsing Heartbeat" if mode == IlluminationMode.INBAND_PIN11 else "Blinking Locate"
                            action_btn.set_text(f"{label_prefix} ({duration}s)... [Stop]")
                            action_btn.props(remove="color=teal-7")
                            action_btn.props("color=amber-9 text-color=white")
                            ui.notify(msg, type="info")
                        else:
                            bay_action_tracker["countdown"] = 0
                            btn_text = "Strobe Pin 11 Pulse (30s)" if mode == IlluminationMode.INBAND_PIN11 else "Blink Locate LED (60s)"
                            btn_icon = "flash_on" if mode == IlluminationMode.INBAND_PIN11 else "lightbulb"
                            action_btn.set_text(btn_text)
                            action_btn.props(remove="color=amber-9")
                            action_btn.props(f"color=teal-7 text-color=white icon={btn_icon}")
                            ui.notify(f"Stopped on {active_s.slot_id}", type="positive")
                    else:
                        ui.notify(f"Hardware response: {msg}", type="warning")

                action_btn = ui.button("Blink Locate LED (60s)", icon="lightbulb", on_click=toggle_bay_action).props("dense color=teal-7 text-color=white text-xs")

            def tick_bay_dialog_timer():
                if bay_action_tracker["countdown"] > 0:
                    bay_action_tracker["countdown"] -= 1
                    m = bay_action_tracker["mode"]
                    label_str = "Pulsing Heartbeat" if m == IlluminationMode.INBAND_PIN11 else "Blinking Locate"
                    action_btn.set_text(f"{label_str} ({bay_action_tracker['countdown']}s)... [Stop]")
                    if bay_action_tracker["countdown"] <= 0:
                        if bay_action_tracker["slot"]:
                            chassis_engine.blink_slot(bay_action_tracker["slot"], False)
                        btn_text = "Strobe Pin 11 Pulse (30s)" if m == IlluminationMode.INBAND_PIN11 else "Blink Locate LED (60s)"
                        btn_icon = "flash_on" if m == IlluminationMode.INBAND_PIN11 else "lightbulb"
                        action_btn.set_text(btn_text)
                        action_btn.props(remove="color=amber-9")
                        action_btn.props(f"color=teal-7 text-color=white icon={btn_icon}")

            ui.timer(1.0, tick_bay_dialog_timer)

        def inspect_bay(bay: BaySlot):
            bay_action_tracker["slot"] = bay
            bay_action_tracker["countdown"] = 0

            mode = getattr(bay, "illumination_mode", IlluminationMode.OOB_SES)
            bay_action_tracker["mode"] = mode

            is_populated = bool(bay.device_path)
            btn_bay_json.set_visibility(is_populated)
            btn_bay_txt.set_visibility(is_populated)

            if mode == IlluminationMode.OOB_SES:
                action_btn.set_visibility(True)
                action_btn.set_text("Blink Locate LED (60s)")
                action_btn.props("color=teal-7 text-color=white icon=lightbulb")
            elif mode == IlluminationMode.INBAND_PIN11:
                action_btn.set_visibility(is_populated)
                action_btn.set_text("Strobe Pin 11 Pulse (30s)")
                action_btn.props("color=teal-7 text-color=white icon=flash_on")
            else:
                action_btn.set_visibility(False)

            dev_clean = bay.device_path.replace("/dev/", "").strip() if bay.device_path else ""
            title_str = f"{bay.slot_id} — /dev/{dev_clean}" if dev_clean else f"{bay.slot_id} — (Unassigned)"
            bay_dialog_title.set_text(title_str)
            bay_dialog_body.clear()

            matched_d = next((d for d in disk_table.rows if serials_match(d.get("serial", ""), bay.serial)), {})

            with bay_dialog_body:
                def modal_row(k: str, v: str, is_mono: bool = False, col: str = ""):
                    with ui.row().classes("justify-between w-full border-b border-slate-100 py-1"):
                        ui.label(k).classes("font-semibold text-slate-600")
                        val_cls = f"font-mono font-bold {col or 'text-blue-900'}" if is_mono else f"font-semibold {col or 'text-slate-800'}"
                        ui.label(v).classes(val_cls)

                modal_row("Serial Number:", bay.serial or "—", is_mono=True)
                modal_row("Drive Model:", bay.model or "—")
                modal_row("Capacity:", bay.capacity or "—")

                # Mount and Pool State
                is_mounted = getattr(bay, "is_mounted", True)
                if bay.pool:
                    modal_row("Storage Pool:", bay.pool, col="text-indigo-900 font-bold")
                elif not is_mounted and bay.is_occupied:
                    modal_row("Mount State:", "Unmounted (No active pool or filesystem)", col="text-amber-800 font-bold")
                elif bay.mount_point:
                    modal_row("Mountpoint:", bay.mount_point, col="text-slate-700")

                modal_row("Current Temperature:", f"{bay.temp}°C" if bay.temp is not None else "—")
                modal_row("Hardware Address:", bay.address or "Direct Breakout / Onboard")

                illum_labels = {
                    IlluminationMode.OOB_SES: "Out-of-Band Locate Beacon (SES / SGPIO)",
                    IlluminationMode.INBAND_PIN11: "In-Band Pin 11 Heartbeat Strobe",
                    IlluminationMode.NONE: "None (Internal / Blind Bracket)",
                }
                modal_row("Hardware Illumination:", illum_labels.get(mode, "Available"), col="text-green-700")

                if bay.location_guide:
                    modal_row("Physical Location:", bay.location_guide, col="text-slate-700")

                if matched_d:
                    modal_row("Protocol:", matched_d.get("drive_type", "—"), is_mono=True)
                    modal_row("SMART Status:", matched_d.get("smart_status", "UNKNOWN"), col="text-green-700" if matched_d.get("smart_status") in ("PASSED", "VALID") else "text-red-700")
                    modal_row("TLER / Error Recovery:", matched_d.get("tler_status", "N/A"), is_mono=True)
                    modal_row("Reallocated Sectors (05):", str(matched_d.get("reallocated_sectors", 0)))
                    modal_row("Pending Sectors (197):", str(matched_d.get("current_pending_sectors", 0)))
                    modal_row("UDMA CRC Errors (199):", str(matched_d.get("udma_crc_errors", 0)))

            bay_dialog.open()

        # Discovered Devices Table
        ui.label("Discovered Physical Devices").classes("text-lg font-bold text-slate-800 mt-4")

        columns = [
            {"name": "dev", "label": "Device", "field": "name", "align": "left", "sortable": True},
            {"name": "serial", "label": "Serial Number", "field": "serial", "align": "left"},
            {"name": "model", "label": "Model", "field": "model", "align": "left"},
            {"name": "type", "label": "Proto", "field": "interface_type", "align": "center", "sortable": True},
            {"name": "mount_state", "label": "Mount / Pool", "field": "mount_display", "align": "left"},
            {"name": "tler", "label": "TLER / Recovery", "field": "tler_status", "align": "center"},
            {"name": "cap", "label": "Capacity", "field": "capacity_human", "align": "right"},
            {"name": "temp", "label": "Temp (°C)", "field": "temperature_c", "align": "center", "sortable": True},
            {"name": "smart", "label": "SMART Status", "field": "smart_status", "align": "center"},
            {"name": "realloc", "label": "Realloc (05)", "field": "reallocated_sectors", "align": "center"},
            {"name": "pending", "label": "Pending (197)", "field": "current_pending_sectors", "align": "center"},
            {"name": "udma", "label": "UDMA (199)", "field": "udma_crc_errors", "align": "center"},
        ]

        disk_table = ui.table(columns=columns, rows=[], row_key="serial").classes("w-full border border-slate-200 bg-white shadow-sm").props("dense flat")

        def populate_ui_state(disks: List[DiskTelemetry], pools: List[PoolTelemetry]):
            """Synchronously renders pools, chassis layout, and device tables from provided telemetry."""
            # Pools
            zpool_container.clear()
            with zpool_container:
                if not pools:
                    with ui.card().classes("p-3 border border-slate-200 bg-white w-full text-slate-500"):
                        ui.label("No ZFS pools detected.").classes("text-sm italic")
                else:
                    for p in pools:
                        status_color = "positive" if p.health == "ONLINE" else "negative"
                        with ui.card().classes("p-3 border border-slate-200 bg-white flex-1 min-w-[280px] shadow-sm"):
                            with ui.row().classes("justify-between items-center w-full"):
                                ui.label(p.name).classes("font-bold text-base text-slate-800")
                                ui.badge(p.health, color=status_color)
                            ui.separator().classes("my-2")
                            ui.label(f"Capacity: {p.used_human} / {p.size_human} ({p.used_percent}%)").classes("text-sm text-slate-600")
                            ui.linear_progress(value=p.used_percent / 100, show_value=False).props("stripe rounded")
                            with ui.row().classes("justify-between w-full text-xs text-slate-500 mt-2"):
                                ui.label(f"Frag: {p.frag_percent}%")
                                ui.label(f"R:{p.read_errors} W:{p.write_errors} Ck:{p.checksum_errors}")

            # Visual Chassis
            chassis_engine.enrich_with_telemetry(disks, pools, config.custom_drives)
            chassis_container.clear()
            with chassis_container:
                ChassisRenderer.render_gui_chassis(chassis_engine.config, on_bay_click=inspect_bay)

            # Table rows enriched with mount state
            table_rows = []
            for d in disks:
                row_dict = d.model_dump()
                if d.pool:
                    row_dict["mount_display"] = f"ZFS: {d.pool}"
                elif not getattr(d, "is_mounted", True):
                    row_dict["mount_display"] = "Unmounted"
                elif d.mount_point:
                    row_dict["mount_display"] = d.mount_point
                else:
                    row_dict["mount_display"] = "No Pool"
                table_rows.append(row_dict)

            disk_table.rows = table_rows
            disk_table.update()

        # Immediate Cold-Boot Render from persistent cache (< 20ms)
        if has_cache:
            populate_ui_state(cached_disks, cached_pools)

        async def load_telemetry():
            pools = await hal.get_zpools()
            disks = await hal.get_disks()

            is_initial_loading["active"] = False
            render_loading.refresh()

            populate_ui_state(disks, pools)
            StateCacheManager.save_telemetry(disks, pools)

        ui.timer(0.1, load_telemetry, once=True)
        ui.timer(config.system.telemetry_poll_interval_seconds, load_telemetry)

    return render_banner
