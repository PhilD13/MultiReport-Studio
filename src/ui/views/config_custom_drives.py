from nicegui import ui
from src.config.manager import ConfigManager
from src.config.models import CustomDriveOverride
from src.hal.base import StorageHardwareBackend


def render_custom_drives_view(config_mgr: ConfigManager, hal: StorageHardwareBackend):
    config = config_mgr.config
    search_state = {"query": ""}

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("storage", size="1.8rem").classes("text-slate-800")
                    ui.label("Custom Drive Configuration").classes("text-xl font-bold text-slate-800")

                ui.button(
                    "Save Page",
                    icon="save",
                    on_click=lambda: (config_mgr.save(), ui.notify("Custom drive overrides saved and synchronized.", type="positive"))
                ).props("dense color=primary")

            with ui.row().classes("items-center gap-4 mt-2"):
                search_input = ui.input(placeholder="Search Serial Number").classes("w-72").props("dense outlined clearable")
                search_input.on_value_change(lambda e: (search_state.update(query=(e.value or "").strip().lower()), render_cards.refresh()))

        cards_container = ui.column().classes("w-full gap-4")

        @ui.refreshable
        def render_cards():
            cards_container.clear()
            with cards_container:
                # Discovered or configured drives
                configured_serials = list(config.custom_drives.keys())
                q = search_state["query"]

                matching_serials = [s for s in configured_serials if not q or q in s.lower()]

                if not matching_serials:
                    with ui.card().classes("w-full p-4 text-slate-500 italic"):
                        ui.label("No drives match search filter.")
                    return

                for sn in matching_serials:
                    override = config.custom_drives.get(sn)
                    if not override:
                        continue

                    # Card per Drive (Exact Screenshot 2 Layout)
                    with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
                        with ui.row().classes("justify-between items-center w-full border-b pb-2 mb-2"):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("hard_drive", size="1.4rem").classes("text-blue-600")
                                ui.label(f"{sn}").classes("font-bold text-base text-slate-800")
                                ui.badge("Active Override", color="blue-8").props("text-color=white")

                        # Table Header
                        with ui.row().classes("w-full bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                            ui.label("Metric").classes("w-48")
                            ui.label("Ignore").classes("w-20 text-center")
                            ui.label("Modify / Offset").classes("w-32 text-center")
                            ui.label("Use Modified").classes("w-28 text-center")
                            ui.label("Mode / Options").classes("flex-1")

                        # Reallocated Sectors Row
                        with ui.row().classes("w-full items-center py-2 px-2 border-b border-slate-100 text-xs"):
                            ui.label("Reallocated Sectors").classes("w-48 text-slate-800 font-semibold")
                            with ui.row().classes("w-20 justify-center"):
                                ui.checkbox().props("dense")
                            with ui.row().classes("w-32 justify-center"):
                                ui.number().bind_value(override, "reallocated_sectors_offset").classes("w-24").props("dense outlined text-xs")
                            with ui.row().classes("w-28 justify-center"):
                                ui.checkbox(value=True).props("dense")
                            with ui.row().classes("flex-1 items-center gap-2"):
                                ui.label("Subtract offset value to zero out baseline alarm").classes("text-slate-400 italic")

        render_cards()
