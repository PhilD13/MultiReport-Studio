"""
src/ui/views/dashboard.py
Main storage overview dashboard displaying ZFS pools, live visual chassis layout,
physical bay inspection with interactive caddy LED blinking, and discovered devices.
"""

import asyncio
from nicegui import ui
from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.core.smr import SMREngine
from src.core.chassis import ChassisEngine, ChassisRenderer, BaySlot
from src.core.chassis.locator import serials_match


def render_dashboard_view(
    config_mgr: ConfigManager,
    hal: StorageHardwareBackend,
    chassis_engine: ChassisEngine,
):
    config = config_mgr.config
    bay_blink_tracker = {"slot": None, "countdown": 0}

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
        # BAY INSPECTION MODAL WITH CADDY LED BLINK CONTROL
        # =========================================================
        with ui.dialog() as bay_dialog, ui.card().classes("w-[500px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("hard_drive", size="1.6rem").classes("text-blue-700")
                    bay_dialog_title = ui.label("Bay Details").classes("text-lg font-bold text-slate-800")
                ui.button(icon="close", on_click=bay_dialog.close).props("flat dense round")

            bay_dialog_body = ui.column().classes("w-full gap-1.5 text-xs text-slate-700")

            # Active Caddy Blink Control Row
            with ui.row().classes("justify-between items-center w-full border-t pt-3 mt-2"):
                ui.button("Close", on_click=bay_dialog.close).props("dense flat")

                async def toggle_caddy_led():
                    active_s: BaySlot = bay_blink_tracker["slot"]
                    if not active_s or not getattr(active_s, "has_led", True):
                        return

                    is_blinking = bay_blink_tracker["countdown"] > 0
                    new_state = not is_blinking

                    ok, msg = chassis_engine.blink_slot(active_s, new_state)
                    if ok:
                        if new_state:
                            bay_blink_tracker["countdown"] = 60
                            blink_btn.set_text("Blinking LED (60s)... [Stop]")
                            blink_btn.props("color=amber-9")
                            ui.notify(f"Blinking caddy LED for {active_s.slot_id} ({active_s.device_path or 'Empty'})", type="info")
                        else:
                            bay_blink_tracker["countdown"] = 0
                            blink_btn.set_text("Blink Caddy LED (60s)")
                            blink_btn.props("color=indigo")
                            ui.notify(f"Stopped blinking {active_s.slot_id}", type="positive")
                    else:
                        ui.notify(f"LED Control: {msg}", type="warning")

                blink_btn = ui.button("Blink Caddy LED (60s)", icon="lightbulb", on_click=toggle_caddy_led).props("dense color=indigo text-xs")
                no_led_badge = ui.badge("No Physical LED", color="slate").props("text-color=white text-xs")

            def tick_bay_dialog_timer():
                if bay_blink_tracker["countdown"] > 0:
                    bay_blink_tracker["countdown"] -= 1
                    blink_btn.set_text(f"Blinking LED ({bay_blink_tracker['countdown']}s)... [Stop]")
                    if bay_blink_tracker["countdown"] <= 0:
                        if bay_blink_tracker["slot"]:
                            chassis_engine.blink_slot(bay_blink_tracker["slot"], False)
                        blink_btn.set_text("Blink Caddy LED (60s)")
                        blink_btn.props("color=indigo")

            ui.timer(1.0, tick_bay_dialog_timer)

        def inspect_bay(bay: BaySlot):
            bay_blink_tracker["slot"] = bay
            bay_blink_tracker["countdown"] = 0

            # Toggle button visibility based on determined hardware capability
            has_led = getattr(bay, "has_led", True) and bay.slot_type != "internal"
            blink_btn.set_visibility(has_led)
            no_led_badge.set_visibility(not has_led)
            blink_btn.set_text("Blink Caddy LED (60s)")
            blink_btn.props("color=indigo")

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
                modal_row("Assigned Pool:", bay.pool or "No Pool", col="text-indigo-900 font-bold")
                modal_row("Current Temperature:", f"{bay.temp}°C" if bay.temp is not None else "—")
                modal_row("Hardware Address:", bay.address or "Direct Breakout / Onboard")
                modal_row("Hardware Locate LED:", "Available" if has_led else "Not Supported (Passive / Internal)", col="text-green-700" if has_led else "text-slate-500")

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
