"""
src/ui/views/config_global_drives.py
Global drive thresholds, alarm setpoints, SCT ERC / TLER auto-enforce orchestration,
and optimized w-18 (72px) input dimensions to fit 3 digits plus Quasar stepper arrows.
"""

import asyncio
import re
from typing import Optional
from nicegui import ui
from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend


def render_global_drives_view(
    config_mgr: ConfigManager,
    hal: Optional[StorageHardwareBackend] = None,
):
    config = config_mgr.config
    gd = config.global_drive_settings
    tler_cfg = config.tler

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("tune", size="1.8rem").classes("text-slate-800")
                    ui.label("Global Drive Thresholds & Firmware Rules").classes("text-xl font-bold text-slate-800")

                ui.button(
                    "Save Page",
                    icon="save",
                    on_click=lambda: (
                        config_mgr.save(),
                        ui.notify("Global thresholds and TLER configuration saved.", type="positive"),
                    ),
                ).props("dense color=primary")

        # =========================================================
        # TLER / ERC / CCTL FIRMWARE RULES & AUDIT ORCHESTRATION
        # =========================================================
        with ui.card().classes("w-full p-5 bg-white border border-slate-300 shadow-sm gap-3"):
            with ui.row().classes("justify-between items-center w-full border-b pb-2 flex-wrap gap-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("timer", size="1.6rem").classes("text-indigo-700")
                    with ui.column().classes("gap-0"):
                        ui.label("Drive Error Recovery Control (TLER / ERC / CCTL)").classes("font-bold text-base text-slate-800")
                        ui.label("Prevents drives from dropping out of ZFS vdevs during deep hardware recovery loops.").classes("text-xs text-slate-500")

                tler_badge = ui.badge(
                    "Auto-Enforce: ACTIVE" if tler_cfg.auto_enforce_enabled else "Auto-Enforce: DISABLED",
                    color="positive" if tler_cfg.auto_enforce_enabled else "slate",
                ).props("text-color=white text-xs")

            ui.label(
                "When a SATA drive encounters a bad sector, consumer firmware retries for 30–120+ seconds, causing ZFS to mark it FAULTED. "
                "Enabling TLER/ERC commands the drive to report read/write faults within 7.0 seconds so ZFS can rebuild from parity without dropping the disk."
            ).classes("text-xs text-slate-600 leading-relaxed")

            with ui.row().classes("w-full gap-6 items-center flex-wrap mt-2"):
                enforce_switch = ui.switch(
                    "Enable TLER / ERC Auto-Enforce",
                    value=tler_cfg.auto_enforce_enabled,
                ).bind_value(tler_cfg, "auto_enforce_enabled").props("dense color=indigo")

                def on_toggle_change(e):
                    tler_badge.set_text("Auto-Enforce: ACTIVE" if e.value else "Auto-Enforce: DISABLED")
                    tler_badge.props(f"color={'positive' if e.value else 'slate'}")

                enforce_switch.on_value_change(on_toggle_change)

                ui.number("Read Timeout (s)", value=tler_cfg.read_timeout_seconds, min=1.0, max=30.0, step=0.5).bind_value(
                    tler_cfg, "read_timeout_seconds"
                ).classes("w-36").props("dense outlined text-xs")

                ui.number("Write Timeout (s)", value=tler_cfg.write_timeout_seconds, min=1.0, max=30.0, step=0.5).bind_value(
                    tler_cfg, "write_timeout_seconds"
                ).classes("w-36").props("dense outlined text-xs")

                ui.checkbox("Skip Spun-Down / Standby Drives").bind_value(
                    tler_cfg, "skip_standby_drives"
                ).props("dense text-xs")

                ui.checkbox("Alert in Report if TLER is Disabled").bind_value(
                    tler_cfg, "alert_on_disabled"
                ).props("dense text-xs")

            # Interactive Audit & Enforce Dialog
            with ui.dialog() as tler_dialog, ui.card().classes("w-[800px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"):
                with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("fact_check", size="1.6rem").classes("text-indigo-700")
                        ui.label("TLER / ERC Hardware Audit & Enforcement").classes("text-lg font-bold text-slate-800")
                    ui.button(icon="close", on_click=tler_dialog.close).props("flat dense round")

                audit_content = ui.column().classes("w-full gap-2 my-2")

                with ui.row().classes("justify-between items-center w-full mt-3 border-t pt-3"):
                    ui.button("Close", on_click=tler_dialog.close).props("flat dense")

                    async def apply_tler_all():
                        btn_apply.props("loading")
                        if not hal:
                            ui.notify("HAL not available for hardware execution.", type="warning")
                            btn_apply.props(remove="loading")
                            return

                        disks = await hal.get_disks()
                        applied_cnt = 0
                        read_ds = int(tler_cfg.read_timeout_seconds * 10)
                        write_ds = int(tler_cfg.write_timeout_seconds * 10)

                        for d in disks:
                            if d.interface_type == "SATA" and not d.is_standby:
                                for cmd_args in (
                                    ["smartctl", "-d", "sat", "-l", f"scterc,{read_ds},{write_ds}", d.device_path],
                                    ["smartctl", "-l", f"scterc,{read_ds},{write_ds}", d.device_path],
                                ):
                                    proc = await asyncio.create_subprocess_exec(
                                        *cmd_args,
                                        stdout=asyncio.subprocess.PIPE,
                                        stderr=asyncio.subprocess.PIPE
                                    )
                                    out, _ = await proc.communicate()
                                    if "Read:" in out.decode("utf-8"):
                                        applied_cnt += 1
                                        break

                        btn_apply.props(remove="loading")
                        ui.notify(f"Successfully applied TLER setpoints to {applied_cnt} SATA drives!", type="positive")
                        await run_audit_scan()

                    btn_apply = ui.button(
                        f"Apply {tler_cfg.read_timeout_seconds}s Timeout to All Supported Drives",
                        icon="play_arrow",
                        on_click=apply_tler_all,
                    ).props("dense color=primary text-xs")

            async def run_audit_scan():
                btn_audit.props("loading")
                audit_content.clear()

                if not hal:
                    with audit_content:
                        ui.label("HAL backend unavailable.").classes("text-xs text-red-600")
                    btn_audit.props(remove="loading")
                    tler_dialog.open()
                    return

                disks = await hal.get_disks()
                btn_audit.props(remove="loading")

                with audit_content:
                    with ui.row().classes("w-full items-center justify-between bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                        ui.label("Device").classes("w-20")
                        ui.label("Model").classes("w-44 truncate")
                        ui.label("Serial").classes("w-32")
                        ui.label("Proto").classes("w-16 text-center")
                        ui.label("TLER / Error Recovery").classes("w-40 text-center")
                        ui.label("Status").classes("flex-1 text-right")

                    for d in disks:
                        tler_str = d.tler_status
                        stat_col = "positive" if "ACTIVE" in tler_str or "SAS" in tler_str else ("warning" if "DISABLED" in tler_str else "slate")

                        with ui.row().classes("w-full items-center justify-between py-1.5 px-2 border-b border-slate-100 text-xs"):
                            ui.label(f"/dev/{d.name}").classes("w-20 font-bold font-mono")
                            ui.label(d.model).classes("w-44 truncate text-slate-700")
                            ui.label(d.serial).classes("w-32 font-mono text-slate-500")
                            ui.label(d.interface_type).classes("w-16 text-center font-bold")
                            ui.label(tler_str).classes("w-40 text-center font-mono")
                            with ui.row().classes("flex-1 justify-end"):
                                ui.badge(stat_col.upper(), color=stat_col).props("text-color=white text-[10px]")

                tler_dialog.open()

            with ui.row().classes("w-full justify-end mt-2"):
                btn_audit = ui.button(
                    "Audit & Enforce TLER Now",
                    icon="fact_check",
                    on_click=run_audit_scan,
                ).props("dense flat color=indigo text-xs")

        # =========================================================
        # THRESHOLD TABLES (HDD, SSD, NVME) - OPTIMIZED (w-18 / 72px)
        # =========================================================
        with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4 items-start"):

            # COLUMN 1: HDD
            with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
                with ui.row().classes("items-center justify-between w-full border-b pb-2 mb-2"):
                    ui.label("HDD").classes("font-bold text-base text-slate-800")
                    ui.input(value=gd.hdd.report_title).bind_value(gd.hdd, "report_title").classes("w-44").props("dense outlined")
                    ui.checkbox("Show", value=True).props("dense")

                with ui.row().classes("w-full items-center justify-between bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                    ui.label("Title").classes("flex-1")
                    with ui.row().classes("items-center gap-2 shrink-0"):
                        ui.label("Warn").classes("w-18 text-center")
                        ui.label("Crit").classes("w-18 text-center")

                def hdd_row(title: str, attr_warn=None, attr_crit=None):
                    with ui.row().classes("w-full items-center justify-between py-1 border-b border-slate-100 text-xs"):
                        ui.label(title).classes("flex-1 text-slate-700 font-medium truncate")
                        with ui.row().classes("items-center gap-2 shrink-0"):
                            if attr_warn:
                                ui.number().bind_value(gd.hdd, attr_warn).classes("w-18").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-18 text-center text-slate-400")

                            if attr_crit:
                                ui.number().bind_value(gd.hdd, attr_crit).classes("w-18").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-18 text-center text-slate-400")

                hdd_row("Device ID")
                hdd_row("Serial Number")
                hdd_row("Model Number")
                hdd_row("Capacity")
                hdd_row("RPM")
                hdd_row("SMART Status")
                hdd_row("Warranty")
                hdd_row("Curr Temp", "temp_warn", "temp_crit")
                hdd_row("Temp Min")
                hdd_row("Temp Max")
                hdd_row("Power On Time")
                hdd_row("Start Stop Count")
                hdd_row("Load Cycle Count")
                hdd_row("Spin Retry Count", "spin_retry_warn", "spin_retry_crit")
                hdd_row("Realloc Sect", "realloc_sect_warn", "realloc_sect_crit")
                hdd_row("Realloc Evnt", "realloc_evnt_warn", "realloc_evnt_crit")
                hdd_row("Curr Pend Sect", "pending_sect_warn", "pending_sect_crit")
                hdd_row("Offl Unc Sect", "offline_unc_warn", "offline_unc_crit")
                hdd_row("UDMA CRC Error", "udma_crc_warn", "udma_crc_crit")
                hdd_row("Command Timeouts", "cmd_timeout_warn", "cmd_timeout_crit")
                hdd_row("Read Error Rate", "raw_read_warn", "raw_read_crit")
                hdd_row("Seek Error Rate", "seek_errors_warn", "seek_errors_crit")
                hdd_row("Multi Zone Error", "multizone_warn", "multizone_crit")
                hdd_row("He Level", "helium_min", "helium_crit")
                hdd_row("Last Test Age", "test_age_warn_days", "test_age_crit_days")
                hdd_row("Last Test Type")
                hdd_row("Lifetime Data Read / Written")

            # COLUMN 2: SSD
            with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
                with ui.row().classes("items-center justify-between w-full border-b pb-2 mb-2"):
                    ui.label("SSD").classes("font-bold text-base text-slate-800")
                    ui.input(value=gd.ssd.report_title).bind_value(gd.ssd, "report_title").classes("w-44").props("dense outlined")
                    ui.checkbox("Show", value=True).props("dense")

                with ui.row().classes("w-full items-center justify-between bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                    ui.label("Title").classes("flex-1")
                    with ui.row().classes("items-center gap-2 shrink-0"):
                        ui.label("Warn").classes("w-18 text-center")
                        ui.label("Crit").classes("w-18 text-center")

                def ssd_row(title: str, attr_warn=None, attr_crit=None):
                    with ui.row().classes("w-full items-center justify-between py-1 border-b border-slate-100 text-xs"):
                        ui.label(title).classes("flex-1 text-slate-700 font-medium truncate")
                        with ui.row().classes("items-center gap-2 shrink-0"):
                            if attr_warn:
                                ui.number().bind_value(gd.ssd, attr_warn).classes("w-18").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-18 text-center text-slate-400")

                            if attr_crit:
                                ui.number().bind_value(gd.ssd, attr_crit).classes("w-18").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-18 text-center text-slate-400")

                ssd_row("Device ID")
                ssd_row("Serial Number")
                ssd_row("Model Number")
                ssd_row("Capacity")
                ssd_row("SMART Status")
                ssd_row("Warranty")
                ssd_row("Curr Temp", "temp_warn", "temp_crit")
                ssd_row("Temp Min")
                ssd_row("Temp Max")
                ssd_row("Power On Time")
                ssd_row("Wear Level", "wear_level_warn", "wear_level_crit")
                ssd_row("Realloc Sect", "realloc_sect_warn", "realloc_sect_crit")
                ssd_row("Realloc Evnt", "realloc_evnt_warn", "realloc_evnt_crit")
                ssd_row("Curr Pend Sect", "pending_sect_warn", "pending_sect_crit")
                ssd_row("Offl Unc Sect", "offline_unc_warn", "offline_unc_crit")
                ssd_row("UDMA CRC Error", "udma_crc_warn", "udma_crc_crit")
                ssd_row("Last Test Age", "test_age_warn_days", "test_age_crit_days")
                ssd_row("Last Test Type")
                ssd_row("Lifetime Data Read / Written")
                ssd_row("Total Data Written 30 Days")

            # COLUMN 3: NVME
            with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
                with ui.row().classes("items-center justify-between w-full border-b pb-2 mb-2"):
                    ui.label("NVME").classes("font-bold text-base text-slate-800")
                    ui.input(value=gd.nvme.report_title).bind_value(gd.nvme, "report_title").classes("w-44").props("dense outlined")
                    ui.checkbox("Show", value=True).props("dense")

                with ui.row().classes("w-full items-center justify-between bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                    ui.label("Title").classes("flex-1")
                    with ui.row().classes("items-center gap-2 shrink-0"):
                        ui.label("Warn").classes("w-18 text-center")
                        ui.label("Crit").classes("w-18 text-center")

                def nvme_row(title: str, attr_warn=None, attr_crit=None):
                    with ui.row().classes("w-full items-center justify-between py-1 border-b border-slate-100 text-xs"):
                        ui.label(title).classes("flex-1 text-slate-700 font-medium truncate")
                        with ui.row().classes("items-center gap-2 shrink-0"):
                            if attr_warn:
                                ui.number().bind_value(gd.nvme, attr_warn).classes("w-18").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-18 text-center text-slate-400")

                            if attr_crit:
                                ui.number().bind_value(gd.nvme, attr_crit).classes("w-18").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-18 text-center text-slate-400")

                nvme_row("Device ID")
                nvme_row("Serial Number")
                nvme_row("Model Number")
                nvme_row("Capacity")
                nvme_row("SMART Status")
                nvme_row("Warranty")
                nvme_row("Critical Warning")
                nvme_row("Curr Temp", "temp_warn", "temp_crit")
                nvme_row("Temp Min")
                nvme_row("Temp Max")
                nvme_row("Power State")
                nvme_row("Power On Time")
                nvme_row("Media Errors", "media_errors_warn", "media_errors_crit")
                nvme_row("Wear Level", "wear_level_warn", "wear_level_crit")
                nvme_row("Last Test Age", "test_age_warn_days", "test_age_crit_days")
                nvme_row("Last Test Type")
                nvme_row("Lifetime Data Read / Written")
                nvme_row("Total Data Written 30 Days")
