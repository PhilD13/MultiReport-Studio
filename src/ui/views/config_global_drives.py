from nicegui import ui
from src.config.manager import ConfigManager


def render_global_drives_view(config_mgr: ConfigManager):
    config = config_mgr.config
    gd = config.global_drive_settings

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("tune", size="1.8rem").classes("text-slate-800")
                    ui.label("Global Drive and Alarm Settings").classes("text-xl font-bold text-slate-800")

                ui.button(
                    "Save Page",
                    icon="save",
                    on_click=lambda: (config_mgr.save(), ui.notify("Global drive thresholds saved and synchronized.", type="positive"))
                ).props("dense color=primary")

        # Dynamic Responsive Grid (1 col on mobile, 2 cols on laptop, 3 cols on desktop/ultrawide)
        with ui.grid().classes("w-full grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4 items-start"):

            # -------------------------------------------------------------
            # COLUMN 1: HDD
            # -------------------------------------------------------------
            with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
                with ui.row().classes("items-center justify-between w-full border-b pb-2 mb-2"):
                    ui.label("HDD").classes("font-bold text-base text-slate-800")
                    ui.input(value=gd.hdd.report_title).bind_value(gd.hdd, "report_title").classes("w-44").props("dense outlined")
                    ui.checkbox("Show", value=True).props("dense")

                with ui.row().classes("w-full items-center justify-between bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                    ui.label("Title").classes("flex-1")
                    with ui.row().classes("items-center gap-2 shrink-0"):
                        ui.label("Warn").classes("w-20 text-center")
                        ui.label("Crit").classes("w-20 text-center")

                def hdd_row(title: str, attr_warn=None, attr_crit=None):
                    with ui.row().classes("w-full items-center justify-between py-1 border-b border-slate-100 text-xs"):
                        ui.label(title).classes("flex-1 text-slate-700 font-medium truncate")
                        with ui.row().classes("items-center gap-2 shrink-0"):
                            if attr_warn:
                                ui.number().bind_value(gd.hdd, attr_warn).classes("w-20").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-20 text-center text-slate-400")

                            if attr_crit:
                                ui.number().bind_value(gd.hdd, attr_crit).classes("w-20").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-20 text-center text-slate-400")

                hdd_row("Device ID")
                hdd_row("Serial Number")
                hdd_row("Model Number")
                hdd_row("Capacity")
                hdd_row("RPM")
                hdd_row("SMART Status")
                hdd_row("Warranty")
                hdd_row("Curr Temp", "temp_warn", "temp_crit")
                hdd_row("Temp Min")
                hdd_row("Temp Max")
                hdd_row("Power On Time")
                hdd_row("Start Stop Count")
                hdd_row("Load Cycle Count")
                hdd_row("Spin Retry Count", "spin_retry_warn", "spin_retry_crit")
                hdd_row("Realloc Sect", "realloc_sect_warn", "realloc_sect_crit")
                hdd_row("Realloc Evnt", "realloc_evnt_warn", "realloc_evnt_crit")
                hdd_row("Curr Pend Sect", "pending_sect_warn", "pending_sect_crit")
                hdd_row("Offl Unc Sect", "offline_unc_warn", "offline_unc_crit")
                hdd_row("UDMA CRC Error", "udma_crc_warn", "udma_crc_crit")
                hdd_row("Read Error Rate", "raw_read_warn", "raw_read_crit")
                hdd_row("Seek Error Rate", "seek_errors_warn", "seek_errors_crit")
                hdd_row("Multi Zone Error", "multizone_warn", "multizone_crit")
                hdd_row("He Level", "helium_min", "helium_crit")
                hdd_row("Last Test Age", "test_age_warn_days", "test_age_crit_days")
                hdd_row("Last Test Type")
                hdd_row("Lifetime Data Read / Written")

            # -------------------------------------------------------------
            # COLUMN 2: SSD
            # -------------------------------------------------------------
            with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
                with ui.row().classes("items-center justify-between w-full border-b pb-2 mb-2"):
                    ui.label("SSD").classes("font-bold text-base text-slate-800")
                    ui.input(value=gd.ssd.report_title).bind_value(gd.ssd, "report_title").classes("w-44").props("dense outlined")
                    ui.checkbox("Show", value=True).props("dense")

                with ui.row().classes("w-full items-center justify-between bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                    ui.label("Title").classes("flex-1")
                    with ui.row().classes("items-center gap-2 shrink-0"):
                        ui.label("Warn").classes("w-20 text-center")
                        ui.label("Crit").classes("w-20 text-center")

                def ssd_row(title: str, attr_warn=None, attr_crit=None):
                    with ui.row().classes("w-full items-center justify-between py-1 border-b border-slate-100 text-xs"):
                        ui.label(title).classes("flex-1 text-slate-700 font-medium truncate")
                        with ui.row().classes("items-center gap-2 shrink-0"):
                            if attr_warn:
                                ui.number().bind_value(gd.ssd, attr_warn).classes("w-20").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-20 text-center text-slate-400")

                            if attr_crit:
                                ui.number().bind_value(gd.ssd, attr_crit).classes("w-20").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-20 text-center text-slate-400")

                ssd_row("Device ID")
                ssd_row("Serial Number")
                ssd_row("Model Number")
                ssd_row("Capacity")
                ssd_row("SMART Status")
                ssd_row("Warranty")
                ssd_row("Curr Temp", "temp_warn", "temp_crit")
                ssd_row("Temp Min")
                ssd_row("Temp Max")
                ssd_row("Power On Time")
                ssd_row("Wear Level", "wear_level_warn", "wear_level_crit")
                ssd_row("Realloc Sect", "realloc_sect_warn", "realloc_sect_crit")
                ssd_row("Realloc Evnt", "realloc_evnt_warn", "realloc_evnt_crit")
                ssd_row("Curr Pend Sect", "pending_sect_warn", "pending_sect_crit")
                ssd_row("Offl Unc Sect", "offline_unc_warn", "offline_unc_crit")
                ssd_row("UDMA CRC Error", "udma_crc_warn", "udma_crc_crit")
                ssd_row("Last Test Age", "test_age_warn_days", "test_age_crit_days")
                ssd_row("Last Test Type")
                ssd_row("Lifetime Data Read / Written")
                ssd_row("Total Data Written 30 Days")

            # -------------------------------------------------------------
            # COLUMN 3: NVME
            # -------------------------------------------------------------
            with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
                with ui.row().classes("items-center justify-between w-full border-b pb-2 mb-2"):
                    ui.label("NVME").classes("font-bold text-base text-slate-800")
                    ui.input(value=gd.nvme.report_title).bind_value(gd.nvme, "report_title").classes("w-44").props("dense outlined")
                    ui.checkbox("Show", value=True).props("dense")

                with ui.row().classes("w-full items-center justify-between bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                    ui.label("Title").classes("flex-1")
                    with ui.row().classes("items-center gap-2 shrink-0"):
                        ui.label("Warn").classes("w-20 text-center")
                        ui.label("Crit").classes("w-20 text-center")

                def nvme_row(title: str, attr_warn=None, attr_crit=None):
                    with ui.row().classes("w-full items-center justify-between py-1 border-b border-slate-100 text-xs"):
                        ui.label(title).classes("flex-1 text-slate-700 font-medium truncate")
                        with ui.row().classes("items-center gap-2 shrink-0"):
                            if attr_warn:
                                ui.number().bind_value(gd.nvme, attr_warn).classes("w-20").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-20 text-center text-slate-400")

                            if attr_crit:
                                ui.number().bind_value(gd.nvme, attr_crit).classes("w-20").props("dense outlined input-class=text-center text-xs")
                            else:
                                ui.label("—").classes("w-20 text-center text-slate-400")

                nvme_row("Device ID")
                nvme_row("Serial Number")
                nvme_row("Model Number")
                nvme_row("Capacity")
                nvme_row("SMART Status")
                nvme_row("Warranty")
                nvme_row("Critical Warning")
                nvme_row("Curr Temp", "temp_warn", "temp_crit")
                nvme_row("Temp Min")
                nvme_row("Temp Max")
                nvme_row("Power State")
                nvme_row("Power On Time")
                nvme_row("Media Errors", "media_errors_warn", "media_errors_crit")
                nvme_row("Wear Level", "wear_level_warn", "wear_level_crit")
                nvme_row("Last Test Age", "test_age_warn_days", "test_age_crit_days")
                nvme_row("Last Test Type")
                nvme_row("Lifetime Data Read / Written")
                nvme_row("Total Data Written 30 Days")
