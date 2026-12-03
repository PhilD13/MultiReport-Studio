"""
src/ui/views/reports_viewer.py
Standalone viewer for compiled historical HTML storage reports.
Features in-place reactive report list refreshing without full browser reloads.
"""

import os
import logging
from pathlib import Path
from nicegui import ui
from src.config.manager import ConfigManager
from src.process.supervisor import supervisor

logger = logging.getLogger("multireport.ui.reports")


def render_reports_view(config_mgr: ConfigManager):
    config = config_mgr.config
    report_dir = Path(config.system.report_output_directory)
    os.makedirs(report_dir, exist_ok=True)

    active_report = {"filename": None}

    def get_available_reports() -> list[str]:
        if not report_dir.exists():
            return []
        files = [f.name for f in report_dir.glob("*.html")]
        files.sort(key=lambda name: (report_dir / name).stat().st_mtime, reverse=True)
        return files

    available_reports = get_available_reports()

    # Report Display Container
    report_display_container = ui.column().classes("w-full")

    def display_selected_report(file_name: str):
        report_display_container.clear()
        active_report["filename"] = file_name

        if not file_name:
            with report_display_container:
                ui.label("No report selected.").classes("text-slate-500 italic p-3")
            return

        full_path = report_dir / file_name
        if not full_path.exists():
            with report_display_container:
                ui.label("Selected report file was not found on disk.").classes("text-red-500 p-3")
            return

        # Full-width dynamic viewport sizing
        with report_display_container:
            ui.element("iframe").props(
                f'id="report-frame" src="/api/reports/{file_name}" style="width: 100%; height: 85vh; min-height: 850px; border: 1px solid #cbd5e1; border-radius: 8px; background: white;"'
            )

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar Card
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("article", size="1.8rem").classes("text-slate-800")
                    ui.label("Generated Storage Reports").classes("text-lg font-bold text-slate-800")

                with ui.row().classes("items-center gap-2"):
                    def trigger_print():
                        ui.run_javascript("const f = document.getElementById('report-frame'); if (f) f.contentWindow.print();")

                    def trigger_download():
                        if active_report["filename"]:
                            file_path = report_dir / active_report["filename"]
                            if file_path.exists():
                                ui.download(file_path)
                                return
                        ui.notify("No active report file to download.", type="warning")

                    def refresh_reports_in_place():
                        """Re-scans reports directory and updates dropdown reactively without reloading page."""
                        new_files = get_available_reports()
                        if new_files:
                            report_select.options = new_files
                            if not active_report["filename"] or active_report["filename"] not in new_files:
                                report_select.value = new_files[0]
                                display_selected_report(new_files[0])
                            report_select.update()
                            ui.notify(f"Updated: {len(new_files)} report(s) available.", type="info")
                        else:
                            report_select.options = []
                            report_select.value = None
                            report_select.update()
                            display_selected_report("")
                            ui.notify("No reports found in /reports.", type="warning")

                    ui.button("Print / Save as PDF", icon="print", on_click=trigger_print).props("flat dense color=primary text-xs")
                    ui.button("Download HTML", icon="download", on_click=trigger_download).props("flat dense color=secondary text-xs")
                    ui.button("Refresh List", icon="refresh", on_click=refresh_reports_in_place).props("flat dense color=indigo text-xs").tooltip(
                        "Re-scans the reports folder and loads newly compiled reports without reloading the page"
                    )

        # Dropdown Card
        with ui.card().classes("w-full p-3 bg-white border border-slate-200 shadow-sm"):
            with ui.row().classes("items-center justify-between w-full"):
                if available_reports:
                    report_select = ui.select(
                        options=available_reports,
                        value=available_reports[0],
                        label="Select Historical Report",
                        on_change=lambda e: display_selected_report(e.value)
                    ).classes("w-96").props("dense outlined text-xs")

                    # Load newest report initially
                    display_selected_report(available_reports[0])
                else:
                    report_select = ui.select(
                        options=[],
                        value=None,
                        label="Select Historical Report",
                    ).classes("w-96").props("dense outlined text-xs")

                    ui.label("No reports found in /reports. Use Console to run a report.").classes("text-slate-500 italic text-xs")
                    ui.button("Generate Demo Report in Simulator Mode", on_click=lambda: (
                        supervisor._generate_mock_report_file(),
                        refresh_reports_in_place()
                    )).props("dense color=amber-9 text-xs")
