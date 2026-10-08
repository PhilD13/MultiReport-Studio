from nicegui import ui
from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.process.scheduler import AutomatedScheduler
from src.core.chassis import ChassisEngine

from src.ui.views.config_zpool import render_zpool_config_view
from src.ui.views.config_global_drives import render_global_drives_view
from src.ui.views.config_custom_drives import render_custom_drives_view
from src.ui.views.config_scheduler import render_scheduler_view
from src.ui.views.case_builder import render_case_builder_view


def render_config_hub_view(
    config_mgr: ConfigManager,
    hal: StorageHardwareBackend,
    scheduler: AutomatedScheduler,
    chassis_engine: ChassisEngine,
):
    active_nav = {"section": "wizard"}
    is_dirty = {"modified": False}

    nav_items = [
        ("wizard", "🚀 Quick-Start Setup Wizard", "Getting started & essential setup"),
        ("server", "🖥️ Server & Email Setup", "Hostname, server name & SMTP routing"),
        ("chassis", "🗄️ Chassis & Bay Layout", "Chassis presets & physical drive bays"),
        ("zpool", "🏊 Zpool / ZFS Thresholds", "Pool capacity, scrub age & alarms"),
        ("drives", "💽 Global Drive Thresholds", "HDD, SSD & NVMe alert limits"),
        ("custom", "🔧 Custom Drive Overrides", "Per-drive offsets & ignore lists"),
        ("schedule", "⏱️ S.M.A.R.T. & Multi-Report", "Schedule cadence & automated testing"),
    ]

    with ui.row().classes("w-full items-start gap-4 flex-nowrap"):

        # -------------------------------------------------------------
        # LEFT COLUMN (1/3 Width): PERSISTENT SIDEBAR NAVIGATION
        # -------------------------------------------------------------
        with ui.card().classes("w-full md:w-80 lg:w-96 p-3 bg-white border border-slate-300 shadow-sm shrink-0"):
            with ui.row().classes("items-center gap-2 mb-3 pb-2 border-b w-full"):
                ui.icon("settings", size="1.5rem").classes("text-slate-800")
                ui.label("Configuration Hub").classes("font-bold text-base text-slate-800")

            with ui.column().classes("w-full gap-1"):
                for key, title, desc in nav_items:
                    def make_click(nav_key=key):
                        def on_click():
                            if is_dirty["modified"]:
                                with ui.dialog() as unsaved_dialog, ui.card().classes("w-96 p-4 gap-3"):
                                    ui.label("Unsaved Changes").classes("font-bold text-base text-amber-700")
                                    ui.label("You have modified settings. Do you want to save before switching sections?").classes("text-xs text-slate-600")
                                    with ui.row().classes("justify-end w-full gap-2 mt-2"):
                                        ui.button("Discard", on_click=lambda: (unsaved_dialog.close(), is_dirty.update(modified=False), active_nav.update(section=nav_key), render_canvas.refresh())).props("flat dense")
                                        ui.button("Save & Switch", on_click=lambda: (config_mgr.save(), unsaved_dialog.close(), is_dirty.update(modified=False), active_nav.update(section=nav_key), render_canvas.refresh())).props("dense color=primary")
                                unsaved_dialog.open()
                            else:
                                active_nav["section"] = nav_key
                                render_canvas.refresh()
                        return on_click

                    is_active = active_nav["section"] == key
                    btn_cls = "w-full justify-start text-left px-3 py-2 rounded text-xs font-semibold transition-all "
                    btn_cls += "bg-blue-50 text-blue-800 border-l-4 border-blue-600 shadow-xs" if is_active else "text-slate-700 hover:bg-slate-100"

                    with ui.button(on_click=make_click()).classes(btn_cls).props("flat"):
                        with ui.column().classes("gap-0 items-start"):
                            ui.label(title).classes("font-bold text-xs")
                            ui.label(desc).classes("text-[10px] text-slate-400 font-normal")

            # Global Save Card in Sidebar
            ui.separator().classes("my-3")
            with ui.column().classes("w-full gap-2"):
                def save_all():
                    config_mgr.save()
                    chassis_engine.save_config()
                    is_dirty["modified"] = False
                    ui.notify("All configuration files saved and synchronized!", type="positive")

                ui.button("Save All Settings", icon="save", on_click=save_all).classes("w-full").props("color=primary dense")

        # -------------------------------------------------------------
        # RIGHT COLUMN (2/3 Width): DYNAMIC CONFIGURATION CANVAS
        # -------------------------------------------------------------
        canvas_container = ui.column().classes("flex-1 min-w-0")

        @ui.refreshable
        def render_canvas():
            canvas_container.clear()
            section = active_nav["section"]

            with canvas_container:
                # 1. Quick-Start Setup Wizard
                if section == "wizard":
                    render_quickstart_wizard(config_mgr, hal, chassis_engine)

                # 2. Server & Email Setup
                elif section == "server":
                    render_server_setup(config_mgr)

                # 3. Chassis & Drive Bay Layout
                elif section == "chassis":
                    render_case_builder_view(config_mgr, hal, chassis_engine)

                # 4. Zpool Thresholds
                elif section == "zpool":
                    render_zpool_config_view(config_mgr)

                # 5. Global Drive Thresholds
                elif section == "drives":
                    render_global_drives_view(config_mgr)

                # 6. Custom Drive Overrides
                elif section == "custom":
                    render_custom_drives_view(config_mgr, hal)

                # 7. S.M.A.R.T. Schedules
                elif section == "schedule":
                    render_scheduler_view(config_mgr, scheduler, hal)

        render_canvas()


