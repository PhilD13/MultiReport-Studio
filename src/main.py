"""
src/main.py
Main application entry point for Multi-Report Storage Manager GUI.
Initializes NiceGUI, FastAPI endpoints, HAL backends, and background workers.
"""

import asyncio
import logging
from pathlib import Path

from fastapi.responses import FileResponse, PlainTextResponse
from nicegui import ui, app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("multireport.main")


def _ensure_midclt_shim():
    """
    Guarantees /usr/local/bin/midclt is installed with valid syntax
    on container boot, bypassing frozen Docker image layers.
    """
    shim = Path("/usr/local/bin/midclt")
    content = """#!/usr/bin/env bash
if [ "$1" = "call" ]; then
    case "$2" in
        system.general.config)
            echo '{"ui_port": 80, "ui_httpsport": 443}' ;;
        mail.config)
            if [ -f /config/user/mail_config.json ]; then
                cat /config/user/mail_config.json
            elif [ -f /config/mail_config.json ]; then
                cat /config/mail_config.json
            else
                echo "{}"
            fi ;;
        system.info)
            echo '{"version": "TrueNAS-SCALE"}' ;;
        disk.query)
            lsblk -J -b -d -o NAME,MODEL,SERIAL,SIZE,ROTA 2>/dev/null | jq '[.blockdevices[]? | select((.name | startswith("loop")) or (.name | startswith("ram")) | not) | {name: .name, devname: .name, model: (.model // ""), serial: (.serial // ""), size: (.size // 0), type: (if .rota == true then "HDD" else "SSD" end), subsystem: "block", togglesmart: true}]' 2>/dev/null || echo "[]" ;;
        pool.query|enclosure.query|disk.get_unused)
            echo "[]" ;;
        *.config)
            echo "{}" ;;
        *)
            echo "[]" ;;
    esac
    exit 0
fi
exit 0
"""
    try:
        shim.write_text(content, encoding="utf-8")
        shim.chmod(0o755)
        logger.info("Verified and updated /usr/local/bin/midclt compatibility shim.")
    except Exception as e:
        logger.warning(f"Could not update /usr/local/bin/midclt shim: {e}")


# Run the self-healer immediately on module load
_ensure_midclt_shim()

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
    asyncio.create_task(
        telemetry.start(config.system.telemetry_poll_interval_seconds)
    )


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
        scheduler.hal = hal

        if banner_updater:
            banner_updater(is_sim)

        ui.notify(
            f"Hardware backend switched to: {'SIMULATOR' if is_sim else 'LIVE HARDWARE'}",
            type="info" if is_sim else "warning",
        )

    render_header(config_mgr, handle_mode_change)

    with ui.tabs().classes(
            "w-full bg-slate-800 text-white shadow-sm flex-wrap border-b border-slate-700"
        ) as tabs:
            tab_dashboard = ui.tab("Dashboard", icon="dashboard")
            tab_diagnostics = ui.tab("Diagnostics & Thermals", icon="monitor_heart")
            tab_reports = ui.tab("Reports Viewer", icon="article")
            tab_terminal = ui.tab("Console & Tasks", icon="terminal")
            tab_config = ui.tab("Configuration", icon="settings")
            tab_help = ui.tab("Help & Docs", icon="menu_book")

        with ui.tab_panels(tabs, value=tab_dashboard).classes(
            "w-full p-4 md:p-6 bg-slate-100 min-h-[calc(100vh-120px)]"
        ):
            with ui.tab_panel(tab_dashboard).classes("gap-4"):
                banner_updater = render_dashboard_view(config_mgr, hal, chassis_engine)

            with ui.tab_panel(tab_diagnostics):
                render_diagnostics_view(config_mgr, hal, telemetry)

            with ui.tab_panel(tab_reports):
                render_reports_view(config_mgr)

            with ui.tab_panel(tab_terminal):
                render_terminal_view(config_mgr, hal)

            with ui.tab_panel(tab_config):
                render_config_hub_view(config_mgr, hal, scheduler, chassis_engine)

            with ui.tab_panel(tab_help):
                from src.ui.views.help_docs import render_help_view
                render_help_view()


if __name__ in {"__main__", "__mp_main__"}:
    ui.run(
        title="Multi-Report Storage Manager",
        host="0.0.0.0",
        port=8080,
        reload=False,
        show=False,
        storage_secret="multireport_secret_key_change_in_prod",
    )
