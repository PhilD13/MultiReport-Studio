"""
src/ui/views/case_builder.py
Interactive Chassis & Drive Bay Layout Builder.
Supports automated backplane topology scanning, Supermicro SC847/CSE829 geometry,
drift audit tracking, and manual compartment editing.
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
    ChassisPresets,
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
from src.core.chassis.locator import DiscoveredHardwareSlot, DiscoveredController


def render_case_builder_view(
    config_mgr: Optional[ConfigManager] = None,
    hal: Optional[StorageHardwareBackend] = None,
    chassis_engine: Optional[ChassisEngine] = None,
    *args,
    **kwargs
):
    """Renders the comprehensive chassis builder, hardware detector, and bay mapper."""

    # Fallback resolver if invoked outside unified hub context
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

    # State stores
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

        # =========================================================
        # 1. TOP CONTROL BAR
        # =========================================================
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("inventory_2", size="1.8rem").classes("text-slate-800")
                    with ui.column().classes("gap-0"):
                        ui.label("Chassis & Drive Bay Layout Builder").classes("text-xl font-bold text-slate-800")
                        ui.label("Map physical server backplane slots to drive serial numbers.").classes("text-xs text-slate-500")

                with ui.row().classes("items-center gap-2"):

                    # Auto-Detect Trigger
                    async def run_auto_detect():
                        auto_btn.props("loading")
                        disks = await hal.get_disks()
                        pools = await hal.get_zpools()

                        # Multi-controller scan matching map_disks.py
                        scan_res = ChassisLocator.scan_lsi_controllers()
                        if len(scan_res) == 3:
                            lsi_slots, hba_serials, controllers = scan_res
                        else:
                            lsi_slots, hba_serials = scan_res[0], scan_res[1]
                            controllers = []

                        # Fallback for systems without LSI CLI tools
                        if not lsi_slots:
                            lsi_slots = ChassisLocator.scan_sysfs_scsi_fallback()
                            hba_serials = {s.serial for s in lsi_slots}

                        # Scan direct motherboard connections (Rear boot caddies, SATADOM, M.2)
                        onboard_slots = ChassisLocator.scan_motherboard_direct_drives(hba_serials)
                        all_live = lsi_slots + onboard_slots

                        auto_btn.props(remove="loading")

                        if not all_live:
                            ui.notify("No hardware controllers or backplane slots could be detected.", type="warning")
                            return

                        rec_cfg, rec_msg = ChassisLocator.auto_detect_chassis(disks, pools)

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
                        on_click=run_auto_detect
                    ).props("dense flat color=indigo text-xs")

                    # Drift Checker Trigger
                    async def run_drift_check():
                        drift_btn.props("loading")
                        scan_res = ChassisLocator.scan_lsi_controllers()
                        lsi_slots = scan_res[0]
                        hba_serials = scan_res[1]

                        if not lsi_slots:
                            lsi_slots = ChassisLocator.scan_sysfs_scsi_fallback()
                            hba_serials = {s.serial for s in lsi_slots}

                        onboard_slots = ChassisLocator.scan_motherboard_direct_drives(hba_serials)
                        live_all = lsi_slots + onboard_slots

                        summary = ChassisDriftAuditor.audit_drift(chassis_engine.config, live_all)
                        drift_state["summary"] = summary
                        drift_state["live_slots"] = live_all
                        drift_btn.props(remove="loading")

                        render_drift_banner.refresh()
                        if summary.has_drift:
                            ui.notify(
                                f"Hardware drift detected ({summary.moved_count} moved, "
                                f"{summary.replaced_count} replaced, {summary.missing_count} missing).",
                                type="warning"
                            )
                        else:
                            ui.notify("Physical hardware is perfectly aligned with saved layout.", type="positive")

                    drift_btn = ui.button(
                        "Check Hardware Drift",
                        icon="fact_check",
                        on_click=run_drift_check
                    ).props("dense flat color=teal text-xs")

                    ui.button(
                        "Add Custom Compartment",
                        icon="add_box",
                        on_click=lambda: add_comp_dialog.open()
                    ).props("dense flat color=secondary text-xs")

                    def save_layout():
                        chassis_engine.save_config()
                        ui.notify("Chassis layout saved and synced to Disk_layout.html!", type="positive")
                        render_editor.refresh()

                    ui.button("Save Chassis Layout", icon="save", on_click=save_layout).props("color=primary dense")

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
                with ui.card().classes("w-full p-4 bg-amber-50 border-2 border-amber-400 rounded shadow-sm"):
                    with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                        with ui.row().classes("items-center gap-2 text-amber-900 font-bold"):
                            ui.icon("warning", size="1.6rem").classes("text-amber-600")
                            ui.label("Physical Hardware Drift Detected").classes("text-base")
                            ui.badge(
                                f"{summary.moved_count} Moved | {summary.replaced_count} Replaced | {summary.missing_count} Missing",
                                color="amber-9"
                            ).props("text-color=white text-xs")

                        def resolve_drift():
                            ChassisDriftAuditor.apply_drift_resolution(chassis_engine.config, drift_state["live_slots"])
                            chassis_engine.save_config()
                            drift_state["summary"] = None
                            render_drift_banner.refresh()
                            render_editor.refresh()
                            ui.notify("Updated saved layout to match current physical hardware positions!", type="positive")

                        ui.button("Update Layout to Match Hardware", icon="sync", on_click=resolve_drift).props("dense color=amber-9 text-xs")

                    ui.label("Discrepancies found between saved layout and physical backplane slots:").classes("text-xs text-amber-800 mt-2 font-semibold")
                    with ui.column().classes("gap-1 mt-1"):
                        for r in summary.reports:
                            ui.label(f"• {r.details}").classes("text-xs font-mono text-amber-900")

        render_drift_banner()

        # =========================================================
        # 3. CHASSIS METADATA & PRESET CONTROLS
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("Chassis Metadata & Rack Location").classes("font-bold text-base text-slate-800 mb-2")

            with ui.row().classes("w-full gap-4 items-center flex-wrap"):
                ui.input(
                    label="Chassis / Server Display Name",
                    value=chassis_engine.config.name
                ).bind_value(chassis_engine.config, "name").classes("w-72").props("dense outlined")

                ui.input(
                    label="Rack Physical Location",
                    placeholder="e.g. Rack 01 (U14 - U17)",
                    value=chassis_engine.config.rack_location
                ).bind_value(chassis_engine.
