"""
src/ui/views/config_scheduler.py
Automated S.M.A.R.T. self-test planner, 14-day rotation forecast,
and Multi-Report execution scheduler with boot catch-up controls.
"""

import logging
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Optional
from nicegui import ui

from src.config.manager import ConfigManager
from src.core.cache import StateCacheManager
from src.process.scheduler import AutomatedScheduler
from src.utils.notifications import EmailNotifier
from src.hal.base import StorageHardwareBackend
from src.core.selftest import SelfTestCoordinator, SelfTestConfig, DailyTestPlan
from src.core.selftest.preview import build_preview
from src.core.selftest.queue import QueueSettings
from src.core.selftest.tracker import TestHistoryTracker

logger = logging.getLogger("multireport.ui.scheduler")

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _render_queue_preview(hal: StorageHardwareBackend, selftest_config: SelfTestConfig) -> None:
    columns = [
        {"name": key, "label": label, "field": key, "align": "left"}
        for key, label in (
            ("serial", "Serial"), ("device", "Device"), ("pool", "Pool / Array"),
            ("group", "Vdev / Controller"), ("last_passed", "Last Passed Long Test"),
            ("status", "What the queue would do"),
        )
    ]
    with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
        with ui.row().classes("justify-between items-center w-full"):
            with ui.column():
                ui.label("New Long-Test Queue (Preview Only)").classes("font-bold text-base text-slate-800")
                ui.label(
                    "Shows what the new queue would do right now. It does not start or stop any test; "
                    "the current scheduler above is still in control. Dates from drive logs are estimates "
                    "based on power-on hours."
                ).classes("text-xs text-slate-500")
            button = ui.button("Run Preview", icon="visibility").props("dense color=primary")
        results = ui.column().classes("w-full")

        async def run_preview():
            button.props("loading")
            try:
                disks = await hal.get_disks()
                StateCacheManager.apply_drive_schedule_metadata(disks)
                preview = await build_preview(
                    hal,
                    disks,
                    TestHistoryTracker().data.get("drives", {}),
                    QueueSettings(allowed_days=set(selftest_config.long_days_of_week)),
                )
                results.clear()
                with results:
                    for notice in preview.notices:
                        ui.label(notice).classes("text-xs text-amber-700")
                    ui.table(
                        columns=columns,
                        rows=[asdict(row) for row in preview.rows],
                        row_key="serial",
                    ).classes("w-full").props("dense flat wrap-cells")
            except Exception as exc:
                logger.exception("Queue preview failed.")
                ui.notify(f"Preview failed: {exc}", type="negative")
            finally:
                button.props(remove="loading")

        button.on_click(run_preview)


