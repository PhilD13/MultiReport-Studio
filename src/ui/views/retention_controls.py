"""Report retention limit, status and pruning confirmation, shared by Settings and Reports."""

import logging
from pathlib import Path
from typing import Callable, Optional

from nicegui import ui

from src.config.manager import ConfigManager
from src.core.reporting.generator import _resolve_reports_dir
from src.core.reporting.retention import (
    approve_report_retention,
    disable_report_retention,
    preview_report_pruning,
    retention_is_approved,
)

logger = logging.getLogger("multireport.ui.retention")

RETENTION_OPTIONS = {
    0: "Keep All (No Limit)",
    15: "Last 15 Reports",
    30: "Last 30 Reports",
    60: "Last 60 Reports",
    90: "Last 90 Reports",
    120: "Last 120 Reports",
    365: "Last 365 Reports",
}


def render_retention_controls(
    config_mgr: ConfigManager,
    show_directory: bool = False,
    on_pruned: Optional[Callable[[], None]] = None,
) -> Callable[[], None]:
    """Renders the controls and returns a callback that re-reads the current approval state."""
    sys_cfg = config_mgr.config.system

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
        if show_directory:
            ui.input(
                "Report Output Directory",
                value=sys_cfg.report_output_directory,
                on_change=retention_directory_changed,
            ).bind_value(sys_cfg, "report_output_directory").classes("flex-1 min-w-[260px]").props("dense outlined text-xs")

        retention_select = ui.select(
            options=RETENTION_OPTIONS,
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
                if on_pruned:
                    on_pruned()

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
    return refresh_retention_controls
