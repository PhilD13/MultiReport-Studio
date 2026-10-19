def render_server_setup(config_mgr: ConfigManager, chassis_engine: ChassisEngine):
    """Consolidated master view for Server Identity, Outgoing SMTP, OAuth 2.0, and Alarms."""
    config = config_mgr.config
    sys_cfg = config.system
    notif = config.notifications

    creds = EmailNotifier.get_smtp_credentials(notif)
    oauth_data = creds.get("oauth", {})

    has_oauth_init = bool(oauth_data.get("client_id") and oauth_data.get("refresh_token"))

    smtp_state = {
        "server": creds.get("server", ""),
        "port": creds.get("port", 587),
        "security": creds.get("security", "TLS"),
        "user": creds.get("user", ""),
        "password": creds.get("password", ""),
        "from_addr": creds.get("from_addr", notif.from_address),
        "from_name": creds.get("from_name", "TrueNAS Storage Monitor"),
        "auth_mode": "OAuth 2.0" if has_oauth_init else "Password",
        "client_id": oauth_data.get("client_id", ""),
        "client_secret": oauth_data.get("client_secret", ""),
        "refresh_token": oauth_data.get("refresh_token", ""),
    }

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar Card with prominent Test Email Button
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("dns", size="1.8rem").classes("text-slate-800")
                    with ui.column().classes("gap-0"):
                        ui.label("Server & Email Delivery Setup").classes("text-xl font-bold text-slate-800")
                        ui.label("Manage server identification, TrueNAS mail integration, and routing.").classes(
                            "text-xs text-slate-500"
                        )

                with ui.row().classes("items-center gap-2"):

                    def test_mail_action():
                        test_btn.props("loading")
                        success, msg = EmailNotifier.send_test_email(notif)
                        test_btn.props(remove="loading")
                        ui.notify(msg, type="positive" if success else "negative")

                    test_btn = ui.button(
                        "Send Test Email",
                        icon="send",
                        on_click=test_mail_action,
                    ).props("dense flat color=secondary text-xs")

                    def save_server_and_mail():
                        config_mgr.save()
                        chassis_engine.save_config()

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
                            "fromemail": smtp_state["from_addr"].strip(),
                            "fromname": smtp_state["from_name"].strip(),
                            "oauth": oauth_block,
                        }
                        EmailNotifier.save_mail_config(mail_payload)
                        ui.notify("Server identity and email delivery configuration saved!", type="positive")

                    ui.button("Save Page", icon="save", on_click=save_server_and_mail).props(
                        "dense color=primary text-xs"
                    )

        # 1. Server Identity & Physical Location
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("1. Server Identity & Location").classes("font-bold text-base text-slate-800 mb-2")

            with ui.row().classes("w-full gap-4 items-center flex-wrap"):
                ui.input(
                    label="Server Display Name (Hostname)",
                    value=sys_cfg.host_display_name,
                ).bind_value(sys_cfg, "host_display_name").classes("w-72").props("dense outlined")

                ui.input(
                    label="Physical Rack Location (Optional)",
                    placeholder="e.g. Rack 01 (U14-U17)",
                    value=chassis_engine.config.rack_location,
                ).bind_value(chassis_engine.config, "rack_location").classes("w-72").props("dense outlined")

        # 2. Outgoing SMTP Transport & OAuth 2.0
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-3 pb-2 border-b flex-wrap gap-2"):
                with ui.column().classes("gap-0"):
                    ui.label("2. Outgoing Mail Transport (SMTP & Credentials)").classes(
                        "font-bold text-base text-slate-800"
                    )
                    ui.label(f"Current Source: {creds['source']}").classes("text-xs text-blue-700 font-mono")

                async def run_truenas_import():
                    import_btn.props("loading")
                    success, msg, data = EmailNotifier.auto_discover_truenas_mail()
                    import_btn.props(remove="loading")
                    if success:
                        smtp_state["server"] = data.get("outgoingserver", "")
                        smtp_state["port"] = int(data.get("port", 587))
                        smtp_state["security"] = data.get("security", "TLS")
                        smtp_state["user"] = data.get("user", "")
                        smtp_state["password"] = data.get("pass", "")
                        smtp_state["from_addr"] = data.get("fromemail", notif.from_address)
                        smtp_state["from_name"] = data.get("fromname", "TrueNAS Storage Monitor")

                        oa = data.get("oauth", {})
                        if oa.get("client_id") and oa.get("refresh_token"):
                            smtp_state["auth_mode"] = "OAuth 2.0"
                            smtp_state["client_id"] = oa.get("client_id", "")
                            smtp_state["client_secret"] = oa.get("client_secret", "")
                            smtp_state["refresh_token"] = oa.get("refresh_token", "")
                        else:
                            smtp_state["auth_mode"] = "Password"

                        notif.from_address = smtp_state["from_addr"]
                        config_mgr.save()
                        render_auth_form.refresh()
                        ui.notify(msg, type="positive")
                    else:
                        ui.notify(f"Auto-import: {msg}", type="warning")

                import_btn = ui.button(
                    "Auto-Import from TrueNAS",
                    icon="sync",
                    on_click=run_truenas_import,
                ).props("dense flat color=indigo text-xs")

            # Server & Port inputs
            with ui.row().classes("w-full gap-4 flex-wrap items-center"):
                ui.input(
                    label="Outgoing SMTP Server",
                    placeholder="e.g. smtp.gmail.com",
                    value=smtp_state["server"],
                ).bind_value(smtp_state, "server").classes("flex-1 min-w-[240px]").props("dense outlined")

                ui.number(
                    label="Port",
                    value=smtp_state["port"],
                    min=1,
                    max=65535,
                ).bind_value(smtp_state, "port").classes("w-28").props("dense outlined")

                ui.select(
                    options=["TLS", "SSL", "Plain"],
                    value=smtp_state["security"],
                    label="Security",
                ).bind_value(smtp_state, "security").classes("w-32").props("dense outlined")

            # Authentication Mode Toggle
            ui.separator().classes("my-2")
            with ui.row().classes("items-center gap-4"):
                ui.label("Authentication Method:").classes("text-xs font-bold text-slate-700")
                auth_radio = ui.radio(
                    ["Password", "OAuth 2.0"],
                    value=smtp_state["auth_mode"],
                ).props("inline dense")

                def on_auth_change(val):
                    smtp_state["auth_mode"] = val
                    render_auth_form.refresh()

                auth_radio.on_value_change(lambda e: on_auth_change(e.value))

            auth_form_container = ui.column().classes("w-full")

            @ui.refreshable
            def render_auth_form():
                auth_form_container.clear()
                with auth_form_container:
                    if smtp_state["auth_mode"] == "Password":
                        with ui.row().classes("w-full gap-4 flex-wrap items-center mt-2"):
                            ui.input(
                                label="SMTP Username / Login Email",
                                value=smtp_state["user"],
                            ).bind_value(smtp_state, "user").classes("flex-1 min-w-[240px]").props("dense outlined")

                            ui.input(
                                label="SMTP Password (or 16-char App Password)",
                                value=smtp_state["password"],
                                password=True,
                                password_toggle_button=True,
                            ).bind_value(smtp_state, "password").classes("flex-1 min-w-[240px]").props("dense outlined")

                        ui.label(
                            "For Gmail with 2-Step Verification, generate a 16-character App Password at myaccount.google.com/apppasswords"
                        ).classes("text-[11px] text-slate-500 italic mt-1")

                    else:
                        with ui.card().classes("w-full p-3 bg-blue-50 border border-blue-200 rounded gap-2 mt-2"):
                            with ui.row().classes("items-center gap-2 text-blue-900 font-bold text-xs"):
                                ui.icon("vpn_key", size="1.2rem")
                                ui.label("OAuth 2.0 Credentials (XOAUTH2)")

                            ui.input(
                                label="Authenticated Email Address",
                                placeholder="user@gmail.com",
                                value=smtp_state["user"],
                            ).bind_value(smtp_state, "user").classes("w-full").props("dense outlined")

                            with ui.row().classes("w-full gap-4"):
                                ui.input(
                                    label="OAuth Client ID",
                                    value=smtp_state["client_id"],
                                ).bind_value(smtp_state, "client_id").classes("flex-1").props("dense outlined text-xs")

                                ui.input(
                                    label="OAuth Client Secret",
                                    value=smtp_state["client_secret"],
                                    password=True,
                                    password_toggle_button=True,
                                ).bind_value(smtp_state, "client_secret").classes("flex-1").props("dense outlined text-xs")

                            ui.input(
                                label="OAuth Refresh Token",
                                value=smtp_state["refresh_token"],
                                password=True,
                                password_toggle_button=True,
                            ).bind_value(smtp_state, "refresh_token").classes("w-full").props("dense outlined text-xs")

                            ui.label(
                                "Auto-Import from TrueNAS will populate these automatically if configured in TrueNAS Web GUI."
                            ).classes("text-[11px] text-blue-800 italic")

            render_auth_form()

        # 3. Notification Routing & Recipients
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-3 pb-2 border-b"):
                ui.label("3. Notification Routing & Recipients").classes("font-bold text-base text-slate-800")
                ui.switch("Enable Email Delivery", value=notif.email_enabled).bind_value(
                    notif, "email_enabled"
                ).props("dense color=primary")

            with ui.row().classes("w-full gap-4 flex-wrap"):
                ui.input(
                    label="Primary Recipient Email(s) (Comma-separated)",
                    placeholder="admin@mydomain.com, ops@mydomain.com",
                    value=", ".join(notif.to_addresses) if notif.to_addresses else "",
                ).classes("flex-1 min-w-[260px]").props("dense outlined").on_value_change(
                    lambda e: setattr(
                        notif,
                        "to_addresses",
                        [x.strip() for x in e.value.split(",") if x.strip()],
                    )
                )

                ui.input(
                    label="Alert / Warning Recipient Email",
                    value=notif.alert_email,
                ).bind_value(notif, "alert_email").classes("flex-1 min-w-[240px]").props("dense outlined")

                ui.input(
                    label="From Address",
                    value=notif.from_address,
                ).bind_value(notif, "from_address").classes("flex-1 min-w-[240px]").props("dense outlined")

        # 4. Trigger Conditions & Alarms
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("4. Notification Triggers & Filter Conditions").classes(
                "font-bold text-base text-slate-800 mb-2"
            )

            with ui.row().classes("w-full gap-6 flex-wrap"):
                ui.checkbox("Send on Warning Temp").bind_value(notif, "alert_on_warning_temp").props("dense")
                ui.checkbox("Send on Warning Error").bind_value(notif, "alert_on_warning_error").props("dense")
                ui.checkbox("Send on Critical Error").bind_value(notif, "alert_on_critical_error").props("dense")
                ui.checkbox("Send on Alarm Only (Suppress Healthy Routine Emails)").bind_value(
                    notif, "email_on_alarm_only"
                ).props("dense")

        # 5. Dynamic Email Subject Lines
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("5. Dynamic Email Subject Line Templates").classes("font-bold text-base text-slate-800 mb-1")
            ui.label("Use '{hostname}' to automatically substitute your server's display name.").classes(
                "text-xs text-slate-500 mb-2"
            )

            with ui.column().classes("w-full gap-2"):
                ui.input(
                    "Critical Subject Line",
                    value=notif.subject_critical,
                ).bind_value(notif, "subject_critical").classes("w-full").props("dense outlined text-xs")

                ui.input(
                    "Warning Subject Line",
                    value=notif.subject_warning,
                ).bind_value(notif, "subject_warning").classes("w-full").props("dense outlined text-xs")

                ui.input(
                    "Normal Subject Line",
                    value=notif.subject_normal,
                ).bind_value(notif, "subject_normal").classes("w-full").props("dense outlined text-xs")
