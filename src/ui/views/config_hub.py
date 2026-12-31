"""
src/ui/views/config_hub.py
Unified Configuration Hub with slimmed sidebar navigation (w-64),
persistent sub-section memory across page refreshes,
dedicated System & Diagnostics management, and consolidated Server & Email setup.
Features reactive source attribution and full two-way master_config & mail_config synchronization.
"""

import socket
from typing import Dict, Any, List, Optional
from nicegui import ui, app

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.process.scheduler import AutomatedScheduler
from src.core.chassis import ChassisEngine
from src.utils.notifications import EmailNotifier

from src.ui.views.config_system import render_system_settings_view
from src.ui.views.config_zpool import render_zpool_config_view
from src.ui.views.config_global_drives import render_global_drives_view
from src.ui.views.config_custom_drives import render_custom_drives_view
from src.ui.views.config_scheduler import render_scheduler_view
from src.ui.views.case_builder import render_case_builder_view
from src.ui.views.system_info import render_system_info_view


def render_config_hub_view(
    config_mgr: ConfigManager,
    hal: StorageHardwareBackend,
    scheduler: AutomatedScheduler,
    chassis_engine: ChassisEngine,
):
    nav_items = [
        ("wizard", "🚀 Quick-Start Setup", "Initial server configuration"),
        ("server", "🖥️ Server Identity & Email", "Host naming, SMTP & OAuth credentials"),
        ("system", "⚙️ System & Diagnostics", "Log levels, debug mode, polling & retention"),
        ("chassis", "🗄️ Chassis & Bay Layout", "Physical backplanes & bays"),
        ("zpool", "🏊 Zpool / ZFS Thresholds", "Pool capacity & scrub alarms"),
        ("drives", "💽 Global Drive Thresholds", "HDD, SSD, NVMe & TLER limits"),
        ("custom", "🔧 Custom Drive Overrides", "Per-drive offsets & baselines"),
        ("schedule", "⏱️ S.M.A.R.T. & MultiReport", "Testing cadence & schedules"),
        ("sysinfo", "ℹ️ System Information", "OS, Kernel, ZFS & DB backup"),
    ]

    valid_sections = [item[0] for item in nav_items]

    # Restore last active sub-section from user session storage
    saved_section = app.storage.user.get("config_section", "wizard")
    if saved_section not in valid_sections:
        saved_section = "wizard"

    active_nav = {"section": saved_section}
    is_dirty = {"modified": False}

    if not config_mgr.config.system.host_display_name or config_mgr.config.system.host_display_name == "TrueNAS":
        try:
            config_mgr.config.system.host_display_name = socket.gethostname()
        except Exception:
            pass

    with ui.row().classes("w-full items-start gap-4 flex-nowrap"):

        # LEFT COLUMN: SLIMMED SPACE-EFFICIENT SIDEBAR (w-64)
        with ui.card().classes("w-full md:w-64 lg:w-64 p-3 bg-white border border-slate-300 shadow-sm shrink-0"):
            with ui.row().classes("items-center gap-2 mb-3 pb-2 border-b w-full"):
                ui.icon("settings", size="1.4rem").classes("text-slate-800")
                ui.label("Configuration").classes("font-bold text-sm text-slate-800")

            sidebar_container = ui.column().classes("w-full gap-1")

            @ui.refreshable
            def render_sidebar():
                sidebar_container.clear()
                with sidebar_container:
                    for key, title, desc in nav_items:
                        is_active = active_nav["section"] == key
                        row_cls = "w-full items-center justify-between px-2.5 py-2 rounded-lg cursor-pointer transition-all "
                        if is_active:
                            row_cls += "bg-blue-50 border-l-4 border-blue-600 shadow-xs"
                        else:
                            row_cls += "hover:bg-slate-100 border-l-4 border-transparent"

                        def make_click(nav_key=key):
                            def on_click():
                                active_nav["section"] = nav_key
                                app.storage.user["config_section"] = nav_key
                                render_sidebar.refresh()
                                render_canvas.refresh()
                            return on_click

                        with ui.row().classes(row_cls).on("click", make_click()):
                            with ui.column().classes("gap-0 min-w-0 pr-1 flex-1"):
                                title_col = "text-blue-900 font-bold" if is_active else "text-slate-800 font-semibold"
                                ui.label(title).classes(f"text-xs {title_col} leading-snug truncate")
                                desc_col = "text-blue-700" if is_active else "text-slate-400"
                                ui.label(desc).classes(f"text-[10px] {desc_col} leading-tight truncate")

                            if is_active:
                                ui.icon("chevron_right", size="1rem").classes("text-blue-600 shrink-0")

            render_sidebar()

            ui.separator().classes("my-3")
            with ui.column().classes("w-full gap-2"):
                def save_all():
                    config_mgr.save()
                    chassis_engine.save_config()
                    is_dirty["modified"] = False
                    ui.notify("All configuration files saved and synchronized!", type="positive")

                ui.button("Save All Settings", icon="save", on_click=save_all).classes("w-full").props("color=primary dense text-xs")

        # RIGHT COLUMN: EXPANDED CANVAS
        canvas_container = ui.column().classes("flex-1 min-w-0")

        @ui.refreshable
        def render_canvas():
            canvas_container.clear()
            section = active_nav["section"]

            with canvas_container:
                if section == "wizard":
                    render_quickstart_wizard(config_mgr, chassis_engine, active_nav, render_sidebar, render_canvas)
                elif section == "server":
                    render_server_setup(config_mgr, chassis_engine)
                elif section == "system":
                    render_system_settings_view(config_mgr)
                elif section == "chassis":
                    render_case_builder_view(config_mgr, hal, chassis_engine)
                elif section == "zpool":
                    render_zpool_config_view(config_mgr)
                elif section == "drives":
                    render_global_drives_view(config_mgr, hal)
                elif section == "custom":
                    render_custom_drives_view(config_mgr, hal)
                elif section == "schedule":
                    render_scheduler_view(config_mgr, scheduler, hal)
                elif section == "sysinfo":
                    render_system_info_view(config_mgr, hal, chassis_engine)

        render_canvas()


