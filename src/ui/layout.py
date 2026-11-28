"""
src/ui/layout.py
Top navigation header, application theme setup, and persistent settings save trigger.
Disambiguates application configuration saves from TrueNAS OS configuration backups.
"""

from nicegui import ui
from src.config.manager import ConfigManager


def setup_theme():
    """Applies clean, high-contrast primary/secondary colors."""
    ui.colors(
        primary="#1976D2",
        secondary="#26A69A",
        accent="#9C27B0"
    )


def render_header(config_mgr: ConfigManager, on_simulator_change):
    """Renders the top navigation header with Simulator toggle and explicit app settings save."""
    config = config_mgr.config

    with ui.header().classes("bg-slate-900 text-white flex justify-between items-center px-4 py-2 border-b border-slate-800"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("storage", size="2rem").classes("text-blue-400")
            ui.label("MultiReport Studio").classes("text-xl font-bold tracking-wide")
            ui.badge("v5.0 Alpha", color="blue-8")

        with ui.row().classes("items-center gap-4"):
            # Simulator Mode Toggle
            with ui.row().classes("items-center gap-2 bg-slate-800 px-3 py-1 rounded border border-slate-700"):
                ui.label("Simulator Mode:").classes("text-sm font-semibold")
                sim_switch = ui.switch(
                    value=config.system.simulator_mode,
                    on_change=on_simulator_change
                ).props("dense color=amber")

            # Explicit Save Application Settings Button
            def save_app_settings():
                config_mgr.save()
                ui.notify(
                    "MultiReport application settings saved to /config/user/master_config.json",
                    type="positive"
                )

            ui.button(
                "Save App Settings",
                icon="save",
                on_click=save_app_settings
            ).props("dense flat color=white text-xs").tooltip(
                "Saves MultiReport application preferences, schedules, and thresholds to persistent storage"
            )

    return sim_switch
