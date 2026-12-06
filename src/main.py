"""
src/main.py
Main application entry point for Multi-Report Storage Manager GUI.
Initializes NiceGUI, FastAPI endpoints, HAL backends, and background workers.
Features persistent URL hash routing, bridge network port-forwarding, and host LAN IP discovery.
"""

import os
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
from src.utils.system_info import SystemInfoCollector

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

VALID_TABS = ["dashboard", "diagnostics", "reports", "console", "config", "help"]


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

    # Log prominent network access banner for host LAN discovery
    host_ip = SystemInfoCollector.get_host_lan_ip()
    host_port = SystemInfoCollector.get_host_port()
    logger.info("=" * 64)
    logger.info("  MultiReport Studio is online!")
    logger.info(f"  👉 Web GUI URL (Host LAN): http://{host_ip}:{host_port}")
    logger.info("  👉 Container Port        : 8080 (Bridge Mode)")
    logger.info("=" * 64)


@ui.page("/")
def main_page():
    setup_theme()
    banner_updater = None

    # Retrieve last active tab from user session storage or fallback to dashboard
    initial_tab = app.storage.user.get("active_tab", "dashboard")
    if initial_tab not in VALID_TABS:
        initial_tab = "dashboard"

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
        tab_dashboard = ui.tab("dashboard", label="Dashboard", icon="dashboard")
        tab_diagnostics = ui.tab("diagnostics", label="Diagnostics & Thermals", icon="monitor_heart")
        tab_reports = ui.tab("reports", label="Reports Viewer", icon="article")
        tab_terminal = ui.tab("console", label="Console & Tasks", icon="terminal")
        tab_config = ui.tab("config", label="Configuration", icon="settings")
        tab_help = ui.tab("help", label="Help & Docs", icon="menu_book")

    with ui.tab_panels(tabs, value=initial_tab).classes(
        "w-full p-4 md:p-6 bg-slate-100 min-h-[calc(100vh-120px)]"
    ) as panels:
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

    # Synchronize tab navigation with browser URL hash and persistent user session
    def on_tab_value_changed(e):
        selected_name = str(e.value)
        if selected_name in VALID_TABS:
            app.storage.user["active_tab"] = selected_name
            ui.run_javascript(f"history.replaceState(null, '', '#{selected_name}');")

    tabs.on_value_change(on_tab_value_changed)

    # On client mount, inspect URL hash for direct links or bookmarks (e.g. #reports)
    async def restore_tab_from_url_hash():
        try:
            hash_str = await ui.run_javascript("window.location.hash.slice(1);")
            if hash_str and hash_str in VALID_TABS:
                tabs.value = hash_str
                panels.value = hash_str
                app.storage.user["active_tab"] = hash_str
            elif initial_tab:
                tabs.value = initial_tab
                panels.value = initial_tab
                ui.run_javascript(f"history.replaceState(null, '', '#{initial_tab}');")
        except Exception:
            pass

    ui.timer(0.05, restore_tab_from_url_hash, once=True)


if __name__ in {"__main__", "__mp_main__"}:
    # In Bridge mode, container listens on 8080 and Docker forwards HOST_PORT -> 8080.
    # In Host mode, container binds directly to PORT on the host interfaces.
    is_host_mode = os.environ.get("HOST_PORT") is None and os.environ.get("PORT") is not None
    bind_port = int(os.environ.get("PORT", "8080")) if is_host_mode else 8080

    ui.run(
        title="MultiReport Studio",
        host="0.0.0.0",
        port=bind_port,
        reload=False,
        show=False,
        storage_secret="multireport_secret_key_change_in_prod",
    )
