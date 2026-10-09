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
from src.ui.views.config_hub import render_config_hub_view

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("multireport.main")

config_mgr = ConfigManager()
config = config_mgr.config

hal: StorageHardwareBackend = (
    SimulatorBackend() if config.system.simulator_mode else HostSystemBackend()
)

scheduler = AutomatedScheduler(config_mgr, hal)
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

    banner_updater = None

    async def handle_mode_change(e):
        global hal
        is_sim = e.value
        config.system.simulator_mode = is_sim
        config_mgr.save()
        hal = SimulatorBackend() if is_sim else HostSystemBackend()
        telemetry.hal = hal
        scheduler.hal = hal  # Keep scheduler hal in sync

        if banner_updater:
            banner_updater(is_sim)

        ui.notify(
            f"Hardware backend switched to: {'SIMULATOR' if is_sim else 'LIVE HARDWARE'}",
            type="info" if is_sim else "warning"
        )

    render_header(config_mgr, handle_mode_change)

    # Streamlined 5-Tab Navigation Bar
    with ui.tabs().classes("w-full bg-slate-800 text-white shadow-sm flex-wrap border-b border-slate-700") as tabs:
        tab_dashboard = ui.tab("Dashboard", icon="dashboard")
        tab_diagnostics = ui.tab("Diagnostics & Thermals", icon="monitor_heart")
        tab_reports = ui.tab("Reports Viewer", icon="article")
        tab_terminal = ui.tab("Console & Tasks", icon="terminal")
        tab_config = ui.tab("Configuration", icon="settings")

    with ui.tab_panels(tabs, value=tab_dashboard).classes("w-full p-4 md:p-6 bg-slate-100 min-h-[calc(100vh-120px)]"):

        # 1. DASHBOARD
        with ui.tab_panel(tab_dashboard).classes("gap-4"):
            banner_updater = render_dashboard_view(config_mgr, hal, chassis_engine)

        # 2. DIAGNOSTICS & THERMALS
        with ui.tab_panel(tab_diagnostics):
            render_diagnostics_view(config_mgr, hal, telemetry)

        # 3. REPORTS VIEWER
        with ui.tab_panel(tab_reports):
            render_reports_view(config_mgr)

        # 4. CONSOLE & TASKS
        with ui.tab_panel(tab_terminal):
            render_terminal_view(config_mgr, hal)

        # 5. UNIFIED CONFIGURATION HUB (1/3 Sidebar + 2/3 Canvas)
        with ui.tab_panel(tab_config):
            render_config_hub_view(config_mgr, hal, scheduler, chassis_engine)


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(
        title="Multi-Report Storage Manager",
        host="0.0.0.0",
        port=8080,
        reload=False,
        show=False,
        storage_secret="multireport_secret_key_change_in_prod"
    )
