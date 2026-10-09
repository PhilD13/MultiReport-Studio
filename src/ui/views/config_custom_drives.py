import asyncio
from nicegui import ui
from src.config.manager import ConfigManager
from src.config.models import CustomDriveOverride
from src.hal.base import StorageHardwareBackend, DiskTelemetry


def render_custom_drives_view(config_mgr: ConfigManager, hal: StorageHardwareBackend):
    config = config_mgr.config
    search_state = {"query": ""}

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar Card
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("storage", size="1.8rem").classes("text-slate-800")
                    ui.label("Custom Drive Overrides & Defect Baselines").classes("text-xl font-bold text-slate-800")

                ui.button(
                    "Save Overrides",
                    icon="save",
                    on_click=lambda: (
                        config_mgr.save(),
                        ui.notify("Custom drive overrides saved and synchronized to multi_report_config.txt!", type="positive")
                    )
                ).props("dense color=primary")

            with ui.column().classes("w-full mt-2"):
                ui.label(
                    "Offsets acknowledge known sector defects so your system tracks future increases without triggering false alarms. "
                    "Drives with active offsets remain highlighted in Yellow/Amber as a visual reminder."
                ).classes("text-xs text-slate-600 mb-2")

                search_input = ui.input(placeholder="Search by Serial Number, Device (/dev/sda), or Model...").classes("w-96").props("dense outlined clearable")
                search_input.on_value_change(lambda e: (search_state.update(query=(e.value or "").strip().lower()), render_drive_list.refresh()))

        # Drive Overrides Container
        drives_container = ui.column().classes("w-full gap-4")

        @ui.refreshable
        async def render_drive_list():
            drives_container.clear()
            disks: list[DiskTelemetry] = await hal.get_disks()
            q = search_state["query"]

            # Filter disks matching search
            matching_disks = [
                d for d in disks
                if not q or (q in d.serial.lower() or q in d.name.lower() or q in d.model.lower())
            ]

            with drives_container:
                if not matching_disks:
                    with ui.card().classes("w-full p-6 text-slate-500 italic text-center"):
                        ui.label("No drives found matching your search filter.")
                    return

                # Sort disks: Drives with defects first, then alphabetical by device name
                matching_disks.sort(key=lambda x: (x.reallocated_sectors == 0, x.name))

                for disk in matching_disks:
                    sn = disk.serial
                    raw_realloc = disk.reallocated_sectors

                    # Ensure entry exists in config model
                    if sn not in config.custom_drives:
                        config.custom_drives[sn] = CustomDriveOverride(reallocated_sectors_offset=0)

                    override_obj = config.custom_drives[sn]
                    current_offset = override_obj.reallocated_sectors_offset
                    net_monitored = max(0, raw_realloc - current_offset)

                    # Determine status and visual badge
                    if raw_realloc == 0:
                        card_border = "border-slate-200"
                        status_badge = ("HEALTHY (0 DEFECTS)", "positive")
                    elif net_monitored == 0:
                        # Acknowledged baseline
                        card_border = "border-amber-400 border-2"
                        status_badge = (f"ACKNOWLEDGED BASELINE ({raw_realloc} SECTORS)", "warning")
                    else:
                        # Unacknowledged or new defects!
                        card_border = "border-red-500 border-2"
                        status_badge = (f"UNACKNOWLEDGED DEFECTS (+{net_monitored} NET)", "negative")

                    with ui.card().classes(f"w-full p-4 bg-white border {card_border} shadow-sm"):
                        # Drive Header Row
                        with ui.row().classes("justify-between items-center w-full border-b pb-2 mb-3"):
                            with ui.row().classes("items-center gap-3"):
                                ui.icon("hard_drive", size="1.6rem").classes("text-blue-700")
                                with ui.column().classes("gap-0"):
                                    ui.label(f"/dev/{disk.name} — {disk.model}").classes("font-bold text-base text-slate-800")
                                    ui.label(f"Serial: {disk.serial} | Capacity: {disk.capacity_human} | Pool: {disk.pool or 'No Pool'}").classes("font-mono text-xs text-slate-500")

                            ui.badge(status_badge[0], color=status_badge[1]).props("text-color=white text-xs")

                        # Reallocated Sectors Baseline Control Grid
                        with ui.row().classes("w-full items-center justify-between p-3 bg-slate-50 rounded border border-slate-200 flex-wrap gap-4"):
                            with ui.column().classes("gap-0"):
                                ui.label("Reallocated Sector Offset (05)").classes("font-bold text-sm text-slate-800")
                                ui.label("Current Live S.M.A.R.T. Raw Count:").classes("text-xs text-slate-500")
                                ui.label(f"{raw_realloc} Sectors").classes("text-sm font-mono font-bold text-slate-800")

                            with ui.row().classes("items-center gap-3"):
                                ui.label("Offset Value:").classes("text-xs font-semibold text-slate-700")
                                offset_input = ui.number(
                                    value=override_obj.reallocated_sectors_offset,
                                    min=0,
                                    max=10000
                                ).bind_value(override_obj, "reallocated_sectors_offset").classes("w-28").props("dense outlined text-xs")

                                def set_to_raw(d_raw=raw_realloc, obj=override_obj):
                                    obj.reallocated_sectors_offset = d_raw
                                    render_drive_list.refresh()

                                ui.button(
                                    f"Set Offset = Raw ({raw_realloc})",
                                    icon="check_circle",
                                    on_click=set_to_raw
                                ).props("dense flat color=amber-9 text-xs").tooltip("Zero out alarm by matching offset to current raw count")

                                def clear_offset(obj=override_obj):
                                    obj.reallocated_sectors_offset = 0
                                    render_drive_list.refresh()

                                ui.button("Reset", icon="refresh", on_click=clear_offset).props("dense flat color=slate text-xs")

                            with ui.column().classes("items-end gap-0"):
                                ui.label("Monitored Net Alarm Value:").classes("text-xs text-slate-500")
                                net_color = "text-green-700" if net_monitored == 0 else "text-red-700 font-bold"
                                ui.label(f"{net_monitored} Sectors").classes(f"text-sm font-mono {net_color}")

        ui.timer(0.2, render_drive_list, once=True)