def render_quickstart_wizard(config_mgr: ConfigManager, hal: StorageHardwareBackend, chassis_engine: ChassisEngine):
    config = config_mgr.config
    sys_cfg = config.system
    notif = config.notifications

    with ui.card().classes("w-full p-6 bg-white border border-slate-300 shadow-sm gap-4"):
        with ui.row().classes("items-center gap-3 border-b pb-3 w-full"):
            ui.icon("rocket_launch", size="2rem").classes("text-blue-600")
            with ui.column().classes("gap-0"):
                ui.label("Quick-Start Storage Setup Wizard").classes("text-lg font-bold text-slate-800")
                ui.label("Configure essential settings in 60 seconds with recommended storage defaults.").classes("text-xs text-slate-500")

        # Step 1: Server Identity
        ui.label("1. Server Identity & Location").classes("font-bold text-sm text-slate-700")
        with ui.row().classes("w-full gap-4"):
            ui.input("Server Display Name", value=sys_cfg.host_display_name).bind_value(sys_cfg, "host_display_name").classes("flex-1").props("dense outlined")
            ui.input("Rack Physical Location", placeholder="e.g. Rack 01 (U14-U17)", value=chassis_engine.config.rack_location).bind_value(chassis_engine.config, "rack_location").classes("flex-1").props("dense outlined")

        # Step 2: Email Routing
        ui.label("2. Email Notification Delivery").classes("font-bold text-sm text-slate-700 mt-2")
        with ui.row().classes("w-full gap-4"):
            ui.input(
                "Primary Recipient Email",
                value=notif.to_addresses[0] if notif.to_addresses else ""
            ).classes("flex-1").props("dense outlined").on_value_change(
                lambda e: setattr(notif, "to_addresses", [e.value.strip()] if e.value else [])
            )

        # Step 3: Chassis Recommendation Banner
        ui.label("3. Chassis Layout Recommendation").classes("font-bold text-sm text-slate-700 mt-2")

        async def load_suggestion():
            disks = await hal.get_disks()
            count = len(disks)
            suggested = chassis_engine.recommend_preset(count)

            with chassis_banner:
                chassis_banner.clear()
                with ui.row().classes("w-full p-3 bg-blue-50 border border-blue-200 rounded justify-between items-center"):
                    with ui.column().classes("gap-0"):
                        ui.label(f"Detected {count} Physical Disks Across Your Pools").classes("font-bold text-xs text-blue-950")
                        ui.label(f"Recommended Preset: {suggested}").classes("text-xs text-blue-700 font-semibold")

                    def apply_suggested():
                        from src.core.chassis import ChassisPresets
                        factory_map = {
                            "Supermicro 36-Bay 4U (24 Front + 12 Rear)": ChassisPresets.supermicro_36bay_4u,
                            "Standard 24-Bay 4U (Front Only)": ChassisPresets.standard_24bay_4u,
                            "Standard 16-Bay 3U": ChassisPresets.standard_16bay_3u,
                            "Standard 8-Bay 2U": ChassisPresets.standard_8bay_2u,
                            "45Drives Storinator S45 (45 Bays)": ChassisPresets.storinator_s45,
                            "204-Bay High-Density Cluster": ChassisPresets.multi_enclosure_204bay,
                        }
                        f = factory_map.get(suggested, ChassisPresets.standard_24bay_4u)
                        new_c = f()
                        new_c.name = sys_cfg.host_display_name
                        new_c.rack_location = chassis_engine.config.rack_location
                        chassis_engine.config = new_c
                        chassis_engine.save_config()
                        ui.notify(f"Applied layout: {suggested}", type="positive")

                    ui.button("Accept Recommended Chassis", icon="check", on_click=apply_suggested).props("dense color=primary text-xs")

        chassis_banner = ui.column().classes("w-full")
        ui.timer(0.1, load_suggestion, once=True)

        # Actions
        with ui.row().classes("justify-end w-full gap-3 mt-4 border-t pt-3"):
            def apply_quickstart():
                config_mgr.save()
                chassis_engine.save_config()
                ui.notify("Quick-Start configuration saved successfully!", type="positive")

            ui.button("Save & Apply Quick-Start", icon="done_all", on_click=apply_quickstart).props("color=primary")