def render_server_setup(config_mgr: ConfigManager, chassis_engine: ChassisEngine):
    """Consolidated master view for Server Identity, Outgoing SMTP, OAuth 2.0, and Alarms."""
    config = config_mgr.config
    sys_cfg = config.system
    notif = config.notifications
    host_name = sys_cfg.host_display_name or socket.gethostname()

    creds = EmailNotifier.get_smtp_credentials(notif, host_name=host_name)
    oauth_data = creds.get("oauth", {})
    has_oauth_init = bool(oauth_data.get("client_id") and oauth_data.get("refresh_token"))

    # Prefer user configured from_address if non-default
    initial_from = notif.from_address if (notif.from_address and notif.from_address != "email@example.com") else creds.get("from_addr", notif.from_address)

    smtp_state = {
        "server": creds.get("server", ""),
        "port": creds.get("port", 587),
        "security": creds.get("security", "TLS"),
        "user": creds.get("user", ""),
        "password": creds.get("password", ""),
        "from_addr": initial_from,
        "from_name": creds.get("from_name", f"MultiReport [{host_name}]"),
        "auth_mode": "OAuth 2.0" if has_oauth_init else "Password",
        "client_id": oauth_data.get("client_id", ""),
        "client_secret": oauth_data.get("client_secret", ""),
        "refresh_token": oauth_data.get("refresh_token", ""),
        "source": creds.get("source", "Application Settings (master_config.json)"),
    }

    with ui.column().classes("w-full gap-4"):
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("dns", size="1.8rem").classes("text-slate-800")
                    with ui.column().classes("gap-0"):
                        ui.label("Server & Email Delivery Setup").classes("text-xl font-bold text-slate-800")
                        ui.label("Manage server identification, outgoing transport, and alert routing.").classes("text-xs text-slate-500")

                with ui.row().classes("items-center gap-2"):
                    def test_mail_action():
                        test_btn.props("loading")
                        success, msg = EmailNotifier.send_test_email(notif, host_name=sys_cfg.host_display_name)
                        test_btn.props(remove="loading")
                        ui.notify(msg, type="positive" if success else "negative", persist=True)

                    test_btn = ui.button("Send Test Email", icon="send", on_click=test_mail_action).props("dense flat color=secondary text-xs")

                    def save_server_and_mail():
                        clean_from = (smtp_state["from_addr"] or notif.from_address or "").strip()
                        if not clean_from:
                            clean_from = "email@example.com"

                        notif.from_address = clean_from
                        smtp_state["from_addr"] = clean_from

                        # 1. Update master_config.json notifications section
                        notif.smtp_server = smtp_state["server"].strip()
                        notif.smtp_port = int(smtp_state["port"])
                        notif.use_tls = (smtp_state["security"] == "TLS")
                        notif.use_auth = (smtp_state["auth_mode"] == "Password")
                        notif.smtp_username = smtp_state["user"].strip()
                        notif.smtp_password = smtp_state["password"] if smtp_state["auth_mode"] == "Password" else ""
                        config_mgr.save()
                        chassis_engine.save_config()

                        # 2. Update persistent /config/user/mail_config.json
                        oauth_block = {}
                        if smtp_state["auth_mode"] == "OAuth 2.0":
                            oauth_block = {
                                "client_id": smtp_state["client_id"].strip(),
                                "client_secret": smtp_state["client_secret"].strip(),
                                "refresh_token": smtp_state["refresh_token"].strip(),
                            }

                        mail_payload = {
                            "id": 1,
                            "outgoingserver": smtp_state["server"].strip(),
                            "port": int(smtp_state["port"]),
                            "security": smtp_state["security"],
                            "smtp": smtp_state["auth_mode"] == "Password",
                            "user": smtp_state["user"].strip(),
                            "pass": smtp_state["password"] if smtp_state["auth_mode"] == "Password" else "",
                            "fromemail": clean_from,
                            "fromname": smtp_state["from_name"].strip() or f"MultiReport [{sys_cfg.host_display_name}]",
                            "source": "MultiReport Studio (/config/user/mail_config.json)",
                            "oauth": oauth_block,
                        }
                        EmailNotifier.save_mail_config(mail_payload)

                        # 3. Update active UI state reactively
                        smtp_state["source"] = "MultiReport Studio (/config/user/mail_config.json)"
                        render_smtp_header.refresh()
                        ui.notify(f"Server identity and email delivery configuration saved (From: {clean_from})!", type="positive")

                    ui.button("Save Page", icon="save", on_click=save_server_and_mail).props("dense color=primary text-xs")

        # 1. Identity
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("1. Server Identity & Location").classes("font-bold text-base text-slate-800 mb-2")
            with ui.row().classes("w-full gap-4 items-center flex-wrap"):
                ui.input(label="Server Display Name (Hostname)", value=sys_cfg.host_display_name).bind_value(
                    sys_cfg, "host_display_name"
                ).classes("w-72").props("dense outlined")
                ui.input(label="Physical Rack Location (Optional)", placeholder="e.g. Rack 01 (U14-U17)", value=chassis_engine.config.rack_location).bind_value(
                    chassis_engine.config, "rack_location"
                ).classes("w-72").props("dense outlined")

        # 2. SMTP & Transport
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            smtp_header_container = ui.row().classes("justify-between items-center w-full mb-3 pb-2 border-b flex-wrap gap-2")

            @ui.refreshable
            def render_smtp_header():
                smtp_header_container.clear()
                with smtp_header_container:
                    with ui.column().classes("gap-0"):
                        ui.label("2. Outgoing Mail Transport (SMTP & Credentials)").classes("font-bold text-base text-slate-800")
                        ui.label(f"Current Source: {smtp_state['source']}").classes("text-xs text-blue-700 font-mono")

                    async def run_mail_import():
                        import_btn.props("loading")
                        success, msg, data = EmailNotifier.auto_discover_truenas_mail()
                        import_btn.props(remove="loading")
                        if success:
                            smtp_state["server"] = data.get("outgoingserver", "")
                            smtp_state["port"] = int(data.get("port", 587))
                            smtp_state["security"] = data.get("security", "TLS")
                            smtp_state["user"] = data.get("user", "")
                            smtp_state["password"] = data.get("pass", "")

                            imported_from = (data.get("fromemail") or "").strip()
                            if imported_from and imported_from != "email@example.com":
                                smtp_state["from_addr"] = imported_from
                                notif.from_address = imported_from

                            smtp_state["from_name"] = data.get("fromname", f"MultiReport [{sys_cfg.host_display_name}]")
                            smtp_state["source"] = data.get("source", "TrueNAS middlewared (Auto-Imported)")

                            oa = data.get("oauth", {})
                            if oa.get("client_id") and oa.get("refresh_token"):
                                smtp_state["auth_mode"] = "OAuth 2.0"
                                smtp_state["client_id"] = oa.get("client_id", "")
                                smtp_state["client_secret"] = oa.get("client_secret", "")
                                smtp_state["refresh_token"] = oa.get("refresh_token", "")
                            else:
                                smtp_state["auth_mode"] = "Password"

                            notif.smtp_server = smtp_state["server"]
                            notif.smtp_port = smtp_state["port"]
                            config_mgr.save()

                            render_smtp_header.refresh()
                            render_auth_form.refresh()
                            ui.notify(msg, type="positive", persist=True)
                        else:
                            ui.notify(msg, type="warning")

                    import_btn = ui.button(
                        "Auto-Import Mail Settings",
                        icon="sync",
                        on_click=run_mail_import
                    ).props("dense flat color=indigo text-xs").tooltip(
                        "Auto-imports active mail settings from TrueNAS middlewared socket or existing /config/user/mail_config.json"
                    )

            render_smtp_header()

            with ui.row().classes("w-full gap-4 flex-wrap items-center"):
                ui.input(label="Outgoing SMTP Server", placeholder="e.g. smtp.gmail.com", value=smtp_state["server"]).bind_value(
                    smtp_state, "server"
                ).classes("flex-1 min-w-[240px]").props("dense outlined")
                ui.number(label="Port", value=smtp_state["port"], min=1, max=65535).bind_value(smtp_state, "port").classes("w-28").props("dense outlined")
                ui.select(options=["TLS", "SSL", "Plain"], value=smtp_state["security"], label="Security").bind_value(
                    smtp_state, "security"
                ).classes("w-32").props("dense outlined")

            ui.separator().classes("my-2")
            with ui.row().classes("items-center gap-4"):
                ui.label("Authentication Method:").classes("text-xs font-bold text-slate-700")
                auth_radio = ui.radio(["Password", "OAuth 2.0"], value=smtp_state["auth_mode"]).props("inline dense")
                auth_radio.on_value_change(lambda e: (smtp_state.update(auth_mode=e.value), render_auth_form.refresh()))

            auth_form_container = ui.column().classes("w-full")

            @ui.refreshable
            def render_auth_form():
                auth_form_container.clear()
                with auth_form_container:
                    if smtp_state["auth_mode"] == "Password":
                        with ui.row().classes("w-full gap-4 flex-wrap items-center mt-2"):
                            ui.input(label="SMTP Username / Login Email", value=smtp_state["user"]).bind_value(
                                smtp_state, "user"
                            ).classes("flex-1 min-w-[240px]").props("dense outlined")
                            ui.input(label="SMTP Password (or 16-char App Password)", value=smtp_state["password"], password=True, password_toggle_button=True).bind_value(
                                smtp_state, "password"
                            ).classes("flex-1 min-w-[240px]").props("dense outlined")
                        ui.label("For Gmail with 2-Step Verification, generate an App Password at myaccount.google.com/apppasswords").classes("text-[11px] text-slate-500 italic mt-1")
                    else:
                        with ui.card().classes("w-full p-3 bg-blue-50 border border-blue-200 rounded gap-2 mt-2"):
                            with ui.row().classes("items-center gap-2 text-blue-900 font-bold text-xs"):
                                ui.icon("vpn_key", size="1.2rem")
                                ui.label("OAuth 2.0 Credentials (XOAUTH2)")
                            ui.input(label="Authenticated Email Address", value=smtp_state["user"]).bind_value(smtp_state, "user").classes("w-full").props("dense outlined")
                            with ui.row().classes("w-full gap-4"):
                                ui.input(label="OAuth Client ID", value=smtp_state["client_id"]).bind_value(smtp_state, "client_id").classes("flex-1").props("dense outlined text-xs")
                                ui.input(label="OAuth Client Secret", value=smtp_state["client_secret"], password=True, password_toggle_button=True).bind_value(smtp_state, "client_secret").classes("flex-1").props("dense outlined text-xs")
                            ui.input(label="OAuth Refresh Token", value=smtp_state["refresh_token"], password=True, password_toggle_button=True).bind_value(smtp_state, "refresh_token").classes("w-full").props("dense outlined text-xs")

            render_auth_form()

        # 3. Routing & Recipients
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-3 pb-2 border-b"):
                ui.label("3. Notification Routing & Recipients").classes("font-bold text-base text-slate-800")
                ui.switch("Enable Email Delivery", value=notif.email_enabled).bind_value(notif, "email_enabled").props("dense color=primary")

            with ui.row().classes("w-full gap-4 flex-wrap"):
                ui.input(
                    label="Primary Recipient Email(s) (Comma-separated)",
                    value=", ".join(notif.to_addresses) if notif.to_addresses else ""
                ).classes("flex-1 min-w-[260px]").props("dense outlined").on_value_change(
                    lambda e: setattr(notif, "to_addresses", [x.strip() for x in e.value.split(",") if x.strip()])
                )

                ui.input(
                    label="Alert / Warning Recipient Email",
                    value=notif.alert_email
                ).bind_value(notif, "alert_email").classes("flex-1 min-w-[240px]").props("dense outlined")

                # Synchronize From Address input simultaneously across smtp_state and notif
                def on_from_address_changed(val: str):
                    clean_val = (val or "").strip()
                    smtp_state["from_addr"] = clean_val
                    notif.from_address = clean_val

                ui.input(
                    label="From Address",
                    value=smtp_state["from_addr"] or notif.from_address,
                    on_change=lambda e: on_from_address_changed(e.value)
                ).classes("flex-1 min-w-[240px]").props("dense outlined")

                ui.input(
                    label="Sender Display Name (From Name)",
                    value=smtp_state["from_name"]
                ).bind_value(smtp_state, "from_name").classes("flex-1 min-w-[240px]").props("dense outlined")

        # 4. Alarms & Filters
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("4. Notification Triggers & Filter Conditions").classes("font-bold text-base text-slate-800 mb-2")
            with ui.row().classes("w-full gap-6 flex-wrap"):
                ui.checkbox("Send on Warning Temp").bind_value(notif, "alert_on_warning_temp").props("dense")
                ui.checkbox("Send on Warning Error").bind_value(notif, "alert_on_warning_error").props("dense")
                ui.checkbox("Send on Critical Error").bind_value(notif, "alert_on_critical_error").props("dense")
                ui.checkbox("Email on Long SMART Self-Test Failure").bind_value(
                    notif, "email_on_long_test_failure"
                ).props("dense").tooltip(
                    "Send confirmed long self-test failures independently of scheduled report email."
                )
                ui.checkbox("Send on Alarm Only (Suppress Healthy Routine Emails)").bind_value(notif, "email_on_alarm_only").props("dense")

        # 5. Subject Lines
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("5. Dynamic Email Subject Line Templates").classes("font-bold text-base text-slate-800 mb-1")
            ui.label("Use '{hostname}' to automatically substitute your server's display name.").classes("text-xs text-slate-500 mb-2")
            with ui.column().classes("w-full gap-2"):
                ui.input("Critical Subject Line", value=notif.subject_critical).bind_value(notif, "subject_critical").classes("w-full").props("dense outlined text-xs")
                ui.input("Warning Subject Line", value=notif.subject_warning).bind_value(notif, "subject_warning").classes("w-full").props("dense outlined text-xs")
                ui.input("Normal Subject Line", value=notif.subject_normal).bind_value(notif, "subject_normal").classes("w-full").props("dense outlined text-xs")


