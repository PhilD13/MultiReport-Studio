"""
src/ui/views/case_builder.py
Interactive Chassis & Drive Bay Layout Builder.
Supports automated backplane topology scanning, Supermicro SC847/CSE829 geometry,
semantic 3-point orientation calibration (Blink 00, 01, Last by hardware slot number),
layout transforms, and verified physical LED blinking.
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


def get_hw_slot_number(slot: BaySlot) -> int:
    """Extracts numeric hardware slot number from address (Enc:X Slot:Y) or slot_id."""
    if slot.address and "Slot:" in slot.address:
        m = re.search(r'Slot:(\d+)', slot.address)
        if m:
            return int(m.group(1))
    m = re.search(r'\d+', slot.slot_id)
    if m:
        return int(m.group(0))
    return -1


def find_slot_by_hw_num(comp: Compartment, target_num: int) -> Optional[BaySlot]:
    """Finds the bay slot matching a specific hardware slot number regardless of display array ordering."""
    for s in comp.slots:
        if get_hw_slot_number(s) == target_num and getattr(s, "has_led", True):
            return s
    return None


def get_slot_grid_position(comp: Compartment, slot: BaySlot) -> str:
    """Calculates human-readable on-screen visual coordinate (e.g. 'Bottom-Left: Col 1, Row 3')."""
    if slot not in comp.slots or comp.cols <= 0 or comp.rows <= 0:
        return "Unknown Position"

    idx = comp.slots.index(slot)
    display_row = (idx // comp.cols) + 1
    display_col = (idx % comp.cols) + 1

    v_desc = "Top" if display_row == 1 and comp.rows > 1 else ("Bottom" if display_row == comp.rows and comp.rows > 1 else f"Row {display_row}")
    h_desc = "Left" if display_col == 1 and comp.cols > 1 else ("Right" if display_col == comp.cols and comp.cols > 1 else f"Col {display_col}")

    pos_label = f"{v_desc}-{h_desc}" if (v_desc in ("Top", "Bottom") and h_desc in ("Left", "Right")) else f"{v_desc}, {h_desc}"
    return f"{pos_label} (Col {display_col}, Row {display_row})"


def render_case_builder_view(
    config_mgr: Optional[ConfigManager] = None,
    hal: Optional[StorageHardwareBackend] = None,
    chassis_engine: Optional[ChassisEngine] = None,
    *args,
    **kwargs,
):
    if not config_mgr or not hal or not chassis_engine:
        from src.config.manager import ConfigManager
        from src.hal.live import HostSystemBackend
        from src.hal.simulator import SimulatorBackend
        from src.core.chassis import ChassisEngine

        cfg_m = ConfigManager()
        h = SimulatorBackend() if cfg_m.config.system.simulator_mode else HostSystemBackend()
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

    blink_state = {"active_slot": None, "countdown": 0, "pos_desc": ""}

    vendor_options = ["All Vendors"] + ChassisCatalog.get_vendors()

    with ui.column().classes("w-full gap-4"):

        # =========================================================
        # 1. TOP CONTROL BAR
        # =========================================================
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("inventory_2", size="1.8rem").classes("text-slate-800")
                    with ui.column().classes("gap-0"):
                        ui.label("Chassis & Drive Bay Layout Builder").classes("text-xl font-bold text-slate-800")
                        ui.label("Select enterprise vendor presets, auto-detect backplanes, and calibrate geometry.").classes("text-xs text-slate-500")

                with ui.row().classes("items-center gap-2 flex-wrap"):
                    async def run_auto_detect():
                        auto_btn.props("loading")
                        disks = await hal.get_disks()
                        pools = await hal.get_zpools()

                        ses_slots, ses_serials = ChassisLocator.scan_sysfs_ses_enclosures()
                        lsi_slots, hba_serials, controllers = ChassisLocator.scan_lsi_controllers()
                        all_serials = ses_serials | hba_serials
                        onboard_slots = ChassisLocator.scan_motherboard_direct_drives(all_serials)
                        active_slots = ses_slots if ses_slots else lsi_slots
                        all_live = active_slots + onboard_slots

                        auto_btn.props(remove="loading")

                        if not all_live:
                            ui.notify("No hardware controllers or backplane slots could be detected.", type="warning")
                            return

                        rec_cfg, rec_msg = ChassisLocator.auto_detect_chassis(disks, pools)
                        detected_state.update(
                            lsi_slots=active_slots,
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
                        ses_slots, ses_serials = ChassisLocator.scan_sysfs_ses_enclosures()
                        lsi_slots, hba_serials, _ = ChassisLocator.scan_lsi_controllers()
                        all_serials = ses_serials | hba_serials
                        onboard_slots = ChassisLocator.scan_motherboard_direct_drives(all_serials)
                        live_all = (ses_slots if ses_slots else lsi_slots) + onboard_slots

                        summary = ChassisDriftAuditor.audit_drift(chassis_engine.config, live_all)
                        drift_state["summary"] = summary
                        drift_state["live_slots"] = live_all
                        drift_btn.props(remove="loading")
                        render_drift_banner.refresh()
                        if summary.has_drift:
                            ui.notify(f"Hardware drift detected ({summary.moved_count} moved, {summary.replaced_count} replaced).", type="warning")
                        else:
                            ui.notify("Physical hardware is perfectly aligned with saved layout.", type="positive")

                    drift_btn = ui.button("Check Hardware Drift", icon="fact_check", on_click=run_drift_check).props("dense flat color=teal text-xs")

                    ui.button("Save as New Preset", icon="bookmark_add", on_click=lambda: save_preset_dialog.open()).props("dense flat color=purple-8 text-xs")
                    ui.button("Add Compartment", icon="add_box", on_click=lambda: add_comp_dialog.open()).props("dense flat color=secondary text-xs")

                    def save_layout():
                        chassis_engine.save_config()
                        ui.notify("Chassis layout saved successfully!", type="positive")
                        render_editor.refresh()

                    ui.button("Save Chassis Layout", icon="save", on_click=save_layout).props("color=primary dense")

        # =========================================================
        # 2. CHASSIS ORIENTATION CALIBRATION CLUSTER
        # =========================================================
        with ui.card().classes("w-full p-4 bg-indigo-50 border border-indigo-200 shadow-sm gap-2"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("explore", size="1.4rem").classes("text-indigo-800")
                    with ui.column().classes("gap-0"):
                        ui.label("3-Point Orientation Calibration & Physical Verification").classes("font-bold text-sm text-indigo-950")
                        ui.label("Blink physical drive caddies to verify starting corner and row vs. column progression.").classes("text-[11px] text-indigo-700")

                status_label = ui.label("All LEDs Idle").classes("font-mono text-xs text-indigo-900 font-semibold bg-white px-2 py-0.5 rounded border border-indigo-200")

            with ui.row().classes("w-full items-center gap-2 flex-wrap mt-1"):
                async def blink_calibration_slot(target_mode: str):
                    if not chassis_engine.config.compartments:
                        ui.notify("No compartments defined.", type="warning")
                        return

                    comp = next((c for c in chassis_engine.config.compartments if not c.is_internal and any(getattr(s, "has_led", True) for s in c.slots)), None)
                    if not comp:
                        comp = chassis_engine.config.compartments[0]

                    target_slot: Optional[BaySlot] = None

                    if target_mode == "00":
                        target_slot = find_slot_by_hw_num(comp, 0)
                        if not target_slot:
                            target_slot = next((s for s in comp.slots if getattr(s, "has_led", True)), comp.slots[0])
                    elif target_mode == "01":
                        target_slot = find_slot_by_hw_num(comp, 1)
                        if not target_slot:
                            target_slot = comp.slots[1] if len(comp.slots) > 1 else comp.slots[0]
                    elif target_mode == "last":
                        hw_slots = [(get_hw_slot_number(s), s) for s in comp.slots if get_hw_slot_number(s) >= 0 and getattr(s, "has_led", True)]
                        if hw_slots:
                            target_slot = max(hw_slots, key=lambda x: x[0])[1]
                        else:
                            target_slot = comp.slots[-1]

                    if not target_slot:
                        ui.notify("No controllable LED slots found in compartment.", type="warning")
                        return

                    if blink_state["active_slot"]:
                        chassis_engine.blink_slot(blink_state["active_slot"], False)

                    pos_desc = get_slot_grid_position(comp, target_slot)
                    blink_state["active_slot"] = target_slot
                    blink_state["countdown"] = 60
                    blink_state["pos_desc"] = pos_desc

                    ok, msg = chassis_engine.blink_slot(target_slot, True)

                    if ok:
                        status_label.set_text(f"Blinking {target_slot.slot_id} ({pos_desc})... 60s")
                        ui.notify(f"Blinking {target_slot.slot_id} | Visual: {pos_desc}", type="info")
                    else:
                        ui.notify(f"Blink: {msg}", type="warning")

                async def stop_all_blinking():
                    if blink_state["active_slot"]:
                        chassis_engine.blink_slot(blink_state["active_slot"], False)
                        blink_state["active_slot"] = None
                        blink_state["countdown"] = 0
                        blink_state["pos_desc"] = ""
                    status_label.set_text("All LEDs Idle")
                    ui.notify("Cleared all locate LEDs.", type="positive")

                ui.button("Blink 00 (Origin)", icon="lightbulb", on_click=lambda: blink_calibration_slot("00")).props("dense color=indigo text-xs").tooltip("Blinks HW Slot 0. Look at the server: verify which corner illuminates")
                ui.button("Blink 01 (Vector)", icon="lightbulb", on_click=lambda: blink_calibration_slot("01")).props("dense color=indigo text-xs").tooltip("Blinks HW Slot 1. If it lights UP -> Column-Major; if RIGHT -> Row-Major")
                ui.button("Blink Last (Corner)", icon="lightbulb", on_click=lambda: blink_calibration_slot("last")).props("dense color=indigo text-xs").tooltip("Blinks the highest-numbered HW slot in the enclosure to confirm boundary")
                ui.button("Stop Blinking", icon="highlight_off", on_click=stop_all_blinking).props("dense flat color=red text-xs")

                ui.separator().props("vertical").classes("mx-2 h-6")
                ui.label("Transforms:").classes("text-xs font-bold text-indigo-900")

                def do_flip():
                    if chassis_engine.config.compartments:
                        chassis_engine.flip_progression(chassis_engine.config.compartments[0].id)
                        ui.notify("Toggled Row-Major <-> Column-Major progression!", type="positive")
                        render_editor.refresh()

                def do_invert_v():
                    if chassis_engine.config.compartments:
                        chassis_engine.invert_vertical(chassis_engine.config.compartments[0].id)
                        ui.notify("Inverted vertical origin (Top <-> Bottom)!", type="positive")
                        render_editor.refresh()

                def do_invert_h():
                    if chassis_engine.config.compartments:
                        chassis_engine.invert_horizontal(chassis_engine.config.compartments[0].id)
                        ui.notify("Inverted horizontal origin (Left <-> Right)!", type="positive")
                        render_editor.refresh()

                ui.button("Flip Row ↔ Col", icon="swap_calls", on_click=do_flip).props("dense flat color=indigo-9 text-xs")
                ui.button("Invert Top ↔ Bottom", icon="swap_vert", on_click=do_invert_v).props("dense flat color=indigo-9 text-xs")
                ui.button("Invert Left ↔ Right", icon="swap_horiz", on_click=do_invert_h).props("dense flat color=indigo-9 text-xs")

            def tick_blink_timer():
                if blink_state["active_slot"] and blink_state["countdown"] > 0:
                    blink_state["countdown"] -= 1
                    s_name = blink_state["active_slot"].slot_id
                    pos = blink_state.get("pos_desc", "")
                    status_label.set_text(f"Blinking {s_name} ({pos})... {blink_state['countdown']}s")
                    if blink_state["countdown"] <= 0:
                        chassis_engine.blink_slot(blink_state["active_slot"], False)
                        blink_state["active_slot"] = None
                        status_label.set_text("All LEDs Idle (Auto-Off Expired)")

            ui.timer(1.0, tick_blink_timer)

        # =========================================================
        # 3. DRIFT BANNER
        # =========================================================
        drift_banner_container = ui.column().classes("w-full")

        @ui.refreshable
        def render_drift_banner():
            drift_banner_container.clear()
            summary: Optional[ChassisDriftSummary] = drift_state["summary"]
            if not summary or not summary.has_drift:
                return

            with drift_banner_container:
                with ui.card().classes("w-full p-4 bg-amber-50 border-2 border-amber-400 rounded shadow-sm"):
                    with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                        with ui.row().classes("items-center gap-2 text-amber-900 font-bold"):
                            ui.icon("warning", size="1.6rem").classes("text-amber-600")
                            ui.label("Physical Hardware Drift Detected").classes("text-base")
                            ui.badge(f"{summary.moved_count} Moved | {summary.replaced_count} Replaced", color="amber-9").props("text-color=white text-xs")

                        def resolve_drift():
                            ChassisDriftAuditor.apply_drift_resolution(chassis_engine.config, drift_state["live_slots"])
                            chassis_engine.save_config()
                            drift_state["summary"] = None
                            render_drift_banner.refresh()
                            render_editor.refresh()
                            ui.notify("Updated saved layout to match current physical hardware positions!", type="positive")

                        ui.button("Update Layout to Match Hardware", icon="sync", on_click=resolve_drift).props("dense color=amber-9 text-xs")

                    with ui.column().classes("gap-1 mt-1"):
                        for r in summary.reports:
                            ui.label(f"• {r.details}").classes("text-xs font-mono text-amber-900")

        render_drift_banner()

        # =========================================================
        # 4. CHASSIS METADATA & PRESETS
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("Chassis Metadata & Vendor Preset Catalog").classes("font-bold text-base text-slate-800 mb-2")
            with ui.row().classes("w-full gap-4 items-center flex-wrap"):
                ui.input(label="Server Display Name", value=chassis_engine.config.name).bind_value(
                    chassis_engine.config, "name"
                ).classes("w-64").props("dense outlined")
                ui.input(label="Rack Physical Location", placeholder="e.g. Rack 01 (U14 - U17)", value=chassis_engine.config.rack_location).bind_value(
                    chassis_engine.config, "rack_location"
                ).classes("w-64").props("dense outlined")

                with ui.row().classes("items-center gap-2 ml-auto flex-wrap"):
                    vendor_select = ui.select(options=vendor_options, value="All Vendors", label="Vendor Catalog").classes("w-44").props("dense outlined")

                    def get_available_models(v_filter: str) -> Dict[str, str]:
                        presets = ChassisCatalog.get_presets_by_vendor(v_filter)
                        return {p.id: f"{p.model_name} [{p.form_factor}]" for p in presets}

                    model_options = get_available_models(vendor_select.value)
                    initial_model = list(model_options.keys())[0] if model_options else ""
                    model_select = ui.select(options=model_options, value=initial_model, label="Chassis Model Preset").classes("w-80").props("dense outlined")

                    def on_vendor_changed(v_val):
                        new_models = get_available_models(v_val)
                        model_select.options = new_models
                        model_select.value = list(new_models.keys())[0] if new_models else ""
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
                            ui.notify(f"Applied preset: {template.model_name}", type="positive")
                            render_editor.refresh()

                    ui.button("Apply Preset", icon="view_quilt", on_click=apply_catalog_preset).props("dense flat color=secondary")

        # =========================================================
        # 5. MODAL: AUTO-DISCOVERY REVIEW
        # =========================================================
        with ui.dialog() as auto_detect_dialog, ui.card().classes("w-[780px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center gap-2 border-b pb-2 w-full"):
                ui.icon("auto_fix_high", size="1.8rem").classes("text-indigo-600")
                ui.label("Backplane & Controller Auto-Discovery").classes("text-lg font-bold text-slate-800")

            discovery_modal_body = ui.column().classes("w-full gap-3 my-2")

            def render_discovery_modal():
                discovery_modal_body.clear()
                with discovery_modal_body:
                    all_live: List[DiscoveredHardwareSlot] = detected_state["all_live"]
                    rec_msg: str = detected_state["rec_msg"]

                    ui.label(f"Discovered {len(all_live)} Physical Slots:").classes("font-bold text-xs text-slate-700")
                    for s in all_live[:10]:
                        led_tag = "[LED Ready]" if s.has_led else "[Passive/No LED]"
                        ui.label(f"• {s.bay_label} in {s.compartment_name} -> {s.device_name or 'Empty'} {led_tag}").classes("text-xs font-mono text-slate-700")
                    if len(all_live) > 10:
                        ui.label(f"... and {len(all_live) - 10} more physical slots").classes("text-xs text-slate-400 italic")

                    with ui.card().classes("w-full p-3 bg-indigo-50 border border-indigo-200 rounded mt-2"):
                        ui.label("Catalog Recommendation:").classes("font-bold text-xs text-indigo-950")
                        ui.label(rec_msg).classes("text-xs text-indigo-800 font-semibold")

            with ui.row().classes("justify-between items-center w-full border-t pt-3 mt-2"):
                ui.button("Cancel", on_click=auto_detect_dialog.close).props("flat dense")

                def adopt_recommended():
                    rec_cfg: Optional[ChassisConfig] = detected_state["rec_cfg"]
                    if rec_cfg:
                        rec_cfg.name = chassis_engine.config.name or rec_cfg.name
                        rec_cfg.rack_location = chassis_engine.config.rack_location
                        chassis_engine.config = rec_cfg
                        chassis_engine.save_config()
                        auto_detect_dialog.close()
                        ui.notify(f"Adopted {rec_cfg.model_name}!", type="positive")
                        render_editor.refresh()

                ui.button("Adopt Recommended Preset", icon="done_all", on_click=adopt_recommended).props("dense color=primary text-xs")

        # =========================================================
        # 6. DIALOG: SAVE PRESET & ADD COMPARTMENT
        # =========================================================
        with ui.dialog() as save_preset_dialog, ui.card().classes("w-[500px] p-6 gap-3 border border-slate-300 shadow-2xl"):
            ui.label("Save as Reusable Preset Template").classes("text-lg font-bold text-slate-800")
            tpl_id_in = ui.input(label="Preset Identifier", value=f"custom_{uuid.uuid4().hex[:6]}").classes("w-full").props("dense outlined")
            tpl_vendor_in = ui.input(label="Vendor / Category", value="Custom User Presets").classes("w-full").props("dense outlined")
            tpl_model_in = ui.input(label="Chassis Model Name", value=chassis_engine.config.name or "Custom Layout").classes("w-full").props("dense outlined")

            with ui.row().classes("justify-end w-full gap-2 mt-4"):
                ui.button("Cancel", on_click=save_preset_dialog.close).props("flat dense")

                def execute_save_preset():
                    ok, msg = ChassisCatalog.save_user_preset(
                        config=chassis_engine.config,
                        preset_id=tpl_id_in.value,
                        vendor=tpl_vendor_in.value,
                        model_name=tpl_model_in.value,
                    )
                    save_preset_dialog.close()
                    ui.notify(msg, type="positive" if ok else "negative")

                ui.button("Save Template", icon="save", on_click=execute_save_preset).props("color=primary dense")

        with ui.dialog() as add_comp_dialog, ui.card().classes("w-[520px] p-6 gap-3 border border-slate-300 shadow-2xl"):
            ui.label("Add Custom Compartment").classes("text-lg font-bold text-slate-800")
            comp_name_in = ui.input(label="Compartment Title", value="Custom Bays").classes("w-full").props("dense outlined")
            comp_internal_cb = ui.checkbox("Internal Device (Lid Required)", value=False).props("dense")
            with ui.row().classes("w-full gap-4"):
                comp_rows_in = ui.number("Rows", value=3, min=1, max=20).classes("flex-1").props("dense outlined")
                comp_cols_in = ui.number("Columns", value=4, min=1, max=20).classes("flex-1").props("dense outlined")

            with ui.row().classes("justify-end w-full gap-2 mt-4"):
                ui.button("Cancel", on_click=add_comp_dialog.close).props("flat dense")

                def create_custom_compartment():
                    rows = int(comp_rows_in.value or 1)
                    cols = int(comp_cols_in.value or 1)
                    slots = [BaySlot(slot_id=f"Bay {i+1:02d}") for i in range(rows * cols)]
                    new_comp = Compartment(
                        id=f"comp_{uuid.uuid4().hex[:6]}",
                        name=comp_name_in.value.strip() or "Custom Section",
                        is_internal=comp_internal_cb.value,
                        rows=rows,
                        cols=cols,
                        slots=slots,
                    )
                    chassis_engine.config.compartments.append(new_comp)
                    chassis_engine.save_config()
                    add_comp_dialog.close()
                    ui.notify(f"Added '{new_comp.name}' with {len(slots)} bays!", type="positive")
                    render_editor.refresh()

                ui.button("Create Compartment", icon="check", on_click=create_custom_compartment).props("color=primary dense")

        # =========================================================
        # 7. INTERACTIVE DRIVE ASSIGNMENT & PER-BAY BLINK EDITOR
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
                sn_clean = normalize_serial(d.serial)
                if sn_clean:
                    disk_options[sn_clean] = f"S/N: {sn_clean} — /dev/{d.name} ({d.model}) [{d.pool or 'No Pool'}]"

            with editor_container:
                if not cfg.compartments:
                    with ui.card().classes("w-full p-8 text-center bg-slate-50 border border-slate-200"):
                        ui.icon("dns", size="3rem").classes("text-slate-400 mb-2")
                        ui.label("No Chassis Compartments Defined").classes("font-bold text-base text-slate-700")
                        ui.button("Auto-Detect Hardware Now", icon="auto_fix_high", on_click=run_auto_detect).props("color=primary dense")
                    return

                for comp in cfg.compartments:
                    with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
                        with ui.row().classes("justify-between items-center w-full mb-3 border-b pb-2 flex-wrap gap-2"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("dns" if not comp.is_internal else "memory", size="1.4rem").classes("text-blue-700")
                                ui.label(comp.name).classes("font-bold text-base text-slate-800")
                                ui.badge(f"{comp.rows} rows × {comp.cols} cols ({len(comp.slots)} bays)", color="slate").props("text-color=white text-xs")

                            def delete_comp(target_comp=comp):
                                cfg.compartments.remove(target_comp)
                                chassis_engine.save_config()
                                ui.notify(f"Removed '{target_comp.name}'", type="info")
                                render_editor.refresh()

                            ui.button(icon="delete", on_click=delete_comp).props("flat dense color=red text-xs").tooltip("Delete compartment")

                        with ui.column().classes("w-full overflow-x-auto pb-2"):
                            with ui.element("div").style(f"display: grid; grid-template-columns: repeat({comp.cols}, 175px); gap: 8px; justify-content: start; min-width: fit-content;"):
                                for slot in comp.slots:
                                    with ui.card().classes("w-[175px] p-2 bg-slate-50 border border-slate-200 shadow-2xs rounded"):
                                        with ui.row().classes("justify-between items-center w-full mb-1"):
                                            ui.input(value=slot.slot_id).bind_value(slot, "slot_id").classes("w-16").props("dense outlined text-xs")

                                            has_led = getattr(slot, "has_led", True) and slot.slot_type != SlotType.INTERNAL_SLED and not comp.is_internal

                                            if has_led:
                                                def toggle_slot_blink(s=slot, c=comp):
                                                    is_on = blink_state["active_slot"] == s
                                                    ok, msg = chassis_engine.blink_slot(s, not is_on)
                                                    if ok:
                                                        pos = get_slot_grid_position(c, s)
                                                        blink_state["active_slot"] = None if is_on else s
                                                        blink_state["countdown"] = 0 if is_on else 60
                                                        blink_state["pos_desc"] = "" if is_on else pos
                                                        ui.notify(f"{'Stopped' if is_on else 'Started'} blinking {s.slot_id} ({pos})", type="info" if not is_on else "positive")
                                                    else:
                                                        ui.notify(f"Blink error: {msg}", type="warning")

                                                is_blinking = blink_state["active_slot"] == slot
                                                ui.button(icon="lightbulb", on_click=toggle_slot_blink).props(
                                                    f"dense flat round text-xs color={'amber-9' if is_blinking else 'slate'}"
                                                ).tooltip("Toggle physical caddy locate LED")
                                            else:
                                                ui.icon("block", size="1rem").classes("text-slate-300").tooltip("Passive caddy / direct cable (No physical LED)")

                                        def assign_drive(selected_serial: str, target_slot: BaySlot = slot):
                                            clean = normalize_serial(selected_serial)
                                            target_slot.serial = clean
                                            if clean:
                                                d = next((x for x in disks if serials_match(x.serial, clean)), None)
                                                if d:
                                                    target_slot.device_path = d.device_path
                                                    target_slot.model = d.model
                                                    target_slot.capacity = d.capacity_human
                                                    target_slot.temp = d.temperature_c if d.temperature_c > 0 else None
                                                    target_slot.has_led = d.has_led
                                                    target_slot.pool = d.pool
                                            else:
                                                target_slot.device_path = ""
                                                target_slot.model = ""
                                                target_slot.capacity = ""
                                                target_slot.pool = ""
                                                target_slot.temp = None
                                                target_slot.has_led = False

                                        slot_selected = normalize_serial(slot.serial)
                                        if slot_selected not in disk_options:
                                            matched_k = next((k for k in disk_options if k and serials_match(k, slot_selected)), "")
                                            slot_selected = matched_k if matched_k in disk_options else ""

                                        ui.select(options=disk_options, value=slot_selected, label="Drive", on_change=lambda e, s=slot: assign_drive(e.value, s)).classes("w-full mt-1").props("dense outlined text-xs")

                                        if slot.is_occupied:
                                            with ui.row().classes("justify-between items-center w-full text-[11px] text-slate-500 mt-1"):
                                                dev_short = slot.device_path.replace("/dev/", "") if slot.device_path else "—"
                                                ui.label(f"/dev/{dev_short}").classes("font-mono font-bold text-blue-700 truncate")
                                                ui.label(f"{slot.temp}°C" if slot.temp else "—").classes("font-semibold")

                ui.label("Live Layout Preview").classes("text-lg font-bold text-slate-800 mt-4")
                ChassisRenderer.render_gui_chassis(cfg)

        ui.timer(0.2, render_editor, once=True)
