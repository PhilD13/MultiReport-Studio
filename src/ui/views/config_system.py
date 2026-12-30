"""
src/ui/views/config_system.py
System, Logging & Diagnostics Configuration View.
Manages Debug Mode toggling, log verbosity, live container log downloads,
telemetry polling frequency, spindown preservation policies, and report archive retention.
Directly queries the in-memory application log buffer for complete diagnostic exports.
"""

import os
import logging
from pathlib import Path
from datetime import datetime
from nicegui import ui

from src.config.manager import ConfigManager
from src.core.reporting.generator import _resolve_reports_dir
from src.core.reporting.retention import (
    approve_report_retention,
    disable_report_retention,
    preview_report_pruning,
    retention_is_approved,
)
from src.process.supervisor import supervisor
from src.utils.app_logger import get_app_log_lines, set_app_log_level

logger = logging.getLogger("multireport.config.system")


def render_system_settings_view(config_mgr: ConfigManager):
    config = config_mgr.config
    sys_cfg = config.system

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("tune", size="1.8rem").classes("text-slate-800")
                    with ui.column().classes("gap-0"):
                        ui.label("System & Diagnostics Settings").classes("text-xl font-bold text-slate-800")
                        ui.label("Manage application logging, background telemetry polling, and report retention.").classes("text-xs text-slate-500")

                def save_system_page():
                    config_mgr.save()
                    ui.notify("System and diagnostics settings saved!", type="positive")

                ui.button("Save Page", icon="save", on_click=save_system_page).props("dense color=primary text-xs")

        # =========================================================
        # CARD 1: DIAGNOSTIC LOGGING & DEBUG MODE
        # =========================================================
        with ui.card().classes("w-full p-5 bg-white border border-slate-300 shadow-sm gap-3"):
            with ui.row().classes("justify-between items-center w-full border-b pb-2 flex-wrap gap-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("bug_report", size="1.5rem").classes("text-indigo-700")
                    with ui.column().classes("gap-0"):
                        ui.label("Application Logging & Verbose Debug Mode").classes("font-bold text-base text-slate-800")
                        ui.label("Control container log detail and enable raw hardware command tracing.").classes("text-xs text-slate-500")

                is_debug_active = sys_cfg.log_level.upper() == "DEBUG"
                debug_badge = ui.badge(
                    "DEBUG MODE ACTIVE" if is_debug_active else "NORMAL LOGGING",
                    color="amber-9" if is_debug_active else "slate"
                ).props("text-color=white text-xs")

            with ui.row().classes("w-full items-center justify-between flex-wrap gap-4 mt-1"):
                def on_debug_toggle(enabled: bool):
                    new_level = "DEBUG" if enabled else "INFO"
                    sys_cfg.log_level = new_level
                    log_select.value = new_level
                    debug_badge.set_text("DEBUG MODE ACTIVE" if enabled else "NORMAL LOGGING")
                    debug_badge.props(f"color={'amber-9' if enabled else 'slate'}")
                    set_app_log_level(new_level)
                    config_mgr.save()
                    ui.notify(f"Logging level set to {new_level}", type="info")

                debug_switch = ui.switch(
                    "Enable Verbose Debug Logging",
                    value=is_debug_active,
                    on_change=lambda e: on_debug_toggle(e.value is True)
                ).props("dense color=amber-9 text-xs")

                def on_level_select(new_val: str):
                    sys_cfg.log_level = new_val
                    is_dbg = (new_val == "DEBUG")
                    debug_switch.value = is_dbg
                    debug_badge.set_text("DEBUG MODE ACTIVE" if is_dbg else "NORMAL LOGGING")
                    debug_badge.props(f"color={'amber-9' if is_dbg else 'slate'}")
                    set_app_log_level(new_val)
                    config_mgr.save()
                    ui.notify(f"Logging level set to {new_val}", type="info")

                log_select = ui.select(
                    options=["DEBUG", "INFO", "WARNING", "ERROR"],
                    value=sys_cfg.log_level.upper(),
                    label="Log Verbosity Level",
                    on_change=lambda e: on_level_select(e.value)
                ).classes("w-48").props("dense outlined text-xs")

                def download_live_logs():
                    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                    log_export_path = Path(f"/tmp/multireport_app_log_{ts}.txt")
                    try:
                        app_lines = get_app_log_lines()
                        task_lines = list(supervisor.log_buffer)

                        content = f"=== MultiReport Studio Application Log ({datetime.now().isoformat()}) ===\n"
                        content += f"Hostname: {sys_cfg.host_display_name} | Log Level: {sys_cfg.log_level.upper()}\n"
                        content += "=" * 70 + "\n\n"

                        content += f"--- Application Event Stream ({len(app_lines)} Entries) ---\n"
                        content += "\n".join(app_lines) if app_lines else "No application log entries recorded.\n"
                        content += "\n\n"

                        if task_lines:
                            content += f"--- Subprocess & Diagnostic Task Output ({len(task_lines)} Entries) ---\n"
                            content += "\n".join(task_lines) + "\n\n"

                        content += f"=== End of Log Export ({len(app_lines)} app lines, {len(task_lines)} task lines) ===\n"

                        log_export_path.write_text(content, encoding="utf-8")
                        ui.download(log_export_path, filename=log_export_path.name)
                        ui.notify(f"Exported {len(app_lines)} application log lines!", type="positive")
                    except Exception as e:
                        ui.notify(f"Error exporting logs: {e}", type="negative")

                ui.button(
                    "Download Recent App Logs (.txt)",
                    icon="download",
                    on_click=download_live_logs
                ).props("dense flat color=indigo text-xs").tooltip(
                    "Downloads the in-memory application log stream (telemetry, hardware scans, debug messages) directly"
                )

        # =========================================================
        # CARD 2: TELEMETRY POLLING & SPINDOWN POLICY
        # =========================================================
        with ui.card().classes("w-full p-5 bg-white border border-slate-300 shadow-sm gap-3"):
            with ui.row().classes("justify-between items-center w-full border-b pb-2 flex-wrap gap-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("speed", size="1.5rem").classes("text-blue-700")
                    with ui.column().classes("gap-0"):
                        ui.label("Telemetry Polling & Drive Spindown Policy").classes("font-bold text-base text-slate-800")
                        ui.label("Configure how frequently metrics are polled and protect sleeping archive disks.").classes("text-xs text-slate-500")

            ui.label(
                "Polling a drive sends SCSI/ATA commands that reset the drive's firmware inactivity timer. "
                "Enabling Spindown Preservation ensures MultiReport queries the ATA power register first "
                "and skips sending wake-up commands to sleeping drives."
            ).classes("text-xs text-slate-600 leading-relaxed")

            with ui.row().classes("w-full items-center gap-6 flex-wrap mt-1"):
                ui.number(
                    "Polling Cadence (Seconds)",
                    value=sys_cfg.telemetry_poll_interval_seconds,
                    min=2,
                    max=120,
                    step=1
                ).bind_value(sys_cfg, "telemetry_poll_interval_seconds").classes("w-44").props("dense outlined text-xs")

                ui.checkbox(
                    "Preserve Low-Power Spindown (Skip Polling Sleeping Drives)",
                    value=sys_cfg.skip_standby_polling
                ).bind_value(sys_cfg, "skip_standby_polling").props("dense text-xs").tooltip(
                    "Executes smartctl -n standby,q first so drives in standby/sleep remain asleep"
                )

        with ui.card().classes("w-full p-5 bg-white border border-slate-300 shadow-sm gap-3"):
            ui.label("Long-Term Drive History").classes("font-bold text-base text-slate-800")
            ui.label(
                "Uses existing telemetry without extra drive polls. History is stored locally in the user configuration directory."
            ).classes("text-xs text-slate-600")
            with ui.row().classes("w-full items-center gap-6 flex-wrap"):
                history_enabled = ui.switch("Collect drive history", value=sys_cfg.trend_collection_enabled)
                hourly_days = ui.number(
                    "Hourly retention (days)", value=sys_cfg.trend_hourly_retention_days,
                    min=1, max=365, step=1, precision=0,
                ).classes("w-44").props("dense outlined")
                daily_days = ui.number(
                    "Daily retention (days)", value=sys_cfg.trend_daily_retention_days,
                    min=1, max=3650, step=1, precision=0,
                ).classes("w-44").props("dense outlined")

            def save_history_settings():
                try:
                    hourly_input = hourly_days.value
                    daily_input = daily_days.value
                    if hourly_input is None or daily_input is None:
                        raise ValueError("Both retention periods are required.")
                    hourly_value = int(hourly_input)
                    daily_value = int(daily_input)
                    if hourly_value != hourly_input or daily_value != daily_input:
                        raise ValueError("Retention periods must be whole days.")
                    if not (1 <= hourly_value <= 365 and 1 <= daily_value <= 3650):
                        raise ValueError("Hourly retention must be 1–365 days and daily retention 1–3650 days.")
                except (TypeError, ValueError, OverflowError) as exc:
                    ui.notify(f"Invalid history retention: {exc}", type="negative")
                    return

                def apply_settings():
                    previous = (
                        sys_cfg.trend_collection_enabled,
                        sys_cfg.trend_hourly_retention_days,
                        sys_cfg.trend_daily_retention_days,
                    )
                    sys_cfg.trend_collection_enabled = history_enabled.value is True
                    sys_cfg.trend_hourly_retention_days = hourly_value
                    sys_cfg.trend_daily_retention_days = daily_value
                    if not config_mgr.save():
                        (
                            sys_cfg.trend_collection_enabled,
                            sys_cfg.trend_hourly_retention_days,
                            sys_cfg.trend_daily_retention_days,
                        ) = previous
                        ui.notify("Could not save drive history settings.", type="negative")
                        return
                    ui.notify("Drive history settings saved.", type="positive")

                if (hourly_value < sys_cfg.trend_hourly_retention_days
                        or daily_value < sys_cfg.trend_daily_retention_days):
                    with ui.dialog() as dialog, ui.card().classes("w-[500px] max-w-full p-5"):
                        ui.label("Shorten Drive History Retention?").classes("text-lg font-bold")
                        ui.label(
                            "Older history outside the new limits will be permanently deleted during collection."
                        )
                        with ui.row().classes("justify-end w-full"):
                            ui.button("Cancel", on_click=dialog.close).props("flat")
                            ui.button(
                                "Confirm", on_click=lambda: (dialog.close(), apply_settings()),
                            ).props("color=negative")
                    dialog.open()
                else:
                    apply_settings()

            ui.button("Save History Settings", on_click=save_history_settings).props("outline color=primary")

        # =========================================================
        # CARD 3: REPORT ARCHIVING & STORAGE RETENTION
        # =========================================================
        with ui.card().classes("w-full p-5 bg-white border border-slate-300 shadow-sm gap-3"):
            with ui.row().classes("justify-between items-center w-full border-b pb-2 flex-wrap gap-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("folder_zip", size="1.5rem").classes("text-teal-700")
                    with ui.column().classes("gap-0"):
                        ui.label("Report Archive & Storage Retention Policy").classes("font-bold text-base text-slate-800")
                        ui.label("Manage output dataset paths and automated historical report pruning.").classes("text-xs text-slate-500")

            def refresh_retention_controls():
                render_retention_status.refresh()
                render_retention_action.refresh()

            def retention_directory_changed(event):
                if str(Path(event.value or "").resolve()) != sys_cfg.report_retention_approved_directory:
                    sys_cfg.report_retention_approved_directory = ""
                    sys_cfg.report_retention_approved_count = -1
                refresh_retention_controls()

            def retention_limit_changed(event):
                if event.value != sys_cfg.report_retention_approved_count:
                    sys_cfg.report_retention_approved_directory = ""
                    sys_cfg.report_retention_approved_count = -1
                refresh_retention_controls()

            with ui.row().classes("w-full items-center gap-6 flex-wrap"):
                ui.input(
                    "Report Output Directory",
                    value=sys_cfg.report_output_directory,
                    on_change=retention_directory_changed,
                ).bind_value(sys_cfg, "report_output_directory").classes("flex-1 min-w-[260px]").props("dense outlined text-xs")

                retention_options = {
                    0: "Keep All (No Limit)",
                    15: "Last 15 Reports",
                    30: "Last 30 Reports",
                    60: "Last 60 Reports",
                    90: "Last 90 Reports",
                    365: "Last 365 Reports",
                }
                retention_select = ui.select(
                    options=retention_options,
                    value=sys_cfg.report_retention_count,
                    label="Historical Report Retention",
                    on_change=retention_limit_changed,
                ).bind_value(sys_cfg, "report_retention_count").classes("w-56").props("dense outlined text-xs")

            def pruning_enabled():
                if (
                    sys_cfg.report_retention_count <= 0
                    or sys_cfg.report_retention_approved_count != sys_cfg.report_retention_count
                    or not sys_cfg.report_retention_approved_directory
                ):
                    return False
                try:
                    reports_dir = _resolve_reports_dir(sys_cfg.report_output_directory)
                    return retention_is_approved(sys_cfg, reports_dir)
                except (OSError, ValueError) as exc:
                    logger.warning("Cannot resolve report retention directory: %s", exc)
                    return False

            @ui.refreshable
            def render_retention_status():
                if sys_cfg.report_retention_count == 0:
                    message = "All storage reports are retained; automatic pruning is off."
                elif pruning_enabled():
                    message = "Automatic pruning is enabled for this directory and limit."
                elif (
                    sys_cfg.report_retention_approved_count == sys_cfg.report_retention_count
                    and sys_cfg.report_retention_approved_directory
                ):
                    message = (
                        f"Pruning is approved only when reports are saved in "
                        f"{sys_cfg.report_retention_approved_directory}."
                    )
                else:
                    message = "Automatic pruning is paused until you preview and confirm this directory and limit."
                ui.label(message).classes("text-xs text-slate-600")

            render_retention_status()
            ui.label(
                "Only local storage reports are pruned. Diagnostic reports, backups, and emailed copies are not affected."
            ).classes("text-xs text-slate-600")

            def preview_retention():
                keep_count = sys_cfg.report_retention_count
                if keep_count <= 0:
                    ui.notify("Choose a report limit before enabling pruning.", type="warning")
                    return
                try:
                    reports_dir = _resolve_reports_dir(sys_cfg.report_output_directory)
                    preview = preview_report_pruning(reports_dir, keep_count)
                except (OSError, ValueError) as exc:
                    logger.warning("Cannot preview report retention: %s", exc)
                    ui.notify(f"Cannot preview report retention: {exc}", type="negative")
                    return

                with ui.dialog() as dialog, ui.card().classes("w-[700px] max-w-full p-5 gap-3"):
                    ui.label("Confirm Report Retention").classes("text-lg font-bold")
                    ui.label(
                        f"Keep the newest {keep_count} storage reports in {reports_dir.resolve()}. "
                        f"The following {len(preview)} report(s) will be permanently deleted now. "
                        "Future reports will be pruned automatically."
                    ).classes("text-sm")
                    if preview:
                        with ui.scroll_area().classes("w-full h-64 border"):
                            for candidate in preview:
                                ui.label(candidate.name).classes("text-xs font-mono")
                    else:
                        ui.label("No existing reports need to be deleted.").classes("text-sm")

                    def confirm_retention():
                        try:
                            current_dir = _resolve_reports_dir(sys_cfg.report_output_directory)
                            if current_dir.resolve() != reports_dir.resolve():
                                raise RuntimeError("Report directory changed; preview again")
                            deleted = approve_report_retention(config_mgr, reports_dir, keep_count, preview)
                        except (OSError, RuntimeError, ValueError) as exc:
                            logger.warning("Report retention operation failed: %s", exc)
                            ui.notify(f"Report retention failed: {exc}. Check the status below.", type="negative")
                            dialog.close()
                            refresh_retention_controls()
                            return
                        dialog.close()
                        refresh_retention_controls()
                        ui.notify(f"Report retention enabled; deleted {deleted} report(s).", type="positive", persist=True)

                    with ui.row().classes("w-full justify-end"):
                        ui.button("Cancel", on_click=dialog.close).props("flat")
                        ui.button("Confirm and Enable", on_click=confirm_retention).props("color=negative")
                dialog.open()

            def disable_retention():
                try:
                    disable_report_retention(config_mgr)
                except RuntimeError as exc:
                    logger.warning("Could not disable report retention: %s", exc)
                    ui.notify(f"Could not disable report retention: {exc}", type="negative")
                    return
                retention_select.value = 0
                refresh_retention_controls()
                ui.notify("Automatic pruning disabled. All reports will be retained.", type="positive")

            @ui.refreshable
            def render_retention_action():
                if pruning_enabled():
                    ui.button("Disable Pruning", icon="pause", on_click=disable_retention).props("outline color=primary")
                else:
                    ui.button("Preview and Enable Pruning", icon="preview", on_click=preview_retention).props("outline color=primary")

            render_retention_action()
