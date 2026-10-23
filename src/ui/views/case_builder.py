"""
src/ui/views/case_builder.py
Interactive Chassis & Drive Bay Layout Builder.
Supports automated backplane topology scanning, Supermicro SC847/CSE829 geometry,
Dell PowerEdge R740xd series catalog, drift audit tracking, and saving custom presets.
"""

import uuid
import asyncio
import re
from typing import Optional, List, Dict, Tuple, Set, Any
from nicegui import ui

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry
from src.core.chassis import (
    ChassisEngine,
    ChassisCatalog,
    ChassisConfig,
    Compartment,
    SlotType,
    ChassisRenderer,
    BaySlot,
    ChassisLocator,
)
from src.core.chassis.drift import (
    ChassisDriftAuditor,
    ChassisDriftSummary,
    SlotDriftReport,
    DriftType,
)
from src.core.chassis.locator import (
    DiscoveredHardwareSlot,
    DiscoveredController,
    normalize_serial,
    serials_match,
)


def render_case_builder_view(
    config_mgr: Optional[ConfigManager] = None,
    hal: Optional[StorageHardwareBackend] = None,
    chassis_engine: Optional[ChassisEngine] = None,
    *args,
    **kwargs,
):
    """Renders the comprehensive chassis builder, hardware detector, and catalog mapper."""

    if not config_mgr or not hal or not chassis_engine:
        from src.config.manager import ConfigManager
        from src.hal.live import HostSystemBackend
        from src.hal.simulator import SimulatorBackend
        from src.core.chassis import ChassisEngine

        cfg_m = ConfigManager()
        h = (
            SimulatorBackend()
            if cfg_m.config.system.simulator_mode
            else HostSystemBackend()
        )
        ce = ChassisEngine()
        config_mgr = config_mgr or cfg_m
        hal = hal or h
        chassis_engine = chassis_engine or ce

    config = config_mgr.config

    drift_state: Dict[str, Any] = {"summary": None, "live_slots": []}
    detected_state: Dict[str, Any] = {
        "lsi_slots": [],
        "onboard_slots": [],
        "all_live": [],
        "controllers": [],
        "rec_cfg": None,
        "rec_msg": "",
        "disks": [],
        "pools": [],
    }

    # State for vendor and model preset selectors
    vendor_options = ["All Vendors"] + ChassisCatalog.get_vendors()
    preset_selection = {
        "vendor": "All Vendors",
        "model_id": "",
    }

    with ui.column().classes("w-full gap-4"):

        # =========================================================
        # 1. TOP CONTROL BAR
        # =========================================================
        with ui.card().classes(
            "w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"
        ):
            with ui.row().classes(
                "justify-between items-center w-full flex-wrap gap-3"
            ):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("inventory_2", size="1.8rem").classes(
                        "text-slate-800"
                    )
                    with ui.column().classes("gap-0"):
                        ui.label(
                            "Chassis & Drive Bay Layout Builder"
                        ).classes("text-xl font-bold text-slate-800")
                        ui.label(
                            "Select enterprise vendor presets or auto-detect physical backplanes."
                        ).classes("text-xs text-slate-500")

                with ui.row().classes("items-center gap-2"):

                    async def run_auto_detect():
                        auto_btn.props("loading")
                        disks = await hal.get_disks()
                        pools = await hal.get_zpools()

                        scan_res = ChassisLocator.scan_lsi_controllers()
                        lsi_slots = scan_res[0]
                        hba_serials = scan_res[1]
                        controllers = scan_res[2] if len(scan_res) == 3 else []

                        if not lsi_slots:
                            lsi_slots = ChassisLocator.scan_sysfs_scsi_fallback()
                            hba_serials = {s.serial for s in lsi_slots}

                        onboard_slots = (
                            ChassisLocator.scan_motherboard_direct_drives(
                                hba_serials
                            )
                        )
                        all_live = lsi_slots + onboard_slots

                        auto_btn.props(remove="loading")

                        if not all_live:
                            ui.notify(
                                "No hardware controllers or backplane slots could be detected.",
                                type="warning",
                            )
                            return

                        rec_cfg, rec_msg = ChassisLocator.auto_detect_chassis(
                            disks, pools
                        )

                        detected_state.update(
                            lsi_slots=lsi_slots,
                            onboard_slots=onboard_slots,
                            all_live=all_live,
                            controllers=controllers,
                            rec_cfg=rec_cfg,
                            rec_msg=rec_msg,
                            disks=disks,
                            pools=pools,
                        )

                        render_discovery_modal()
                        auto_detect_dialog.open()

                    auto_btn = ui.button(
                        "Auto-Detect Backplane & Bays",
                        icon="auto_fix_high",
                        on_click=run_auto_detect,
                    ).props("dense flat color=indigo text-xs")

                    async def run_drift_check():
                        drift_btn.props("loading")
                        scan_res = ChassisLocator.scan_lsi_controllers()
                        lsi_slots = scan_res[0]
                        hba_serials = scan_res[1]

                        if not lsi_slots:
                            lsi_slots = ChassisLocator.scan_sysfs_scsi_fallback()
                            hba_serials = {s.serial for s in lsi_slots}

                        onboard_slots = (
                            ChassisLocator.scan_motherboard_direct_drives(
                                hba_serials
                            )
                        )
                        live_all = lsi_slots + onboard_slots

                        summary = ChassisDriftAuditor.audit_drift(
                            chassis_engine.config, live_all
                        )
                        drift_state["summary"] = summary
                        drift_state["live_slots"] = live_all
                        drift_btn.props(remove="loading")

                        render_drift_banner.refresh()
                        if summary.has_drift:
                            ui.notify(
                                f"Hardware drift detected ({summary.moved_count} moved, "
                                f"{summary.replaced_count} replaced, {summary.missing_count} missing).",
                                type="warning",
                            )
                        else:
                            ui.notify(
                                "Physical hardware is perfectly aligned with saved layout.",
                                type="positive",
                            )

                    drift_btn = ui.button(
                        "Check Hardware Drift",
                        icon="fact_check",
                        on_click=run_drift_check,
                    ).props("dense flat color=teal text-xs")

                    ui.button(
                        "Save as New Preset",
                        icon="bookmark_add",
                        on_click=lambda: save_preset_dialog.open(),
                    ).props("dense flat color=purple-8 text-xs").tooltip(
                        "Save current layout as a reusable template in /config/user/presets/"
                    )

                    ui.button(
                        "Add Compartment",
                        icon="add_box",
                        on_click=lambda: add_comp_dialog.open(),
                    ).props("dense flat color=secondary text-xs")

                    def save_layout():
                        chassis_engine.save_config()
                        ui.notify(
                            "Chassis layout saved successfully!",
                            type="positive",
                        )
                        render_editor.refresh()

                    ui.button(
                        "Save Chassis Layout",
                        icon="save",
                        on_click=save_layout,
                    ).props("color=primary dense")

        # =========================================================
        # 2. DRIFT ALERT BANNER
        # =========================================================
        drift_banner_container = ui.column().classes("w-full")

        @ui.refreshable
        def render_drift_banner():
            drift_banner_container.clear()
            summary: Optional[ChassisDriftSummary] = drift_state["summary"]
            if not summary or not summary.has_drift:
                return

            with drift_banner_container:
                with ui.card().classes(
                    "w-full p-4 bg-amber-50 border-2 border-amber-400 rounded shadow-sm"
                ):
                    with ui.row().classes(
                        "justify-between items-center w-full flex-wrap gap-2"
                    ):
                        with ui.row().classes(
                            "items-center gap-2 text-amber-900 font-bold"
                        ):
                            ui.icon("warning", size="1.6rem").classes(
                                "text-amber-600"
                            )
                            ui.label("Physical Hardware Drift Detected").classes(
                                "text-base"
                            )
                            ui.badge(
                                f"{summary.moved_count} Moved | {summary.replaced_count} Replaced | {summary.missing_count} Missing",
                                color="amber-9",
                            ).props("text-color=white text-xs")

                        def resolve_drift():
                            ChassisDriftAuditor.apply_drift_resolution(
                                chassis_engine.config, drift_state["live_slots"]
                            )
                            chassis_engine.save_config()
                            drift_state["summary"] = None
                            render_drift_banner.refresh()
                            render_editor.refresh()
                            ui.notify(
                                "Updated saved layout to match current physical hardware positions!",
                                type="positive",
                            )

                        ui.button(
                            "Update Layout to Match Hardware",
                            icon="sync",
                            on_click=resolve_drift,
                        ).props("dense color=amber-9 text-xs")

                    ui.label(
                        "Discrepancies found between saved layout and physical backplane slots:"
                    ).classes("text-xs text-amber-800 mt-2 font-semibold")
                    with ui.column().classes("gap-1 mt-1"):
                        for r in summary.reports:
                            ui.label(f"• {r.details}").classes(
                                "text-xs font-mono text-amber-900"
                            )

        render_drift_banner()

        # =========================================================
        # 3. CHASSIS METADATA & TWO-TIER CATALOG PRESET PICKER
        # =========================================================
        with ui.card().classes(
            "w-full p-4 bg-white border border-slate-300 shadow-sm"
        ):
            ui.label("Chassis Metadata & Vendor Preset Catalog").classes(
                "font-bold text-base text-slate-800 mb-2"
            )

            with ui.row().classes("w-full gap-4 items-center flex-wrap"):
                name_input = ui.input(
                    label="Server Display Name",
                    value=chassis_engine.config.name,
                ).classes("w-64").props("dense outlined")
                name_input.bind_value(chassis_engine.config, "name")

                rack_input = ui.input(
                    label="Rack Physical Location",
                    placeholder="e.g. Rack 01 (U14 - U17)",
                    value=chassis_engine.config.rack_location,
                ).classes("w-64").props("dense outlined")
                rack_input.bind_value(chassis_engine.config, "rack_location")

                # Two-Tier Vendor -> Model Catalog Picker
                with ui.row().classes("items-center gap-2 ml-auto flex-wrap"):
                    vendor_select = ui.select(
                        options=vendor_options,
                        value="All Vendors",
                        label="Vendor Catalog",
                    ).classes("w-44").props("dense outlined")

                    def get_available_models(v_filter: str) -> Dict[str, str]:
                        presets = ChassisCatalog.get_presets_by_vendor(v_filter)
                        return {p.id: f"{p.model_name} [{p.form_factor}]" for p in presets}

                    model_options = get_available_models(vendor_select.value)
                    initial_model = list(model_options.keys())[0] if model_options else ""

                    model_select = ui.select(
                        options=model_options,
                        value=initial_model,
                        label="Chassis Model Preset",
                    ).classes("w-80").props("dense outlined")

                    def on_vendor_changed(v_val):
                        new_models = get_available_models(v_val)
                        model_select.options = new_models
                        if new_models:
                            model_select.value = list(new_models.keys())[0]
                        else:
                            model_select.value = ""
                        model_select.update()

                    vendor_select.on_value_change(lambda e: on_vendor_changed(e.value))

                    def apply_catalog_preset():
                        if not model_select.value:
                            ui.notify("Please select a chassis preset.", type="warning")
                            return
                        template = ChassisCatalog.get_preset_by_id(model_select.value)
                        if template:
                            template.name = chassis_engine.config.name or template.name
                            template.rack_location = chassis_engine.config.rack_location
                            chassis_engine.config = template
                            chassis_engine.save_config()
                            ui.notify(
                                f"Applied preset: {template.model_name}",
                                type="positive",
                            )
                            render_editor.refresh()

                    ui.button(
                        "Apply Preset",
                        icon="view_quilt",
                        on_click=apply_catalog_preset,
                    ).props("dense flat color=secondary")

        # =========================================================
        # 4. MODAL: AUTO-DISCOVERY & TOPOLOGY REVIEW
        # =========================================================
        with ui.dialog() as auto_detect_dialog, ui.card().classes(
            "w-[780px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"
        ):
            with ui.row().classes("items-center gap-2 border-b pb-2 w-full"):
                ui.icon("auto_fix_high", size="1.8rem").classes(
                    "text-indigo-600"
                )
                with ui.column().classes("gap-0"):
                    ui.label("Backplane & Controller Auto-Discovery").classes(
                        "text-lg font-bold text-slate-800"
                    )
                    ui.label(
                        "Review discovered controllers, backplanes, and catalog recommendations."
                    ).classes("text-xs text-slate-500")

            discovery_modal_body = ui.column().classes("w-full gap-3 my-2")

            def render_discovery_modal():
                discovery_modal_body.clear()
                with discovery_modal_body:
                    controllers: List[DiscoveredController] = detected_state[
                        "controllers"
                    ]
                    all_live: List[DiscoveredHardwareSlot] = detected_state[
                        "all_live"
                    ]
                    rec_msg: str = detected_state["rec_msg"]

                    ui.label(
                        "Detected Storage Controllers"
                    ).classes("font-bold text-xs text-slate-700")
                    with ui.row().classes("w-full gap-2 flex-wrap"):
                        if controllers:
                            for ctrl in controllers:
                                bg_c = (
                                    "bg-green-50 border-green-300"
                                    if ctrl.is_active
                                    else "bg-slate-100 border-slate-300"
                                )
                                badge_c = "green-8" if ctrl.is_active else "slate"
                                stat_txt = (
                                    f"{ctrl.drive_count} Drives"
                                    if ctrl.is_active
                                    else "Standby / Empty"
                                )
                                with ui.card().classes(
                                    f"p-2 border {bg_c} rounded shadow-2xs flex-1 min-w-[200px]"
                                ):
                                    with ui.row().classes(
                                        "justify-between items-center w-full"
                                    ):
                                        ui.label(
                                            f"{ctrl.tool.upper()} [Index {ctrl.index}]"
                                        ).classes(
                                            "font-bold text-xs text-slate-800"
                                        )
                                        ui.badge(
                                            stat_txt, color=badge_c
                                        ).props(
                                            "text-color=white text-[10px]"
                                        )
                                    enc_str = (
                                        ", ".join(
                                            f"Enc:{e}"
                                            for e in sorted(ctrl.enclosures)
                                        )
                                        if ctrl.enclosures
                                        else "No Enclosures"
                                    )
                                    ui.label(enc_str).classes(
                                        "text-[10px] text-slate-500 font-mono mt-1"
                                    )
                        else:
                            ui.label(
                                "Direct SAS/SATA/NVMe discovery active"
                            ).classes("text-xs text-slate-500 italic")

                    ui.label("Discovered Enclosure Topologies").classes(
                        "font-bold text-xs text-slate-700 mt-2"
                    )
                    enc2 = [s for s in all_live if s.enclosure_id == "2"]
                    enc1 = [s for s in all_live if s.enclosure_id == "1"]
                    enc3 = [s for s in all_live if s.enclosure_id == "3"]
                    onboard = [s for s in all_live if s.enclosure_id == "onboard"]

                    with ui.column().classes(
                        "w-full bg-slate-50 p-3 rounded border border-slate-200 text-xs gap-1 font-mono"
                    ):
                        if enc2:
                            ui.label(
                                f"• Enc: 2 [Front Backplane]: {len(enc2)} drives detected "
                                f"(Slots {min(s.slot_raw for s in enc2)}–{max(s.slot_raw for s in enc2)})"
                            ).classes("text-blue-900 font-bold")
                        if enc1:
                            ui.label(
                                f"• Enc: 1 [Mid-Chassis Internal]: {len(enc1)} drives detected "
                                f"(Slots {min(s.slot_raw for s in enc1)}–{max(s.slot_raw for s in enc1)})"
                            ).classes("text-amber-900 font-bold")
                        if enc3:
                            ui.label(
                                f"• Enc: 3 [Rear Backplane]: {len(enc3)} drives detected "
                                f"(Slots {min(s.slot_raw for s in enc3)}–{max(s.slot_raw for s in enc3)})"
                            ).classes("text-indigo-900 font-bold")
                        if onboard:
                            ui.label(
                                f"• Onboard [Direct Motherboard SATA/NVMe]: {len(onboard)} drives detected"
                            ).classes("text-emerald-900 font-bold")

                    with ui.card().classes(
                        "w-full p-3 bg-indigo-50 border border-indigo-200 rounded"
                    ):
                        ui.label("Catalog Recommendation:").classes(
                            "font-bold text-xs text-indigo-950"
                        )
                        ui.label(rec_msg).classes(
                            "text-xs text-indigo-800 font-semibold"
                        )

            with ui.row().classes(
                "justify-between items-center w-full border-t pt-3 mt-2"
            ):
                ui.button("Cancel", on_click=auto_detect_dialog.close).props(
                    "flat dense"
                )

                with ui.row().classes("gap-2 items-center"):

                    def apply_to_active_layout():
                        lsi_slots = detected_state["lsi_slots"]
                        onboard_slots = detected_state["onboard_slots"]
                        disks = detected_state["disks"]
                        count = ChassisLocator.populate_chassis_with_hardware(
                            chassis_engine.config,
                            lsi_slots,
                            onboard_slots,
                            disks,
                        )
                        chassis_engine.save_config()
                        auto_detect_dialog.close()
                        ui.notify(
                            f"Mapped {count} drives into active chassis layout!",
                            type="positive",
                        )
                        render_editor.refresh()

                    def apply_recommended_preset():
                        rec_cfg: Optional[ChassisConfig] = detected_state[
                            "rec_cfg"
                        ]
                        if rec_cfg:
                            rec_cfg.name = (
                                chassis_engine.config.name or rec_cfg.name
                            )
                            rec_cfg.rack_location = (
                                chassis_engine.config.rack_location
                            )
                            chassis_engine.config = rec_cfg
                            chassis_engine.save_config()
                            auto_detect_dialog.close()
                            ui.notify(
                                f"Adopted {rec_cfg.model_name} and mapped all drives!",
                                type="positive",
                            )
                            render_editor.refresh()

                    if chassis_engine.config.compartments:
                        ui.button(
                            "Map into Current Layout",
                            icon="input",
                            on_click=apply_to_active_layout,
                        ).props("dense flat color=primary text-xs")

                    ui.button(
                        "Adopt Recommended Preset",
                        icon="done_all",
                        on_click=apply_recommended_preset,
                    ).props("dense color=primary text-xs")

        # =========================================================
        # 5. DIALOG: SAVE CURRENT LAYOUT AS USER PRESET TEMPLATE
        # =========================================================
        with ui.dialog() as save_preset_dialog, ui.card().classes(
            "w-[500px] p-6 gap-3 border border-slate-300 shadow-2xl"
        ):
            ui.label("Save as Reusable Preset Template").classes(
                "text-lg font-bold text-slate-800"
            )
            ui.label(
                "Exports this layout into /config/user/presets/ so it appears in the vendor catalog."
            ).classes("text-xs text-slate-500 mb-2")

            tpl_id_in = ui.input(
                label="Preset Identifier (Unique slug)",
                value=f"custom_{uuid.uuid4().hex[:6]}",
            ).classes("w-full").props("dense outlined")

            tpl_vendor_in = ui.input(
                label="Vendor / Category",
                value="Custom User Presets",
            ).classes("w-full").props("dense outlined")

            tpl_model_in = ui.input(
                label="Chassis Model Name",
                value=chassis_engine.config.name or "Custom Storage Chassis",
            ).classes("w-full").props("dense outlined")

            with ui.row().classes("w-full gap-4"):
                tpl_form_in = ui.select(
                    ["1U", "2U", "3U", "4U", "Top-Loader", "JBOD"],
                    value=chassis_engine.config.form_factor or "2U",
                    label="Form Factor",
                ).classes("flex-1").props("dense outlined")

                tpl_desc_in = ui.input(
                    label="Description (Optional)",
                    placeholder="e.g. 14-Bay Backup Node with NVMe",
                ).classes("flex-1").props("dense outlined")

            with ui.row().classes("justify-end w-full gap-2 mt-4"):
                ui.button("Cancel", on_click=save_preset_dialog.close).props(
                    "flat dense"
                )

                def execute_save_preset():
                    ok, msg = ChassisCatalog.save_user_preset(
                        config=chassis_engine.config,
                        preset_id=tpl_id_in.value,
                        vendor=tpl_vendor_in.value,
                        model_name=tpl_model_in.value,
                        form_factor=tpl_form_in.value,
                        description=tpl_desc_in.value,
                    )
                    save_preset_dialog.close()
                    ui.notify(msg, type="positive" if ok else "negative")

                    # Refresh vendor options in UI
                    new_v = ["All Vendors"] + ChassisCatalog.get_vendors()
                    vendor_select.options = new_v
                    vendor_select.value = "Custom User Presets"
                    on_vendor_changed("Custom User Presets")

                ui.button(
                    "Save Template",
                    icon="save",
                    on_click=execute_save_preset,
                ).props("color=primary dense")

        # =========================================================
        # 6. DIALOG: ADD CUSTOM COMPARTMENT
        # =========================================================
        with ui.dialog() as add_comp_dialog, ui.card().classes(
            "w-[520px] p-6 gap-3 border border-slate-300 shadow-2xl"
        ):
            ui.label("Add Custom Compartment").classes(
                "text-lg font-bold text-slate-800"
            )
            ui.label(
                "Define a custom chassis section, drawer, or internal boot area."
            ).classes("text-xs text-slate-500 mb-2")

            comp_name_in = ui.input(
                label="Compartment Title", value="Custom Bays"
            ).classes("w-full").props("dense outlined")
            comp_rack_in = ui.input(
                label="Rack Unit / Location Tag (Optional)",
                placeholder="e.g. U14-U17",
            ).classes("w-full").props("dense outlined")
            comp_internal_cb = ui.checkbox(
                "Internal Device / Lid Required (e.g. SATADOM / Sleds)",
                value=False,
            ).props("dense")

            with ui.row().classes("w-full gap-4"):
                comp_rows_in = ui.number(
                    "Rows", value=3, min=1, max=20
                ).classes("flex-1").props("dense outlined")
                comp_cols_in = ui.number(
                    "Columns", value=4, min=1, max=20
                ).classes("flex-1").props("dense outlined")

            with ui.row().classes("w-full gap-4"):
                comp_prefix_in = ui.input(
                    "Bay Label Prefix", value="Bay "
                ).classes("flex-1").props("dense outlined")
                comp_start_in = ui.number(
                    "Start Numbering At", value=1, min=0
                ).classes("flex-1").props("dense outlined")

            with ui.row().classes("justify-end w-full gap-2 mt-4"):
                ui.button("Cancel", on_click=add_comp_dialog.close).props(
                    "flat dense"
                )

                def create_custom_compartment():
                    rows = int(comp_rows_in.value or 1)
                    cols = int(comp_cols_in.value or 1)
                    prefix = comp_prefix_in.value or "Bay "
                    start_num = int(comp_start_in.value or 1)

                    generated_slots = []
                    for i in range(rows * cols):
                        slot_num = start_num + i
                        slot_type = (
                            SlotType.SATADOM
                            if comp_internal_cb.value
                            else SlotType.HOTSWAP_BAY
                        )
                        generated_slots.append(
                            BaySlot(
                                slot_id=f"{prefix}{slot_num:02d}",
                                slot_type=slot_type,
                            )
                        )

                    new_comp = Compartment(
                        id=f"comp_{uuid.uuid4().hex[:6]}",
                        name=comp_name_in.value.strip() or "Custom Section",
                        rack_unit=comp_rack_in.value.strip(),
                        is_internal=comp_internal_cb.value,
                        rows=rows,
                        cols=cols,
                        slots=generated_slots,
                    )

                    chassis_engine.config.compartments.append(new_comp)
                    chassis_engine.save_config()
                    add_comp_dialog.close()
                    ui.notify(
                        f"Added compartment '{new_comp.name}' with {len(generated_slots)} bays!",
                        type="positive",
                    )
                    render_editor.refresh()

                ui.button(
                    "Create Compartment",
                    icon="check",
                    on_click=create_custom_compartment,
                ).props("color=primary dense")

        # =========================================================
        # 7. INTERACTIVE DRIVE ASSIGNMENT EDITOR
        # =========================================================
        editor_container = ui.column().classes("w-full gap-4")

        @ui.refreshable
        async def render_editor():
            editor_container.clear()
            disks = await hal.get_disks()
            pools = await hal.get_zpools()

            chassis_engine.enrich_with_telemetry(disks, pools)
            cfg = chassis_engine.config

            disk_options: Dict[str, str] = {"": "— Unassigned / Empty Bay —"}
            for d in disks:
                pool_name = d.pool or "No Pool"
                sn_str = normalize_serial(d.serial)
                disk_options[sn_str] = (
                    f"S/N: {sn_str} — /dev/{d.name} "
                    f"({d.model} - {d.capacity_human}) [{pool_name}]"
                )

            for comp in cfg.compartments:
                for slot in comp.slots:
                    if slot.serial:
                        slot_norm = normalize_serial(slot.serial)
                        if slot_norm not in disk_options:
                            dev_hint = (
                                f" (/dev/{slot.drive_id})"
                                if slot.device_path
                                else ""
                            )
                            model_hint = (
                                f" [{slot.model}]" if slot.model else ""
                            )
                            disk_options[slot_norm] = (
                                f"S/N: {slot_norm}{dev_hint}{model_hint} [Backplane Slot]"
                            )

            with editor_container:
                if not cfg.compartments:
                    with ui.card().classes(
                        "w-full p-8 text-center bg-slate-50 border border-slate-200"
                    ):
                        ui.icon("dns", size="3rem").classes(
                            "text-slate-400 mb-2"
                        )
                        ui.label("No Chassis Compartments Defined").classes(
                            "font-bold text-base text-slate-700"
                        )
                        ui.label(
                            "Select an enterprise preset from the catalog above or auto-detect."
                        ).classes("text-xs text-slate-500 mb-4")
                        ui.button(
                            "Auto-Detect Hardware Now",
                            icon="auto_fix_high",
                            on_click=run_auto_detect,
                        ).props("color=primary dense")
                    return

                for comp in cfg.compartments:
                    with ui.card().classes(
                        "w-full p-4 bg-white border border-slate-300 shadow-sm"
                    ):
                        with ui.row().classes(
                            "justify-between items-center w-full mb-3 border-b pb-2 flex-wrap gap-2"
                        ):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon(
                                    "dns" if not comp.is_internal else "memory",
                                    size="1.4rem",
                                ).classes("text-blue-700")
                                ui.label(comp.name).classes(
                                    "font-bold text-base text-slate-800"
                                )
                                tag_text = (
                                    "INTERNAL (LID REQUIRED)"
                                    if comp.is_internal
                                    else "HOT-SWAP"
                                )
                                ui.badge(
                                    tag_text,
                                    color="amber-9"
                                    if comp.is_internal
                                    else "blue-8",
                                ).props("text-color=white text-xs")

                            with ui.row().classes("items-center gap-2"):
                                ui.label(
                                    f"Grid: {comp.rows} rows × {comp.cols} cols ({len(comp.slots)} bays)"
                                ).classes(
                                    "text-xs text-slate-500 font-semibold"
                                )

                                def delete_comp(target_comp=comp):
                                    cfg.compartments.remove(target_comp)
                                    chassis_engine.save_config()
                                    ui.notify(
                                        f"Removed '{target_comp.name}'",
                                        type="info",
                                    )
                                    render_editor.refresh()

                                ui.button(
                                    icon="delete", on_click=delete_comp
                                ).props(
                                    "flat dense color=red text-xs"
                                ).tooltip(
                                    "Delete this compartment"
                                )

                        with ui.column().classes("w-full overflow-x-auto pb-2"):
                            with ui.element("div").style(
                                f"display: grid; grid-template-columns: repeat({comp.cols}, 175px); gap: 8px; justify-content: start; min-width: fit-content;"
                            ):
                                for slot in comp.slots:
                                    with ui.card().classes(
                                        "w-[175px] p-2 bg-slate-50 border border-slate-200 shadow-2xs rounded"
                                    ):
                                        with ui.row().classes(
                                            "justify-between items-center w-full mb-1"
                                        ):
                                            ui.input(
                                                value=slot.slot_id
                                            ).bind_value(
                                                slot, "slot_id"
                                            ).classes("w-20").props(
                                                "dense outlined text-xs"
                                            )

                                            ui.select(
                                                options=[
                                                    t.value for t in SlotType
                                                ],
                                                value=slot.slot_type.value,
                                            ).on_value_change(
                                                lambda e, s=slot: setattr(
                                                    s,
                                                    "slot_type",
                                                    SlotType(e.value),
                                                )
                                            ).classes("w-20").props(
                                                "dense outlined text-[10px]"
                                            )

                                        def assign_drive(
                                            selected_serial: str,
                                            target_slot: BaySlot = slot,
                                        ):
                                            target_slot.serial = selected_serial
                                            if selected_serial:
                                                d = next(
                                                    (
                                                        x
                                                        for x in disks
                                                        if serials_match(
                                                            x.serial,
                                                            selected_serial,
                                                        )
                                                    ),
                                                    None,
                                                )
                                                if d:
                                                    target_slot.device_path = (
                                                        d.device_path
                                                    )
                                                    target_slot.model = d.model
                                                    target_slot.capacity = (
                                                        d.capacity_human
                                                    )
                                                    target_slot.temp = (
                                                        d.temperature_c
                                                        if d.temperature_c > 0
                                                        else None
                                                    )
                                                    target_slot.pool = d.pool
                                            else:
                                                target_slot.device_path = ""
                                                target_slot.model = ""
                                                target_slot.capacity = ""
                                                target_slot.pool = ""
                                                target_slot.temp = None

                                        slot_selected_val = ""
                                        if slot.serial:
                                            s_norm = normalize_serial(
                                                slot.serial
                                            )
                                            if s_norm in disk_options:
                                                slot_selected_val = s_norm
                                            else:
                                                for (
                                                    opt_k
                                                ) in disk_options.keys():
                                                    if opt_k and serials_match(
                                                        opt_k, slot.serial
                                                    ):
                                                        slot_selected_val = (
                                                            opt_k
                                                        )
                                                        break

                                        ui.select(
                                            options=disk_options,
                                            value=slot_selected_val,
                                            label="Assigned Drive",
                                            on_change=lambda e, s=slot: assign_drive(
                                                e.value, s
                                            ),
                                        ).classes("w-full mt-1").props(
                                            "dense outlined text-xs"
                                        )

                                        if slot.is_occupied:
                                            with ui.row().classes(
                                                "justify-between items-center w-full text-[11px] text-slate-500 mt-1"
                                            ):
                                                clean_dev = (
                                                    slot.device_path.replace(
                                                        "/dev/", ""
                                                    )
                                                    if slot.device_path
                                                    else "—"
                                                )
                                                ui.label(
                                                    f"Dev: /dev/{clean_dev}"
                                                ).classes(
                                                    "font-mono font-bold text-blue-700 truncate"
                                                )
                                                temp_str = (
                                                    f"{slot.temp}°C"
                                                    if slot.temp
                                                    else "—"
                                                )
                                                ui.label(
                                                    f"Temp: {temp_str}"
                                                ).classes("font-semibold")

                # Live Layout Preview
                ui.label("Live Layout & Email Preview").classes(
                    "text-lg font-bold text-slate-800 mt-4"
                )
                ChassisRenderer.render_gui_chassis(cfg)

        ui.timer(0.2, render_editor, once=True)