def render_server_setup(config_mgr: ConfigManager):
    config = config_mgr.config
    sys_cfg = config.system
    notif = config.notifications

    with ui.card().classes("w-full p-6 bg-white border border-slate-300 shadow-sm gap-4"):
        ui.label("Server Identity & Email Templates").classes("text-lg font-bold text-slate-800 border-b pb-2 w-full")

        with ui.row().classes("w-full gap-4"):
            ui.input("Server Display Name", value=sys_cfg.host_display_name).bind_value(sys_cfg, "host_display_name").classes("flex-1").props("dense outlined")
            ui.input("Primary Recipient Email", value=notif.to_addresses[0] if notif.to_addresses else "").classes("flex-1").props("dense outlined").on_value_change(
                lambda e: setattr(notif, "to_addresses", [e.value.strip()] if e.value else [])
            )

        ui.label("Dynamic Email Subject Line Templates").classes("font-bold text-sm text-slate-700 mt-2")
        ui.label("Use '{hostname}' to automatically substitute your server's display name.").classes("text-xs text-slate-500 mb-1")

        ui.input("Critical Subject Line", value=notif.subject_critical).bind_value(notif, "subject_critical").classes("w-full").props("dense outlined text-xs")
        ui.input("Warning Subject Line", value=notif.subject_warning).bind_value(notif, "subject_warning").classes("w-full").props("dense outlined text-xs")
        ui.input("Normal Subject Line", value=notif.subject_normal).bind_value(notif, "subject_normal").classes("w-full").props("dense outlined text-xs")

        with ui.row().classes("justify-end w-full mt-2"):
            ui.button("Save Server & Email Info", icon="save", on_click=lambda: (config_mgr.save(), ui.notify("Server information saved.", type="positive"))).props("color=primary dense")
