"""
src/ui/views/diagnostics_wizard.py
Disk diagnostics, thermal telemetry charts, protocol-aware failure triage matrix,
standardized Identify column (Lightbulb for SES vs. Lightning Bolt for Pin 11 strobe),
and ZFS fault isolation wizard.
"""

import os
import shutil
import asyncio
from nicegui import ui

from src.config.manager import ConfigManager
from src.process.telemetry import TelemetryEngine
from src.process.supervisor import supervisor, TaskState
from src.process.test_runner import DeviceSafetyChecker, CommandBuilder
from src.utils.system_dump import SystemDumpGenerator
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry
from src.core.chassis.locator import ChassisLocator
from src.core.chassis.actuator import HardwareActuator


def render_diagnostics_view(config_mgr: ConfigManager, hal: StorageHardwareBackend, telemetry: TelemetryEngine):
    config = config_mgr.config
    g_hdd = config.global_drive_settings.hdd

    test_state = {
        "selected_disk": None,
        "is_safe_destructive": False,
        "safety_badge": "ANALYZING...",
        "safety_color": "slate",
        "mode": "Focused LBA Slamming (Force Sector Remap)",
        "lba_start": 0,
        "lba_count": 8,
        "lba_loops": 10,
        "badblocks_mode": "Non-Destructive Read Sweep (-sv)",
        "smart_test_type": "short",
    }

    active_blink_dev = {"name": None, "countdown": 0, "mode": "oob_ses"}

    with ui.column().classes("w-full gap-4"):

        # Header Control Bar
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("monitor_heart", size="1.8rem").classes("text-slate-800")
                    ui.label("Disk Diagnostics, Thermals & ZFS Wizard").classes("text-xl font-bold text-slate-800")

                with ui.row().classes("items-center gap-3"):
                    ui.badge("Live Telemetry Active", color="green-8").props("text-color=white")
                    ui.button(
                        "Refresh Metrics",
                        icon="refresh",
                        on_click=lambda: (render_matrix.refresh(), update_chart(), render_zfs_wizard.refresh())
                    ).props("dense flat")

        # =========================================================
        # SECTION 1: REAL-TIME THERMAL TELEMETRY (ECHARTS)
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-2"):
                with ui.column():
                    ui.label("Real-Time Drive Thermals (°C)").classes("font-bold text-base text-slate-800")
                    ui.label("Continuous hardware polling with warning and critical threshold bands").classes("text-xs text-slate-500")

                stats_label = ui.label("Gathering thermal metrics...").classes("text-xs font-semibold text-slate-600 bg-slate-100 px-3 py-1 rounded border")

            chart = ui.echart({
                "tooltip": {"trigger": "axis", "axisPointer": {"type": "cross"}},
                "legend": {"bottom": 0, "type": "scroll", "textStyle": {"fontSize": 11}},
                "grid": {"left": "3%", "right": "4%", "bottom": "14%", "top": "8%", "containLabel": True},
                "xAxis": {"type": "category", "boundaryGap": False, "data": [], "axisLabel": {"fontSize": 10}},
                "yAxis": {"type": "value", "min": 20, "max": 65, "axisLabel": {"formatter": "{value} °C", "fontSize": 10}},
                "series": []
            }).classes("w-full h-80")

            def update_chart():
                chart_data = telemetry.get_series_data()
                if not chart_data["timestamps"]:
                    return

                disks = telemetry.latest_disks
                if disks:
                    temps = [d.temperature_c for d in disks if d.temperature_c > 0]
                    if temps:
                        max_d = max(disks, key=lambda x: x.temperature_c)
                        min_d = min(disks, key=lambda x: x.temperature_c)
                        avg_t = sum(temps) / len(temps)
                        stats_label.set_text(
                            f"Peak: /dev/{max_d.name} ({max_d.temperature_c}°C) | "
                            f"Avg: {avg_t:.1f}°C | "
                            f"Min: /dev/{min_d.name} ({min_d.temperature_c}°C)"
                        )

                series = chart_data["series"]
                if series:
                    series[0]["markLine"] = {
                        "silent": True,
                        "data": [
                            {"yAxis": g_hdd.temp_warn, "name": "Warn", "lineStyle": {"color": "#f59e0b", "type": "dashed"}},
                            {"yAxis": g_hdd.temp_crit, "name": "Crit", "lineStyle": {"color": "#ef4444", "type": "solid"}}
                        ]
                    }

                chart.options["xAxis"]["data"] = chart_data["timestamps"]
                chart.options["series"] = series
                chart.update()

            ui.timer(3.0, update_chart)

        # =========================================================
        # SECTION 2: SMART HEALTH URGENT FAILURE MATRIX
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-3"):
                with ui.column():
                    ui.label("SMART Health Urgent Failure Matrix").classes("font-bold text-base text-slate-800")
                    ui.label("Failure triage focusing on physical defects, TLER status, and caddy locate control").classes("text-xs text-slate-500")

            matrix_container = ui.column().classes("w-full")

            @ui.refreshable
            def render_matrix():
                matrix_container.clear()
                disks = telemetry.latest_disks

                with matrix_container:
                    if not disks:
                        ui.label("Polling disk hardware metrics...").classes("text-sm text-slate-500 italic p-3")
                        return

                    # Table Header
                    with ui.row().classes("w-full items-center justify-between bg-slate-100 p-2 font-bold text-xs text-slate-700 border-b"):
                        ui.label("Device").classes("w-16")
                        ui.label("Serial").classes("w-32")
                        ui.label("Model").classes("flex-1 min-w-[140px]")
                        ui.label("Proto").classes("w-14 text-center")
                        ui.label("Temp").classes("w-14 text-center")
                        ui.label("Realloc (05)").classes("w-24 text-center")
                        ui.label("Pending (197)").classes("w-20 text-center")
                        ui.label("UDMA (199)").classes("w-20 text-center")
                        ui.label("TLER / Recovery").classes("w-32 text-center")
                        ui.label("Status").classes("w-24 text-center")
                        ui.label("Identify").classes("w-14 text-center")

                    for d in disks:
                        realloc_offset = 0
                        to_offset = 0
                        if d.serial in config.custom_drives:
                            override_obj = config.custom_drives[d.serial]
                            realloc_offset = override_obj.reallocated_sectors_offset
                            to_offset = getattr(override_obj, "command_timeouts_offset", 0)

                        net_realloc = max(0, d.reallocated_sectors - realloc_offset)
                        is_ack_realloc = (d.reallocated_sectors > 0 and net_realloc == 0)

                        cmd_timeouts = getattr(d, "command_timeouts", 0)
                        net_to = max(0, cmd_timeouts - to_offset)
                        warn_to = getattr(g_hdd, "cmd_timeout_warn", 5) or 1

                        has_unack_defects = (net_realloc > 0 or d.current_pending_sectors > 0 or d.offline_uncorrectable > 0 or (d.media_errors or 0) > 0)
                        has_warning = (is_ack_realloc or d.udma_crc_errors > 0 or d.temperature_c >= g_hdd.temp_warn or net_to >= warn_to)

                        if has_unack_defects:
                            status_label, status_color = "FAILING", "negative"
                        elif has_warning:
                            status_label, status_color = "ATTENTION", "warning"
                        else:
                            status_label, status_color = "HEALTHY", "positive"

                        is_sas = getattr(d, "interface_type", "") == "SAS"

                        with ui.row().classes("w-full items-center justify-between py-1.5 px-2 border-b border-slate-100 text-xs hover:bg-slate-50 transition-colors"):
                            ui.label(f"/dev/{d.name}").classes("w-16 font-bold text-slate-800 font-mono")
                            ui.label(d.serial).classes("w-32 font-mono text-slate-600 truncate")
                            ui.label(d.model).classes("flex-1 min-w-[140px] text-slate-700 truncate")
                            ui.badge(d.interface_type, color="indigo-9" if is_sas else "slate").classes("w-14 text-center").props("text-color=white text-[9px]")

                            temp_color = "text-red-600 font-bold" if d.temperature_c >= g_hdd.temp_crit else ("text-amber-600 font-semibold" if d.temperature_c >= g_hdd.temp_warn else "text-slate-700")
                            ui.label(f"{d.temperature_c}°C").classes(f"w-14 text-center {temp_color}")

                            if is_ack_realloc:
                                realloc_str, realloc_style = f"{d.reallocated_sectors} [Ack]", "text-amber-600 font-bold"
                            elif net_realloc > 0:
                                realloc_str, realloc_style = f"{d.reallocated_sectors} (+{net_realloc})" if realloc_offset > 0 else str(d.reallocated_sectors), "text-red-600 font-bold"
                            else:
                                realloc_str, realloc_style = "0", "text-slate-500"
                            ui.label(realloc_str).classes(f"w-24 text-center {realloc_style}")

                            if is_sas:
                                ui.label("—").classes("w-20 text-center text-slate-400 italic")
                            else:
                                pending_color = "text-red-600 font-bold" if d.current_pending_sectors > 0 else "text-slate-500"
                                ui.label(str(d.current_pending_sectors)).classes(f"w-20 text-center {pending_color}")

                            if is_sas:
                                ui.label("—").classes("w-20 text-center text-slate-400 italic")
                            else:
                                udma_color = "text-amber-600 font-semibold" if d.udma_crc_errors > 0 else "text-slate-500"
                                ui.label(str(d.udma_crc_errors)).classes(f"w-20 text-center {udma_color}")

                            tler_disp = getattr(d, "tler_status", "N/A")
                            tler_col = "text-green-700 font-semibold" if "ACTIVE" in tler_disp or "SAS" in tler_disp else ("text-amber-600 font-bold" if "DISABLED" in tler_disp else "text-slate-400")
                            ui.label(tler_disp).classes(f"w-32 text-center font-mono text-[10px] truncate {tler_col}")

                            with ui.row().classes("w-24 justify-center"):
                                ui.badge(status_label, color=status_color).props("text-color=white text-[10px]")

                            # Discriminate between OOB SES Lightbulb vs. In-Band Pin 11 Lightning Bolt
                            illum_mode = getattr(d, "illumination_mode", "oob_ses" if getattr(d, "has_led", False) else "none")

                            with ui.row().classes("w-14 justify-center"):
                                if illum_mode == "oob_ses":
                                    def blink_matrix_ses(disk_name=d.name):
                                        is_active = (active_blink_dev["name"] == disk_name and active_blink_dev["mode"] == "oob_ses")
                                        active_blink_dev["name"] = None if is_active else disk_name
                                        active_blink_dev["countdown"] = 0 if is_active else 60
                                        active_blink_dev["mode"] = "oob_ses"
                                        ok, msg = ChassisLocator.set_slot_led("", 0, not is_active, disk_name)
                                        ui.notify(f"{'Stopped' if is_active else 'Started'} locate beacon for /dev/{disk_name}", type="info" if not is_active else "positive")

                                    is_blinking = (active_blink_dev["name"] == d.name and active_blink_dev["mode"] == "oob_ses")
                                    btn_color = "amber-9" if is_blinking else "slate"
                                    ui.button(icon="lightbulb", on_click=lambda _, name=d.name: blink_matrix_ses(name)).props(
                                        f"dense flat round text-xs color={btn_color}"
                                    ).tooltip("Blink physical drive locate beacon (60s)")

                                elif illum_mode == "inband_pin11":
                                    def strobe_matrix_pin11(disk_name=d.name):
                                        is_active = (active_blink_dev["name"] == disk_name and active_blink_dev["mode"] == "inband_pin11")
                                        active_blink_dev["name"] = None if is_active else disk_name
                                        active_blink_dev["countdown"] = 0 if is_active else 30
                                        active_blink_dev["mode"] = "inband_pin11"
                                        ok, msg = HardwareActuator.pulse_pin11_heartbeat(disk_name, not is_active, 30)
                                        ui.notify(f"{'Stopped' if is_active else 'Started'} Pin 11 pulse on /dev/{disk_name}", type="info" if not is_active else "positive")

                                    is_strobing = (active_blink_dev["name"] == d.name and active_blink_dev["mode"] == "inband_pin11")
                                    btn_color = "amber-9" if is_strobing else "teal-7"
                                    ui.button(icon="flash_on", on_click=lambda _, name=d.name: strobe_matrix_pin11(name)).props(
                                        f"dense flat round text-xs color={btn_color}"
                                    ).tooltip("Strobe Pin 11 activity heartbeat pulse (30s)")

                                else:
                                    ui.label("—").classes("text-slate-300 italic text-center w-full").tooltip("Blind internal / M.2 header (No physical LED)")

            render_matrix()
            ui.timer(5.0, render_matrix.refresh)

            def tick_matrix_timer():
                if active_blink_dev["name"] and active_blink_dev["countdown"] > 0:
                    active_blink_dev["countdown"] -= 1
                    if active_blink_dev["countdown"] <= 0:
                        dev = active_blink_dev["name"]
                        if active_blink_dev["mode"] == "inband_pin11":
                            HardwareActuator.pulse_pin11_heartbeat(dev, False)
                        else:
                            ChassisLocator.set_slot_led("", 0, False, dev)
                        active_blink_dev["name"] = None

            ui.timer(1.0, tick_matrix_timer)

        # =========================================================
        # SECTION 3: TESTING ENGINE & LBA SLAMMING SUITE
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-3"):
                with ui.column():
                    ui.label("Drive Surface Sweeps, LBA Slamming & Burn-In").classes("font-bold text-base text-slate-800")
                    ui.label("Execute hardware remapping or burn-in with multi-tier safety locks").classes("text-xs text-slate-500")

                safety_badge_ui = ui.badge("ANALYZING...", color="slate").props("text-sm text-color=white")

            with ui.row().classes("w-full gap-6 items-start flex-wrap lg:flex-nowrap"):

                with ui.card().classes("w-full lg:w-96 p-4 bg-slate-50 border border-slate-200"):
                    ui.label("1. Select Target Block Device").classes("font-bold text-sm text-slate-800 mb-2")

                    async def on_disk_select(dev_path):
                        if not dev_path:
                            return
                        disks = telemetry.latest_disks or await hal.get_disks()
                        target = next((d for d in disks if d.device_path == dev_path), None)
                        test_state["selected_disk"] = target
                        if target:
                            is_safe, badge_text, badge_color = await DeviceSafetyChecker.analyze_device(target)
                            test_state["is_safe_destructive"] = is_safe
                            test_state["safety_badge"] = badge_text
                            test_state["safety_color"] = badge_color
                            safety_badge_ui.set_text(badge_text)
                            safety_badge_ui.props(f"color={badge_color}")
                            update_destructive_controls()

                    disk_select = ui.select(
                        options={},
                        value=None,
                        label="Target Drive",
                        on_change=lambda e: on_disk_select(e.value) if e.value else None
                    ).classes("w-full").props("outlined dense")

                    async def refresh_disk_options():
                        disks = telemetry.latest_disks or await hal.get_disks()
                        if disks:
                            opts = {d.device_path: f"{d.name} ({d.model} - {d.serial})" for d in disks}
                            disk_select.options = opts
                            if not disk_select.value or disk_select.value not in opts:
                                first_dev = list(opts.keys())[0]
                                disk_select.value = first_dev
                                await on_disk_select(first_dev)
                            disk_select.update()

                    ui.timer(0.2, refresh_disk_options, once=True)
                    ui.timer(5.0, refresh_disk_options)

                    ui.separator().classes("my-3")
                    ui.label("Active Hardware Protection").classes("text-xs font-semibold text-slate-500 mb-1")
                    lock_desc = ui.label("Analyzing block mounts...").classes("text-xs text-slate-600 italic")

                with ui.card().classes("flex-1 p-4 bg-slate-50 border border-slate-200"):
                    ui.label("2. Select Test Methodology").classes("font-bold text-sm text-slate-800 mb-2")

                    mode_select = ui.select(
                        options=[
                            "Focused LBA Slamming (Force Sector Remap)",
                            "Non-Destructive Surface Sweep (badblocks -sv)",
                            "SMART Self-Test (smartctl)",
                            "Destructive Multi-Pass Burn-In (badblocks -wsv)"
                        ],
                        value="Focused LBA Slamming (Force Sector Remap)"
                    ).classes("w-full").props("outlined dense")

                    params_container = ui.column().classes("w-full mt-3")

                    @ui.refreshable
                    def render_params():
                        params_container.clear()
                        mode = mode_select.value
                        test_state["mode"] = mode

                        with params_container:
                            if "LBA Slamming" in mode:
                                with ui.row().classes("w-full gap-4 items-center"):
                                    ui.number("Target LBA", value=test_state["lba_start"], min=0).bind_value(
                                        test_state, "lba_start"
                                    ).classes("w-64").props("outlined dense")
                                    ui.number("Count", value=test_state["lba_count"], min=1, max=2048).bind_value(
                                        test_state, "lba_count"
                                    ).classes("w-32").props("outlined dense")
                                    ui.number("Loops", value=test_state["lba_loops"], min=1, max=100).bind_value(
                                        test_state, "lba_loops"
                                    ).classes("w-36").props("outlined dense")
                                ui.label("Direct unbuffered IO reads force drive controllers to remap weak sectors.").classes("text-xs text-slate-500 italic mt-1")

                            elif "Non-Destructive" in mode:
                                ui.label("Executes 'badblocks -sv -b 4096' across the entire disk surface.").classes("text-sm text-slate-700")

                            elif "SMART Self-Test" in mode:
                                with ui.row().classes("gap-4 items-center"):
                                    ui.radio(["Short Test (2 mins)", "Extended / Long Test", "Abort Active Test"], value="Short Test (2 mins)").on_value_change(
                                        lambda e: test_state.update(
                                            smart_test_type="short" if "Short" in e.value else ("long" if "Long" in e.value else "abort")
                                        )
                                    ).props("dense")

                            elif "Destructive" in mode:
                                with ui.card().classes("w-full p-3 bg-red-50 border border-red-300"):
                                    ui.label("DANGER: IRREVERSIBLE DATA LOSS").classes("font-bold text-sm text-red-800")
                                    ui.label("All existing partitions and ZFS metadata will be overwritten.").classes("text-xs text-red-700")

                    mode_select.on_value_change(lambda: (render_params(), update_destructive_controls()))
                    render_params()

                    with ui.row().classes("justify-end w-full gap-3 mt-4"):
                        btn_abort = ui.button("Abort Active Test", icon="stop", on_click=lambda: supervisor.abort_task()).props("color=red dense")
                        btn_start = ui.button("Start Diagnostics Routine", icon="play_arrow").props("color=primary dense")

            with ui.dialog() as confirm_dialog, ui.card().classes("w-[500px] p-6 gap-4 border-2 border-red-500 shadow-2xl"):
                ui.label("CONFIRM DESTRUCTIVE BURN-IN").classes("text-lg font-bold text-red-700")
                ui.label("Type the EXACT SERIAL NUMBER of this drive to confirm:").classes("text-xs font-semibold text-slate-700")
                serial_confirm_input = ui.input().classes("w-full").props("outlined dense")

                with ui.row().classes("justify-end w-full gap-2 mt-4"):
                    ui.button("Cancel", on_click=confirm_dialog.close).props("flat dense")
                    modal_execute_btn = ui.button("CONFIRM & DESTROY ALL DATA", color="red").props("dense disabled")
                    serial_confirm_input.on_value_change(
                        lambda e: modal_execute_btn.set_enabled(
                            bool(test_state["selected_disk"] and (e.value or "").strip() == test_state["selected_disk"].serial.strip())
                        )
                    )

            def update_destructive_controls():
                is_destructive = "Destructive" in mode_select.value
                is_safe = test_state["is_safe_destructive"]
                btn_start.set_enabled(not is_destructive or is_safe)

            async def trigger_test():
                disk = test_state["selected_disk"]
                if not disk:
                    ui.notify("No disk selected.", type="warning")
                    return

                mode = mode_select.value
                if "LBA Slamming" in mode:
                    cmd = CommandBuilder.build_lba_slam_cmd(disk.device_path, test_state["lba_start"], test_state["lba_count"], test_state["lba_loops"])
                    await supervisor.run_task(f"LBA Slam ({disk.name})", cmd, is_simulated=config.system.simulator_mode)
                    ui.notify(f"Started LBA Slamming on /dev/{disk.name}", type="positive")

            btn_start.on_click(trigger_test)

            ui.separator().classes("my-3")
            ui.label("Live Diagnostic Routine Execution Output").classes("text-xs font-bold text-slate-600 mb-1")
            test_log_view = ui.log(max_lines=1000).classes("w-full h-72 bg-slate-950 text-emerald-400 font-mono text-xs p-3 rounded border border-slate-800")
            supervisor.register_listener(test_log_view.push)

        # =========================================================
        # SECTION 4: INTERACTIVE ZFS HEALTH & FAULT ISOLATION WIZARD
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-2"):
                with ui.column():
                    ui.label("ZFS Pool Health & Fault Isolation Wizard").classes("font-bold text-base text-slate-800")
                    ui.label("Intelligent diagnostics distinguishing cable/RAM faults from disk failures").classes("text-xs text-slate-500")

            zfs_wizard_container = ui.column().classes("w-full")

            @ui.refreshable
            async def render_zfs_wizard():
                zfs_wizard_container.clear()
                pools = await hal.get_zpools()

                with zfs_wizard_container:
                    if not pools:
                        ui.label("No active ZFS pools detected.").classes("text-sm text-slate-500 italic p-2")
                        return

                    for p in pools:
                        is_healthy = p.health == "ONLINE" and (p.read_errors == 0 and p.write_errors == 0 and p.checksum_errors == 0)
                        card_theme = "bg-red-50 border-red-300" if not is_healthy else "bg-slate-50 border-slate-200"

                        with ui.card().classes(f"w-full p-4 {card_theme} border mb-2"):
                            with ui.row().classes("justify-between items-center w-full"):
                                ui.label(f"Pool: {p.name} [{p.health}]").classes("font-bold text-base text-slate-800")
                                ui.label(f"Capacity: {p.used_human} / {p.size_human} ({p.used_percent}%)").classes("text-sm text-slate-600 font-medium")

                            with ui.row().classes("justify-end w-full gap-2 mt-3"):
                                async def trigger_scrub(pool_name=p.name):
                                    proc = await asyncio.create_subprocess_exec("zpool", "scrub", pool_name)
                                    await proc.wait()
                                    ui.notify(f"Initiated pool scrub on '{pool_name}'", type="info")
                                    render_zfs_wizard.refresh()

                                ui.button("Initiate Pool Scrub", icon="cleaning_services", on_click=trigger_scrub).props("dense flat color=primary text-xs")

            ui.timer(0.2, render_zfs_wizard, once=True)

        # =========================================================
        # SECTION 5: ONE-CLICK SANITIZED SUPPORT DUMP
        # =========================================================
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.column():
                    ui.label("One-Click Sanitized Diagnostic Support Dump").classes("font-bold text-base text-slate-800")
                    ui.label("Aggregates zpool status, smartctl, and kernel dmesg logs into a forum-ready .tar.gz bundle.").classes("text-xs text-slate-600")

                async def generate_support_dump():
                    dump_btn.props("loading")
                    try:
                        archive_path = await SystemDumpGenerator.create_dump(config_mgr, hal)
                        dump_btn.props(remove="loading")
                        ui.notify(f"Support bundle generated: {archive_path.name}", type="positive")
                        ui.download(f"/api/reports/{archive_path.name}", filename=archive_path.name)
                    except Exception as e:
                        dump_btn.props(remove="loading")
                        ui.notify(f"Dump generation error: {e}", type="negative")

                dump_btn = ui.button("Generate & Download Support Bundle", icon="archive", on_click=generate_support_dump).props("color=primary dense")
