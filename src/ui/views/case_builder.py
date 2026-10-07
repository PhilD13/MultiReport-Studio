import asyncio
from nicegui import ui

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.core.chassis import (
    ChassisEngine,
    ChassisPresets,
    ChassisConfig,
    SlotType,
    ChassisRenderer,
    BaySlot,
)


def render_case_builder_view(config_mgr: ConfigManager, hal: StorageHardwareBackend, chassis_engine: ChassisEngine):
    config = chassis_engine.config

    preset_map = {
        "Supermicro 12+4+2": ChassisPresets.supermicro_12_4_2,
        "Standard 8-Bay 2U": ChassisPresets.standard_8bay_2u,
        "Standard 16-Bay 3U": ChassisPresets.standard_16bay_3u,
        "45Drives Storinator S45": ChassisPresets.storinator_s45,
        "204-Bay High-Density Cluster": ChassisPresets.multi_enclosure_204bay,
    }

    with ui.column().classes("w-full gap-4"):

        # Top Action Bar
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("inventory_2", size="1.8rem").classes("text-slate-800")
                    ui.label("Chassis & Drive Bay Layout Builder").classes("text-xl font-bold text-slate-800")

                with ui.row().classes("items-center gap-2"):
                    def save_layout():
                        chassis_engine.save_config()
                        ui.notify("Chassis layout saved and synced to Disk_layout.html!", type="positive")
                        render_editor.refresh()

                    ui.button("Save Chassis Layout", icon="save", on_click=save_layout).props("color=primary dense")

        # Chassis & Rack Location Metadata Card
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("Chassis Metadata & Rack Location").classes("font-bold text-base text-slate-800 mb-2")

            with ui.row().classes("w-full gap-4 items-center flex-wrap"):
                ui.input(
                    label="Chassis / Server Display Name",
                    value=config.name
                ).bind_value(config, "name").classes("w-72").props("dense outlined")

                ui.input(
                    label="Rack Physical Location",
                    placeholder="e.g. Rack 01 (U14 - U17)",
                    value=config.rack_location
                ).bind_value(config, "rack_location").classes("w-72").props("dense outlined")

                # Preset Selector
                with ui.row().classes("items-center gap-2 ml-auto"):
                    preset_select = ui.select(
                        options=list(preset_map.keys()),
                        value="Supermicro 12+4+2",
                        label="Chassis Preset"
                    ).classes("w-60").props("dense outlined")

                    def apply_preset():
                        factory = preset_map.get(preset_select.value)
                        if factory:
                            new_cfg = factory()
                            new_cfg.name = config.name
                            new_cfg.rack_location = config.rack_location
                            chassis_engine.config = new_cfg
                            chassis_engine.save_config()
                            ui.notify(f"Applied preset: {preset_select.value}", type="info")
                            render_editor.refresh()

                    ui.button("Apply Preset", icon="view_quilt", on_click=apply_preset).props("dense flat color=secondary")

        # Interactive Drive Assignment Editor
        editor_container = ui.column().classes("w-full gap-4")

        @ui.refreshable
        async def render_editor():
            editor_container.clear()
            disks = await hal.get_disks()
            pools = await hal.get_zpools()

            # Enrich slots with live data
            chassis_engine.enrich_with_telemetry(disks, pools)
            cfg = chassis_engine.config

            # Build options for drive selector: { serial: "sda (ST8000... - 8TB) [Pool1]" }
            disk_options = {"": "— Unassigned / Empty Bay —"}
            for d in disks:
                pool_name = "No Pool"
                for p in pools:
                    if any(d.name in str(v) for v in p.vdevs):
                        pool_name = p.name
                        break
                disk_options[d.serial] = f"{d.name} ({d.model} - {d.capacity_human}) [{pool_name}]"

            with editor_container:
                for comp in cfg.compartments:
                    with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
                        # Compartment Title Bar
                        with ui.row().classes("justify-between items-center w-full mb-3 border-b pb-2"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("dns" if not comp.is_internal else "memory", size="1.4rem").classes("text-blue-700")
                                ui.label(comp.name).classes("font-bold text-base text-slate-800")
                                tag_text = "INTERNAL (LID REQUIRED)" if comp.is_internal else "HOT-SWAP"
                                ui.badge(tag_text, color="amber-9" if comp.is_internal else "blue-8").props("text-color=white text-xs")

                            ui.label(f"Grid: {comp.rows} rows × {comp.cols} cols ({len(comp.slots)} bays)").classes("text-xs text-slate-500 font-semibold")

                        # Slots Assignment Grid
                        with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3"):
                            for slot in comp.slots:
                                with ui.card().classes("p-3 bg-slate-50 border border-slate-200 shadow-2xs rounded"):
                                    with ui.row().classes("justify-between items-center w-full mb-1"):
                                        ui.input(value=slot.slot_id).bind_value(slot, "slot_id").classes("w-28").props("dense outlined text-xs")

                                        # Slot Type dropdown (Hotswap, SATADOM, M.2)
                                        ui.select(
                                            options=[t.value for t in SlotType],
                                            value=slot.slot_type.value
                                        ).on_value_change(
                                            lambda e, s=slot: setattr(s, "slot_type", SlotType(e.value))
                                        ).classes("w-28").props("dense outlined text-xs")

                                    # Drive Selector Dropdown
                                    def assign_drive(selected_serial, target_slot=slot):
                                        target_slot.serial = selected_serial
                                        if selected_serial:
                                            d = next((x for x in disks if x.serial == selected_serial), None)
                                            if d:
                                                target_slot.device_path = d.device_path
                                                target_slot.model = d.model
                                                target_slot.capacity = d.capacity_human
                                                target_slot.temp = d.temperature_c if d.temperature_c > 0 else None
                                        else:
                                            target_slot.device_path = ""
                                            target_slot.model = ""
                                            target_slot.capacity = ""
                                            target_slot.pool = ""
                                            target_slot.temp = None

                                    ui.select(
                                        options=disk_options,
                                        value=slot.serial if slot.serial in disk_options else "",
                                        label="Assigned Drive",
                                        on_change=lambda e, s=slot: assign_drive(e.value, s)
                                    ).classes("w-full mt-1").props("dense outlined text-xs")

                                    if slot.is_occupied:
                                        with ui.row().classes("justify-between items-center w-full text-[11px] text-slate-500 mt-1"):
                                            ui.label(f"Dev: /dev/{slot.device_path.replace('/dev/', '')}").classes("font-mono font-bold text-blue-700")
                                            temp_str = f"{slot.temp}°C" if slot.temp else "—"
                                            ui.label(f"Temp: {temp_str}").classes("font-semibold")

                # Live Visual Preview Section
                ui.label("Live Layout & Email Preview").classes("text-lg font-bold text-slate-800 mt-4")
                ChassisRenderer.render_gui_chassis(cfg)

        ui.timer(0.2, render_editor, once=True)
