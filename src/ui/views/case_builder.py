import uuid
import asyncio
from nicegui import ui

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.core.chassis import (
    ChassisEngine,
    ChassisPresets,
    ChassisConfig,
    Compartment,
    SlotType,
    ChassisRenderer,
    BaySlot,
)


def render_case_builder_view(config_mgr: ConfigManager, hal: StorageHardwareBackend, chassis_engine: ChassisEngine):
    config = chassis_engine.config

    preset_map = {
        "Supermicro 36-Bay 4U (24 Front + 12 Rear)": ChassisPresets.supermicro_36bay_4u,
        "Supermicro 12+4+2 (4U)": ChassisPresets.supermicro_12_4_2,
        "Standard 24-Bay 4U (Front Only)": ChassisPresets.standard_24bay_4u,
        "Standard 16-Bay 3U": ChassisPresets.standard_16bay_3u,
        "Standard 8-Bay 2U": ChassisPresets.standard_8bay_2u,
        "45Drives Storinator S45 (45 Bays)": ChassisPresets.storinator_s45,
        "204-Bay High-Density Cluster": ChassisPresets.multi_enclosure_204bay,
    }

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar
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

                    ui.button("Add Custom Compartment", icon="add_box", on_click=lambda: add_comp_dialog.open()).props("dense flat color=secondary")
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

                # Preset Selector Dropdown
                with ui.row().classes("items-center gap-2 ml-auto"):
                    preset_select = ui.select(
                        options=list(preset_map.keys()),
                        value="Supermicro 36-Bay 4U (24 Front + 12 Rear)",
                        label="Chassis Preset"
                    ).classes("w-72").props("dense outlined")

                    def apply_preset():
                        factory = preset_map.get(preset_select.value)
                        if factory:
                            new_cfg = factory()
                            new_cfg.name = config.name or new_cfg.name
                            new_cfg.rack_location = config.rack_location
                            chassis_engine.config = new_cfg
                            chassis_engine.save_config()
                            ui.notify(f"Applied preset: {preset_select.value}", type="info")
                            render_editor.refresh()

                    ui.button("Apply Preset", icon="view_quilt", on_click=apply_preset).props("dense flat color=secondary")

        # =========================================================
        # DIALOG: ADD CUSTOM COMPARTMENT
        # =========================================================
        with ui.dialog() as add_comp_dialog, ui.card().classes("w-[520px] p-6 gap-3 border border-slate-300 shadow-2xl"):
            ui.label("Add Custom Compartment").classes("text-lg font-bold text-slate-800")
            ui.label("Define a custom chassis section, drawer, or internal boot area.").classes("text-xs text-slate-500 mb-2")

            comp_name_in = ui.input(label="Compartment Title", value="Custom Bays").classes("w-full").props("dense outlined")
            comp_rack_in = ui.input(label="Rack Unit / Location Tag (Optional)", placeholder="e.g. U14-U17").classes("w-full").props("dense outlined")
            comp_internal_cb = ui.checkbox("Internal Device / Lid Required (e.g. SATADOM / Sleds)", value=False).props("dense")

            with ui.row().classes("w-full gap-4"):
                comp_rows_in = ui.number("Rows", value=3, min=1, max=20).classes("flex-1").props("dense outlined")
                comp_cols_in = ui.number("Columns", value=4, min=1, max=20).classes("flex-1").props("dense outlined")

            with ui.row().classes("w-full gap-4"):
                comp_prefix_in = ui.input("Bay Label Prefix", value="Bay ").classes("flex-1").props("dense outlined")
                comp_start_in = ui.number("Start Numbering At", value=1, min=0).classes("flex-1").props("dense outlined")

            with ui.row().classes("justify-end w-full gap-2 mt-4"):
                ui.button("Cancel", on_click=add_comp_dialog.close).props("flat dense")

                def create_custom_compartment():
                    rows = int(comp_rows_in.value or 1)
                    cols = int(comp_cols_in.value or 1)
                    prefix = comp_prefix_in.value or "Bay "
                    start_num = int(comp_start_in.value or 1)

                    generated_slots = []
                    for i in range(rows * cols):
                        slot_num = start_num + i
                        slot_type = SlotType.SATADOM if comp_internal_cb.value else SlotType.HOTSWAP_BAY
                        generated_slots.append(
                            BaySlot(
                                slot_id=f"{prefix}{slot_num:02d}",
                                slot_type=slot_type
                            )
                        )

                    new_comp = Compartment(
                        id=f"comp_{uuid.uuid4().hex[:6]}",
                        name=comp_name_in.value.strip() or "Custom Section",
                        rack_unit=comp_rack_in.value.strip(),
                        is_internal=comp_internal_cb.value,
                        rows=rows,
                        cols=cols,
                        slots=generated_slots
                    )

                    chassis_engine.config.compartments.append(new_comp)
                    chassis_engine.save_config()
                    add_comp_dialog.close()
                    ui.notify(f"Added compartment '{new_comp.name}' with {len(generated_slots)} bays!", type="positive")
                    render_editor.refresh()

                ui.button("Create Compartment", icon="check", on_click=create_custom_compartment).props("color=primary dense")

        # Interactive Drive Assignment Editor
        editor_container = ui.column().classes("w-full gap-4")

        @ui.refreshable
        async def render_editor():
            editor_container.clear()
            disks = await hal.get_disks()
            pools = await hal.get_zpools()

            chassis_engine.enrich_with_telemetry(disks, pools)
            cfg = chassis_engine.config

            # Build drive selector map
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
                        with ui.row().classes("justify-between items-center w-full mb-3 border-b pb-2"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("dns" if not comp.is_internal else "memory", size="1.4rem").classes("text-blue-700")
                                ui.label(comp.name).classes("font-bold text-base text-slate-800")
                                tag_text = "INTERNAL (LID REQUIRED)" if comp.is_internal else "HOT-SWAP"
                                ui.badge(tag_text, color="amber-9" if comp.is_internal else "blue-8").props("text-color=white text-xs")

                            with ui.row().classes("items-center gap-2"):
                                ui.label(f"Grid: {comp.rows} rows × {comp.cols} cols ({len(comp.slots)} bays)").classes("text-xs text-slate-500 font-semibold")

                                def delete_comp(target_comp=comp):
                                    cfg.compartments.remove(target_comp)
                                    chassis_engine.save_config()
                                    ui.notify(f"Removed '{target_comp.name}'", type="info")
                                    render_editor.refresh()

                                ui.button(icon="delete", on_click=delete_comp).props("flat dense color=red text-xs").tooltip("Delete this compartment")

                        # Slots Grid
                        with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3"):
                            for slot in comp.slots:
                                with ui.card().classes("p-3 bg-slate-50 border border-slate-200 shadow-2xs rounded"):
                                    with ui.row().classes("justify-between items-center w-full mb-1"):
                                        ui.input(value=slot.slot_id).bind_value(slot, "slot_id").classes("w-28").props("dense outlined text-xs")

                                        ui.select(
                                            options=[t.value for t in SlotType],
                                            value=slot.slot_type.value
                                        ).on_value_change(
                                            lambda e, s=slot: setattr(s, "slot_type", SlotType(e.value))
                                        ).classes("w-28").props("dense outlined text-xs")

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
