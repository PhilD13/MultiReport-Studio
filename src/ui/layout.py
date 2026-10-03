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
    """Renders the clean, top navigation header with the Simulator switch."""
    config = config_mgr.config

    with ui.header().classes("bg-slate-900 text-white flex justify-between items-center px-4 py-2 border-b border-slate-800"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("storage", size="2rem").classes("text-blue-400")
            ui.label("Multi-Report Storage Manager").classes("text-xl font-bold tracking-wide")
            ui.badge("v4.0 Native", color="blue-8")

        with ui.row().classes("items-center gap-4"):
            # Simulator Mode Toggle
            with ui.row().classes("items-center gap-2 bg-slate-800 px-3 py-1 rounded border border-slate-700"):
                ui.label("Simulator Mode:").classes("text-sm font-semibold")
                sim_switch = ui.switch(
                    value=config.system.simulator_mode,
                    on_change=on_simulator_change
                ).props("dense color=amber")

            # Save Config Button
            ui.button(
                "Save Config",
                icon="save",
                on_click=lambda: (
                    config_mgr.save(),
                    ui.notify("Configuration saved to master_config.json and synced to multi_report_config.txt", type="positive")
                )
            ).props("dense flat")

    return sim_switch
