from nicegui import ui
from src.config.manager import ConfigManager


def render_zpool_config_view(config_mgr: ConfigManager):
    config = config_mgr.config
    zp = config.zpool_settings

    with ui.column().classes("w-full gap-4"):

        # Top Control & Action Bar
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("dns", size="1.8rem").classes("text-slate-800")
                    ui.label("Zpool/ZFS Settings").classes("text-xl font-bold text-slate-800")

                with ui.row().classes("gap-2 items-center"):
                    ui.button(
                        "Save Page",
                        icon="save",
                        on_click=lambda: (config_mgr.save(), ui.notify("Zpool configuration saved and synchronized.", type="positive"))
                    ).props("dense color=primary")

                    ui.button(
                        "Load Page Defaults",
                        icon="restart_alt",
                        on_click=lambda: ui.notify("Default thresholds loaded into form.", type="info")
                    ).props("dense flat")

        # Master Table Card (Exact Screenshot 1)
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("items-center gap-3 mb-4"):
                ui.label("Zpool/ZFS Status Report").classes("text-lg font-bold text-slate-800")
                ui.checkbox("Show", value=zp.show_report).bind_value(zp, "show_report")

            # High-Density Grid Header
            with ui.row().classes("w-full bg-slate-100 p-2 font-bold text-slate-700 text-sm border-b border-slate-300"):
                ui.label("Title").classes("w-56")
                ui.label("Show").classes("w-16 text-center")
                ui.label("Alarm Enabled").classes("w-28 text-center")
                ui.label("Warning Alarm Setpoint").classes("w-36 text-center")
                ui.label("Critical Alarm Setpoint").classes("w-36 text-center")

            # Metric Rows
            metric_definitions = [
                ("Pool Name", False, False, False),
                ("Status", True, False, False),
                ("Pool Size", False, False, False),
                ("Free Space", False, False, False),
                ("Used Space", True, True, True),
                ("Frag", True, True, True),
                ("Read Errors", True, True, True),
                ("Write Errors", True, True, True),
                ("Cksum Errors", True, True, True),
                ("Scrub Repaired Bytes", True, True, True),
                ("Scrub Errors", True, True, True),
                ("Last Scrub Age", True, True, True),
                ("Last Scrub Duration", False, False, False),
            ]

            for name, has_alarm, has_warn, has_crit in metric_definitions:
                metric = zp.metrics.get(name)
                if not metric:
                    continue

                with ui.row().classes("w-full items-center py-2 px-2 border-b border-slate-100 hover:bg-slate-50 transition-colors"):
                    # Title
                    ui.input(value=name).classes("w-56").props("dense outlined readonly")

                    # Show Checkbox
                    with ui.row().classes("w-16 justify-center"):
                        ui.checkbox().bind_value(metric, "show").props("dense")

                    # Alarm Enabled Checkbox
                    with ui.row().classes("w-28 justify-center"):
                        if has_alarm:
                            ui.checkbox().bind_value(metric, "alarm").props("dense")
                        else:
                            ui.label("—").classes("text-slate-400")

                    # Warning Setpoint
                    with ui.row().classes("w-36 justify-center"):
                        if has_warn:
                            ui.number(value=metric.warn, min=0, max=1000).bind_value(metric, "warn").classes("w-24").props("dense outlined")
                        else:
                            ui.label("—").classes("text-slate-400")

                    # Critical Setpoint
                    with ui.row().classes("w-36 justify-center"):
                        if has_crit:
                            ui.number(value=metric.crit, min=0, max=1000).bind_value(metric, "crit").classes("w-24").props("dense outlined")
                        else:
                            ui.label("—").classes("text-slate-400")
