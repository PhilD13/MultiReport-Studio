""""
src/ui/views/case_builder.py
Interactive Chassis & Drive Bay Layout Builder (Layer 4 UI).
Consumes HardwareScanner, TopologyMapper, HardwareActuator, and StateCacheManager.
Features 210px grid cards, non-blocking asynchronous hardware scans,
illuminated amber/orange calibration lightbulbs with live countdown labels,
interactive auto-discovery preset selector, guided custom layout creation from discovered hardware,
custom user preset deletion, discard/revert controls, and [UNMOUNTED] badge indicators.
Preloads persistent cache from /config/user/cache/ for instant cold-boot rendering (< 30ms).
"""

import uuid
import asyncio
import re
import logging
from typing import Optional, List, Dict, Tuple, Set, Any
from nicegui import ui

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry
from src.core.cache import StateCacheManager
from src.core.chassis.engine import ChassisEngine
from src.core.chassis.locator import serials_match
from src.core.chassis.models_hardware import (
    HardwareTopologySnapshot,
    ControllerDevice,
    EnclosureDevice,
    DiscoveredDrive,
    normalize_serial,
    normalize_wwn,
)
from src.core.chassis.actuator import HardwareActuator
from src.core.chassis.mapper import TopologyMapper, addresses_match, enclosure_wwn_from_address, get_hw_slot_from_slot
from src.core.chassis.scanner import HardwareScanner
from src.core.chassis.models import (
    ChassisConfig,
    Compartment,
    BaySlot,
    SlotType,
    IlluminationMode,
)
from src.core.chassis.catalog import ChassisCatalog
from src.core.chassis.drift import ChassisDriftSummary, SlotDriftReport, DriftType
from src.core.chassis.renderer import ChassisRenderer
from src.ui.refresh import refresh_view

logger = logging.getLogger("multireport.ui.case_builder")


