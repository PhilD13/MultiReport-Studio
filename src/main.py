import asyncio
import logging
from pathlib import Path

from fastapi.responses import FileResponse, PlainTextResponse
from nicegui import ui, app

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.hal.live import HostSystemBackend
from src.hal.simulator import SimulatorBackend

from src.process.scheduler import AutomatedScheduler
from src.process.telemetry import TelemetryEngine
from src.core.chassis import ChassisEngine

from src.ui.layout import setup_theme, render_header
from src.ui.views.dashboard import render_dashboard_view
from src.ui.views.diagnostics_wizard import render_diagnostics_view
from src.ui.views.reports_viewer import render_reports_view
from src.ui.views.terminal_console import render_terminal_view
from src.ui.views.config_zpool import render_zpool_config_view
from src.ui.views.config_global_drives import render_global_drives_view
from src.ui.views.config_custom_drives import render_custom_drives_view
from src.ui.views.config_scheduler import render_scheduler_view
from src.ui.views.case_builder import render_case_builder_view

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("multireport.main")

config_mgr = ConfigManager()
config = config_mgr.config

hal: StorageHardwareBackend = (
    SimulatorBackend() if config.system.simulator_mode else HostSystemBackend()
)

scheduler = AutomatedScheduler(config_mgr)
telemetry = TelemetryEngine(hal)
chassis_engine = ChassisEngine()


@app.get("/api/reports/{filename}")
def serve_report_file(filename: str):
    file_path = Path("/reports") / filename
    if file_path.is_file() and file_path.exists():
        return FileResponse(file_path, media_type="text/html")
    return PlainTextResponse("Report not found", status_code=404)


@app.on_startup
def start_background_workers():
    asyncio.create_task(scheduler.start())
    asyncio.create_task(telemetry.start(config.system.telemetry_poll_interval_seconds))


@ui.page("/")
def main_page():
    setup_theme()

    # First-run onboarding modal
    is_placeholder_email = not config.notifications.to_addresses or config.notifications.to_addresses == ["email@example.com"]

    if config_mgr.is_first_run or is_placeholder_email:
        with ui.dialog() as setup_dialog, ui.card().classes("w-[500px] p-6 gap-4 border border-slate-300 shadow-2xl"):
            ui.label("🚀 Welcome to Multi-Report").classes("text-xl font-bold text-slate-800")
            ui.label(
                "Default storage thresholds and drive settings have been loaded. "
                "Please provide your recipient email to complete initial setup."
            ).classes("text-sm text-slate-600")

            email_input = ui.input(
                label="Notification Recipient Email",
                placeholder="admin@yourdomain.com",
                value="" if is_placeholder_email else config.notifications.to_addresses[0]
            ).classes("w-full").props("outlined dense")

            host_input = ui.input(
                label="TrueNAS Host Name",
                value=config.system.host_display_name
            ).classes("w-full").props("outlined dense")

            def complete_setup():
                entered_email = email_input.value.strip()
                if not entered_email or "@" not in entered_email:
                    ui.notify("Please enter a valid email address.", type="warning")
                    return
                config.notifications.to_addresses = [entered_email]
                config.notifications.from_address = entered_email
                config.notifications.alert_email = entered_email
                config.system.host_display_name = host_input.value.strip() or "TrueNAS"

                config_mgr.is_first_run = False
                config_mgr.save()
                setup_dialog.close()
                ui.notify("Configuration saved! Multi-Report is ready to run.", type="positive")

            with ui.row().classes("justify-end w-full gap-2 mt-4"):
                ui.button("Save & Complete Setup", icon="check", on_click=complete_setup).props("color=primary dense")

        ui.timer(0.2, setup_dialog.open, once=True)

    banner_updater = None

    async def handle_mode_change(e):
        global hal
        is_sim = e.value
        config.system.simulator_mode = is_sim
        config_mgr.save()
        hal = SimulatorBackend() if is_sim else HostSystemBackend()
        telemetry.hal = hal

        if banner_updater:
            banner_updater(is_sim)

        ui.notify(
            f"Hardware backend switched to: {'SIMULATOR' if is_sim else 'LIVE HARDWARE'}",
            type="info" if is_sim else "warning"
        )

    # Render Header
    render_header(config_mgr, handle_mode_change)

    # Primary Tab Navigation
    with ui.tabs().classes("w-full bg-slate-800 text-white shadow-sm flex-wrap border-b border-slate-700") as tabs:
        tab_dashboard = ui.tab("Dashboard", icon="dashboard")
        tab_diagnostics = ui.tab("Diagnostics & Thermals", icon="monitor_heart")
        tab_chassis = ui.tab("Chassis Layout", icon="inventory_2")
        tab_reports = ui.tab("Reports Viewer", icon="article")
        tab_terminal = ui.tab("Console & Tasks", icon="terminal")
        tab_zpool = ui.tab("Zpool/ZFS Settings", icon="dns")
        tab_global = ui.tab("Global Drive Settings", icon="tune")
        tab_custom = ui.tab("Custom Drives", icon="developer_board")
        tab_scheduler = ui.tab("Scheduler & Email", icon="schedule")

    # Full-Width Responsive Tab Panels
    with ui.tab_panels(tabs, value=tab_dashboard).classes("w-full p-4 md:p-6 bg-slate-100 min-h-[calc(100vh-120px)]"):

        # TAB 1: DASHBOARD
        with ui.tab_panel(tab_dashboard).classes("gap-4"):
            banner_updater = render_dashboard_view(config_mgr, hal, chassis_engine)

        # TAB 2: DIAGNOSTICS & THERMALS
        with ui.tab_panel(tab_diagnostics):
            render_diagnostics_view(config_mgr, hal, telemetry)

        # TAB 3: CHASSIS & DRIVE BAY BUILDER
        with ui.tab_panel(tab_chassis):
            render_case_builder_view(config_mgr, hal, chassis_engine)

        # TAB 4: REPORTS VIEWER
        with ui.tab_panel(tab_reports):
            render_reports_view(config_mgr)

        # TAB 5: CONSOLE & TASKS
        with ui.tab_panel(tab_terminal):
            render_terminal_view(config_mgr, hal)

        # TAB 6: ZPOOL/ZFS SETTINGS
        with ui.tab_panel(tab_zpool):
            render_zpool_config_view(config_mgr)

        # TAB 7: GLOBAL DRIVE SETTINGS
        with ui.tab_panel(tab_global):
            render_global_drives_view(config_mgr)

        # TAB 8: CUSTOM DRIVE CONFIGURATION
        with ui.tab_panel(tab_custom):
            render_custom_drives_view(config_mgr, hal)

        # TAB 9: SCHEDULER & EMAIL
        with ui.tab_panel(tab_scheduler):
            render_scheduler_view(config_mgr, scheduler, hal)


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(
        title="Multi-Report Storage Manager",
        host="0.0.0.0",
        port=8080,
        reload=False,
        show=False,
        storage_secret="multireport_secret_key_change_in_prod"
    )
