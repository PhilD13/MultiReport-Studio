"""
src/ui/views/dashboard.py
Main storage overview dashboard displaying ZFS pools, live visual chassis layout,
and discovered physical storage devices.
"""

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

    with ui.column().classes("w-full gap-4"):

        # Dynamic Status Banner
        banner_container = ui.row().classes("w-full")

        def render_banner(is_sim: bool):
            banner_container.clear()
            mode_text = (
                "SIMULATOR (MOCK HARDWARE)"
                if is_sim
                else "LIVE PRODUCTION HARDWARE"
            )
            badge_color = "amber-9" if is_sim else "green-8"
            card_bg = (
                "bg-amber-50 border-amber-300"
                if is_sim
                else "bg-slate-50 border-slate-300"
            )
            icon_name = "science" if is_sim else "dns"
            icon_color = "text-amber-800" if is_sim else "text-green-800"
            text_color = "text-amber-900" if is_sim else "text-slate-800"

            with banner_container:
                with ui.card().classes(
                    f"w-full p-3 {card_bg} border shadow-sm transition-all"
                ):
                    with ui.row().classes(
                        "justify-between items-center w-full"
                    ):
                        with ui.row().classes("items-center gap-3"):
                            ui.icon(icon_name, size="1.6rem").classes(icon_color)
                            ui.label(
                                f"Active Hardware Layer: {mode_text}"
                            ).classes(
                                f"font-bold {text_color} text-sm md:text-base"
                            )
                        ui.badge(mode_text, color=badge_color).props(
                            "text-color=white text-sm"
                        )

        render_banner(config.system.simulator_mode)

        # ZFS Storage Pools Overview
        ui.label("ZFS Storage Pools").classes(
            "text-lg font-bold text-slate-800 mt-2"
        )
        zpool_container = ui.row().classes("w-full gap-4")

        # =========================================================
        # INTERACTIVE VISUAL CHASSIS & DRIVE BAYS
        # =========================================================
        ui.label("Physical Chassis & Drive Bay Layout").classes(
            "text-lg font-bold text-slate-800 mt-2"
        )
        chassis_container = ui.column().classes("w-full")

        # Drive Bay Inspection Dialog Modal
        with ui.dialog() as bay_dialog, ui.card().classes(
            "w-[480px] p-6 gap-3 border border-slate-300 shadow-2xl"
        ):
            with ui.row().classes("items-center gap-3"):
                ui.icon("hard_drive", size="1.8rem").classes("text-blue-700")
                bay_dialog_title = ui.label("Bay Details").classes(
                    "text-lg font-bold text-slate-800"
                )

            ui.separator()
            bay_dialog_body = ui.column().classes(
                "w-full gap-2 text-xs text-slate-700"
            )
            with ui.row().classes("justify-end w-full mt-2"):
                ui.button("Close", on_click=bay_dialog.close).props(
                    "dense flat"
                )

        def inspect_bay(bay: BaySlot):
            dev_clean = (
                bay.device_path.replace("/dev/", "").strip()
                if bay.device_path
                else ""
            )
            title_str = (
                f"{bay.slot_id} — /dev/{dev_clean}"
                if dev_clean
                else f"{bay.slot_id} — (Unassigned)"
            )
            bay_dialog_title.set_text(title_str)
            bay_dialog_body.clear()

            # Find matching disk for full metrics using fuzzy SAS matching
            matched_d = next(
                (
                    d
                    for d in disk_table.rows
                    if serials_match(d.get("serial", ""), bay.serial)
                ),
                {},
            )

            with bay_dialog_body:
                with ui.row().classes("justify-between w-full border-b py-1"):
                    ui.label("Serial Number:").classes("font-bold")
                    ui.label(bay.serial or "—").classes(
                        "font-mono font-bold text-blue-700"
                    )
                with ui.row().classes("justify-between w-full border-b py-1"):
                    ui.label("Drive Model:").classes("font-bold")
                    ui.label(bay.model or "—")
                with ui.row().classes("justify-between w-full border-b py-1"):
                    ui.label("Capacity:").classes("font-bold")
                    ui.label(bay.capacity or "—")
                with ui.row().classes("justify-between w-full border-b py-1"):
                    ui.label("Assigned Pool:").classes("font-bold")
                    ui.label(bay.pool or "No Pool")
                with ui.row().classes("justify-between w-full border-b py-1"):
                    ui.label("Current Temperature:").classes("font-bold")
                    ui.label(f"{bay.temp}°C" if bay.temp is not None else "—")

                # Detailed Diagnostic Counters
                if matched_d:
                    with ui.row().classes("justify-between w-full border-b py-1"):
                        ui.label("SMART Health Status:").classes("font-bold")
                        ui.label(
                            matched_d.get("smart_status", "UNKNOWN")
                        ).classes("font-bold")
                    with ui.row().classes("justify-between w-full border-b py-1"):
                        ui.label("Reallocated Sectors (05):").classes("font-bold")
                        ui.label(str(matched_d.get("reallocated_sectors", 0)))
                    with ui.row().classes("justify-between w-full border-b py-1"):
                        ui.label("Current Pending (197):").classes("font-bold")
                        ui.label(str(matched_d.get("current_pending_sectors", 0)))
                    with ui.row().classes("justify-between w-full border-b py-1"):
                        ui.label("Offline Uncorrectable (198):").classes("font-bold")
                        ui.label(str(matched_d.get("offline_uncorrectable", 0)))
                    with ui.row().classes("justify-between w-full border-b py-1"):
                        ui.label("UDMA CRC Errors (199):").classes("font-bold")
                        ui.label(str(matched_d.get("udma_crc_errors", 0)))

                with ui.row().classes("justify-between w-full py-1"):
                    ui.label("Slot Type:").classes("font-bold")
                    ui.label(
                        bay.slot_type.value
                        if hasattr(bay.slot_type, "value")
                        else str(bay.slot_type)
                    )
            bay_dialog.open()

        # Discovered Physical Devices Table
        ui.label(
            "Discovered Physical Devices"
        ).classes("text-lg font-bold text-slate-800 mt-4")

        columns = [
            {"name": "dev", "label": "Device", "field": "name", "align": "left", "sortable": True},
            {"name": "serial", "label": "Serial Number", "field": "serial", "align": "left"},
            {"name": "model", "label": "Model", "field": "model", "align": "left"},
            {"name": "type", "label": "Type", "field": "drive_type", "align": "center", "sortable": True},
            {"name": "tech", "label": "Tech", "field": "recording_tech", "align": "center", "sortable": True},
            {"name": "cap", "label": "Capacity", "field": "capacity_human", "align": "right"},
            {"name": "temp", "label": "Temp (°C)", "field": "temperature_c", "align": "center", "sortable": True},
            {"name": "smart", "label": "SMART Status", "field": "smart_status", "align": "center"},
            {"name": "realloc", "label": "Realloc Sectors", "field": "reallocated_sectors", "align": "center"},
            {"name": "pending", "label": "Pending Sectors", "field": "current_pending_sectors", "align": "center"},
            {"name": "udma", "label": "UDMA Errors", "field": "udma_crc_errors", "align": "center"},
        ]

        disk_table = ui.table(
            columns=columns, rows=[], row_key="serial"
        ).classes("w-full border border-slate-200 bg-white shadow-sm").props("dense flat")

        async def load_telemetry():
            pools = await hal.get_zpools()
            disks = await hal.get_disks()

            # 1. Render ZFS Pools
            zpool_container.clear()
            with zpool_container:
                if not pools:
                    with ui.card().classes(
                        "p-3 border border-slate-200 bg-white w-full text-slate-500"
                    ):
                        ui.label(
                            "No ZFS pools detected or zpool query unavailable."
                        ).classes("text-sm italic")
                else:
                    for p in pools:
                        status_color = (
                            "positive" if p.health == "ONLINE" else "negative"
                        )
                        with ui.card().classes(
                            "p-3 border border-slate-200 bg-white flex-1 min-w-[280px] shadow-sm"
                        ):
                            with ui.row().classes(
                                "justify-between items-center w-full"
                            ):
                                ui.label(p.name).classes(
                                    "font-bold text-base text-slate-800"
                                )
                                ui.badge(p.health, color=status_color)
                            ui.separator().classes("my-2")
                            ui.label(
                                f"Capacity: {p.used_human} used / {p.size_human} total ({p.used_percent}%)"
                            ).classes("text-sm text-slate-600")
                            ui.linear_progress(
                                value=p.used_percent / 100, show_value=False
                            ).props("stripe rounded")
                            with ui.row().classes(
                                "justify-between w-full text-xs text-slate-500 mt-2"
                            ):
                                ui.label(f"Frag: {p.frag_percent}%")
                                ui.label(
                                    f"Read: {p.read_errors} | Write: {p.write_errors} | Cksum: {p.checksum_errors}"
                                )

            # 2. Render Live Visual Chassis (with custom drive offsets)
            chassis_engine.enrich_with_telemetry(
                disks, pools, config.custom_drives
            )
            chassis_container.clear()
            with chassis_container:
                ChassisRenderer.render_gui_chassis(
                    chassis_engine.config, on_bay_click=inspect_bay
                )

            # 3. Update Discovered Disks Table
            row_data = []
            for d in disks:
                d_dict = d.model_dump()
                if d.drive_type in ("SSD", "NVME"):
                    d_dict["recording_tech"] = "FLASH"
                else:
                    smr_res = SMREngine.check_model(
                        d.model, dev_name=d.name, serial_str=d.serial
                    )
                    d_dict["recording_tech"] = (
                        "SMR (RISK)" if smr_res.is_smr else "CMR"
                    )
                row_data.append(d_dict)

            disk_table.rows = row_data
            disk_table.update()

        ui.timer(0.1, load_telemetry, once=True)
        ui.timer(config.system.telemetry_poll_interval_seconds, load_telemetry)

    return render_banner