def render_scheduler_view(config_mgr: ConfigManager, scheduler: AutomatedScheduler, hal: StorageHardwareBackend):
    config = config_mgr.config
    sys_cfg = config.system
    st_cfg = config.smart_selftest
    notif = config.notifications

    selftest_config = SelfTestConfig.from_model(st_cfg)
    coordinator = SelfTestCoordinator(hal, selftest_config)

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("schedule", size="1.8rem").classes("text-slate-800")
                    ui.label("Automated Scheduler & S.M.A.R.T. Orchestration").classes("text-xl font-bold text-slate-800")

                with ui.row().classes("items-center gap-2"):

                    def test_mail_action():
                        test_email_btn.props("loading")
                        success, msg = EmailNotifier.send_test_email(notif)
                        test_email_btn.props(remove="loading")
                        ui.notify(msg, type="positive" if success else "negative", persist=True)

                    test_email_btn = ui.button(
                        "Send Test Email",
                        icon="send",
                        on_click=test_mail_action,
                    ).props("dense flat color=secondary text-xs")

                    ui.button(
                        "Save Configuration",
                        icon="save",
                        on_click=lambda: (
                            config_mgr.save(),
                            ui.notify("Scheduler & S.M.A.R.T. configuration saved.", type="positive"),
                        ),
                    ).props("dense color=primary text-xs")

        # =========================================================
        # SECTION 1: TODAY'S S.M.A.R.T. PLAN & EXECUTION
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-2"):
                with ui.column():
                    ui.label("Today's S.M.A.R.T. Self-Test Plan").classes("font-bold text-base text-slate-800")
                    ui.label("Intelligent plan generated by the native coordinator with automatic de-duplication").classes(
                        "text-xs text-slate-500"
                    )

                with ui.row().classes("gap-2 items-center"):
                    btn_run_plan = ui.button("Execute Plan Natively", icon="play_arrow").props("dense color=primary")
                    btn_refresh_plan = ui.button(icon="refresh").props("dense flat")

            plan_container = ui.column().classes("w-full")
            current_plan: dict[str, Optional[DailyTestPlan]] = {"data": None}

            @ui.refreshable
            async def render_plan():
                disks = await hal.get_disks()
                pools = await hal.get_zpools()
                StateCacheManager.apply_drive_schedule_metadata(disks)
                if any(
                    disk.drive_type not in ("RAM", "VIRTUAL")
                    and (
                        disk.smart_long_duration_min is None
                        or disk.smart_duration_source in ("", "unknown")
                        or (
                            (
                                disk.drive_type.upper() == "NVME"
                                or disk.interface_type.upper() in ("SAS", "SCSI", "NVME")
                            )
                            and disk.smart_short_duration_min is None
                        )
                    )
                    for disk in disks
                ):
                    await coordinator.refresh_drive_duration_metadata(disks)
                scrub_schedules, scrub_schedule_status = await hal.get_scrub_schedules(pools=pools)
                coordinator.assign_long_test_days(
                    disks,
                    pools,
                    scrub_schedules=scrub_schedules,
                    scrub_schedule_status=scrub_schedule_status,
                )
                plan = coordinator.plan_tests(
                    disks,
                    pools,
                    scrub_schedules=scrub_schedules,
                    scrub_schedule_status=scrub_schedule_status,
                )
                current_plan["data"] = plan

                # Cleared after the awaits so overlapping refreshes cannot duplicate the content.
                plan_container.clear()
                with plan_container:
                    with ui.row().classes(
                        "w-full gap-4 items-center bg-slate-50 p-3 rounded border border-slate-200 text-xs"
                    ):
                        long_names = (
                            ", ".join(f"/dev/{d.name} ({d.serial})" for d in plan.long_test_drives)
                            or "None scheduled today"
                        )
                        with ui.column().classes("flex-1"):
                            ui.label("Long Test Target:").classes("font-bold text-slate-700")
                            ui.label(long_names).classes("font-mono text-blue-700 font-semibold")

                        short_count = len(plan.short_test_drives)
                        with ui.column().classes("w-44"):
                            ui.label("Short Test Drives:").classes("font-bold text-slate-700")
                            ui.label(f"{short_count} drives queued").classes("font-semibold text-slate-700")

                        if plan.skipped_drives:
                            with ui.column().classes("flex-1 text-slate-500"):
                                ui.label("Skipped / De-duplication:").classes("font-bold")
                                for s, reason in plan.skipped_drives.items():
                                    ui.label(f"{s}: {reason}").classes("italic")

            btn_refresh_plan.on_click(lambda: render_plan.refresh())
            ui.timer(0.2, render_plan, once=True)

            selftest_log = ui.log(max_lines=300).classes(
                "w-full h-40 bg-slate-950 text-emerald-400 font-mono text-xs p-3 rounded border border-slate-800 mt-2"
            )
            email_manual_plan = ui.checkbox("Email the report", value=True).props("dense").tooltip(
                "Send this report even when alarm-only email is enabled. Email delivery must be enabled."
            )
            ui.label("A report is saved after this manual test plan, whether or not email is selected.").classes(
                "text-xs text-slate-500"
            )

            async def execute_today_plan():
                if not current_plan["data"]:
                    ui.notify("The test plan is not ready yet. Refresh the plan and try again.", type="warning")
                    return
                btn_run_plan.props("loading")
                selftest_log.clear()
                try:
                    ui.notify("Executing S.M.A.R.T. test plan...", type="info")
                    coordinator.config.short_completion_delay_seconds = st_cfg.short_test_delay_seconds
                    succeeded, message = await scheduler.run_manual_test_plan(
                        coordinator,
                        current_plan["data"],
                        send_email=email_manual_plan.value,
                        log_callback=selftest_log.push,
                    )
                    btn_run_plan.props(remove="loading")
                    ui.notify(message, type="positive" if succeeded else "negative", persist=True)
                    render_plan.refresh()
                    render_timeline.refresh()
                except Exception as e:
                    btn_run_plan.props(remove="loading")
                    ui.notify(f"Execution error: {e}", type="negative")

            btn_run_plan.on_click(execute_today_plan)

        _render_queue_preview(hal, selftest_config)

        # =========================================================
        # SECTION 2: 14-DAY ROTATION FORECAST TIMELINE
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-3"):
                with ui.column():
                    ui.label("14-Day Visual Rotation Schedule (Forecast)").classes("font-bold text-base text-slate-800")
                    ui.label("Predictive calendar tracking long-test drive rotations and authorized test days").classes(
                        "text-xs text-slate-500"
                    )

                ui.button("Refresh Forecast", icon="update", on_click=lambda: render_timeline.refresh()).props(
                    "dense flat"
                )

            timeline_container = ui.column().classes("w-full")

            @ui.refreshable
            async def render_timeline():
                disks = await hal.get_disks()
                StateCacheManager.apply_drive_schedule_metadata(disks)
                pools = await hal.get_zpools()
                scrub_schedules, scrub_schedule_status = await hal.get_scrub_schedules(pools=pools)
                forecast = coordinator.get_forecast(
                    disks,
                    days=14,
                    pools=pools,
                    scrub_schedules=scrub_schedules,
                    scrub_schedule_status=scrub_schedule_status,
                )

                timeline_container.clear()
                with timeline_container:
                    with ui.grid().classes("w-full grid-cols-2 md:grid-cols-4 lg:grid-cols-7 gap-2"):
                        today_str = datetime.now().strftime("%Y-%m-%d")

                        for day in forecast:
                            is_today = day.date_str == today_str
                            card_border = "border-blue-500 border-2" if is_today else "border-slate-200"
                            bg_color = (
                                "bg-blue-50"
                                if is_today
                                else ("bg-slate-50" if day.long_test_drives else "bg-slate-100")
                            )

                            with ui.card().classes(f"p-2 border {card_border} {bg_color} shadow-xs text-xs"):
                                with ui.row().classes("justify-between items-center w-full"):
                                    ui.label(f"{day.day_name[:3]} {day.date_str[5:]}").classes(
                                        "font-bold text-slate-700"
                                    )
                                    if is_today:
                                        ui.badge("TODAY", color="blue-8").props("text-color=white text-xs")

                                ui.separator().classes("my-1")

                                if day.long_test_drives:
                                    for target in day.long_test_drives:
                                        ui.badge(f"Long: {target.name}", color="indigo-7").classes(
                                            "w-full text-center"
                                        ).props("text-color=white")
                                else:
                                    ui.label("Long: None").classes("text-slate-400 italic text-center w-full")

                                short_cnt = len(day.short_test_drives)
                                if short_cnt > 0:
                                    ui.label(f"Short: {short_cnt} drives").classes(
                                        "text-slate-600 font-medium text-center w-full mt-1"
                                    )
                                else:
                                    ui.label("Short: Rest Day").classes("text-slate-400 text-center w-full mt-1")

            ui.timer(0.3, render_timeline, once=True)

        # =========================================================
        # SECTION 3: S.M.A.R.T. SELF-TEST PARAMETERS
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("S.M.A.R.T. Self-Test Parameters").classes("font-bold text-base text-slate-800 mb-2")

            with ui.row().classes("w-full gap-6 items-center flex-wrap"):
                ui.select(
                    options={
                        1: "Mode 1: Daily Rotation Subset",
                        2: "Mode 2: Test All Drives",
                        3: "Mode 3: Disabled",
                    },
                    value=st_cfg.long_test_mode,
                    label="Long Test Mode",
                ).bind_value(st_cfg, "long_test_mode").classes("w-72").props("dense outlined")

                ui.number("Long Drives Per Day", value=st_cfg.long_drives_per_day, min=1, max=10).bind_value(
                    st_cfg, "long_drives_per_day"
                ).classes("w-40").props("dense outlined")

                ui.select(
                    options=["Serial", "DriveID"],
                    value=st_cfg.long_testing_order,
                    label="Sort Order",
                ).bind_value(st_cfg, "long_testing_order").classes("w-40").props("dense outlined")

                ui.number(
                    "Maximum Short-Test Wait (s)",
                    value=st_cfg.short_test_delay_seconds,
                    min=1,
                    max=86400,
                ).bind_value(st_cfg, "short_test_delay_seconds").classes("w-56").props("dense outlined").tooltip(
                    "Maximum time to wait for short tests before reporting any that remain in progress."
                )

                async def determine_short_test_wait():
                    disks = await hal.get_disks()
                    recommended_wait = await coordinator.get_suggested_short_test_wait(
                        disks,
                        persist=True,
                    )
                    estimates = {
                        disk.name: int(disk.smart_short_duration_min * 60)
                        for disk in disks
                        if disk.smart_short_duration_min is not None
                    }
                    if recommended_wait is None:
                        configured_wait = st_cfg.short_test_delay_seconds
                        fallback_wait = max(configured_wait, 180)
                        st_cfg.short_test_delay_seconds = fallback_wait
                        fallback_action = "raised to" if fallback_wait > configured_wait else "left at"
                        unreported_devices = ", ".join(
                            f"/dev/{disk.name} ({disk.interface_type})"
                            for disk in disks
                            if disk.drive_type not in ("RAM", "VIRTUAL")
                        )
                        unreported_text = (
                            f" Devices without estimates: {unreported_devices}."
                            if unreported_devices else ""
                        )
                        ui.notify(
                            "No drive reported or had a protocol-default short-test duration. "
                            f"The configured wait was {fallback_action} {fallback_wait}s as a fallback, "
                            "not a drive-derived estimate. See the app log for query errors."
                            f"{unreported_text}",
                            type="warning",
                        )
                        return

                    st_cfg.short_test_delay_seconds = recommended_wait
                    known = ", ".join(
                        f"/dev/{disk.name}: {disk.smart_short_duration_min:g}m "
                        f"({disk.smart_short_duration_source})"
                        for disk in sorted(disks, key=lambda item: item.name)
                        if disk.smart_short_duration_min is not None
                    )
                    unreported = sorted(
                        disk.name for disk in disks
                        if disk.drive_type not in ("RAM", "VIRTUAL")
                        and disk.name not in estimates
                    )
                    unreported_text = (
                        f" No estimate reported by: {', '.join('/dev/' + name for name in unreported)}."
                        if unreported else ""
                    )
                    ui.notify(
                        f"Suggested maximum wait set to {recommended_wait}s using drive estimates, "
                        "a safety margin, and confirmed runtime history where available. "
                        f"Reported: {known}.{unreported_text}",
                        type="positive",
                        persist=True,
                    )

                ui.button(
                    "Determine Short-Test Wait",
                    icon="timer",
                    on_click=determine_short_test_wait,
                ).props("dense outline color=primary")

            def set_test_day(field: str, day: int, enabled: bool):
                days = getattr(selftest_config, field)
                if field == "short_days_of_week" and not enabled and days == [day]:
                    ui.notify("At least one short-test day must remain selected.", type="warning")
                    return False
                days[:] = sorted(set(days) | {day} if enabled else set(days) - {day})
                setattr(st_cfg, field, ",".join(map(str, days)))
                render_plan.refresh()
                render_timeline.refresh()
                return True

            ui.separator().classes("my-3")
            for field, title in (("long_days_of_week", "Long Test Days"), ("short_days_of_week", "Short Test Days")):
                with ui.row().classes("items-center gap-3"):
                    ui.label(title).classes("text-xs font-semibold text-slate-500 w-28")
                    for day, name in enumerate(WEEKDAYS, start=1):
                        checkbox = ui.checkbox(
                            name,
                            value=day in getattr(selftest_config, field),
                        ).props("dense")
                        def update_day(event, field=field, day=day, checkbox=checkbox):
                            if not set_test_day(field, day, event.value):
                                checkbox.value = True
                        checkbox.on_value_change(update_day)
            ui.label(
                "Automatic short and long tests run on the selected days, independent of email report days. "
                "A storage report is saved after each automatic or manual test plan."
            ).classes("text-xs text-slate-500 mt-1")

            def confirm_automatic_tests():
                with ui.dialog() as dialog, ui.card().classes("p-5 gap-3"):
                    ui.label("Enable automatic testing?").classes("text-lg font-bold")
                    ui.label(
                        "SMART tests may start on the selected test days at the scheduled time. "
                        "Report email days do not restrict testing."
                    )

                    def confirm():
                        sys_cfg.automatic_tests_enabled = True
                        if not config_mgr.save():
                            sys_cfg.automatic_tests_enabled = False
                            ui.notify("Could not save automatic testing approval.", type="negative", persist=True)
                            return
                        dialog.close()
                        render_automatic_test_approval.refresh()

                    with ui.row().classes("w-full justify-end"):
                        ui.button("Cancel", on_click=dialog.close).props("flat")
                        ui.button("Enable Testing", on_click=confirm).props("color=primary")
                dialog.open()

            @ui.refreshable
            def render_automatic_test_approval():
                if not sys_cfg.automatic_tests_enabled:
                    ui.label(
                        "Automatic testing remains off because the previous schedule was disabled. "
                        "Review the test days and confirm before enabling it."
                    ).classes("text-xs text-amber-700")
                    ui.button(
                        "Enable Automatic Testing", on_click=confirm_automatic_tests,
                    ).props("dense outline color=primary")

            render_automatic_test_approval()

            def save_short_pause(until):
                previous = st_cfg.short_test_paused_until
                st_cfg.short_test_paused_until = until
                if not config_mgr.save():
                    st_cfg.short_test_paused_until = previous
                    ui.notify("Could not save the short-test pause.", type="negative", persist=True)
                    return
                render_short_pause.refresh()
                ui.notify(
                    "Short-test pause saved." if until else "Automatic short tests resumed.",
                    type="positive",
                )

            def pause_short_tests():
                value = pause_days.value
                try:
                    days = int(value)
                    if days != value or not 1 <= days <= 30:
                        raise ValueError
                except (TypeError, ValueError, OverflowError):
                    ui.notify("Choose a whole number of days from 1 to 30.", type="warning")
                    return
                save_short_pause(datetime.now().astimezone() + timedelta(days=days))

            with ui.row().classes("items-center gap-3 flex-wrap"):
                pause_days = ui.number(
                    "Pause short tests (days)", value=7, min=1, max=30, precision=0,
                ).classes("w-48").props("dense outlined")
                ui.button("Pause Short Tests", on_click=pause_short_tests).props("dense outline color=primary")
                ui.button(
                    "Resume Short Tests", on_click=lambda: save_short_pause(None),
                ).props("dense flat color=primary")

            @ui.refreshable
            def render_short_pause():
                until = st_cfg.short_test_paused_until
                if until and datetime.now().astimezone() < until.astimezone():
                    ui.label(
                        f"Automatic short tests are paused until {until.astimezone():%Y-%m-%d %H:%M %Z}; "
                        "manual plans are not paused."
                    ).classes("text-xs text-amber-700")
                else:
                    ui.label("Short-test pauses resume automatically after at most 30 days.").classes(
                        "text-xs text-slate-500"
                    )

            render_short_pause()
            ui.timer(60.0, render_short_pause.refresh)

        # =========================================================
        # SECTION 4: MULTI-REPORT AUTOMATED SCHEDULE ENGINE
        # =========================================================
        with ui.card().classes("w-full p-4 bg-blue-50 border border-blue-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-2"):
                with ui.column().classes("gap-0"):
                    ui.label("Automated Multi-Report Schedule Engine").classes("font-bold text-blue-900 text-base")
                    countdown_label = ui.label(f"Next Run: {scheduler.get_next_run_display()}").classes(
                        "text-sm text-blue-700"
                    )
                    today_tag = f"Report completed today ({scheduler.last_run_file})" if scheduler.last_run_date == datetime.now().strftime("%Y-%m-%d") else "Pending for scheduled window"
                    last_run_label = ui.label(f"Status: {today_tag} | Last: {scheduler.last_run_status}").classes(
                        "text-xs text-blue-800 font-semibold mt-1"
                    )

                async def trigger_manual_schedule():
                    run_sched_btn.props("loading")
                    ui.notify("Triggering scheduled report...", type="info")
                    succeeded = await scheduler.trigger_scheduled_run(force_email=True)
                    run_sched_btn.props(remove="loading")
                    today_tag_updated = (
                        f"Report completed today ({scheduler.last_run_file})"
                        if succeeded
                        else "Report run failed"
                    )
                    last_run_label.set_text(f"Status: {today_tag_updated} | Last: {scheduler.last_run_status}")
                    ui.notify(
                        f"Report completed: {scheduler.last_run_status}"
                        if succeeded else f"Report failed: {scheduler.last_run_status}",
                        type="positive" if succeeded else "negative",
                        persist=True,
                    )

                run_sched_btn = ui.button(
                    "Run Scheduled Report Now",
                    icon="play_arrow",
                    on_click=trigger_manual_schedule,
                ).props("dense color=primary text-xs")

            ui.label("Run Scheduled Report Now requests email, regardless of report email days.").classes(
                "text-xs text-blue-800"
            )
            ui.timer(1.0, lambda: countdown_label.set_text(f"Next Run: {scheduler.get_next_run_display()}"))

        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            ui.label("Automated Schedule Timing").classes(
                "font-bold text-base text-slate-800 mb-2"
            )

            with ui.row().classes("items-center gap-6 w-full flex-wrap"):
                ui.select(
                    options=["Daily", "Weekly", "Disabled"],
                    label="Report Frequency",
                    value=sys_cfg.schedule_mode,
                ).bind_value(sys_cfg, "schedule_mode").classes("w-44").props("dense outlined")

                ui.input(
                    label="Execution Time (24h HH:MM)",
                    placeholder="08:00",
                    value=sys_cfg.schedule_time,
                ).bind_value(sys_cfg, "schedule_time").classes("w-44").props("dense outlined")

                ui.switch("Auto-Send Email on Schedule", value=sys_cfg.schedule_auto_email).bind_value(
                    sys_cfg, "schedule_auto_email"
                ).props("dense color=blue text-xs")

                ui.switch("Catch Up Missed Runs on Boot", value=sys_cfg.schedule_catchup_missed).bind_value(
                    sys_cfg, "schedule_catchup_missed"
                ).props("dense color=indigo text-xs").tooltip(
                    "If the server was powered down or offline during the scheduled time, execute a report upon startup. "
                    "When disabled (default), container restarts never send unexpected emails."
                )

            ui.separator().classes("my-3")
            ui.label("Email Report Days (Weekly mode)").classes("text-xs font-semibold text-slate-500")
            ui.label(
                "Days the scheduled report is emailed. Test days are set separately above. "
                "A manually requested scheduled report is emailed when delivery is enabled."
            ).classes("text-xs text-slate-500 mb-1")

            with ui.row().classes("gap-3"):
                for num, name in ((str(i), day) for i, day in enumerate(WEEKDAYS, start=1)):
                    cb = ui.checkbox(name, value=num in sys_cfg.schedule_days).props("dense")

                    def toggle_day(val, d_num=num):
                        if val and d_num not in sys_cfg.schedule_days:
                            sys_cfg.schedule_days.append(d_num)
                        elif not val and d_num in sys_cfg.schedule_days:
                            sys_cfg.schedule_days.remove(d_num)

                    cb.on_value_change(lambda e, d_num=num: toggle_day(e.value, d_num))
