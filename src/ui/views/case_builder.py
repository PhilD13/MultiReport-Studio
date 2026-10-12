import re
import logging
from typing import List, Dict, Optional, Any
from nicegui import ui

from src.core.chassis.engine import ChassisEngine, get_chassis_engine
from src.core.chassis.models import (
    ChassisConfig,
    ChassisPresets,
    Compartment,
    BaySlot,
    SlotType,
)
from src.core.chassis.locator import ChassisLocator, DiscoveredHardwareSlot
from src.hal import get_hal
from src.hal.base import DiskTelemetry, PoolTelemetry

logger = logging.getLogger("multireport.ui.case_builder")


def _sync_compartment_slots(comp: Compartment, base_offset: int = 0):
    """Safely synchronizes comp.slots array length to match comp.rows * comp.cols

    without throwing list offset or out-of-bounds indexing errors.
    """
    target_count = max(1, comp.rows * comp.cols)
    current_count = len(comp.slots)

    if current_count < target_count:
        for i in range(current_count, target_count):
            # Compute column-major coordinates
            col = i // comp.rows
            row = i % comp.rows
            global_idx = base_offset + i
            comp.slots.append(
                BaySlot(
                    slot_id=f"slot_{global_idx:02d}",
                    label=f"Bay {global_idx:02d}",
                    row=row,
                    col=col,
                    slot_type=SlotType.HOTSWAP_BAY if not comp.is_internal else SlotType.INTERNAL_SLED,
                )
            )
    elif current_count > target_count:
        comp.slots = comp.slots[:target_count]

    # Re-normalize row and col coordinates safely
    for idx, slot in enumerate(comp.slots):
        slot.col = idx // comp.rows
        slot.row = idx % comp.rows


