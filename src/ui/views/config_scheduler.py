from nicegui import ui
from src.config.manager import ConfigManager
from src.process.scheduler import AutomatedScheduler
from src.utils.notifications import EmailNotifier


def render_scheduler_view(config_mgr: ConfigManager, scheduler: AutomatedScheduler):
    config = config_mgr.config
    sys_cfg = config.system
    notif = config.notifications

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("schedule", size="1.8rem").classes("text-slate-800")
                    ui.label("Automated Scheduler & Email Notification").classes("text-xl font-bold text-slate-800")

                with ui.row().classes("items-center gap-2"):
                    def run_test_email():
                        test_email_btn.props("loading")
                        success, msg = EmailNotifier.send_test_email(notif)
                        test_email_btn.props(remove="loading")
                        ui.notify(msg, type="positive" if success else "negative")

                    test_email_btn = ui.button("Send Test Email", icon="send", on_click=run_test_email).props("dense flat color=secondary")

                    ui.button(
                        "Save Configuration",
                        icon="save",
                        on_click=lambda: (config_mgr.save(), ui.notify("Scheduler & Email settings saved.", type="positive"))
                    ).props("dense color=primary")

        # Scheduler Status Card
        with ui.card().classes("w-full p-4 bg-blue-50 border border-blue-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full"):
                with ui.column():
                    ui.label("Automated Schedule Engine").classes("font-bold text-blue-900 text-base")
                    countdown_label = ui.label(f"Next Run: {scheduler.get_next_run_display()}").classes("text-sm text-blue-700")
                ui.badge(sys_cfg.schedule_mode.upper(), color="blue-9").props("text-color=white text-sm")

            ui.timer(1.0, lambda: countdown_label.set_text(f"Next Run: {scheduler.get_next_run_display()}"))

        # Schedule Frequency & Time Settings Card
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("Schedule Triggers").classes("font-bold text-base text-slate-800 mb-2")

            with ui.row().classes("items-center gap-6 w-full flex-wrap"):
                ui.select(
                    options=["Daily", "Weekly", "Disabled"],
                    label="Frequency Mode",
                    value=sys_cfg.schedule_mode
                ).bind_value(sys_cfg, "schedule_mode").classes("w-48").props("dense outlined")

                ui.input(
                    label="Execution Time (24h HH:MM)",
                    placeholder="08:00",
                    value=sys_cfg.schedule_time
                ).bind_value(sys_cfg, "schedule_time").classes("w-48").props("dense outlined")

                ui.switch("Auto-Send Email on Schedule", value=sys_cfg.schedule_auto_email).bind_value(
                    sys_cfg, "schedule_auto_email"
                ).props("dense color=blue")

            ui.separator().classes("my-3")
            ui.label("Weekly Authorized Days (for Weekly mode)").classes("text-xs font-semibold text-slate-500 mb-1")

            days_map = [("1", "Mon"), ("2", "Tue"), ("3", "Wed"), ("4", "Thu"), ("5", "Fri"), ("6", "Sat"), ("7", "Sun")]
            with ui.row().classes("gap-3"):
                for num, name in days_map:
                    cb = ui.checkbox(name, value=num in sys_cfg.schedule_days).props("dense")

                    def toggle_day(val, d_num=num):
                        if val and d_num not in sys_cfg.schedule_days:
                            sys_cfg.schedule_days.append(d_num)
                        elif not val and d_num in sys_cfg.schedule_days:
                            sys_cfg.schedule_days.remove(d_num)

                    cb.on_value_change(lambda e, d_num=num: toggle_day(e.value, d_num))

        # Email Notification Configuration Card
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("Email Delivery Settings (sendemail.py)").classes("font-bold text-base text-slate-800 mb-2")

            with ui.row().classes("w-full gap-4 flex-wrap"):
                ui.input(
                    label="Primary Recipient Email",
                    value=notif.to_addresses[0] if notif.to_addresses else ""
                ).classes("w-80").props("dense outlined").on_value_change(
                    lambda e: setattr(notif, "to_addresses", [e.value.strip()] if e.value else [])
                )

                ui.input(
                    label="Alert / Warning Email",
                    value=notif.alert_email
                ).bind_value(notif, "alert_email").classes("w-80").props("dense outlined")

                ui.input(
                    label="From Address",
                    value=notif.from_address
                ).bind_value(notif, "from_address").classes("w-80").props("dense outlined")

            with ui.row().classes("gap-6 mt-4"):
                ui.checkbox("Send on Warning Temp").bind_value(notif, "alert_on_warning_temp").props("dense")
                ui.checkbox("Send on Warning Error").bind_value(notif, "alert_on_warning_error").props("dense")
                ui.checkbox("Send on Critical Error").bind_value(notif, "alert_on_critical_error").props("dense")
                ui.checkbox("Send on Alarm Only").bind_value(notif, "email_on_alarm_only").props("dense")