def get_hw_slot_number(slot: BaySlot) -> int:
    """Extracts numeric hardware slot number from address or slot_id."""
    return get_hw_slot_from_slot(slot, fallback=-1)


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
    if config_mgr is None:
        config_mgr = ConfigManager()
    if hal is None:
        from src.hal.live import HostSystemBackend
        from src.hal.simulator import SimulatorBackend

        hal = (
            SimulatorBackend()
            if config_mgr.config.system.simulator_mode
            else HostSystemBackend()
        )
    if chassis_engine is None:
        chassis_engine = ChassisEngine()

    config = config_mgr.config

    # Ensure persistent configuration from disk is loaded into memory
    chassis_engine.reload_config()

    # Preload persistent hardware topology and telemetry cache for instant cold-boot rendering
    cached_snapshot = StateCacheManager.load_topology()
    cached_disks, cached_pools, _ = StateCacheManager.load_telemetry()

    snapshot_state: Dict[str, Any] = {"snapshot": cached_snapshot, "fresh": False}
    drift_state: Dict[str, Any] = {"summary": None}
    unmapped_shelves_state: List[Dict[str, Any]] = []

    if cached_snapshot:
        unmapped_shelves_state.extend(
            TopologyMapper.detect_unmapped_shelves(chassis_engine.config, cached_snapshot)
        )

    cached_telemetry = {
        "disks": cached_disks,
        "pools": cached_pools,
    }

    blink_state = {"active_slot": None, "active_btn": None, "active_mode": "oob_ses", "calib_mode": None, "countdown": 0, "pos_desc": ""}
    expanded_standby_shelves: Set[str] = set()
    selected_target_comp_id: Dict[str, str] = {"id": ""}
    is_scanning = {"active": False}

    vendor_options = ["All Vendors"] + ChassisCatalog.get_vendors()

    def render_controller_details(ctrl: ControllerDevice, snapshot: HardwareTopologySnapshot):
        if ctrl.tool != "ahci":
            channels = ", ".join(f"Enc {e}" for e in sorted(ctrl.enclosure_ids)) if ctrl.enclosure_ids else "Direct Breakout / Onboard"
            ui.label(f"Channels: {channels}").classes("text-[10px] text-slate-500 font-mono mt-1")
            return
        if ctrl.pci_bdf:
            ui.label(f"Controller: {ctrl.pci_bdf}").classes("text-[10px] text-slate-500 font-mono mt-1")
        drives = [d for d in snapshot.drives if ctrl.pci_bdf and d.controller_pci_bdf == ctrl.pci_bdf]
        if not drives:
            ui.label("Port details unavailable; refresh hardware.").classes("text-[10px] text-slate-500")
        for drive in drives:
            text = f"Hardware address: {drive.canonical_address}" if drive.canonical_address else f"Port unavailable: {drive.device_path or drive.name}"
            ui.label(text).classes("text-[10px] text-slate-500 font-mono")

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
                        ui.label("Manage physical controllers, expansion shelves, and chassis presets.").classes("text-xs text-slate-500")

                with ui.row().classes("items-center gap-2 flex-wrap"):
                    async def run_auto_detect():
                        if is_scanning["active"]:
                            ui.notify("A hardware scan is already running.", type="info")
                            return
                        auto_btn.props("loading")
                        is_scanning["active"] = True
                        snapshot_state["fresh"] = False
                        refresh_view(render_controllers_strip)

                        rec_cfg = None
                        rec_msg = ""
                        try:
                            snapshot = await HardwareScanner.scan()
                            snapshot_state["snapshot"] = snapshot
                            StateCacheManager.save_topology(snapshot)

                            disks = await hal.get_disks()
                            pools = await hal.get_zpools()
                            cached_telemetry["disks"] = disks
                            cached_telemetry["pools"] = pools
                            StateCacheManager.save_telemetry(disks, pools)

                            rec_cfg, rec_msg = TopologyMapper.auto_detect_layout(snapshot, disks, pools)
                            snapshot_state["fresh"] = True
                        except Exception as e:
                            logger.exception("Auto-detect failed")
                            ui.notify(f"Auto-detect failed: {e}", type="negative")
                            return
                        finally:
                            auto_btn.props(remove="loading")
                            is_scanning["active"] = False
                            refresh_view(render_controllers_strip)

                        if not rec_cfg:
                            ui.notify("No storage hardware detected.", type="warning")
                            return

                        unmapped_shelves_state.clear()
                        unmapped_shelves_state.extend(TopologyMapper.detect_unmapped_shelves(chassis_engine.config, snapshot_state["snapshot"]))

                        render_discovery_modal(rec_cfg, rec_msg)
                        auto_detect_dialog.open()

                    auto_btn = ui.button(
                        "Auto-Detect Backplane & Bays",
                        icon="auto_fix_high",
                        on_click=run_auto_detect,
                    ).props("dense flat color=indigo text-xs")

                    async def run_drift_check():
                        if is_scanning["active"]:
                            ui.notify("A hardware scan is already running.", type="info")
                            return
                        drift_btn.props("loading")
                        is_scanning["active"] = True
                        snapshot_state["fresh"] = False
                        refresh_view(render_controllers_strip)

                        try:
                            snapshot = await HardwareScanner.scan()
                            snapshot_state["snapshot"] = snapshot
                            StateCacheManager.save_topology(snapshot)

                            disks = await hal.get_disks()
                            pools = await hal.get_zpools()
                            cached_telemetry["disks"] = disks
                            cached_telemetry["pools"] = pools
                            StateCacheManager.save_telemetry(disks, pools)
                            chassis_engine.enrich_with_telemetry(disks, pools)

                            summary = TopologyMapper.audit_drift(chassis_engine.config, snapshot)
                            drift_state["summary"] = summary
                            snapshot_state["fresh"] = True
                        except Exception as e:
                            logger.exception("Hardware drift check failed")
                            ui.notify(f"Hardware drift check failed: {e}", type="negative")
                            return
                        finally:
                            drift_btn.props(remove="loading")
                            is_scanning["active"] = False
                            refresh_view(render_controllers_strip)

                        unmapped_shelves_state.clear()
                        unmapped_shelves_state.extend(TopologyMapper.detect_unmapped_shelves(chassis_engine.config, snapshot_state["snapshot"]))

                        refresh_view(render_drift_banner)
                        refresh_view(render_controllers_strip)
                        refresh_view(render_calibration_cluster)
                        refresh_view(render_editor)

                        if drift_state["summary"]:
                            s = drift_state["summary"]
                            if s.has_drift:
                                ui.notify(f"Hardware review needed ({s.moved_count} moved, {s.replaced_count} replaced, {s.missing_count} missing, {s.new_count} new, {s.unresolved_count} unresolved).", type="warning")
                            elif s.location_unverified_count:
                                ui.notify(f"{s.location_unverified_count} assigned drive(s) detected; physical bay locations cannot be verified automatically.", type="info", persist=True)
                            elif s.standby_shelves_count > 0:
                                ui.notify(f"Hardware aligned (Note: {s.standby_shelves_count} external shelf/shelves in standby).", type="info", persist=True)
                            else:
                                ui.notify("Physical hardware is perfectly aligned with saved layout.", type="positive", persist=True)

                    drift_btn = ui.button("Check Hardware Drift", icon="fact_check", on_click=run_drift_check).props("dense flat color=teal text-xs")

                    async def refresh_hardware():
                        await initial_chassis_probe()

                    ui.button("Refresh Hardware", icon="refresh", on_click=refresh_hardware).props("dense flat color=blue-8 text-xs")
                    ui.button("Review Bay Assignments", icon="manage_search", on_click=lambda: review_corrections()).props("dense flat color=amber-9 text-xs")
                    ui.button("Calibrate Backplane LEDs", icon="tune", on_click=lambda: open_calibration_wizard()).props("dense flat color=indigo-9 text-xs")
                    ui.button("Save as New Preset", icon="bookmark_add", on_click=lambda: save_preset_dialog.open()).props("dense flat color=purple-8 text-xs")
                    ui.button("Add Compartment", icon="add_box", on_click=lambda: add_comp_dialog.open()).props("dense flat color=secondary text-xs")

                    # Discard / Revert Edits Button
                    def discard_layout_changes():
                        chassis_engine.reload_config()
                        disks = cached_telemetry["disks"]
                        pools = cached_telemetry["pools"]
                        chassis_engine.enrich_with_telemetry(disks, pools)
                        refresh_drift_after_layout_change()
                        render_calibration_cluster.refresh()
                        render_editor.refresh()
                        ui.notify("Discarded unsaved changes and reloaded layout from disk.", type="info")

                    ui.button("Discard Changes", icon="undo", on_click=discard_layout_changes).props("dense flat color=slate text-xs").tooltip(
                        "Revert any unsaved compartment or bay edits back to the last saved configuration"
                    )

                    def save_layout():
                        ok = chassis_engine.save_config()
                        if ok:
                            refresh_drift_after_layout_change()
                            ui.notify(f"Chassis layout saved to {chassis_engine.config_path.name}!", type="positive")
                        else:
                            ui.notify("Failed to save chassis layout! Check file permissions.", type="negative")
                        render_calibration_cluster.refresh()
                        render_editor.refresh()

                    ui.button("Save Chassis Layout", icon="save", on_click=save_layout).props("color=primary dense text-xs")

        # =========================================================
        # 2. CONTROLLER TOPOLOGY & UNMAPPED SHELF ASSISTANT
        # =========================================================
        controllers_container = ui.column().classes("w-full")

        with ui.dialog() as add_shelf_dialog, ui.card().classes("w-[580px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("extension", size="1.6rem").classes("text-purple-700")
                    ui.label("Add Expansion Shelf to Layout").classes("text-lg font-bold text-slate-800")
                ui.button(icon="close", on_click=add_shelf_dialog.close).props("flat dense round")

            shelf_modal_state: Dict[str, Any] = {"info": None}
            modal_name_inp = ui.input(label="Shelf Display Name", value="").classes("w-full").props("dense outlined")
            with ui.row().classes("w-full gap-4"):
                modal_rows_inp = ui.number(label="Rows", value=3, min=1, max=24).classes("flex-1").props("dense outlined")
                modal_cols_inp = ui.number(label="Columns", value=4, min=1, max=24).classes("flex-1").props("dense outlined")

            def on_modal_orient_changed(new_orient: str):
                s_info = shelf_modal_state["info"]
                ctrl_num = s_info["ctrl_idx"] if s_info else 0
                r_val = int(modal_rows_inp.value or 3)
                c_val = int(modal_cols_inp.value or 4)
                total_bays = r_val * c_val

                if new_orient == "qnap_row_major":
                    if total_bays == 12:
                        modal_name_inp.value = f"QNAP REXP-1220U-RP (Controller {ctrl_num})"
                    elif total_bays == 8:
                        modal_name_inp.value = f"QNAP TS-879U-RP (Controller {ctrl_num})"
                    else:
                        modal_name_inp.value = f"QNAP {total_bays}-Bay 2U (Controller {ctrl_num})"
                elif new_orient == "supermicro_col_major":
                    if total_bays == 16:
                        modal_name_inp.value = f"Supermicro SC836 16-Bay 3U (Controller {ctrl_num})"
                    elif total_bays == 24:
                        modal_name_inp.value = f"Supermicro SC846 24-Bay 4U (Controller {ctrl_num})"
                    elif total_bays == 12:
                        modal_name_inp.value = f"Supermicro SC826 12-Bay 2U (Controller {ctrl_num})"
                    else:
                        modal_name_inp.value = f"Supermicro {total_bays}-Bay (Controller {ctrl_num})"
                elif new_orient == "standard_row_major":
                    modal_name_inp.value = f"Standard {total_bays}-Bay 2U (Controller {ctrl_num})"

            modal_orient_select = ui.select(
                options={
                    "qnap_row_major": "QNAP Row-Major (Bottom-Left 01 Origin)",
                    "supermicro_col_major": "Supermicro Column-Major (Bottom-Left 00 Origin)",
                    "standard_row_major": "Standard Row-Major (Top-Left 00/01 Origin)",
                },
                value="qnap_row_major",
                label="Backplane Progression & Numbering",
                on_change=lambda e: on_modal_orient_changed(e.value),
            ).classes("w-full").props("dense outlined text-xs")

            with ui.row().classes("justify-end w-full gap-2 mt-3 border-t pt-3"):
                ui.button("Cancel", on_click=add_shelf_dialog.close).props("flat dense")

                async def confirm_add_shelf():
                    s_info = shelf_modal_state["info"]
                    if not s_info:
                        return
                    disks = cached_telemetry["disks"] or await hal.get_disks()
                    comp_id = s_info["comp_id"]
                    r = int(modal_rows_inp.value or s_info["rows"])
                    c = int(modal_cols_inp.value or s_info["cols"])
                    cap = r * c
                    custom_name = modal_name_inp.value.strip() or s_info["shelf_name"]
                    orient = modal_orient_select.value

                    if orient == "qnap_row_major":
                        shelf_bay_slots = [
                            BaySlot(
                                slot_id=f"Bay {(row_idx * c) + col_idx + 1:02d}",
                                slot_type=SlotType.HOTSWAP_BAY,
                                has_led=True,
                                illumination_mode=IlluminationMode.OOB_SES,
                                location_guide=f"{custom_name} Bay {(row_idx * c) + col_idx + 1:02d}",
                            )
                            for row_idx in reversed(range(r))
                            for col_idx in range(c)
                        ]
                    elif orient == "supermicro_col_major":
                        shelf_bay_slots = [
                            BaySlot(
                                slot_id=f"Slot {(col_idx * r) + row_idx:02d}",
                                slot_type=SlotType.HOTSWAP_BAY,
                                has_led=True,
                                illumination_mode=IlluminationMode.OOB_SES,
                                location_guide=f"{custom_name} Slot {(col_idx * r) + row_idx:02d}",
                            )
                            for row_idx in reversed(range(r))
                            for col_idx in range(c)
                        ]
                    else:
                        shelf_bay_slots = [
                            BaySlot(
                                slot_id=f"Bay {idx:02d}",
                                slot_type=SlotType.HOTSWAP_BAY,
                                has_led=True,
                                illumination_mode=IlluminationMode.OOB_SES,
                                location_guide=f"{custom_name} Bay {idx:02d}",
                            )
                            for idx in range(cap)
                        ]

                    new_comp = Compartment(
                        id=comp_id,
                        name=custom_name,
                        is_external=True,
                        is_powered_on=True,
                        enclosure_wwn=s_info["wwn"],
                        rows=r,
                        cols=c,
                        slots=shelf_bay_slots,
                        illumination_mode=IlluminationMode.OOB_SES,
                    )
                    chassis_engine.config.compartments.append(new_comp)

                    if snapshot_state["snapshot"]:
                        reserved = {
                            normalize_serial(slot.serial)
                            for comp in chassis_engine.config.compartments if comp is not new_comp
                            for slot in comp.slots if slot.serial
                        }
                        available_snapshot = snapshot_state["snapshot"].model_copy(update={
                            "drives": [
                                drive for drive in snapshot_state["snapshot"].drives
                                if normalize_serial(drive.serial) not in reserved
                            ]
                        })
                        TopologyMapper.populate_chassis_from_snapshot(
                            ChassisConfig(compartments=[new_comp]), available_snapshot, disks
                        )

                    chassis_engine.save_config()
                    add_shelf_dialog.close()

                    if s_info in unmapped_shelves_state:
                        unmapped_shelves_state.remove(s_info)

                    ui.notify(f"Added {new_comp.name} ({r}x{c}) with {s_info['drive_count']} active drives!", type="positive")
                    refresh_view(render_controllers_strip)
                    refresh_view(render_calibration_cluster)
                    render_editor.refresh()

                ui.button("Confirm & Append to Chassis", icon="check", on_click=confirm_add_shelf).props("dense color=purple-8")

        @ui.refreshable
        def render_controllers_strip():
            controllers_container.clear()
            snapshot: Optional[HardwareTopologySnapshot] = snapshot_state["snapshot"]

            with controllers_container:
                if is_scanning["active"]:
                    with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 text-center"):
                        with ui.row().classes("justify-center items-center gap-3 w-full py-2"):
                            ui.spinner("dots", size="2rem", color="primary")
                            ui.label("Enumerating storage controllers and SAS backplanes...").classes("text-xs text-slate-600 font-semibold animate-pulse")

                if snapshot and snapshot.controllers:
                    with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm gap-2"):
                        with ui.row().classes("justify-between items-center w-full mb-1"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("developer_board", size="1.4rem").classes("text-blue-800")
                                ui.label("Hardware Storage Controllers & Bus Topology").classes("font-bold text-sm text-slate-800")
                            ui.badge(f"{len(snapshot.controllers)} Controllers Enumerated", color="blue-9").props("text-color=white text-xs")

                        with ui.row().classes("w-full gap-3 flex-wrap"):
                            for ctrl in snapshot.controllers:
                                is_act = ctrl.is_active
                                bg_cls = "bg-green-50 border-green-300" if is_act else "bg-slate-50 border-slate-200"
                                stat_badge = f"{ctrl.drive_count} Drives Active" if is_act else "Standby (0 Drives)"
                                badge_col = "positive" if is_act else "slate"

                                with ui.card().classes(f"p-3 border {bg_cls} rounded shadow-2xs flex-1 min-w-[220px]"):
                                    with ui.row().classes("justify-between items-center w-full"):
                                        ui.label(ctrl.name).classes("font-bold text-xs text-slate-800")
                                        ui.badge(stat_badge, color=badge_col).props("text-color=white text-[10px]")

                                    render_controller_details(ctrl, snapshot)

                if unmapped_shelves_state:
                    for shelf_info in unmapped_shelves_state:
                        with ui.card().classes("w-full p-4 bg-purple-50 border-2 border-purple-400 rounded shadow-md mt-2"):
                            with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                                with ui.row().classes("items-center gap-3"):
                                    ui.icon("extension", size="1.8rem").classes("text-purple-700")
                                    with ui.column().classes("gap-0"):
                                        ui.label(f"Unmapped Expansion Chassis: {shelf_info['shelf_name']}").classes("font-bold text-sm text-purple-950")
                                        d_count = shelf_info["drive_count"]
                                        dev_list = ", ".join(f"{d.bay_label} (S/N: {d.serial})" for d in shelf_info["drives"][:4])
                                        bp_tag = f"Backplane: {shelf_info['model']} • " if shelf_info.get("model") else ""
                                        ui.label(f"{bp_tag}Found {d_count} populated drive(s): {dev_list}").classes("text-xs text-purple-800")
                                        possible = shelf_info.get("possible_saved_shelves", [])
                                        if possible:
                                            ui.label(f"Drives are also assigned in: {', '.join(possible)}. Verify whether this is an existing shelf.").classes("text-xs text-amber-900")

                                def prompt_add_shelf(s=shelf_info):
                                    shelf_modal_state["info"] = s
                                    modal_name_inp.value = s["shelf_name"]
                                    modal_rows_inp.value = s["rows"]
                                    modal_cols_inp.value = s["cols"]
                                    modal_orient_select.value = s.get("layout_type", "qnap_row_major")
                                    on_modal_orient_changed(modal_orient_select.value)
                                    add_shelf_dialog.open()

                                if possible:
                                    ui.button("Review Existing Shelf", icon="fact_check", on_click=lambda: review_corrections()).props("dense flat color=amber-9 text-xs")
                                ui.button(
                                    f"+ Add as New Expansion Shelf ({shelf_info['est_capacity']} Bays, {shelf_info['rows']}x{shelf_info['cols']})",
                                    icon="add_circle",
                                    on_click=lambda _, s=shelf_info: prompt_add_shelf(s),
                                ).props("dense color=purple-8 text-xs")

        render_controllers_strip()

        # =========================================================
        # 3. 3-POINT CALIBRATION CLUSTER (ILLUMINATED LIGHTBULBS)
        # =========================================================
        calibration_container = ui.column().classes("w-full")

        @ui.refreshable
        def render_calibration_cluster():
            calibration_container.clear()
            comps = chassis_engine.config.compartments
            if not comps:
                return

            comp_options = {c.id: f"{c.name} ({len(c.slots)} bays)" for c in comps}
            if selected_target_comp_id["id"] not in comp_options:
                selected_target_comp_id["id"] = list(comp_options.keys())[0]

            with calibration_container:
                with ui.card().classes("w-full p-4 bg-indigo-50 border border-indigo-200 shadow-sm gap-2"):
                    with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("explore", size="1.4rem").classes("text-indigo-800")
                            with ui.column().classes("gap-0"):
                                ui.label("3-Point Orientation Calibration & Physical Verification").classes("font-bold text-sm text-indigo-950")
                                ui.label("Blink physical drive caddies to verify starting corner and row vs. column progression.").classes("text-[11px] text-indigo-700")

                        status_label = ui.label("All LEDs Idle").classes("font-mono text-xs text-indigo-900 font-semibold bg-white px-2 py-0.5 rounded border border-indigo-200")

                    with ui.row().classes("w-full items-center gap-2 flex-wrap mt-1"):
                        def on_target_comp_changed(c_id: str):
                            selected_target_comp_id["id"] = c_id
                            stop_all_blinking_sync()

                        ui.select(
                            options=comp_options,
                            value=selected_target_comp_id["id"],
                            label="Target Backplane / Shelf",
                            on_change=lambda e: on_target_comp_changed(e.value),
                        ).classes("w-72").props("dense outlined text-xs bg-white")

                        def get_current_target_comp() -> Compartment:
                            target_c = next((c for c in comps if c.id == selected_target_comp_id["id"]), None)
                            return target_c or comps[0]

                        async def blink_calibration_slot(target_mode: str):
                            comp = get_current_target_comp()
                            if comp.is_external and not comp.is_powered_on:
                                ui.notify(f"Cannot blink LEDs on '{comp.name}': shelf is in standby / powered off.", type="warning")
                                return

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
                            blink_state["calib_mode"] = target_mode
                            blink_state["countdown"] = 60
                            blink_state["pos_desc"] = pos_desc

                            ok, msg = chassis_engine.blink_slot(target_slot, True)

                            if ok:
                                status_label.set_text(f"Blinking {target_slot.slot_id} ({pos_desc})... 60s")
                                ui.notify(f"Blinking {target_slot.slot_id} on '{comp.name}' | Visual: {pos_desc}", type="info")
                            else:
                                ui.notify(f"Blink: {msg}", type="warning")

                            refresh_view(render_calibration_cluster)

                        def stop_all_blinking_sync():
                            if blink_state["active_slot"]:
                                chassis_engine.blink_slot(blink_state["active_slot"], False)
                                blink_state["active_slot"] = None
                                blink_state["calib_mode"] = None
                                blink_state["countdown"] = 0
                                blink_state["pos_desc"] = ""
                            status_label.set_text("All LEDs Idle")

                        async def stop_all_blinking():
                            stop_all_blinking_sync()
                            refresh_view(render_calibration_cluster)
                            ui.notify("Cleared all locate LEDs.", type="positive")

                        # Active Lightbulb Coloring
                        calib_active = blink_state.get("calib_mode")
                        is_00_on = (calib_active == "00" and blink_state["active_slot"] is not None)
                        is_01_on = (calib_active == "01" and blink_state["active_slot"] is not None)
                        is_last_on = (calib_active == "last" and blink_state["active_slot"] is not None)

                        # Button 00
                        icon_00_col = "text-amber-400" if is_00_on else "text-white"
                        text_00 = f"Blinking 00 ({blink_state['countdown']}s)" if is_00_on else "Blink 00 (Origin)"
                        with ui.button(on_click=lambda: blink_calibration_slot("00")).props("dense color=indigo text-xs text-white").tooltip("Blinks HW Slot 0. Look at server to verify origin corner"):
                            ui.icon("lightbulb", size="1.1rem").classes(f"{icon_00_col} mr-1")
                            ui.label(text_00)

                        # Button 01
                        icon_01_col = "text-amber-400" if is_01_on else "text-white"
                        text_01 = f"Blinking 01 ({blink_state['countdown']}s)" if is_01_on else "Blink 01 (Vector)"
                        with ui.button(on_click=lambda: blink_calibration_slot("01")).props("dense color=indigo text-xs text-white").tooltip("Blinks HW Slot 1. If it lights UP -> Column-Major; if RIGHT -> Row-Major"):
                            ui.icon("lightbulb", size="1.1rem").classes(f"{icon_01_col} mr-1")
                            ui.label(text_01)

                        # Button Last
                        icon_last_col = "text-amber-400" if is_last_on else "text-white"
                        text_last = f"Blinking Last ({blink_state['countdown']}s)" if is_last_on else "Blink Last (Corner)"
                        with ui.button(on_click=lambda: blink_calibration_slot("last")).props("dense color=indigo text-xs text-white").tooltip("Blinks the highest-numbered HW slot in the enclosure to confirm boundary"):
                            ui.icon("lightbulb", size="1.1rem").classes(f"{icon_last_col} mr-1")
                            ui.label(text_last)

                        ui.button("Stop Blinking", icon="highlight_off", on_click=stop_all_blinking).props("dense flat color=red text-xs")

                        ui.separator().props("vertical").classes("mx-2 h-6")
                        ui.label("Transforms:").classes("text-xs font-bold text-indigo-900")

                        def do_flip():
                            c = get_current_target_comp()
                            chassis_engine.flip_progression(c.id)
                            ui.notify(f"Toggled Row-Major ↔ Column-Major on '{c.name}'!", type="positive")
                            render_editor.refresh()

                        def do_invert_v():
                            c = get_current_target_comp()
                            chassis_engine.invert_vertical(c.id)
                            ui.notify(f"Inverted vertical origin (Top ↔ Bottom) on '{c.name}'!", type="positive")
                            render_editor.refresh()

                        def do_invert_h():
                            c = get_current_target_comp()
                            chassis_engine.invert_horizontal(c.id)
                            ui.notify(f"Inverted horizontal origin (Left ↔ Right) on '{c.name}'!", type="positive")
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
                                blink_state["calib_mode"] = None
                                status_label.set_text("All LEDs Idle (Auto-Off Expired)")
                                refresh_view(render_calibration_cluster)

                    ui.timer(1.0, tick_blink_timer)

        render_calibration_cluster()

        # =========================================================
        # 4. DRIFT BANNER (WITH STANDBY SHELF PROTECTION)
        # =========================================================
        drift_banner_container = ui.column().classes("w-full")

        def refresh_drift_after_layout_change():
            if drift_state["summary"] is None:
                return
            snapshot = snapshot_state["snapshot"]
            if snapshot and snapshot_state["fresh"] and not is_scanning["active"]:
                drift_state["summary"] = TopologyMapper.audit_drift(chassis_engine.config, snapshot)
            else:
                drift_state["summary"] = None
            refresh_view(render_drift_banner)

        def go_to_bay_editor():
            ui.run_javascript(f'document.getElementById("c{editor_container.id}")?.scrollIntoView({{behavior: "smooth", block: "start"}})')
            ui.notify("Edit the Drive selections below, then choose Save Chassis Layout. Unassign a drive before moving it to another bay.", type="info")

        def review_corrections():
            if is_scanning["active"] or not snapshot_state["fresh"]:
                ui.notify("A successful current hardware scan is required before reviewing bay assignments.", type="warning")
                return
            snapshot = snapshot_state["snapshot"]
            if not snapshot:
                ui.notify("Scan the hardware before reviewing bay assignments.", type="warning")
                return
            baseline = chassis_engine.config.model_dump_json()
            groups = TopologyMapper.unidentified_shelf_groups(snapshot)
            group_keys = list(groups)
            selected_groups: Dict[str, str] = {}
            with ui.dialog() as dialog, ui.card().classes("w-[760px] max-w-full p-5 gap-3"):
                ui.label("Review Proposed Bay Corrections").classes("text-lg font-bold")
                ui.label("No changes are saved until you approve them. Uncertain assignments remain unchanged.").classes("text-xs text-slate-600")
                linkable_shelves = []
                for compartment in chassis_engine.config.compartments:
                    wwn = normalize_wwn(compartment.enclosure_wwn)
                    if not compartment.is_external or not wwn:
                        continue
                    if sum(1 for c in chassis_engine.config.compartments if c.id == compartment.id) != 1:
                        continue
                    matching_enclosures = [e for e in snapshot.enclosures if e.is_powered_on and normalize_wwn(e.wwn) == wwn]
                    matching_drives = [
                        d for d in snapshot.drives
                        if (normalize_wwn(d.enclosure_wwn) or enclosure_wwn_from_address(d.canonical_address)) == wwn
                    ]
                    if len(matching_enclosures) == 1 and not matching_drives:
                        linkable_shelves.append(compartment)

                if linkable_shelves and groups:
                    ui.label("Optional: associate a detected group with a saved shelf only after physically verifying its drives and slots. This association is for this scan only.").classes("text-xs text-amber-900")
                    for index, key in enumerate(group_keys):
                        drives = groups[key]
                        details = ", ".join(f"slot {d.slot_raw}: {d.serial}" for d in sorted(drives, key=lambda drive: drive.slot_raw))
                        ui.label(f"Group {index + 1} — {drives[0].compartment_name}, controller {key[1]}, enclosure {key[2]}: {details}").classes("text-xs font-mono")
                    options = {"": "Do not associate"} | {
                        str(index): f"Group {index + 1}: {groups[key][0].compartment_name} (controller {key[1]}, enclosure {key[2]})"
                        for index, key in enumerate(group_keys)
                    }

                    def select_group(event, comp_id: str):
                        selected_groups[comp_id] = event.value or ""
                        render_proposal()

                    for compartment in linkable_shelves:
                        selected_groups[compartment.id] = ""
                        ui.select(
                            options=options, value="", label=f"Verified group for {compartment.name} ({compartment.enclosure_wwn})",
                            on_change=lambda event, comp_id=compartment.id: select_group(event, comp_id),
                        ).classes("w-full").props("dense outlined")

                proposal_body = ui.column().classes("w-full max-h-96 overflow-auto gap-1")

                def render_proposal():
                    proposal_body.clear()
                    selected_at_review = dict(selected_groups)
                    links = {
                        comp_id: group_keys[int(index)]
                        for comp_id, index in selected_at_review.items() if index
                    }
                    proposed, changes, warnings = TopologyMapper.propose_drift_resolution(
                        chassis_engine.config, snapshot, manual_shelf_groups=links
                    )
                    with proposal_body:
                        if not changes:
                            ui.label("No corrections can be proposed from the available evidence.").classes("text-sm")
                        for compartment, bay, old, new, old_address, new_address in changes:
                            ui.label(f"{compartment} / {bay}: {old or 'Empty'} → {new or 'Empty'}").classes("text-xs font-mono")
                            if old_address != new_address:
                                ui.label(f"{old_address or 'No address'} → {new_address or 'No address'}").classes("text-xs font-mono text-slate-500")
                        for warning in warnings:
                            ui.label(warning).classes("text-xs text-amber-800")
                        def save_reviewed():
                            if (
                                snapshot_state["snapshot"] is not snapshot
                                or not snapshot_state["fresh"]
                                or is_scanning["active"]
                                or chassis_engine.config.model_dump_json() != baseline
                                or selected_groups != selected_at_review
                            ):
                                ui.notify("The layout or hardware snapshot changed. Review the corrections again.", type="warning")
                                dialog.close()
                                return
                            if not chassis_engine.save_config(proposed):
                                ui.notify("Failed to save the reviewed layout. Check permissions.", type="negative")
                                return
                            drift_state["summary"] = None
                            dialog.close()
                            refresh_view(render_drift_banner)
                            refresh_view(render_calibration_cluster)
                            refresh_view(render_editor)
                            ui.notify("Reviewed bay corrections saved.", type="positive")

                        with ui.row().classes("justify-end w-full"):
                            def edit_assignments():
                                dialog.close()
                                go_to_bay_editor()

                            ui.button("Edit Bay Assignments", on_click=edit_assignments).props("flat color=primary")
                            ui.button("Cancel", on_click=dialog.close).props("flat")
                            if changes:
                                ui.button("Save Reviewed Corrections", on_click=save_reviewed).props("color=primary")
                render_proposal()
            dialog.open()

        @ui.refreshable
        def render_drift_banner():
            drift_banner_container.clear()
            summary: Optional[ChassisDriftSummary] = drift_state["summary"]
            if not summary:
                return

            if not summary.has_drift and summary.standby_shelves_count == 0 and summary.location_unverified_count == 0:
                return

            with drift_banner_container:
                if summary.has_drift:
                    with ui.card().classes("w-full p-4 bg-amber-50 border-2 border-amber-400 rounded shadow-sm"):
                        with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                            with ui.row().classes("items-center gap-2 text-amber-900 font-bold"):
                                ui.icon("warning", size="1.6rem").classes("text-amber-600")
                                ui.label("Physical Hardware Review Needed").classes("text-base")
                                ui.badge(f"{summary.moved_count} Moved | {summary.replaced_count} Replaced | {summary.missing_count} Missing | {summary.new_count} New | {summary.unresolved_count} Unresolved", color="amber-9").props("text-color=white text-xs")

                            ui.button("Review Proposed Corrections", icon="fact_check", on_click=review_corrections).props("dense color=amber-9 text-xs")

                        with ui.column().classes("gap-1 mt-1"):
                            for r in summary.reports:
                                if r.drift_type not in (DriftType.STANDBY_SHELF, DriftType.LOCATION_UNVERIFIED):
                                    ui.label(f"• {r.details}").classes("text-xs font-mono text-amber-900")

                if summary.location_unverified_count:
                    with ui.card().classes("w-full p-3 bg-blue-50 border border-blue-200 rounded shadow-2xs mt-2"):
                        ui.label(f"{summary.location_unverified_count} assigned drive(s) detected; physical bay locations cannot be verified automatically. Saved assignments are unchanged.").classes("text-xs font-semibold text-blue-900")
                        for report in summary.reports:
                            if report.drift_type == DriftType.LOCATION_UNVERIFIED:
                                ui.label(f"• {report.details}").classes("text-xs text-blue-900")
                        ui.button("Edit Bay Assignments", icon="edit", on_click=go_to_bay_editor).props("dense flat color=blue-9 text-xs")

                if summary.standby_shelves_count > 0:
                    with ui.card().classes("w-full p-3 bg-blue-50 border border-blue-200 rounded shadow-2xs mt-2"):
                        with ui.row().classes("justify-between items-center w-full"):
                            with ui.row().classes("items-center gap-2 text-blue-900"):
                                ui.icon("power_off", size="1.3rem").classes("text-blue-600")
                                ui.label(f"External Shelves in Standby ({summary.standby_shelves_count}): {', '.join(summary.standby_shelves)}").classes("text-xs font-semibold")
                            ui.badge("Powered Off / Standby", color="blue-7").props("text-color=white text-[10px]")

        render_drift_banner()

        # =========================================================
        # 5. CHASSIS METADATA & PRESET CATALOG SELECTOR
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
                    vendor_select = ui.select(options=vendor_options, value="All Vendors", label="Vendor Catalog").classes("w-44").props("dense outlined text-xs")

                    def get_available_models(v_filter: str) -> Dict[str, str]:
                        presets = ChassisCatalog.get_presets_by_vendor(v_filter)
                        return {p.id: f"{p.model_name} [{p.form_factor}]" for p in presets}

                    model_options = get_available_models(vendor_select.value)
                    initial_model = list(model_options.keys())[0] if model_options else ""
                    model_select = ui.select(options=model_options, value=initial_model, label="Chassis Model Preset").classes("w-80").props("dense outlined text-xs")

                    # Reactive Action Buttons (Apply Preset & Delete Custom Preset)
                    preset_actions_container = ui.row().classes("items-center gap-2")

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
                            render_calibration_cluster.refresh()
                            render_editor.refresh()

                    delete_target_id = {"id": ""}

                    @ui.refreshable
                    def render_preset_actions():
                        preset_actions_container.clear()
                        current_id = model_select.value
                        target_preset = ChassisCatalog.get_preset_by_id(current_id) if current_id else None

                        with preset_actions_container:
                            ui.button("Apply Preset", icon="view_quilt", on_click=apply_catalog_preset).props("dense flat color=secondary text-xs")

                            if target_preset is not None and target_preset.is_custom:
                                def confirm_delete_preset(pid=current_id, pname=target_preset.model_name):
                                    delete_preset_dialog_title.set_text(f"Delete Custom Preset: '{pname}'?")
                                    delete_target_id["id"] = pid
                                    delete_preset_confirm_dialog.open()

                                ui.button("Delete Preset", icon="delete_forever", on_click=confirm_delete_preset).props(
                                    "dense flat color=red text-xs"
                                ).tooltip(f"Permanently delete custom preset '{target_preset.model_name}'")

                    render_preset_actions()

                    def on_vendor_changed(v_val):
                        new_models = get_available_models(v_val)
                        model_select.options = new_models
                        model_select.value = list(new_models.keys())[0] if new_models else ""
                        model_select.update()
                        render_preset_actions.refresh()

                    vendor_select.on_value_change(lambda e: on_vendor_changed(e.value))
                    model_select.on_value_change(lambda _: render_preset_actions.refresh())

        # Modal for Confirming Custom Preset Deletion
        with ui.dialog() as delete_preset_confirm_dialog, ui.card().classes("w-[500px] p-6 gap-3 border-2 border-red-500 shadow-2xl"):
            with ui.row().classes("items-center gap-2 text-red-700"):
                ui.icon("warning", size="1.8rem")
                delete_preset_dialog_title = ui.label("Delete Custom Preset?").classes("text-base font-bold")
            ui.label("This will permanently delete this custom layout from /config/user/presets/. This action cannot be undone.").classes("text-xs text-slate-700")

            with ui.row().classes("justify-end w-full gap-2 mt-2"):
                ui.button("Cancel", on_click=delete_preset_confirm_dialog.close).props("flat dense text-xs")

                def do_delete_preset():
                    pid = delete_target_id["id"]
                    if not pid:
                        return
                    ok, msg = ChassisCatalog.delete_user_preset(pid)
                    delete_preset_confirm_dialog.close()
                    if ok:
                        ui.notify(msg, type="positive")
                        new_vendors = ["All Vendors"] + ChassisCatalog.get_vendors()
                        vendor_select.options = new_vendors
                        vendor_select.value = "All Vendors"
                        on_vendor_changed("All Vendors")
                    else:
                        ui.notify(msg, type="negative")

                ui.button("Delete Permanently", color="red", on_click=do_delete_preset).props("dense text-xs")

        # =========================================================
        # 6. ENHANCED AUTO-DISCOVERY MODAL (PRESET DROPDOWN + WIZARD)
        # =========================================================
        with ui.dialog() as auto_detect_dialog, ui.card().classes("w-[840px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between border-b pb-2 w-full"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("auto_fix_high", size="1.8rem").classes("text-indigo-600")
                    ui.label("Backplane & Controller Auto-Discovery").classes("text-lg font-bold text-slate-800")

                def close_auto_dialog():
                    auto_detect_dialog.close()
                    refresh_view(render_controllers_strip)
                    refresh_view(render_editor)

                ui.button(icon="close", on_click=close_auto_dialog).props("flat dense round")

            discovery_modal_body = ui.column().classes("w-full gap-3 my-2")

            def render_discovery_modal(rec_cfg: Optional[ChassisConfig], rec_msg: str):
                discovery_modal_body.clear()
                snapshot: Optional[HardwareTopologySnapshot] = snapshot_state["snapshot"]

                all_catalog_presets = ChassisCatalog.list_presets()
                preset_options: Dict[str, str] = {}

                # 1. Top recommendation
                if rec_cfg:
                    preset_options["__rec__"] = f"⭐ Recommended Match: {rec_cfg.model_name}"

                # 2. Custom User Presets
                custom_presets = [p for p in all_catalog_presets if p.is_custom]
                for cp in custom_presets:
                    preset_options[cp.id] = f"⭐ [Custom User Preset] {cp.model_name} ({cp.total_drives_capacity} Bays)"

                # 3. Built-in presets
                builtins = [p for p in all_catalog_presets if not p.is_custom]
                for bp in builtins:
                    preset_options[bp.id] = f"{bp.vendor}: {bp.model_name} [{bp.form_factor}]"

                modal_selected_preset = {"id": "__rec__" if rec_cfg else list(preset_options.keys())[0]}

                with discovery_modal_body:
                    ui.label("Detected Storage Controllers:").classes("font-bold text-xs text-slate-700")
                    with ui.row().classes("w-full gap-2 flex-wrap"):
                        if snapshot and snapshot.controllers:
                            for ctrl in snapshot.controllers:
                                bg_c = "bg-green-50 border-green-300" if ctrl.is_active else "bg-slate-100 border-slate-300"
                                badge_c = "green-8" if ctrl.is_active else "slate"
                                stat_txt = f"{ctrl.drive_count} Drives Active" if ctrl.is_active else "Standby / Empty (0 Drives)"
                                with ui.card().classes(f"p-2.5 border {bg_c} rounded shadow-2xs flex-1 min-w-[220px]"):
                                    with ui.row().classes("justify-between items-center w-full"):
                                        ui.label(f"{ctrl.name}").classes("font-bold text-xs text-slate-800")
                                        ui.badge(stat_txt, color=badge_c).props("text-color=white text-[10px]")
                                    render_controller_details(ctrl, snapshot)
                        else:
                            ui.label("No discrete SAS/RAID controllers enumerated (Onboard SATA / NVMe only).").classes("text-xs text-slate-500 italic")

                    ui.separator().classes("my-1")

                    ui.label(f"Discovered Physical Drive Slots ({len(snapshot.drives) if snapshot else 0} Total):").classes("font-bold text-xs text-slate-700")
                    if snapshot:
                        for d in snapshot.drives[:12]:
                            method_tag = f"[{d.illumination_mode.value.upper()}]"
                            addr_tag = f"<{d.canonical_address}>" if d.canonical_address else ""
                            ui.label(f"• {d.bay_label} ({addr_tag}) in {d.compartment_name} -> {d.name or 'Empty'} (S/N: {d.serial or '—'}) {method_tag}").classes("text-xs font-mono text-slate-700")
                        if len(snapshot.drives) > 12:
                            ui.label(f"... and {len(snapshot.drives) - 12} more physical slots").classes("text-xs text-slate-400 italic")

                    with ui.card().classes("w-full p-4 bg-indigo-50 border border-indigo-200 rounded mt-2 gap-2"):
                        ui.label("Hardware Topology Assessment & Recommendation:").classes("font-bold text-xs text-indigo-950")
                        ui.label(rec_msg).classes("text-xs text-indigo-800 font-semibold")

                        ui.separator().classes("my-1")

                        ui.label("Choose Layout to Adopt:").classes("text-xs font-bold text-slate-700 mt-1")
                        preset_dropdown = ui.select(
                            options=preset_options,
                            value=modal_selected_preset["id"],
                            label="Preset or Custom Layout to Apply",
                            on_change=lambda e: modal_selected_preset.update(id=e.value)
                        ).classes("w-full bg-white").props("dense outlined text-xs")

                with discovery_modal_body, ui.row().classes("justify-between items-center w-full border-t pt-3 mt-2 flex-wrap gap-2"):
                    ui.button("Continue Without Changing Layout", on_click=close_auto_dialog).props("flat dense text-xs")

                    with ui.row().classes("gap-2 items-center"):
                        def launch_custom_wizard():
                            auto_detect_dialog.close()
                            open_custom_layout_wizard()

                        ui.button(
                            "Build Custom Layout from Discovered Hardware",
                            icon="handyman",
                            on_click=launch_custom_wizard
                        ).props("dense flat color=purple-8 text-xs").tooltip(
                            "Create an exact custom layout tailored to your specific laptop, desktop, or server"
                        )

                        def adopt_selected():
                            sel_id = modal_selected_preset["id"]
                            target_cfg: Optional[ChassisConfig] = None

                            if sel_id == "__rec__":
                                target_cfg = rec_cfg
                            else:
                                target_cfg = ChassisCatalog.get_preset_by_id(sel_id)

                            if target_cfg:
                                target_cfg.name = chassis_engine.config.name or target_cfg.name
                                target_cfg.rack_location = chassis_engine.config.rack_location

                                if snapshot_state["snapshot"]:
                                    disks = cached_telemetry["disks"]
                                    TopologyMapper.populate_chassis_from_snapshot(target_cfg, snapshot_state["snapshot"], disks)
                                    TopologyMapper.record_missing_addresses(target_cfg, snapshot_state["snapshot"])

                                chassis_engine.config = target_cfg
                                chassis_engine.save_config()
                                auto_detect_dialog.close()
                                ui.notify(f"Adopted layout: '{target_cfg.model_name}'!", type="positive")
                                render_controllers_strip.refresh()
                                render_calibration_cluster.refresh()
                                render_editor.refresh()

                        ui.button("Adopt Selected Preset", icon="done_all", on_click=adopt_selected).props("dense color=primary text-xs")

            auto_detect_dialog.on("hide", lambda: (render_controllers_strip.refresh(), render_editor.refresh()))

        # =========================================================
        # 7. GUIDED WIZARD: CREATE CUSTOM LAYOUT FROM DISCOVERED HARDWARE
        # =========================================================
        with ui.dialog() as custom_wizard_dialog, ui.card().classes("w-[740px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("handyman", size="1.6rem").classes("text-purple-700")
                    ui.label("Build Custom Layout from Discovered Drives").classes("text-lg font-bold text-slate-800")
                ui.button(icon="close", on_click=custom_wizard_dialog.close).props("flat dense round")

            wizard_body = ui.column().classes("w-full gap-3 my-1")

            def open_custom_layout_wizard():
                wizard_body.clear()
                snapshot: Optional[HardwareTopologySnapshot] = snapshot_state["snapshot"]
                drives = [d for d in snapshot.drives if not d.is_external] if snapshot else []
                num_drives = len(drives)

                is_all_nvme = all(d.slot_type == SlotType.M2_NVME for d in drives) if drives else False
                default_name = "Internal M.2 NVMe Storage" if is_all_nvme else "Main Drive Compartment"
                default_cols = min(num_drives, 4) if num_drives > 0 else 2
                default_rows = (num_drives + default_cols - 1) // default_cols if default_cols > 0 else 1

                with wizard_body:
                    ui.label("Discovered Host Storage Devices:").classes("font-bold text-xs text-slate-700")
                    with ui.card().classes("w-full p-3 bg-slate-50 border rounded gap-1 max-h-36 overflow-y-auto"):
                        if drives:
                            for idx, d in enumerate(drives):
                                ui.label(f"• Drive {idx+1}: /dev/{d.name} ({d.model}) — S/N: {d.serial} — <{d.canonical_address}>").classes("font-mono text-xs text-slate-700")
                        else:
                            ui.label("No active drives enumerated.").classes("text-xs text-slate-400 italic")

                    ui.separator().classes("my-1")

                    with ui.row().classes("w-full gap-4"):
                        wiz_name_inp = ui.input(label="Compartment Name", value=default_name).classes("flex-1").props("dense outlined text-xs")
                        wiz_model_inp = ui.input(label="Custom Model / Chassis Name", value=chassis_engine.config.name or "Custom Storage").classes("flex-1").props("dense outlined text-xs")

                    with ui.row().classes("w-full gap-4"):
                        wiz_rows_inp = ui.number(label="Grid Rows", value=default_rows, min=1, max=12).classes("flex-1").props("dense outlined text-xs")
                        wiz_cols_inp = ui.number(label="Grid Columns", value=default_cols, min=1, max=16).classes("flex-1").props("dense outlined text-xs")

                    with ui.row().classes("w-full gap-4"):
                        slot_type_options = {
                            SlotType.M2_NVME.value: "M.2 NVMe (PCIe Carrier / Motherboard)",
                            SlotType.HOTSWAP_BAY.value: "Hot-Swap Drive Caddy (3.5\" / 2.5\")",
                            SlotType.INTERNAL_SLED.value: "Internal Drive Sled (Mid-Chassis / Floor)",
                            SlotType.SATADOM.value: "SATADOM (Flash Disk-On-Module)",
                        }
                        default_st_val = SlotType.M2_NVME.value if is_all_nvme else SlotType.HOTSWAP_BAY.value
                        wiz_slot_type = ui.select(options=slot_type_options, value=default_st_val, label="Default Slot Type").classes("flex-1").props("dense outlined text-xs")

                        illum_options = {
                            IlluminationMode.NONE.value: "None (Internal / Motherboard - No LEDs)",
                            IlluminationMode.OOB_SES.value: "Out-of-Band (SES / SGPIO Locate LED)",
                            IlluminationMode.INBAND_PIN11.value: "In-Band Pin 11 Activity Strobe",
                        }
                        default_il_val = IlluminationMode.NONE.value if is_all_nvme else IlluminationMode.OOB_SES.value
                        wiz_illum = ui.select(options=illum_options, value=default_il_val, label="Chassis Illumination Mode").classes("flex-1").props("dense outlined text-xs")

                    wiz_autopop_cb = ui.checkbox(
                        "Auto-populate discovered drives in order with pre-stamped hardware addresses",
                        value=True
                    ).props("dense text-xs")

                with ui.row().classes("justify-between items-center w-full border-t pt-3 mt-2"):
                    ui.button("Cancel", on_click=custom_wizard_dialog.close).props("flat dense text-xs")

                    def confirm_create_custom_layout():
                        r = int(wiz_rows_inp.value or 1)
                        c = int(wiz_cols_inp.value or 1)
                        total_slots = r * c
                        st_enum = SlotType(wiz_slot_type.value)
                        il_enum = IlluminationMode(wiz_illum.value)

                        slots = []
                        for idx in range(total_slots):
                            if wiz_autopop_cb.value and idx < len(drives):
                                d = drives[idx]
                                s_label = f"M.2 Slot {idx + 1}" if st_enum == SlotType.M2_NVME else f"Slot {idx:02d}"
                                slots.append(
                                    BaySlot(
                                        slot_id=s_label,
                                        slot_type=st_enum,
                                        serial=d.serial,
                                        model=d.model,
                                        device_path=d.device_path,
                                        address=d.canonical_address,
                                        has_led=(il_enum != IlluminationMode.NONE),
                                        illumination_mode=il_enum,
                                    )
                                )
                            else:
                                slots.append(
                                    BaySlot(
                                        slot_id=f"Slot {idx:02d}",
                                        slot_type=st_enum,
                                        has_led=(il_enum != IlluminationMode.NONE),
                                        illumination_mode=il_enum,
                                    )
                                )

                        new_comp = Compartment(
                            id="main_custom_bays",
                            name=wiz_name_inp.value.strip() or "Custom Drive Bays",
                            rows=r,
                            cols=c,
                            slots=slots,
                            illumination_mode=il_enum,
                        )

                        custom_chassis = ChassisConfig(
                            id=f"custom_{uuid.uuid4().hex[:6]}",
                            name=wiz_model_inp.value.strip() or "Custom Storage Chassis",
                            vendor="Custom User Presets",
                            model_name=wiz_model_inp.value.strip() or "Custom Layout",
                            form_factor="Custom",
                            description=f"Tailored layout with {len(slots)} slots and pre-stamped hardware addresses.",
                            compartments=[new_comp],
                            is_custom=True,
                        )

                        ChassisCatalog.save_user_preset(
                            config=custom_chassis,
                            preset_id=custom_chassis.id,
                            vendor="Custom User Presets",
                            model_name=custom_chassis.model_name,
                            form_factor="Custom",
                        )

                        chassis_engine.config = custom_chassis
                        chassis_engine.save_config()
                        custom_wizard_dialog.close()

                        ui.notify(f"Created custom layout '{custom_chassis.model_name}' ({r}x{c}) with pre-stamped addresses!", type="positive")
                        render_controllers_strip.refresh()
                        render_calibration_cluster.refresh()
                        render_editor.refresh()

                    ui.button("Create & Apply Custom Layout", icon="check", on_click=confirm_create_custom_layout).props("dense color=purple-8 text-xs")

                custom_wizard_dialog.open()

        # =========================================================
        # 8. MODAL: CALIBRATION WIZARD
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
                    chassis_engine.blink_slot(calib_state["groups"][calib_state["current_idx"]]["rep_slot"], False)

                calib_state["stage"] = stage_name
                target_slot = calib_state["groups"][calib_state["current_idx"]]["rep_slot"]

                if stage_name == "oob":
                    chassis_engine.blink_slot(target_slot, True)
                elif stage_name == "inband":
                    clean = target_slot.device_path.replace("/dev/", "").strip()
                    HardwareActuator.pulse_pin11_heartbeat(clean, True, duration=60)

                render_calibration_step()

            def save_group_method(method_val: str):
                grp = calib_state["groups"][calib_state["current_idx"]]
                chassis_engine.config.topology_groups[grp["group_id"]] = method_val

                for c in chassis_engine.config.compartments:
                    if (c.topology_group_id or c.id) == grp["group_id"]:
                        c.illumination_mode = IlluminationMode(method_val)
                        for s in c.slots:
                            s.illumination_mode = IlluminationMode(method_val)

                if calib_state["active_dev"]:
                    chassis_engine.blink_slot(calib_state["groups"][calib_state["current_idx"]]["rep_slot"], False)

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
                render_calibration_cluster.refresh()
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
        # 9. MODALS: SAVE AS NEW PRESET & ENHANCED ADD COMPARTMENT
        # =========================================================
        with ui.dialog() as save_preset_dialog, ui.card().classes("w-[500px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("bookmark_add", size="1.6rem").classes("text-purple-700")
                    ui.label("Save Current Layout as Preset").classes("text-lg font-bold text-slate-800")
                ui.button(icon="close", on_click=save_preset_dialog.close).props("flat dense round")

            preset_vendor_inp = ui.input(label="Vendor / Category", value="Custom User Presets").classes("w-full").props("dense outlined text-xs")
            preset_model_inp = ui.input(label="Chassis Model Name", placeholder="e.g. ThinkPad Laptop P73").classes("w-full").props("dense outlined text-xs")
            preset_ff_inp = ui.select(options=["Laptop / Desktop", "1U", "2U", "3U", "4U", "JBOD Shelf", "Custom"], value="Laptop / Desktop", label="Form Factor").classes("w-full").props("dense outlined text-xs")
            preset_id_inp = ui.input(label="Preset Identifier (Slug)", placeholder="e.g. thinkpad_p73_2nvme").classes("w-full").props("dense outlined text-xs")

            with ui.row().classes("justify-end w-full gap-2 mt-2"):
                ui.button("Cancel", on_click=save_preset_dialog.close).props("flat dense text-xs")

                def do_save_preset():
                    if not preset_model_inp.value.strip():
                        ui.notify("Please enter a model name.", type="warning")
                        return
                    clean_slug = preset_id_inp.value.strip() or preset_model_inp.value.strip().lower().replace(" ", "_")
                    ok, msg = ChassisCatalog.save_user_preset(
                        config=chassis_engine.config,
                        preset_id=clean_slug,
                        vendor=preset_vendor_inp.value.strip() or "Custom User Presets",
                        model_name=preset_model_inp.value.strip(),
                        form_factor=preset_ff_inp.value,
                    )
                    if ok:
                        save_preset_dialog.close()
                        ui.notify(msg, type="positive")
                    else:
                        ui.notify(msg, type="negative")

                ui.button("Save Preset", icon="save", on_click=do_save_preset).props("dense color=purple-8 text-xs")

        # Enhanced Add Chassis Compartment Modal
        with ui.dialog() as add_comp_dialog, ui.card().classes("w-[560px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("add_box", size="1.6rem").classes("text-teal-700")
                    ui.label("Add Chassis Compartment").classes("text-lg font-bold text-slate-800")
                ui.button(icon="close", on_click=add_comp_dialog.close).props("flat dense round")

            c_name_inp = ui.input(label="Compartment Name", value="Front Bays").classes("w-full").props("dense outlined text-xs")
            with ui.row().classes("w-full gap-4"):
                c_rows_inp = ui.number(label="Rows", value=1, min=1, max=24).classes("flex-1").props("dense outlined text-xs")
                c_cols_inp = ui.number(label="Columns", value=4, min=1, max=24).classes("flex-1").props("dense outlined text-xs")

            with ui.row().classes("w-full gap-4"):
                add_st_options = {
                    SlotType.HOTSWAP_BAY.value: "Hot-Swap 3.5\" / 2.5\" Caddy",
                    SlotType.M2_NVME.value: "M.2 NVMe (PCIe Carrier / Motherboard)",
                    SlotType.INTERNAL_SLED.value: "Internal Drive Sled (Mid-Chassis / Floor)",
                    SlotType.SATADOM.value: "SATADOM (Flash Module)",
                }
                c_slot_type_select = ui.select(options=add_st_options, value=SlotType.HOTSWAP_BAY.value, label="Default Slot Type").classes("flex-1").props("dense outlined text-xs")

                add_il_options = {
                    IlluminationMode.OOB_SES.value: "Out-of-Band (SES / SGPIO Locate LED)",
                    IlluminationMode.INBAND_PIN11.value: "In-Band Pin 11 Activity Pulse",
                    IlluminationMode.NONE.value: "None (Internal / Motherboard - No LEDs)",
                }
                c_illum_select = ui.select(options=add_il_options, value=IlluminationMode.OOB_SES.value, label="Illumination Mode").classes("flex-1").props("dense outlined text-xs")

            c_auto_populate_cb = ui.checkbox("Auto-populate with unassigned discovered drives in sequence", value=True).props("dense text-xs")
            with ui.row().classes("gap-4"):
                c_external_cb = ui.checkbox("External JBOD Expansion Shelf", value=False).props("dense text-xs")
                c_internal_cb = ui.checkbox("Internal Bracket / Lid Required", value=False).props("dense text-xs")

            with ui.row().classes("justify-end w-full gap-2 mt-2 border-t pt-2"):
                ui.button("Cancel", on_click=add_comp_dialog.close).props("flat dense text-xs")

                def do_add_comp():
                    new_id = f"comp_{uuid.uuid4().hex[:6]}"
                    r = int(c_rows_inp.value or 1)
                    c = int(c_cols_inp.value or 1)
                    total_bays = r * c
                    st_enum = SlotType(c_slot_type_select.value)
                    il_enum = IlluminationMode(c_illum_select.value)

                    snapshot = snapshot_state.get("snapshot")
                    assigned_serials = {s.serial for comp in chassis_engine.config.compartments for s in comp.slots if s.serial}
                    unassigned_drives = [d for d in snapshot.drives if d.serial not in assigned_serials] if snapshot else []

                    slots = []
                    for i in range(total_bays):
                        if c_auto_populate_cb.value and i < len(unassigned_drives):
                            d = unassigned_drives[i]
                            s_label = f"M.2 Slot {i + 1}" if st_enum == SlotType.M2_NVME else f"Slot {i:02d}"
                            slots.append(
                                BaySlot(
                                    slot_id=s_label,
                                    slot_type=st_enum,
                                    serial=d.serial,
                                    model=d.model,
                                    device_path=d.device_path,
                                    address=d.canonical_address,
                                    has_led=(il_enum != IlluminationMode.NONE),
                                    illumination_mode=il_enum,
                                    is_mounted=getattr(d, "is_mounted", True),
                                    mount_point=getattr(d, "mount_point", ""),
                                )
                            )
                        else:
                            slots.append(
                                BaySlot(
                                    slot_id=f"Slot {i:02d}",
                                    slot_type=st_enum,
                                    has_led=(il_enum != IlluminationMode.NONE),
                                    illumination_mode=il_enum,
                                )
                            )

                    comp = Compartment(
                        id=new_id,
                        name=c_name_inp.value.strip() or "Compartment",
                        rows=r,
                        cols=c,
                        is_external=c_external_cb.value is True,
                        is_internal=c_internal_cb.value is True,
                        slots=slots,
                        illumination_mode=il_enum,
                    )
                    chassis_engine.config.compartments.append(comp)
                    chassis_engine.save_config()
                    add_comp_dialog.close()
                    ui.notify(f"Added compartment '{comp.name}' ({r}x{c})", type="positive")
                    render_calibration_cluster.refresh()
                    render_editor.refresh()

                ui.button("Create Compartment", icon="add", on_click=do_add_comp).props("dense color=teal-8 text-xs")

        # =========================================================
        # 10. INTERACTIVE DRIVE ASSIGNMENT & PER-BAY BLINK EDITOR
        # =========================================================
        editor_container = ui.column().classes("w-full gap-4")

        @ui.refreshable
        async def render_editor():
            editor_container.clear()
            if is_scanning["active"]:
                with editor_container:
                    with ui.card().classes("w-full p-8 text-center bg-slate-50 border border-slate-200"):
                        ui.spinner("dots", size="2.5rem", color="primary").classes("mb-2")
                        ui.label("Loading physical chassis layout and drive telemetry...").classes("text-sm text-slate-600 font-semibold animate-pulse")
                return

            disks = cached_telemetry["disks"] or await hal.get_disks()
            pools = cached_telemetry["pools"] or await hal.get_zpools()
            chassis_engine.enrich_with_telemetry(disks, pools)
            cfg = chassis_engine.config

            disk_options: Dict[str, str] = {"": "— Unassigned / Empty Bay —"}
            for d in disks:
                sn_clean = normalize_serial(d.serial)
                if sn_clean:
                    disk_options[sn_clean] = f"S/N: {sn_clean} — /dev/{d.name} ({d.model}) [{d.pool or 'No Pool'}]"

            snapshot = snapshot_state["snapshot"]
            if snapshot:
                for d in snapshot.drives:
                    sn_clean = normalize_serial(d.serial)
                    if sn_clean and sn_clean not in disk_options:
                        disk_options[sn_clean] = f"S/N: {sn_clean} — {d.canonical_address or 'location unavailable'} [Discovered]"

            for comp in cfg.compartments:
                for s in comp.slots:
                    if s.serial:
                        clean_s = normalize_serial(s.serial)
                        if clean_s and clean_s not in disk_options:
                            disk_options[clean_s] = f"S/N: {clean_s} (Offline / Standby)"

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
                        # Compartment Header with Inline Editable Title & Per-Compartment Transforms
                        with ui.row().classes("justify-between items-center w-full mb-3 border-b pb-2 flex-wrap gap-2"):
                            with ui.row().classes("items-center gap-2 flex-wrap"):
                                ui.icon("dns" if not comp.is_internal else "memory", size="1.4rem").classes("text-blue-700")

                                def on_name_changed(new_val: str, c=comp):
                                    c.name = new_val.strip() or c.name
                                    render_calibration_cluster.refresh()

                                ui.input(
                                    value=comp.name,
                                    on_change=lambda e, c=comp: on_name_changed(e.value, c)
                                ).classes("w-72").props("dense outlined text-xs font-bold")

                                ui.badge(f"{comp.rows} rows × {comp.cols} cols ({len(comp.slots)} bays)", color="slate").props("text-color=white text-xs")
                                if comp.is_external:
                                    status_color = "positive" if comp.is_powered_on else "blue-7"
                                    ui.badge("Online" if comp.is_powered_on else "Standby Shelf (Powered Off)", color=status_color).props("text-color=white text-xs")

                            # Per-Compartment Quick Transforms & Illumination
                            with ui.row().classes("items-center gap-1.5 flex-wrap"):
                                def comp_flip(c_id=comp.id):
                                    chassis_engine.flip_progression(c_id)
                                    ui.notify(f"Toggled Row ↔ Col on '{comp.name}'", type="positive")
                                    render_editor.refresh()

                                def comp_invert_v(c_id=comp.id):
                                    chassis_engine.invert_vertical(c_id)
                                    ui.notify(f"Inverted Top ↔ Bottom on '{comp.name}'", type="positive")
                                    render_editor.refresh()

                                def comp_invert_h(c_id=comp.id):
                                    chassis_engine.invert_horizontal(c_id)
                                    ui.notify(f"Inverted Left ↔ Right on '{comp.name}'", type="positive")
                                    render_editor.refresh()

                                ui.button(icon="swap_calls", on_click=lambda _, cid=comp.id: comp_flip(cid)).props("dense flat text-xs color=indigo-9").tooltip(f"Flip Row ↔ Col on {comp.name}")
                                ui.button(icon="swap_vert", on_click=lambda _, cid=comp.id: comp_invert_v(cid)).props("dense flat text-xs color=indigo-9").tooltip(f"Invert Top ↔ Bottom on {comp.name}")
                                ui.button(icon="swap_horiz", on_click=lambda _, cid=comp.id: comp_invert_h(cid)).props("dense flat text-xs color=indigo-9").tooltip(f"Invert Left ↔ Right on {comp.name}")

                                ui.separator().props("vertical").classes("mx-1 h-5")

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
                                ).classes("w-44").props("dense outlined text-xs")

                                def delete_comp(target_comp=comp):
                                    cfg.compartments.remove(target_comp)
                                    chassis_engine.save_config()
                                    ui.notify(f"Removed '{target_comp.name}'", type="info")
                                    render_calibration_cluster.refresh()
                                    render_editor.refresh()

                                ui.button(icon="delete", on_click=delete_comp).props("flat dense color=red text-xs").tooltip("Delete compartment")

                        # Collapsed card for standby expansion shelves
                        if is_standby and not is_expanded:
                            with ui.card().classes("w-full p-4 bg-slate-50 border border-dashed border-slate-300 rounded text-center my-2"):
                                with ui.row().classes("justify-between items-center w-full"):
                                    with ui.row().classes("items-center gap-2 text-slate-600"):
                                        ui.icon("power_off", size="1.4rem").classes("text-slate-400")
                                        ui.label(f"External shelf '{comp.name}' is currently powered off / in standby.").classes("text-xs font-semibold")
                                        if comp.enclosure_wwn:
                                            ui.label(f"(WWN: {comp.enclosure_wwn})").classes("text-[10px] font-mono text-slate-400")

                                    def toggle_expand(c_id=comp.id):
                                        expanded_standby_shelves.add(c_id)
                                        render_editor.refresh()

                                    ui.button("Show Grid", icon="visibility", on_click=toggle_expand).props("dense flat text-xs color=slate")
                            continue

                        if is_standby and is_expanded:
                            with ui.row().classes("w-full justify-between items-center px-2 py-1 bg-slate-100 rounded mb-2 text-xs text-slate-500"):
                                ui.label(f"Displaying offline slots for standby shelf '{comp.name}' (WWN: {comp.enclosure_wwn or 'N/A'})")

                                def toggle_collapse(c_id=comp.id):
                                    expanded_standby_shelves.discard(c_id)
                                    render_editor.refresh()

                                ui.button("Hide Grid", icon="visibility_off", on_click=toggle_collapse).props("dense flat text-xs color=slate")

                        # Render physical grid with widened 210px columns
                        with ui.column().classes("w-full overflow-x-auto pb-2"):
                            with ui.element("div").style(f"display: grid; grid-template-columns: repeat({comp.cols}, 210px); gap: 8px; justify-content: start; min-width: fit-content;"):
                                for slot in comp.slots:
                                    is_mounted = getattr(slot, "is_mounted", True)

                                    with ui.card().classes("w-[210px] p-2 bg-slate-50 border border-slate-200 shadow-2xs rounded"):
                                        with ui.row().classes("justify-between items-center w-full mb-1"):
                                            with ui.row().classes("items-center gap-1"):
                                                ui.input(value=slot.slot_id).bind_value(slot, "slot_id").classes("w-20").props("dense outlined text-xs")
                                                if not is_mounted and slot.is_occupied:
                                                    ui.badge("UNMOUNTED", color="slate").props("text-color=white text-[8px] px-1").tooltip("Drive is detected but has no active pool or filesystem mountpoint")

                                            mode_val = getattr(slot, "illumination_mode", comp.illumination_mode)

                                            # Direct reactive button color switching
                                            if mode_val == IlluminationMode.OOB_SES:
                                                is_on_init = (blink_state["active_slot"] == slot)
                                                slot_btn = ui.button(icon="lightbulb").props(
                                                    f"dense flat round text-xs color={'amber-9' if is_on_init else 'slate'}"
                                                ).tooltip("Out-of-band locate beacon (SES / SGPIO)")

                                                def make_toggle_ses(b=slot_btn, s=slot, c=comp):
                                                    def toggle_action():
                                                        is_on = (blink_state["active_slot"] == s)
                                                        ok, msg = chassis_engine.blink_slot(s, not is_on)
                                                        pos = get_slot_grid_position(c, s)
                                                        if is_on:
                                                            blink_state["active_slot"] = None
                                                            blink_state["active_btn"] = None
                                                            blink_state["countdown"] = 0
                                                            blink_state["pos_desc"] = ""
                                                            b.props(remove="color=amber-9")
                                                            b.props("color=slate")
                                                            ui.notify(f"Stopped blinking {s.slot_id} ({pos})", type="info")
                                                        else:
                                                            if blink_state["active_btn"]:
                                                                try:
                                                                    prev_mode = blink_state.get("active_mode", "oob_ses")
                                                                    blink_state["active_btn"].props(remove="color=amber-9")
                                                                    blink_state["active_btn"].props(f"color={'slate' if prev_mode == 'oob_ses' else 'teal-7'}")
                                                                except Exception:
                                                                    pass
                                                            blink_state["active_slot"] = s
                                                            blink_state["active_btn"] = b
                                                            blink_state["active_mode"] = "oob_ses"
                                                            blink_state["countdown"] = 60
                                                            blink_state["pos_desc"] = pos
                                                            b.props(remove="color=slate")
                                                            b.props("color=amber-9")
                                                            ui.notify(f"Started blinking {s.slot_id} ({pos})", type="positive")
                                                    return toggle_action

                                                slot_btn.on_click(make_toggle_ses())

                                            elif mode_val == IlluminationMode.INBAND_PIN11:
                                                is_on_init = (blink_state["active_slot"] == slot)
                                                slot_btn = ui.button(icon="flash_on").props(
                                                    f"dense flat round text-xs color={'amber-9' if is_on_init else 'teal-7'}"
                                                ).tooltip("In-band Pin 11 activity heartbeat pulse")

                                                def make_toggle_inband(b=slot_btn, s=slot, c=comp):
                                                    def toggle_action():
                                                        is_on = (blink_state["active_slot"] == s)
                                                        ok, msg = chassis_engine.blink_slot(s, not is_on)
                                                        pos = get_slot_grid_position(c, s)
                                                        if is_on:
                                                            blink_state["active_slot"] = None
                                                            blink_state["active_btn"] = None
                                                            blink_state["countdown"] = 0
                                                            blink_state["pos_desc"] = ""
                                                            b.props(remove="color=amber-9")
                                                            b.props("color=teal-7")
                                                            ui.notify(f"Stopped Pin 11 pulse on {s.slot_id} ({pos})", type="info")
                                                        else:
                                                            if blink_state["active_btn"]:
                                                                try:
                                                                    prev_mode = blink_state.get("active_mode", "oob_ses")
                                                                    blink_state["active_btn"].props(remove="color=amber-9")
                                                                    blink_state["active_btn"].props(f"color={'slate' if prev_mode == 'oob_ses' else 'teal-7'}")
                                                                except Exception:
                                                                    pass
                                                            blink_state["active_slot"] = s
                                                            blink_state["active_btn"] = b
                                                            blink_state["active_mode"] = "inband_pin11"
                                                            blink_state["countdown"] = 30
                                                            blink_state["pos_desc"] = pos
                                                            b.props(remove="color=teal-7")
                                                            b.props("color=amber-9")
                                                            ui.notify(f"Started Pin 11 pulse on {s.slot_id} ({pos})", type="positive")
                                                    return toggle_action

                                                slot_btn.on_click(make_toggle_inband())

                                            else:
                                                ui.icon("block", size="1rem").classes("text-slate-300").tooltip("Blind caddy / internal bracket (No physical LED)")

                                        # Canonical Hardware Address Badge
                                        if slot.address:
                                            ui.label(slot.address).classes("font-mono text-[9px] text-slate-500 truncate w-full").tooltip(f"Observed Hardware Address: {slot.address}")
                                        else:
                                            ui.label("Address Unassigned").classes("text-[9px] text-slate-400 italic")

                                        # Drive Assignment with Canonical Address Pre-Stamping
                                        def assign_drive(selected_serial: str, target_slot: BaySlot = slot):
                                            clean = normalize_serial(selected_serial)
                                            bay_address = target_slot.address if enclosure_wwn_from_address(target_slot.address) else ""
                                            if clean and any(
                                                other is not target_slot and normalize_serial(other.serial) == clean
                                                for compartment in chassis_engine.config.compartments
                                                for other in compartment.slots
                                            ):
                                                ui.notify("This drive is already assigned to another bay. Unassign it there first.", type="warning")
                                                refresh_view(render_editor)
                                                return
                                            if clean != normalize_serial(target_slot.serial):
                                                target_slot.device_path = ""
                                                target_slot.model = ""
                                                target_slot.capacity = ""
                                                target_slot.pool = ""
                                                target_slot.temp = None
                                                target_slot.led_color = "grey"
                                                target_slot.address = bay_address
                                                target_slot.is_mounted = False
                                                target_slot.mount_point = ""
                                            target_slot.serial = clean
                                            if clean:
                                                d = next((x for x in disks if serials_match(x.serial, clean)), None)
                                                if d:
                                                    target_slot.device_path = d.device_path
                                                    target_slot.model = d.model
                                                    target_slot.capacity = d.capacity_human
                                                    target_slot.temp = d.temperature_c if d.temperature_c > 0 else None
                                                    target_slot.pool = d.pool
                                                    target_slot.is_mounted = getattr(d, "is_mounted", True)
                                                    target_slot.mount_point = getattr(d, "mount_point", "")

                                                # Pre-stamp canonical hardware address and slot type from live snapshot
                                                snapshot = snapshot_state.get("snapshot")
                                                if snapshot:
                                                    matches = [x for x in snapshot.drives if normalize_serial(x.serial) == clean]
                                                    if len(matches) == 1:
                                                        snap_d = matches[0]
                                                        if not d:
                                                            target_slot.device_path = snap_d.device_path
                                                            target_slot.model = snap_d.model
                                                            target_slot.capacity = snap_d.capacity_human
                                                            target_slot.temp = snap_d.temperature_c
                                                        if not bay_address:
                                                            target_slot.address = snap_d.canonical_address or target_slot.address
                                                        target_slot.slot_type = snap_d.slot_type or target_slot.slot_type
                                                        target_slot.has_led = snap_d.has_led
                                                        target_slot.illumination_mode = snap_d.illumination_mode
                                                        if snap_d.location_guide:
                                                            target_slot.location_guide = snap_d.location_guide
                                                    elif len(matches) > 1:
                                                        ui.notify("Multiple detected drives share this serial; verify the bay address manually.", type="warning")
                                            else:
                                                target_slot.device_path = ""
                                                target_slot.model = ""
                                                target_slot.capacity = ""
                                                target_slot.pool = ""
                                                target_slot.temp = None
                                                target_slot.address = bay_address
                                                target_slot.is_mounted = False
                                                target_slot.mount_point = ""

                                        slot_selected = normalize_serial(slot.serial)
                                        if slot_selected not in disk_options:
                                            matched_k = next((k for k in disk_options if k and serials_match(k, slot_selected)), "")
                                            slot_selected = matched_k if matched_k in disk_options else ""

                                        ui.select(
                                            options=disk_options,
                                            value=slot_selected,
                                            label="Drive",
                                            on_change=lambda e, s=slot: assign_drive(e.value, s)
                                        ).classes("w-full mt-1").props("dense outlined text-xs")

                                        # Device Node & Temperature Line
                                        with ui.row().classes("justify-between items-center w-full text-[11px] text-slate-500 mt-1"):
                                            if slot.device_path:
                                                dev_short = slot.device_path.replace("/dev/", "").strip()
                                                ui.label(f"/dev/{dev_short}").classes("font-mono font-bold text-blue-700 truncate")
                                                temp_str = f"{slot.temp}°C" if slot.temp is not None else "—"
                                                ui.label(temp_str).classes("font-semibold text-slate-600")
                                            elif slot.serial:
                                                ui.label("Offline (Standby)").classes("font-mono font-semibold text-slate-400 text-[10px] truncate")
                                                ui.label("—").classes("font-semibold text-slate-400")
                                            else:
                                                ui.label("Empty Bay").classes("text-[10px] text-slate-400 italic truncate")
                                                ui.label("")

                                        # Pool / Mount State & Capacity Line
                                        with ui.row().classes("justify-between items-center w-full text-[10px] text-slate-500 mt-0.5"):
                                            if slot.pool:
                                                ui.label(slot.pool).classes("font-semibold text-indigo-900 truncate")
                                            elif not is_mounted and slot.is_occupied:
                                                ui.label("Unmounted").classes("font-semibold text-slate-500 italic")
                                            elif slot.mount_point:
                                                ui.label(slot.mount_point).classes("font-semibold text-slate-600 truncate")
                                            else:
                                                ui.label("No Pool").classes("text-slate-400")

                                            if slot.capacity:
                                                ui.label(slot.capacity).classes("text-slate-500")

                ui.label("Live Layout Preview").classes("text-lg font-bold text-slate-800 mt-4")
                ChassisRenderer.render_gui_chassis(cfg)

        # Initial controller & layout probe on mount with non-blocking loading spinner
        async def initial_chassis_probe():
            if is_scanning["active"]:
                ui.notify("A hardware scan is already running.", type="info")
                return
            is_scanning["active"] = True
            snapshot_state["fresh"] = False
            refresh_view(render_controllers_strip)
            refresh_view(render_editor)

            try:
                snapshot = await HardwareScanner.scan()
                disks = await hal.get_disks()
                pools = await hal.get_zpools()
                snapshot_state["snapshot"] = snapshot
                drift_state["summary"] = None
                StateCacheManager.save_topology(snapshot)
                cached_telemetry["disks"] = disks
                cached_telemetry["pools"] = pools
                StateCacheManager.save_telemetry(disks, pools)
                chassis_engine.enrich_with_telemetry(disks, pools)
                unmapped_shelves_state.clear()
                unmapped_shelves_state.extend(TopologyMapper.detect_unmapped_shelves(chassis_engine.config, snapshot))
                snapshot_state["fresh"] = True
            except Exception as e:
                logger.exception("Hardware refresh failed")
                ui.notify(f"Hardware refresh failed: {e}", type="negative")
            finally:
                is_scanning["active"] = False
                refresh_view(render_controllers_strip)
                refresh_view(render_calibration_cluster)
                refresh_view(render_drift_banner)
                await render_editor()

        ui.timer(0.1, initial_chassis_probe, once=True)