def case_builder_view():
    """Case Builder / Physical Chassis & Bay Layout View."""
    chassis_engine: ChassisEngine = get_chassis_engine()
    hal = get_hal()

    # Shared dialog state
    selected_slot_data: Dict[str, Any] = {"comp": None, "slot": None, "idx": None}

    # -------------------------------------------------------------------------
    # Modal: Edit Single Drive Bay
    # -------------------------------------------------------------------------
    slot_dialog = ui.dialog()
    with slot_dialog, ui.card().classes("w-[500px] p-6 bg-white shadow-xl rounded-xl border border-slate-200"):
        dlg_title = ui.label("Configure Drive Bay").classes("text-lg font-bold text-slate-800 mb-2")

        with ui.column().classes("w-full gap-3"):
            lbl_input = ui.input(label="Bay Label", placeholder="e.g. Slot 00, Rear Boot-L").classes("w-full")
            serial_input = ui.input(label="Drive Serial", placeholder="e.g. ZA2C57FB").classes("w-full")
            model_input = ui.input(label="Drive Model", placeholder="e.g. ST10000NM0086").classes("w-full")
            dev_input = ui.input(label="Device Path", placeholder="e.g. /dev/sda").classes("w-full")
            pool_input = ui.input(label="ZFS Pool", placeholder="e.g. tank, boot-pool").classes("w-full")

            drive_select = ui.select(
                label="Assign from Active Disks",
                options={},
                with_input=True,
            ).classes("w-full")

            def on_drive_selected(e):
                val = e.value
                if not val or not isinstance(val, dict):
                    return
                serial_input.value = val.get("serial", "")
                model_input.value = val.get("model", "")
                dev_input.value = val.get("device_path", "")
                pool_input.value = val.get("pool", "")

            drive_select.on("update:model-value", on_drive_selected)

            with ui.row().classes("w-full justify-between items-center mt-4 pt-3 border-t border-slate-200"):
                def clear_bay():
                    slot: Optional[BaySlot] = selected_slot_data.get("slot")
                    if slot:
                        slot.serial = None
                        slot.model = None
                        slot.device_path = None
                        slot.capacity = None
                        slot.pool = None
                        slot.temp = None
                        slot.address = None
                        chassis_engine.save_config()
                        ui.notify(f"Cleared {slot.label}", type="info")
                        render_editor.refresh()
                        slot_dialog.close()

                ui.button("Clear Bay", on_click=clear_bay, color="red").props("flat")

                with ui.row().classes("gap-2"):
                    ui.button("Cancel", on_click=slot_dialog.close).props("flat color=grey")

                    def save_bay():
                        slot: Optional[BaySlot] = selected_slot_data.get("slot")
                        if slot:
                            slot.label = lbl_input.value.strip() or slot.label
                            slot.serial = serial_input.value.strip() or None
                            slot.model = model_input.value.strip() or None
                            slot.device_path = dev_input.value.strip() or None
                            slot.pool = pool_input.value.strip() or None

                            chassis_engine.save_config()
                            ui.notify(f"Updated {slot.label}", type="positive")
                            render_editor.refresh()
                            slot_dialog.close()

                    ui.button("Save", on_click=save_bay).classes("bg-slate-800 text-white")

    async def open_slot_editor(comp: Compartment, slot_idx: int):
        # Safe relative array lookup
        if slot_idx < 0 or slot_idx >= len(comp.slots):
            ui.notify(f"Invalid slot index {slot_idx}", type="negative")
            return

        slot = comp.slots[slot_idx]
        selected_slot_data["comp"] = comp
        selected_slot_data["slot"] = slot
        selected_slot_data["idx"] = slot_idx

        dlg_title.text = f"Configure {comp.name} — {slot.label}"
        lbl_input.value = slot.label or f"Bay {slot_idx:02d}"
        serial_input.value = slot.serial or ""
        model_input.value = slot.model or ""
        dev_input.value = slot.device_path or ""
        pool_input.value = slot.pool or ""

        # Populate drive selector options
        disks = await hal.get_disks()
        opts = {}
        for d in disks:
            label = f"{d.device_path} ({d.capacity_human}) - {d.model} [{d.serial}]"
            opts[label] = {
                "serial": d.serial,
                "model": d.model,
                "device_path": d.device_path,
                "pool": d.pool or "",
            }
        drive_select.options = opts
        drive_select.value = None

        slot_dialog.open()

    # -------------------------------------------------------------------------
    # Main Reactive Editor Canvas
    # -------------------------------------------------------------------------
    @ui.refreshable
    def render_editor():
        config: ChassisConfig = chassis_engine.config

        with ui.column().classes("w-full max-w-[1440px] mx-auto p-4 md:p-6 gap-6"):

            # Header & Control Hub
            with ui.card().classes("w-full p-6 bg-white shadow-sm rounded-xl border border-slate-200"):
                with ui.row().classes("w-full justify-between items-center flex-wrap gap-4"):
                    with ui.column().classes("gap-1"):
                        ui.label("Physical Chassis & Bay Layout").classes("text-2xl font-black text-slate-800 tracking-tight")
                        ui.label("Configure physical enclosures, column-major silkscreens, and slot mappings").classes("text-sm text-slate-500")

                    with ui.row().classes("items-center gap-3"):
                        # Preset Selector
                        presets = {
                            "supermicro_36bay_4u": "Supermicro 36-Bay 4U (SC847)",
                            "supermicro_12_4_2": "Supermicro 12+4+2 (4U)",
                            "supermicro_24bay_4u": "Supermicro 24-Bay (2U/4U)",
                            "supermicro_12bay_2u": "Supermicro 12-Bay (2U/3U)",
                        }
                        preset_dropdown = ui.select(
                            options=presets,
                            value="supermicro_36bay_4u" if len(config.compartments) >= 2 and any(c.id == "rear" for c in config.compartments) else "supermicro_12_4_2",
                            label="Chassis Preset"
                        ).classes("w-64")

                        async def apply_preset():
                            selected = preset_dropdown.value
                            if hasattr(ChassisPresets, selected):
                                new_cfg = getattr(ChassisPresets, selected)()
                                new_cfg.name = config.name or new_cfg.name
                                new_cfg.rack_location = config.rack_location
                                chassis_engine.config = new_cfg

                                # Automatically populate with live hardware telemetry
                                disks = await hal.get_disks()
                                lsi_slots, hba_serials = ChassisLocator.scan_lsi_controllers()
                                onboard_slots = ChassisLocator.scan_motherboard_direct_drives(hba_serials, disks)
                                ChassisLocator.populate_chassis_with_hardware(new_cfg, lsi_slots, onboard_slots, disks)

                                chassis_engine.save_config()
                                ui.notify(f"Applied {presets.get(selected, selected)} preset!", type="positive")
                                render_editor.refresh()

                        ui.button("Apply Preset", on_click=apply_preset).props("outline color=primary")

                        # Auto-Detect Button
                        auto_btn = ui.button("Auto-Detect Backplane & Bays").classes("bg-blue-600 text-white font-medium")

                        async def run_auto_detect():
                            auto_btn.props("loading")
                            disks = await hal.get_disks()
                            pools = await hal.get_zpools()

                            lsi_slots, hba_serials = ChassisLocator.scan_lsi_controllers()
                            onboard_slots = ChassisLocator.scan_motherboard_direct_drives(hba_serials, disks)
                            auto_btn.props(remove="loading")

                            if not lsi_slots and not onboard_slots:
                                ui.notify("No hardware controllers or backplane slots could be detected.", type="warning")
                                return

                            new_cfg, msg = ChassisLocator.auto_detect_chassis(disks, pools, lsi_slots, onboard_slots)
                            if new_cfg:
                                if config.name:
                                    new_cfg.name = config.name
                                if config.rack_location:
                                    new_cfg.rack_location = config.rack_location

                                chassis_engine.config = new_cfg
                                chassis_engine.save_config()
                                ui.notify(msg, type="positive")
                                render_editor.refresh()

                        auto_btn.on_click(run_auto_detect)

                # Chassis Details Form
                with ui.row().classes("w-full grid grid-cols-1 md:grid-cols-3 gap-4 mt-4 pt-4 border-t border-slate-100"):
                    name_input = ui.input(
                        label="System / Chassis Name",
                        value=config.name or "Primary Storage Head",
                    ).classes("w-full")

                    rack_input = ui.input(
                        label="Rack Location",
                        value=config.rack_location or "Rack A - RU 18-21",
                    ).classes("w-full")

                    def save_chassis_metadata():
                        config.name = name_input.value.strip()
                        config.rack_location = rack_input.value.strip()
                        chassis_engine.save_config()
                        ui.notify("Saved chassis settings", type="positive")

                    name_input.on("blur", save_chassis_metadata)
                    rack_input.on("blur", save_chassis_metadata)

            # -----------------------------------------------------------------
            # Compartment Visual Grids
            # -----------------------------------------------------------------
            if not config.compartments:
                with ui.card().classes("w-full p-12 text-center bg-white rounded-xl border border-slate-200"):
                    ui.icon("inventory_2", size="48px").classes("text-slate-400 mx-auto mb-2")
                    ui.label("No compartments configured.").classes("text-lg font-bold text-slate-700")
                    ui.label("Click 'Apply Preset' or 'Auto-Detect Backplane & Bays' above to generate layout.").classes("text-sm text-slate-500 mb-4")
            else:
                for comp_idx, comp in enumerate(config.compartments):
                    # Ensure comp.slots array matches comp.rows * comp.cols without index errors
                    _sync_compartment_slots(comp)

                    with ui.card().classes("w-full p-6 bg-white shadow-sm rounded-xl border border-slate-200"):
                        # Compartment Title Bar
                        with ui.row().classes("w-full justify-between items-center mb-4 flex-wrap gap-2"):
                            with ui.row().classes("items-center gap-3"):
                                icon_name = "dns" if comp.id == "front" else ("view_in_ar" if comp.is_internal else "storage")
                                ui.icon(icon_name, size="24px").classes("text-slate-700")
                                ui.label(comp.name).classes("text-xl font-bold text-slate-800")

                                # Compartment Badge
                                badge_text = f"{comp.cols} Cols × {comp.rows} Rows ({len(comp.slots)} Bays)"
                                ui.badge(badge_text, color="slate").props("outline")

                                if comp.is_internal:
                                    ui.badge("Internal Sleds", color="amber").props("outline")

                            with ui.row().classes("gap-2 items-center"):
                                def make_delete_comp(target_idx: int):
                                    def delete_comp():
                                        if 0 <= target_idx < len(config.compartments):
                                            removed = config.compartments.pop(target_idx)
                                            chassis_engine.save_config()
                                            ui.notify(f"Removed {removed.name}", type="info")
                                            render_editor.refresh()
                                    return delete_comp

                                ui.button(icon="delete", on_click=make_delete_comp(comp_idx)).props("flat dense color=red")

                        # Grid Visualizer: Enforce strict Column-Major Silkscreen Geometry
                        # Horizontal scroll container ensures no wrapping happens on narrower displays
                        with ui.element("div").classes("w-full overflow-x-auto pb-4"):
                            grid_style = f"display: grid; grid-template-columns: repeat({comp.cols}, 175px); grid-template-rows: repeat({comp.rows}, 125px); gap: 10px;"
                            with ui.element("div").style(grid_style):
                                for row in range(comp.rows):
                                    for col in range(comp.cols):
                                        # Strict Column-Major Silkscreen Mapping: slot_idx = col * rows + row
                                        slot_idx = col * comp.rows + row

                                        if slot_idx < len(comp.slots):
                                            slot = comp.slots[slot_idx]
                                            is_occupied = bool(slot.device_path or slot.serial)

                                            # Bay Card Styling
                                            card_bg = "bg-slate-50 border-slate-300 hover:border-blue-400" if is_occupied else "bg-slate-100/60 border-dashed border-slate-300 hover:border-slate-400"
                                            card_cursor = "cursor-pointer"

                                            with ui.card().classes(
                                                f"w-[175px] h-[125px] p-2 rounded-lg border flex flex-col justify-between {card_bg} {card_cursor} transition-all shadow-none select-none"
                                            ):
                                                # Click to configure bay
                                                def make_click_handler(c=comp, s_i=slot_idx):
                                                    return lambda: open_slot_editor(c, s_i)

                                                ui.button().classes("absolute inset-0 opacity-0").on("click", make_click_handler())

                                                # Header: Bay Silkscreen Label + Address
                                                with ui.row().classes("w-full justify-between items-center no-wrap"):
                                                    ui.label(slot.label or f"Bay {slot_idx:02d}").classes("text-xs font-bold text-slate-700 truncate")
                                                    if slot.temp:
                                                        ui.badge(f"{slot.temp}°C", color="emerald" if slot.temp < 45 else "red").classes("text-[10px] px-1 py-0")
                                                    elif is_occupied:
                                                        ui.badge("OK", color="blue").classes("text-[10px] px-1 py-0")

                                                # Body: Device info or Empty status
                                                if is_occupied:
                                                    with ui.column().classes("gap-0 leading-tight w-full overflow-hidden"):
                                                        ui.label(slot.device_path or "Assigned").classes("text-xs font-mono font-bold text-blue-700 truncate")
                                                        ui.label(slot.capacity or slot.model or "Unknown").classes("text-[11px] text-slate-600 truncate")
                                                        if slot.serial:
                                                            ui.label(slot.serial).classes("text-[10px] font-mono text-slate-400 truncate")

                                                    # Footer: Pool badge
                                                    with ui.row().classes("w-full justify-between items-center text-[10px] text-slate-500 pt-1 border-t border-slate-200/60"):
                                                        pool_txt = f"[{slot.pool}]" if slot.pool else "No Pool"
                                                        ui.label(pool_txt).classes("font-semibold text-slate-600 truncate")
                                                        if slot.address:
                                                            ui.label(slot.address).classes("text-[9px] text-slate-400")
                                                else:
                                                    with ui.column().classes("w-full h-full justify-center items-center"):
                                                        ui.label("EMPTY").classes("text-[11px] font-bold text-slate-400 tracking-wider")

                        # Quick Compartment Geometry Resizer
                        with ui.expansion("Compartment Dimensions & Layout Settings").classes("w-full mt-2 text-sm text-slate-600"):
                            with ui.row().classes("items-center gap-4 p-2"):
                                name_edit = ui.input("Name", value=comp.name).classes("w-60")
                                cols_edit = ui.number("Columns", value=comp.cols, min=1, max=12).classes("w-28")
                                rows_edit = ui.number("Rows", value=comp.rows, min=1, max=12).classes("w-28")
                                int_edit = ui.checkbox("Internal / Non-Hotswap", value=comp.is_internal)

                                def save_geometry(c=comp, n=name_edit, co=cols_edit, ro=rows_edit, ie=int_edit):
                                    c.name = n.value.strip() or c.name
                                    c.cols = int(co.value or c.cols)
                                    c.rows = int(ro.value or c.rows)
                                    c.is_internal = bool(ie.value)
                                    _sync_compartment_slots(c)
                                    chassis_engine.save_config()
                                    ui.notify(f"Updated {c.name} dimensions", type="positive")
                                    render_editor.refresh()

                                ui.button("Apply Changes", on_click=save_geometry).props("dense outline color=primary")

    # Initial Render
    render_editor()
