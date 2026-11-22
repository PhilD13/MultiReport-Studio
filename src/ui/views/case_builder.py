"""
src/ui/views/case_builder.py
Interactive Chassis & Drive Bay Layout Builder.
Supports automated backplane topology scanning, Supermicro SC847/CSE829 geometry,
full controller inventory cards, 3-point orientation calibration,
canonical hardware address badges (allowing arbitrary bay renaming without drift alarms),
and graceful standby/external shelf handling.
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
    IlluminationMode,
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
    """Extracts numeric hardware slot number from address or slot_id."""
    if slot.address:
        m_slot = re.search(r'Slot:(\d+)', slot.address, re.IGNORECASE)
        if m_slot:
            return int(m_slot.group(1))
        m_port = re.search(r'Port:(\d+)', slot.address, re.IGNORECASE)
        if m_port:
            return int(m_port.group(1))
        m_tgt = re.search(r'Target:(\d+)', slot.address, re.IGNORECASE)
        if m_tgt:
            return int(m_tgt.group(1))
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
    expanded_standby_shelves: Set[str] = set()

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
                        ui.label("Calibrate backplane orientation, map physical controllers, and manage layout presets.").classes("text-xs text-slate-500")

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

                        # Enumerate active motherboard SATA controller alongside LSI HBAs
                        onboard_sata_cnt = sum(1 for s in onboard_slots if s.compartment_id == "rear")
                        if onboard_sata_cnt > 0 and not any(c.tool == "ahci" for c in controllers):
                            controllers.append(
                                DiscoveredController(
                                    tool="ahci",
                                    index=0,
                                    name="Intel SATA Controller [AHCI]",
                                    is_active=True,
                                    drive_count=onboard_sata_cnt,
                                    enclosures={"Motherboard SATA (Rear Boot)"}
                                )
                            )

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
                        elif summary.standby_shelves_count > 0:
                            ui.notify(f"Hardware aligned (Note: {summary.standby_shelves_count} external shelf/shelves in standby).", type="info")
                        else:
                            ui.notify("Physical hardware is perfectly aligned with saved layout.", type="positive")

                    drift_btn = ui.button("Check Hardware Drift", icon="fact_check", on_click=run_drift_check).props("dense flat color=teal text-xs")

                    ui.button("Calibrate Backplane LEDs", icon="tune", on_click=lambda: open_calibration_wizard()).props("dense flat color=indigo-9 text-xs")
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
        # 3. DRIFT BANNER (WITH STANDBY SHELF PROTECTION)
        # =========================================================
        drift_banner_container = ui.column().classes("w-full")

        @ui.refreshable
        def render_drift_banner():
            drift_banner_container.clear()
            summary: Optional[ChassisDriftSummary] = drift_state["summary"]
            if not summary:
                return

            if not summary.has_drift and summary.standby_shelves_count == 0:
                return

            with drift_banner_container:
                if summary.has_drift:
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
                                if r.drift_type != DriftType.STANDBY_SHELF:
                                    ui.label(f"• {r.details}").classes("text-xs font-mono text-amber-900")

                if summary.standby_shelves_count > 0:
                    with ui.card().classes("w-full p-3 bg-blue-50 border border-blue-200 rounded shadow-2xs mt-2"):
                        with ui.row().classes("justify-between items-center w-full"):
                            with ui.row().classes("items-center gap-2 text-blue-900"):
                                ui.icon("power_off", size="1.3rem").classes("text-blue-600")
                                ui.label(f"External Shelves in Standby ({summary.standby_shelves_count}): {', '.join(summary.standby_shelves)}").classes("text-xs font-semibold")
                            ui.badge("Powered Off / Standby", color="blue-7").props("text-color=white text-[10px]")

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
        # 5. MODAL: AUTO-DISCOVERY REVIEW (WITH PHYSICAL CONTROLLERS)
        # =========================================================
        with ui.dialog() as auto_detect_dialog, ui.card().classes("w-[820px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center gap-2 border-b pb-2 w-full"):
                ui.icon("auto_fix_high", size="1.8rem").classes("text-indigo-600")
                ui.label("Backplane & Controller Auto-Discovery").classes("text-lg font-bold text-slate-800")

            discovery_modal_body = ui.column().classes("w-full gap-3 my-2")

            def render_discovery_modal():
                discovery_modal_body.clear()
                with discovery_modal_body:
                    controllers: List[DiscoveredController] = detected_state["controllers"]
                    all_live: List[DiscoveredHardwareSlot] = detected_state["all_live"]
                    rec_msg: str = detected_state["rec_msg"]

                    # 1. Detected Storage Controllers Cards
                    ui.label("Detected Storage Controllers & Interfaces:").classes("font-bold text-xs text-slate-700")
                    with ui.row().classes("w-full gap-2 flex-wrap"):
                        if controllers:
                            for ctrl in controllers:
                                bg_c = "bg-green-50 border-green-300" if ctrl.is_active else "bg-slate-100 border-slate-300"
                                badge_c = "green-8" if ctrl.is_active else "slate"
                                stat_txt = f"{ctrl.drive_count} Drives Active" if ctrl.is_active else "Standby / Empty (0 Drives)"
                                with ui.card().classes(f"p-2.5 border {bg_c} rounded shadow-2xs flex-1 min-w-[220px]"):
                                    with ui.row().classes("justify-between items-center w-full"):
                                        ui.label(f"{ctrl.name}").classes("font-bold text-xs text-slate-800")
                                        ui.badge(stat_txt, color=badge_c).props("text-color=white text-[10px]")
                                    enc_str = ", ".join(f"{e}" for e in sorted(ctrl.enclosures)) if ctrl.enclosures else "Direct Breakout"
                                    ui.label(f"Channels: {enc_str}").classes("text-[10px] text-slate-500 font-mono mt-1")
                        else:
                            ui.label("No discrete SAS/RAID controllers enumerated; direct SATA/NVMe discovery active.").classes("text-xs text-slate-500 italic")

                    ui.separator().classes("my-1")

                    # 2. Discovered Slots Summary with Canonical Addresses
                    ui.label(f"Discovered Physical Drive Slots ({len(all_live)} Total):").classes("font-bold text-xs text-slate-700")
                    for s in all_live[:12]:
                        method_tag = f"[{s.illumination_mode.value.upper()}]"
                        addr_tag = f"<{s.address}>" if s.address else ""
                        ui.label(f"• {s.bay_label} ({addr_tag}) in {s.compartment_name} -> {s.device_name or 'Empty'} (S/N: {s.serial or '—'}) {method_tag}").classes("text-xs font-mono text-slate-700")
                    if len(all_live) > 12:
                        ui.label(f"... and {len(all_live) - 12} more physical slots").classes("text-xs text-slate-400 italic")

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
        # 6. USER-IN-THE-LOOP CALIBRATION WIZARD MODAL
        # =========================================================
        calib_state = {
            "groups": [],
            "current_idx": 0,
            "stage": "oob",
            "active_dev": None,
        }

        with ui.dialog() as calib_dialog, ui.card().classes("w-[680px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("tune", size="1.6rem").classes("text-indigo-700")
                    ui.label("Backplane & Enclosure LED Calibration Wizard").classes("text-lg font-bold text-slate-800")
                ui.button(icon="close", on_click=calib_dialog.close).props("flat dense round")

            calib_body = ui.column().classes("w-full gap-3 my-2")

            def render_calibration_step():
                calib_body.clear()
                groups = calib_state["groups"]
                idx = calib_state["current_idx"]

                if idx >= len(groups):
                    with calib_body:
                        with ui.card().classes("w-full p-4 bg-green-50 border border-green-200 text-center"):
                            ui.icon("check_circle", size="2.5rem").classes("text-green-700 mb-1")
                            ui.label("Calibration Complete!").classes("text-base font-bold text-green-900")
                            ui.label("All backplane groups have been validated and saved permanently.").classes("text-xs text-green-700")
                        with ui.row().classes("justify-end w-full mt-3"):
                            ui.button("Finish & Apply", icon="check", on_click=finish_calibration).props("color=primary dense")
                    return

                grp = groups[idx]
                target_slot = grp["rep_slot"]
                dev_name = target_slot.device_path.replace("/dev/", "").strip()
                calib_state["active_dev"] = dev_name

                with calib_body:
                    ui.badge(f"Testing Group {idx+1} of {len(groups)}", color="blue-8").props("text-color=white text-xs")
                    ui.label(f"Hardware Group: {grp['name']}").classes("font-bold text-base text-slate-800")
                    ui.label(f"Representative Drive: /dev/{dev_name} ({target_slot.slot_id} • S/N: {target_slot.serial})").classes("font-mono text-xs text-blue-900")

                    if calib_state["stage"] == "oob":
                        with ui.card().classes("w-full p-4 bg-indigo-50 border border-indigo-200 gap-2"):
                            ui.label("Step 1: Testing Out-of-Band Locate LED (SES / SGPIO)").classes("font-bold text-sm text-indigo-950")
                            ui.label("Triggering hardware locate beacon on this drive. Look at your server rack:").classes("text-xs text-indigo-800")
                            ui.label("Is a physical Blue or Red Locate/Fault LED blinking on this drive caddy?").classes("text-xs font-bold text-slate-800 mt-1")

                        with ui.row().classes("justify-between w-full mt-3"):
                            ui.button("Skip Group", on_click=skip_group).props("flat dense text-xs")
                            with ui.row().classes("gap-2"):
                                ui.button("No (Try In-Band)", icon="close", on_click=lambda: advance_to_stage("inband")).props("dense color=amber-9 text-xs")
                                ui.button("Yes (LED Is Blinking)", icon="check", on_click=lambda: save_group_method("oob_ses")).props("dense color=positive text-xs")

                    elif calib_state["stage"] == "inband":
                        with ui.card().classes("w-full p-4 bg-teal-50 border border-teal-200 gap-2"):
                            ui.label("Step 2: Testing In-Band Pin 11 Activity Pulse").classes("font-bold text-sm text-teal-950")
                            ui.label("Pulsing distinctive 'heartbeat' read bursts across SATA Pin 11 (120ms x3 / 700ms pause).").classes("text-xs text-teal-800")
                            ui.label("Is the Green or Blue Activity LED pulsing in a steady, distinct beat?").classes("text-xs font-bold text-slate-800 mt-1")

                        with ui.row().classes("justify-between w-full mt-3"):
                            ui.button("Back to OOB", on_click=lambda: advance_to_stage("oob")).props("flat dense text-xs")
                            with ui.row().classes("gap-2"):
                                ui.button("No (No LEDs Visible / Blind)", icon="close", on_click=lambda: save_group_method("none")).props("dense color=slate text-xs")
                                ui.button("Yes (Activity LED is Pulsing)", icon="check", on_click=lambda: save_group_method("inband_pin11")).props("dense color=positive text-xs")

            def advance_to_stage(stage_name: str):
                if calib_state["active_dev"]:
                    chassis_engine.trigger_activity_strobe(calib_state["active_dev"], False)
                    ChassisLocator.set_slot_led("", 0, False, calib_state["active_dev"])

                calib_state["stage"] = stage_name
                target_slot = calib_state["groups"][calib_state["current_idx"]]["rep_slot"]

                if stage_name == "oob":
                    chassis_engine.blink_slot(target_slot, True)
                elif stage_name == "inband":
                    clean = target_slot.device_path.replace("/dev/", "").strip()
                    chassis_engine.trigger_activity_strobe(clean, True, duration=60)

                render_calibration_step()

            def save_group_method(method_val: str):
                grp = calib_state["groups"][calib_state["current_idx"]]
                chassis_engine.config.topology_groups[grp["group_id"]] = method_val

                # Synchronize matching compartment illumination mode directly
                for c in chassis_engine.config.compartments:
                    if (c.topology_group_id or c.id) == grp["group_id"]:
                        c.illumination_mode = IlluminationMode(method_val)
                        for s in c.slots:
                            s.illumination_mode = IlluminationMode(method_val)

                if calib_state["active_dev"]:
                    chassis_engine.trigger_activity_strobe(calib_state["active_dev"], False)
                    ChassisLocator.set_slot_led("", 0, False, calib_state["active_dev"])

                ui.notify(f"Group '{grp['name']}' calibrated as: {method_val.upper()}", type="positive")
                calib_state["current_idx"] += 1
                calib_state["stage"] = "oob"

                if calib_state["current_idx"] < len(calib_state["groups"]):
                    nxt_slot = calib_state["groups"][calib_state["current_idx"]]["rep_slot"]
                    chassis_engine.blink_slot(nxt_slot, True)

                render_calibration_step()

            def skip_group():
                calib_state["current_idx"] += 1
                calib_state["stage"] = "oob"
                render_calibration_step()

            def finish_calibration():
                chassis_engine.save_config()
                calib_dialog.close()
                render_editor.refresh()
                ui.notify("Chassis illumination settings successfully saved!", type="positive")

            def open_calibration_wizard():
                groups_map: Dict[str, Dict[str, Any]] = {}
                for comp in chassis_engine.config.compartments:
                    for s in comp.slots:
                        if not s.device_path:
                            continue
                        grp_id = s.topology_group_id or comp.topology_group_id or comp.id
                        if grp_id not in groups_map:
                            groups_map[grp_id] = {
                                "group_id": grp_id,
                                "name": comp.name,
                                "rep_slot": s,
                            }

                calib_state["groups"] = list(groups_map.values())
                calib_state["current_idx"] = 0
                calib_state["stage"] = "oob"

                if not calib_state["groups"]:
                    ui.notify("No populated drives found to calibrate.", type="warning")
                    return

                first_slot = calib_state["groups"][0]["rep_slot"]
                chassis_engine.blink_slot(first_slot, True)

                render_calibration_step()
                calib_dialog.open()

        # =========================================================
        # 7. MODALS: SAVE AS NEW PRESET & ADD COMPARTMENT
        # =========================================================
        with ui.dialog() as save_preset_dialog, ui.card().classes("w-[500px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("bookmark_add", size="1.6rem").classes("text-purple-700")
                    ui.label("Save Current Layout as Preset").classes("text-lg font-bold text-slate-800")
                ui.button(icon="close", on_click=save_preset_dialog.close).props("flat dense round")

            preset_vendor_inp = ui.input(label="Vendor / Category", value="Custom").classes("w-full").props("dense outlined")
            preset_model_inp = ui.input(label="Chassis Model Name", placeholder="e.g. My 36-Bay Storage Server").classes("w-full").props("dense outlined")
            preset_ff_inp = ui.select(options=["1U", "2U", "3U", "4U", "JBOD Shelf", "Custom"], value="4U", label="Form Factor").classes("w-full").props("dense outlined")
            preset_id_inp = ui.input(label="Preset Identifier (Slug)", placeholder="e.g. my_custom_36bay").classes("w-full").props("dense outlined")

            with ui.row().classes("justify-end w-full gap-2 mt-2"):
                ui.button("Cancel", on_click=save_preset_dialog.close).props("flat dense")

                def do_save_preset():
                    if not preset_model_inp.value.strip():
                        ui.notify("Please enter a model name.", type="warning")
                        return
                    clean_slug = preset_id_inp.value.strip() or preset_model_inp.value.strip().lower().replace(" ", "_")
                    ok, msg = ChassisCatalog.save_user_preset(
                        config=chassis_engine.config,
                        preset_id=clean_slug,
                        vendor=preset_vendor_inp.value.strip() or "Custom",
                        model_name=preset_model_inp.value.strip(),
                        form_factor=preset_ff_inp.value,
                    )
                    if ok:
                        save_preset_dialog.close()
                        ui.notify(msg, type="positive")
                    else:
                        ui.notify(msg, type="negative")

                ui.button("Save Preset", icon="save", on_click=do_save_preset).props("dense color=purple-8")

        with ui.dialog() as add_comp_dialog, ui.card().classes("w-[500px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("add_box", size="1.6rem").classes("text-teal-700")
                    ui.label("Add Chassis Compartment").classes("text-lg font-bold text-slate-800")
                ui.button(icon="close", on_click=add_comp_dialog.close).props("flat dense round")

            c_name_inp = ui.input(label="Compartment Name", value="Front Bays").classes("w-full").props("dense outlined")
            with ui.row().classes("w-full gap-4"):
                c_rows_inp = ui.number(label="Rows", value=6, min=1, max=24).classes("flex-1").props("dense outlined")
                c_cols_inp = ui.number(label="Columns", value=4, min=1, max=24).classes("flex-1").props("dense outlined")
            c_external_cb = ui.checkbox("External JBOD Expansion Shelf", value=False).props("dense")
            c_internal_cb = ui.checkbox("Internal Bracket / Lid Required", value=False).props("dense")

            with ui.row().classes("justify-end w-full gap-2 mt-2"):
                ui.button("Cancel", on_click=add_comp_dialog.close).props("flat dense")

                def do_add_comp():
                    new_id = f"comp_{uuid.uuid4().hex[:6]}"
                    r = int(c_rows_inp.value or 1)
                    c = int(c_cols_inp.value or 1)
                    slots = [BaySlot(slot_id=f"Slot {i:02d}") for i in range(r * c)]
                    comp = Compartment(
                        id=new_id,
                        name=c_name_inp.value.strip() or "Compartment",
                        rows=r,
                        cols=c,
                        is_external=c_external_cb.value,
                        is_internal=c_internal_cb.value,
                        slots=slots
                    )
                    chassis_engine.config.compartments.append(comp)
                    chassis_engine.save_config()
                    add_comp_dialog.close()
                    ui.notify(f"Added compartment '{comp.name}' ({r}x{c})", type="positive")
                    render_editor.refresh()

                ui.button("Create Compartment", icon="add", on_click=do_add_comp).props("dense color=teal-8")

        # =========================================================
        # 8. INTERACTIVE DRIVE ASSIGNMENT & PER-BAY BLINK EDITOR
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
                    is_standby = comp.is_external and not comp.is_powered_on
                    is_expanded = comp.id in expanded_standby_shelves

                    with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
                        with ui.row().classes("justify-between items-center w-full mb-3 border-b pb-2 flex-wrap gap-2"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("dns" if not comp.is_internal else "memory", size="1.4rem").classes("text-blue-700")
                                ui.label(comp.name).classes("font-bold text-base text-slate-800")
                                ui.badge(f"{comp.rows} rows × {comp.cols} cols ({len(comp.slots)} bays)", color="slate").props("text-color=white text-xs")
                                if comp.is_external:
                                    status_color = "positive" if comp.is_powered_on else "blue-7"
                                    ui.badge("Online" if comp.is_powered_on else "Standby Shelf", color=status_color).props("text-color=white text-xs")

                            with ui.row().classes("items-center gap-2"):
                                ui.label("Illumination:").classes("text-xs font-semibold text-slate-600")
                                illum_opts = {
                                    IlluminationMode.OOB_SES.value: "💡 Out-of-Band (Locate)",
                                    IlluminationMode.INBAND_PIN11.value: "⚡ In-Band (Pin 11)",
                                    IlluminationMode.NONE.value: "— None (Blind)",
                                }

                                def on_comp_illum_changed(val, c=comp):
                                    c.illumination_mode = IlluminationMode(val)
                                    grp_key = c.topology_group_id or c.id
                                    chassis_engine.config.topology_groups[grp_key] = val
                                    for s in c.slots:
                                        s.illumination_mode = IlluminationMode(val)
                                        s.has_led = (val != "none")
                                    chassis_engine.save_config()
                                    ui.notify(f"Updated {c.name} illumination mode to: {val.upper()}", type="info")
                                    render_editor.refresh()

                                ui.select(
                                    options=illum_opts,
                                    value=comp.illumination_mode.value,
                                    on_change=lambda e, c=comp: on_comp_illum_changed(e.value, c),
                                ).classes("w-48").props("dense outlined text-xs")

                                def delete_comp(target_comp=comp):
                                    cfg.compartments.remove(target_comp)
                                    chassis_engine.save_config()
                                    ui.notify(f"Removed '{target_comp.name}'", type="info")
                                    render_editor.refresh()

                                ui.button(icon="delete", on_click=delete_comp).props("flat dense color=red text-xs").tooltip("Delete compartment")

                        # If external shelf is powered off, show sleek collapsed card by default
                        if is_standby and not is_expanded:
                            with ui.card().classes("w-full p-4 bg-slate-50 border border-dashed border-slate-300 rounded text-center my-2"):
                                with ui.row().classes("justify-between items-center w-full"):
                                    with ui.row().classes("items-center gap-2 text-slate-600"):
                                        ui.icon("power_off", size="1.4rem").classes("text-slate-400")
                                        ui.label(f"External shelf '{comp.name}' is currently powered off / disconnected.").classes("text-xs font-semibold")
                                        if comp.enclosure_wwn:
                                            ui.label(f"(WWN: {comp.enclosure_wwn})").classes("text-[10px] font-mono text-slate-400")

                                    def toggle_expand(c_id=comp.id):
                                        expanded_standby_shelves.add(c_id)
                                        render_editor.refresh()

                                    ui.button("Show Grid", icon="visibility", on_click=toggle_expand).props("dense flat text-xs color=slate")
                            continue

                        # When expanded or online, render the physical grid with hardware address badges
                        with ui.column().classes("w-full overflow-x-auto pb-2"):
                            with ui.element("div").style(f"display: grid; grid-template-columns: repeat({comp.cols}, 175px); gap: 8px; justify-content: start; min-width: fit-content;"):
                                for slot in comp.slots:
                                    with ui.card().classes("w-[175px] p-2 bg-slate-50 border border-slate-200 shadow-2xs rounded"):
                                        with ui.row().classes("justify-between items-center w-full mb-1"):
                                            # Customizable display name (User can rename freely!)
                                            ui.input(value=slot.slot_id).bind_value(slot, "slot_id").classes("w-16").props("dense outlined text-xs")

                                            mode_val = getattr(slot, "illumination_mode", comp.illumination_mode)
                                            if mode_val == IlluminationMode.OOB_SES:
                                                def toggle_slot_blink(s=slot, c=comp):
                                                    is_on = blink_state["active_slot"] == s
                                                    ok, msg = chassis_engine.blink_slot(s, not is_on)
                                                    pos = get_slot_grid_position(c, s)
                                                    blink_state["active_slot"] = None if is_on else s
                                                    blink_state["countdown"] = 0 if is_on else 60
                                                    blink_state["pos_desc"] = "" if is_on else pos
                                                    ui.notify(f"{'Stopped' if is_on else 'Started'} blinking {s.slot_id} ({pos})", type="info" if not is_on else "positive")

                                                is_blinking = blink_state["active_slot"] == slot
                                                ui.button(icon="lightbulb", on_click=toggle_slot_blink).props(
                                                    f"dense flat round text-xs color={'amber-9' if is_blinking else 'slate'}"
                                                ).tooltip("Out-of-band locate beacon (SES / SGPIO)")

                                            elif mode_val == IlluminationMode.INBAND_PIN11:
                                                def toggle_slot_strobe(s=slot, c=comp):
                                                    is_on = blink_state["active_slot"] == s
                                                    ok, msg = chassis_engine.blink_slot(s, not is_on)
                                                    pos = get_slot_grid_position(c, s)
                                                    blink_state["active_slot"] = None if is_on else s
                                                    blink_state["countdown"] = 0 if is_on else 30
                                                    blink_state["pos_desc"] = "" if is_on else pos
                                                    ui.notify(f"{'Stopped' if is_on else 'Started'} Pin 11 pulse on {s.slot_id} ({pos})", type="info" if not is_on else "positive")

                                                is_blinking = blink_state["active_slot"] == slot
                                                ui.button(icon="flash_on", on_click=toggle_slot_strobe).props(
                                                    f"dense flat round text-xs color={'amber-9' if is_blinking else 'teal-7'}"
                                                ).tooltip("In-band Pin 11 activity heartbeat pulse")
                                            else:
                                                ui.icon("block", size="1rem").classes("text-slate-300").tooltip("Blind caddy / internal bracket (No physical LED)")

                                        # Canonical Hardware Address Badge
                                        if slot.address:
                                            ui.label(slot.address).classes("font-mono text-[9px] text-slate-500 truncate w-full").tooltip(f"Immutable Physical Address: {slot.address}")
                                        else:
                                            ui.label("Address Unassigned").classes("text-[9px] text-slate-400 italic")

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
                                                    target_slot.pool = d.pool
                                            else:
                                                target_slot.device_path = ""
                                                target_slot.model = ""
                                                target_slot.capacity = ""
                                                target_slot.pool = ""
                                                target_slot.temp = None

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
