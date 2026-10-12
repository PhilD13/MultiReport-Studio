import re
import logging
from typing import List, Dict, Optional, Any, Tuple
from nicegui import ui

# Robust import handling for ChassisEngine / chassis_engine instance
from src.core.chassis import engine as chassis_module
from src.core.chassis.engine import ChassisEngine

if hasattr(chassis_module, "chassis_engine"):
    chassis_engine = getattr(chassis_module, "chassis_engine")
else:
    chassis_engine = ChassisEngine()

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


def render_case_builder_view(container=None):
    """Primary Case Builder / Physical Chassis & Bay Layout View.

    Exported for src/ui/views/config_hub.py.
    """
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
                    _sync_compartment_slots(comp)

                    with ui.card().classes("w-full p-6 bg-white shadow-sm rounded-xl border border-slate-200"):
                        # Compartment Title Bar
                        with ui.row().classes("w-full justify-between items-center mb-4 flex-wrap gap-2"):
                            with ui.row().classes("items-center gap-3"):
                                icon_name = "dns" if comp.id == "front" else ("view_in_ar" if comp.is_internal else "storage")
                                ui.icon(icon_name, size="24px").classes("text-slate-700")
                                ui.label(comp.name).classes("text-xl font-bold text-slate-800")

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

                        # Grid Visualizer: Strictly Non-Wrapping Column-Major Grid
                        with ui.element("div").classes("w-full overflow-x-auto pb-4"):
                            grid_style = f"display: grid; grid-template-columns: repeat({comp.cols}, 175px); grid-template-rows: repeat({comp.rows}, 125px); gap: 10px;"
                            with ui.element("div").style(grid_style):
                                for row in range(comp.rows):
                                    for col in range(comp.cols):