def render_quickstart_wizard(config_mgr: ConfigManager, chassis_engine: ChassisEngine, active_nav, render_sidebar, render_canvas):
    """Streamlined initial setup focusing purely on Identity, Email, and Schedules."""
    config = config_mgr.config
    sys_cfg = config.system
    notif = config.notifications
    host_name = sys_cfg.host_display_name or socket.gethostname()

    with ui.card().classes("w-full p-6 bg-white border border-slate-300 shadow-sm gap-4"):
        with ui.row().classes("items-center gap-3 border-b pb-3 w-full"):
            ui.icon("rocket_launch", size="2rem").classes("text-blue-600")
            with ui.column().classes("gap-0"):
                ui.label("Quick-Start Storage Setup Wizard").classes("text-lg font-bold text-slate-800")
                ui.label("Configure essential server settings and automated delivery in 60 seconds.").classes("text-xs text-slate-500")

        ui.label("1. Server Identity").classes("font-bold text-sm text-slate-700")
        with ui.row().classes("w-full gap-4"):
            ui.input("Server Display Name", value=sys_cfg.host_display_name).bind_value(sys_cfg, "host_display_name").classes("flex-1").props("dense outlined")
            ui.input("Rack Location", placeholder="e.g. Rack 01 (U14-U17)", value=chassis_engine.config.rack_location).bind_value(chassis_engine.config, "rack_location").classes("flex-1").props("dense outlined")

        ui.label("2. Email Delivery Recipient").classes("font-bold text-sm text-slate-700 mt-2")
        with ui.row().classes("w-full gap-4 items-center"):
            ui.input("Primary Recipient Email", value=notif.to_addresses[0] if notif.to_addresses else "").classes("flex-1").props("dense outlined").on_value_change(
                lambda e: setattr(notif, "to_addresses", [e.value.strip()] if e.value else [])
            )

            def quick_mail_import():
                success, msg, data = EmailNotifier.auto_discover_truenas_mail()
                if success:
                    imported_from = (data.get("fromemail") or "").strip()
                    if imported_from and imported_from != "email@example.com":
                        notif.from_address = imported_from
                    notif.smtp_server = data.get("outgoingserver", notif.smtp_server)
                    notif.smtp_port = int(data.get("port", notif.smtp_port))
                    config_mgr.save()
                    ui.notify(msg, type="positive", persist=True)
                else:
                    ui.notify(msg, type="warning")

            ui.button(
                "Auto-Import Mail Settings",
                icon="sync",
                on_click=quick_mail_import
            ).props("dense flat color=indigo text-xs").tooltip(
                "Auto-imports active mail settings from TrueNAS middlewared socket or existing /config/user/mail_config.json"
            )

        ui.label("3. Routine Report Schedule").classes("font-bold text-sm text-slate-700 mt-2")
        with ui.row().classes("w-full gap-4 items-center"):
            ui.select(["Daily", "Weekly", "Disabled"], value=sys_cfg.schedule_mode, label="Report Frequency").bind_value(sys_cfg, "schedule_mode").classes("w-44").props("dense outlined")
            ui.input("Delivery Time (24h HH:MM)", value=sys_cfg.schedule_time).bind_value(sys_cfg, "schedule_time").classes("w-44").props("dense outlined")
            ui.switch("Auto-Send Email on Schedule", value=sys_cfg.schedule_auto_email).bind_value(sys_cfg, "schedule_auto_email").props("dense color=blue")

        ui.label("Automatic SMART testing is configured separately under S.M.A.R.T. & MultiReport.").classes(
            "text-xs text-slate-500"
        )
        with ui.row().classes("justify-end w-full gap-3 mt-4 border-t pt-3"):
            def apply_quickstart():
                config_mgr.save()
                chassis_engine.save_config()
                ui.notify("Quick-Start saved! Navigating to Chassis & Bay Layout...", type="positive")
                active_nav["section"] = "chassis"
                app.storage.user["config_section"] = "chassis"
                render_sidebar.refresh()
                render_canvas.refresh()

            ui.button("Save & Proceed to Chassis Layout", icon="arrow_forward", on_click=apply_quickstart).props("color=primary")
