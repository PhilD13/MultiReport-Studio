"""
src/ui/views/dashboard.py
Main storage overview dashboard displaying ZFS pools, live visual chassis layout,
physical bay inspection with 4-tier illumination actions (Locate, Strobe, Location Guide),
and discovered devices.
"""

import asyncio
from nicegui import ui
from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.core.smr import SMREngine
from src.core.chassis import ChassisEngine, ChassisRenderer, BaySlot
from src.core.chassis.models import IlluminationMode
from src.core.chassis.locator import serials_match


def render_dashboard_view(
    config_mgr: ConfigManager,
    hal: StorageHardwareBackend,
    chassis_engine: ChassisEngine,
):
    config = config_mgr.config
    bay_action_tracker = {"slot": None, "countdown": 0, "mode": None}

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

        # ZFS Storage Pools Overview
        ui.label("ZFS Storage Pools").classes("text-lg font-bold text-slate-800 mt-2")
        zpool_container = ui.row().classes("w-full gap-4")

        # Visual Chassis Layout
        ui.label("Physical Chassis & Drive Bay Layout").classes("text-lg font-bold text-slate-800 mt-2")
        chassis_container = ui.column().classes("w-full")

        # =========================================================
        # BAY INSPECTION MODAL (4-TIER ILLUMINATION & GUIDE)
        # =========================================================
        with ui.dialog() as bay_dialog, ui.card().classes("w-[540px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("hard_drive", size="1.6rem").classes("text-blue-700")
                    bay_dialog_title = ui.label("Bay Details").classes("text-lg font-bold text-slate-800")
                ui.button(icon="close", on_click=bay_dialog.close).props("flat dense round")

            bay_dialog_body = ui.column().classes("w-full gap-1.5 text-xs text-slate-700")

            # Dynamic Physical Location Guide Card (Rendered for blind internal sleds)
            location_guide_container = ui.column().classes("w-full")

            # Active Action Row
            with ui.row().classes("justify-between items-center w-full border-t pt-3 mt-2"):
                ui.button("Close", on_click=bay_dialog.close).props("dense flat")

                async def toggle_bay_action():
                    active_s: BaySlot = bay_action_tracker["slot"]
                    if not active_s:
                        return

                    mode = getattr(active_s, "illumination_mode", IlluminationMode.SES_LOCATE)
                    is_active = bay_action_tracker["countdown"] > 0
                    new_state = not is_active

                    ok, msg = chassis_engine.blink_slot(active_s, new_state)
                    if ok:
                        if new_state:
                            duration = 30 if mode == IlluminationMode.ACTIVITY_STROBE else 60
                            bay_action_tracker["countdown"] = duration
                            bay_action_tracker["mode"] = mode
                            action_btn.set_text(f"{'Strobing' if mode == IlluminationMode.ACTIVITY_STROBE else 'Blinking'} ({duration}s)... [Stop]")
                            action_btn.props("color=amber-9")
                            ui.notify(msg, type="info")
                        else:
                            bay_action_tracker["countdown"] = 0
                            btn_text = "Strobe Activity LED (30s)" if mode == IlluminationMode.ACTIVITY_STROBE else "Blink Locate LED (60s)"
                            btn_col = "teal-8" if mode == IlluminationMode.ACTIVITY_STROBE else "indigo"
                            action_btn.set_text(btn_text)
                            action_btn.props(f"color={btn_col}")
                            ui.notify(f"Stopped on {active_s.slot_id}", type="positive")
                    else:
                        ui.notify(f"Hardware response: {msg}", type="warning")

                action_btn = ui.button("Blink Locate LED (60s)", icon="lightbulb", on_click=toggle_bay_action).props("dense color=indigo text-xs")

            def tick_bay_dialog_timer():
                if bay_action_tracker["countdown"] > 0:
                    bay_action_tracker["countdown"] -= 1
                    m = bay_action_tracker["mode"]
                    label_str = "Strobing Activity" if m == IlluminationMode.ACTIVITY_STROBE else "Blinking Locate"
                    action_btn.set_text(f"{label_str} ({bay_action_tracker['countdown']}s)... [Stop]")
                    if bay_action_tracker["countdown"] <= 0:
                        if bay_action_tracker["slot"]:
                            chassis_engine.blink_slot(bay_action_tracker["slot"], False)
                        btn_text = "Strobe Activity LED (30s)" if m == IlluminationMode.ACTIVITY_STROBE else "Blink Locate LED (60s)"
                        btn_col = "teal-8" if m == IlluminationMode.ACTIVITY_STROBE else "indigo"
                        action_btn.set_text(btn_text)
                        action_btn.props(f"color={btn_col}")

            ui.timer(1.0, tick_bay_dialog_timer)

        def inspect_bay(bay: BaySlot):
            bay_action_tracker["slot"] = bay
            bay_action_tracker["countdown"] = 0
            mode = getattr(bay, "illumination_mode", IlluminationMode.SES_LOCATE)
            bay_action_tracker["mode"] = mode

            # Configure button visibility based on 4-tier model
            if mode == IlluminationMode.SES_LOCATE:
                action_btn.set_visibility(True)
                action_btn.set_text("Blink Locate LED (60s)")
                action_btn.props("color=indigo icon=lightbulb")
            elif mode == IlluminationMode.ACTIVITY_STROBE:
                action_btn.set_visibility(bool(bay.device_path))
                action_btn.set_text("Strobe Activity LED (30s)")
                action_btn.props("color=teal-8 icon=flash_on")
            else:
                action_btn.set_visibility(False)

            dev_clean = bay.device_path.replace("/dev/", "").strip() if bay.device_path else ""
            title_str = f"{bay.slot_id} — /dev/{dev_clean}" if dev_clean else f"{bay.slot_id} — (Unassigned)"
            bay_dialog_title.set_text(title_str)
            bay_dialog_body.clear()
            location_guide_container.clear()

            matched_d = next((d for d in disk_table.rows if serials_match(d.get("serial", ""), bay.serial)), {})

            # Render Physical Location Guide for blind internal sleds
            if mode == IlluminationMode.BLIND_INTERNAL:
                with location_guide_container:
                    with ui.card().classes("w-full p-3 bg-slate-100 border border-slate-300 rounded gap-1 my-1"):
                        with ui.row().classes("items-center gap-2 text-slate-800 font-bold text-xs"):
                            ui.icon("lock", size="1.2rem").classes("text-slate-600")
                            ui.label("Physical Location Guide (Internal Drive — No LEDs)")
                        guide_text = bay.location_guide or "Under chassis lid on non-hot-swap mounting bracket."
                        ui.label(guide_text).classes("text-[11px] text-slate-700 leading-relaxed font-semibold")
                        ui.label(f"• Drive Serial to verify on label: {bay.serial or 'Unknown'}").classes("text-[11px] font-mono text-blue-900")
                        ui.label("• Non-Hot-Swap: Requires server lid removal; verify pool health before pulling.").classes("text-[10px] text-amber-900 italic")

            with bay_dialog_body:
                def modal_row(k: str, v: str, is_mono: bool = False, col: str = ""):
                    with ui.row().classes("justify-between w-full border-b border-slate-100 py-1"):
                        ui.label(k).classes("font-semibold text-slate-600")
                        val_cls = f"font-mono font-bold {col or 'text-blue-900'}" if is_mono else f"font-semibold {col or 'text-slate-800'}"
                        ui.label(v).classes(val_cls)

                modal_row("Serial Number:", bay.serial or "—", is_mono=True)
                modal_row("Drive Model:", bay.model or "—")
                modal_row("Capacity:", bay.capacity or "—")
                modal_row("Assigned Pool:", bay.pool or "No Pool", col="text-indigo-900 font-bold")
                modal_row("Current Temperature:", f"{bay.temp}°C" if bay.temp is not None else "—")
                modal_row("Hardware Address:", bay.address or "Direct Breakout / Onboard")

                illum_labels = {
                    IlluminationMode.SES_LOCATE: "In-Band SES Locate LED",
                    IlluminationMode.ACTIVITY_STROBE: "Direct Activity Strobe (Pin 11)",
                    IlluminationMode.BLIND_INTERNAL: "None (Internal Sled / Under Lid)",
                }
                modal_row("Hardware Illumination:", illum_labels.get(mode, "Available"))

                if matched_d:
                    modal_row("Protocol:", matched_d.get("drive_type", "—"), is_mono=True)
                    modal_row("SMART Status:", matched_d.get("smart_status", "UNKNOWN"), col="text-green-700" if matched_d.get("smart_status") == "PASSED" else "text-red-700")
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
            {"name": "tler", "label": "TLER / Recovery", "field": "tler_status", "align": "center"},
            {"name": "cap", "label": "Capacity", "field": "capacity_human", "align": "right"},
            {"name": "temp", "label": "Temp (°C)", "field": "temperature_c", "align": "center", "sortable": True},
            {"name": "smart", "label": "SMART Status", "field": "smart_status", "align": "center"},
            {"name": "realloc", "label": "Realloc (05)", "field": "reallocated_sectors", "align": "center"},
            {"name": "pending", "label": "Pending (197)", "field": "current_pending_sectors", "align": "center"},
            {"name": "udma", "label": "UDMA (199)", "field": "udma_crc_errors", "align": "center"},
        ]

        disk_table = ui.table(columns=columns, rows=[], row_key="serial").classes("w-full border border-slate-200 bg-white shadow-sm").props("dense flat")

        async def load_telemetry():
            pools = await hal.get_zpools()
            disks = await hal.get_disks()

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

            # Table
            row_data = []
            for d in disks:
                d_dict = d.model_dump()
                row_data.append(d_dict)

            disk_table.rows = row_data
            disk_table.update()

        ui.timer(0.1, load_telemetry, once=True)
        ui.timer(config.system.telemetry_poll_interval_seconds, load_telemetry)

    return render_banner
