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
        # SECTION 1: REAL-TIME THERMAL TELEMETRY (APACHE ECHARTS)
        # =========================================================
        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-2"):
                with ui.column():
                    ui.label("Real-Time Drive Thermals (°C)").classes("font-bold text-base text-slate-800")
                    ui.label("Continuous hardware polling with warning and critical threshold bands").classes("text-xs text-slate-500")

                stats_label = ui.label("Gathering thermal metrics...").classes("text-xs font-semibold text-slate-600 bg-slate-100 px-3 py-1 rounded border")

            chart = ui.echart({
                "tooltip": {
                    "trigger": "axis",
                    "axisPointer": {"type": "cross"}
                },
                "legend": {
                    "bottom": 0,
                    "type": "scroll",
                    "textStyle": {"fontSize": 11}
                },
                "grid": {
                    "left": "3%",
                    "right": "4%",
                    "bottom": "14%",
                    "top": "8%",
                    "containLabel": True
                },
                "xAxis": {
                    "type": "category",
                    "boundaryGap": False,
                    "data": [],
                    "axisLabel": {"fontSize": 10}
                },
                "yAxis": {
                    "type": "value",
                    "min": 20,
                    "max": 65,
                    "axisLabel": {"formatter": "{value} °C", "fontSize": 10}
                },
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
                    ui.label("Failure triage focusing strictly on physical sector defects and controller errors").classes("text-xs text-slate-500")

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
                        ui.label("Device").classes("w-20")
                        ui.label("Serial").classes("w-36")
                        ui.label("Model").classes("flex-1 min-w-[160px]")
                        ui.label("Type").classes("w-24 text-center")
                        ui.label("Temp").classes("w-16 text-center")
                        ui.label("Realloc Sect (05)").classes("w-28 text-center")
                        ui.label("Pending (197)").classes("w-24 text-center")
                        ui.label("Uncorrect (198)").classes("w-24 text-center")
                        ui.label("UDMA CRC (199)").classes("w-24 text-center")
                        ui.label("Triage Status").classes("w-28 text-center")

                    for d in disks:
                        # Check custom override offset
                        offset = 0
                        if d.serial in config.custom_drives:
                            offset = config.custom_drives[d.serial].reallocated_sectors_offset

                        net_realloc = max(0, d.reallocated_sectors - offset)
                        is_ack_realloc = (d.reallocated_sectors > 0 and net_realloc == 0)

                        # Triage status logic respecting overrides:
                        # FAILING (Red): Net reallocated > 0, pending sectors, uncorrectable, or NVMe media errors
                        # ATTENTION (Amber): Acknowledged baseline, UDMA CRC cable errors, or high temperature
                        # HEALTHY (Green): 0 defects
                        has_unack_defects = (net_realloc > 0 or d.current_pending_sectors > 0 or d.offline_uncorrectable > 0 or (d.media_errors or 0) > 0)
                        has_warning = (is_ack_realloc or d.udma_crc_errors > 0 or d.temperature_c >= g_hdd.temp_warn)

                        if has_unack_defects:
                            status_label, status_color = "FAILING", "negative"
                        elif has_warning:
                            status_label, status_color = "ATTENTION", "warning"
                        else:
                            status_label, status_color = "HEALTHY", "positive"

                        # Protocol & Transport Detection
                        is_sas = getattr(d, "interface_type", "") == "SAS"
                        type_badge = f"{d.drive_type} ({d.interface_type})" if getattr(d, "interface_type", "") else d.drive_type

                        with ui.row().classes("w-full items-center justify-between py-2 px-2 border-b border-slate-100 text-xs hover:bg-slate-50 transition-colors"):
                            ui.label(f"/dev/{d.name}").classes("w-20 font-bold text-slate-800")
                            ui.label(d.serial).classes("w-36 font-mono text-slate-600")
                            ui.label(d.model).classes("flex-1 min-w-[160px] text-slate-700 truncate")
                            ui.badge(type_badge, color="indigo-9" if is_sas else "slate").classes("w-24 text-center").props("text-color=white text-[10px]")

                            # Temperature
                            temp_color = "text-red-600 font-bold" if d.temperature_c >= g_hdd.temp_crit else ("text-amber-600 font-semibold" if d.temperature_c >= g_hdd.temp_warn else "text-slate-700")
                            ui.label(f"{d.temperature_c}°C").classes(f"w-16 text-center {temp_color}")

                            # Reallocated Sectors (ATA Attribute 05 or SCSI Grown Defect List)
                            if is_ack_realloc:
                                realloc_str = f"{d.reallocated_sectors} [Ack]"
                                realloc_style = "text-amber-600 font-bold"
                            elif net_realloc > 0:
                                realloc_str = f"{d.reallocated_sectors} (+{net_realloc})" if offset > 0 else str(d.reallocated_sectors)
                                realloc_style = "text-red-600 font-bold"
                            else:
                                realloc_str = "0"
                                realloc_style = "text-slate-500"

                            ui.label(realloc_str).classes(f"w-28 text-center {realloc_style}")

                            # Pending Sectors (ATA-only register; SAS manages pending sectors internally in firmware)
                            if is_sas:
                                ui.label("—").classes("w-24 text-center text-slate-400 italic").tooltip("Pending register is ATA-specific (SAS firmware managed)")
                            else:
                                pending_color = "text-red-600 font-bold" if d.current_pending_sectors > 0 else "text-slate-500"
                                ui.label(str(d.current_pending_sectors)).classes(f"w-24 text-center {pending_color}")

                            # Uncorrected Errors (ATA 198 or SCSI Error Counter Log)
                            uncorr_color = "text-red-600 font-bold" if d.offline_uncorrectable > 0 else "text-slate-500"
                            ui.label(str(d.offline_uncorrectable)).classes(f"w-24 text-center {uncorr_color}")

                            # UDMA CRC Errors (ATA-only; SAS uses serial PHY links)
                            if is_sas:
                                ui.label("—").classes("w-24 text-center text-slate-400 italic").tooltip("UDMA CRC is ATA-specific (SAS uses PHY links)")
                            else:
                                udma_color = "text-amber-600 font-semibold" if d.udma_crc_errors > 0 else "text-slate-500"
                                ui.label(str(d.udma_crc_errors)).classes(f"w-24 text-center {udma_color}")

                            # Triage Status Badge
                            with ui.row().classes("w-28 justify-center"):
                                ui.badge(status_label, color=status_color).props("text-color=white text-xs")

            render_matrix()
            ui.timer(5.0, render_matrix.refresh)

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

                # Left: Target Drive Selection Card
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

                # Right: Parameters & Controls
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
                                    ui.number("Target Logical Block Address (LBA)", value=test_state["lba_start"], min=0).bind_value(
                                        test_state, "lba_start"
                                    ).classes("w-64").props("outlined dense")

                                    ui.number("Sector Count", value=test_state["lba_count"], min=1, max=2048).bind_value(
                                        test_state, "lba_count"
                                    ).classes("w-32").props("outlined dense")

                                    ui.number("Read Slam Loops", value=test_state["lba_loops"], min=1, max=100).bind_value(
                                        test_state, "lba_loops"
                                    ).classes("w-36").props("outlined dense")

                                ui.label("Direct-IO unbuffered reads bypass the OS buffer cache to trigger controller sector reallocations.").classes(
                                    "text-xs text-slate-500 italic mt-1"
                                )

                            elif "Non-Destructive" in mode:
                                ui.label("Executes 'badblocks -sv -b 4096' across the entire disk surface.").classes("text-sm text-slate-700")
                                ui.label("Safe: Preserves existing pool and filesystem data.").classes("text-xs text-green-700 font-semibold")

                            elif "SMART Self-Test" in mode:
                                with ui.row().classes("gap-4 items-center"):
                                    ui.radio(["Short Test (2 mins)", "Extended / Long Test", "Abort Active Test"], value="Short Test (2 mins)").on_value_change(
                                        lambda e: test_state.update(
                                            smart_test_type="short" if "Short" in e.value else ("long" if "Long" in e.value else "abort")
                                        )
                                    ).props("dense")

                            elif "Destructive" in mode:
                                with ui.card().classes("w-full p-3 bg-red-50 border border-red-300"):
                                    with ui.row().classes("items-center gap-2 text-red-800"):
                                        ui.icon("warning", size="1.4rem")
                                        ui.label("DANGER: IRREVERSIBLE DATA LOSS").classes("font-bold text-sm")
                                    ui.label("All existing files, partitions, and ZFS metadata on this drive will be overwritten.").classes("text-xs text-red-700")

                                with ui.row().classes("w-full gap-4 mt-2 items-center"):
                                    ui.select(
                                        options=["1-Pass Fast Pattern (Zero/Pattern Sweep)", "4-Pass Standard Burn-In (0xaa, 0x55, 0xff, 0x00)"],
                                        value="1-Pass Fast Pattern (Zero/Pattern Sweep)",
                                        label="Write Pattern Mode"
                                    ).classes("w-96").props("outlined dense").on_value_change(
                                        lambda e: test_state.update(badblocks_mode=e.value)
                                    )

                    mode_select.on_value_change(lambda: (render_params(), update_destructive_controls()))
                    render_params()

                    with ui.row().classes("justify-end w-full gap-3 mt-4"):
                        btn_abort = ui.button("Abort Active Test", icon="stop", on_click=lambda: supervisor.abort_task()).props("color=red dense")
                        btn_start = ui.button("Start Diagnostics Routine", icon="play_arrow").props("color=primary dense")

            # Destructive confirmation modal
            with ui.dialog() as confirm_dialog, ui.card().classes("w-[500px] p-6 gap-4 border-2 border-red-500 shadow-2xl"):
                with ui.row().classes("items-center gap-3 text-red-700"):
                    ui.icon("dangerous", size="2rem")
                    ui.label("CONFIRM DESTRUCTIVE BURN-IN").classes("text-lg font-bold")

                ui.label(
                    "You are about to execute a destructive surface write sweep. "
                    "This will completely DESTROY all datasets, partitions, and data on:"
                ).classes("text-xs text-slate-700")

                target_info_label = ui.label("").classes("font-mono font-bold text-sm text-red-900 bg-red-100 p-2 rounded w-full text-center")

                ui.label("To confirm, type the EXACT SERIAL NUMBER of this drive:").classes("text-xs font-semibold text-slate-700")
                serial_confirm_input = ui.input(placeholder="Enter serial number").classes("w-full").props("outlined dense")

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

                if is_destructive and not is_safe:
                    btn_start.set_enabled(False)
                    lock_desc.set_text("Destructive burn-in is disabled because this drive is active in a pool or boot device.")
                else:
                    btn_start.set_enabled(supervisor.state != TaskState.RUNNING)
                    lock_desc.set_text("Drive is authorized for the selected test mode.")

            async def trigger_test():
                disk = test_state["selected_disk"]
                if not disk:
                    ui.notify("No disk selected.", type="warning")
                    return

                mode = mode_select.value

                if "Destructive" in mode:
                    if not test_state["is_safe_destructive"]:
                        ui.notify("Cannot execute destructive test on protected pool/boot drive.", type="negative")
                        return
                    target_info_label.set_text(f"/dev/{disk.name} | Model: {disk.model} | S/N: {disk.serial}")
                    serial_confirm_input.value = ""
                    modal_execute_btn.set_enabled(False)

                    async def on_modal_confirm():
                        confirm_dialog.close()
                        passes = 4 if "4-Pass" in test_state["badblocks_mode"] else 1
                        cmd = CommandBuilder.build_badblocks_cmd(disk.device_path, destructive=True, passes=passes)
                        await supervisor.run_task(
                            task_name=f"Destructive Burn-In ({disk.name})",
                            cmd=cmd,
                            cwd="/app/legacy",
                            is_simulated=config.system.simulator_mode
                        )
                        ui.notify(f"Started Destructive Burn-In on /dev/{disk.name}", type="negative")

                    modal_execute_btn.on_click(on_modal_confirm)
                    confirm_dialog.open()
                    return

                if "LBA Slamming" in mode:
                    cmd = CommandBuilder.build_lba_slam_cmd(
                        disk.device_path,
                        test_state["lba_start"],
                        test_state["lba_count"],
                        test_state["lba_loops"]
                    )
                    started = await supervisor.run_task(
                        task_name=f"LBA Slam ({disk.name})",
                        cmd=cmd,
                        cwd="/app/legacy",
                        is_simulated=config.system.simulator_mode
                    )
                    if started:
                        ui.notify(f"Started LBA Slamming on /dev/{disk.name}", type="positive")

                elif "Non-Destructive" in mode:
                    cmd = CommandBuilder.build_badblocks_cmd(disk.device_path, destructive=False)
                    started = await supervisor.run_task(
                        task_name=f"Surface Sweep ({disk.name})",
                        cmd=cmd,
                        cwd="/app/legacy",
                        is_simulated=config.system.simulator_mode
                    )
                    if started:
                        ui.notify(f"Started Non-Destructive Surface Sweep on /dev/{disk.name}", type="positive")

                elif "SMART Self-Test" in mode:
                    cmd = CommandBuilder.build_smartctl_test_cmd(disk.device_path, test_state["smart_test_type"])
                    started = await supervisor.run_task(
                        task_name=f"SMART {test_state['smart_test_type'].upper()} ({disk.name})",
                        cmd=cmd,
                        cwd="/app/legacy",
                        is_simulated=config.system.simulator_mode
                    )
                    if started:
                        ui.notify(f"Dispatched SMART {test_state['smart_test_type']} command to /dev/{disk.name}", type="info")

            btn_start.on_click(trigger_test)

            ui.separator().classes("my-3")
            ui.label("Live Diagnostic Routine Execution Output").classes("text-xs font-bold text-slate-600 mb-1")
            test_log_view = ui.log(max_lines=1000).classes(
                "w-full h-72 bg-slate-950 text-emerald-400 font-mono text-xs p-3 rounded border border-slate-800"
            )
            supervisor.register_listener(test_log_view.push)

            def sync_test_buttons():
                is_running = supervisor.state == TaskState.RUNNING
                btn_abort.set_enabled(is_running)
                update_destructive_controls()

            ui.timer(1.0, sync_test_buttons)

        # =========================================================
        # SECTION 4: INTERACTIVE ZFS HEALTH & TROUBLESHOOTING WIZARD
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
                        ui.label("No active ZFS pools detected or query unavailable.").classes("text-sm text-slate-500 italic p-2")
                        return

                    for p in pools:
                        is_healthy = p.health == "ONLINE" and (p.read_errors == 0 and p.write_errors == 0 and p.checksum_errors == 0)
                        has_checksum_only = (p.checksum_errors > 0 and p.read_errors == 0 and p.write_errors == 0)
                        has_io_errors = (p.read_errors > 0 or p.write_errors > 0)
                        has_high_scrub_age = p.last_scrub_age_days >= 30

                        if has_io_errors:
                            triage_msg = f"CRITICAL: Physical IO errors detected on pool '{p.name}'. A drive is failing or dropping commands. Cross-reference with the SMART Urgent Matrix above."
                            card_theme = "bg-red-50 border-red-300"
                            icon_name, icon_col = "error", "text-red-700"
                        elif has_checksum_only:
                            triage_msg = f"WARNING: Silent checksum errors detected on '{p.name}' with 0 read/write faults. This typically indicates a marginal SATA/SAS data cable, backplane port, or RAM bit-flip."
                            card_theme = "bg-amber-50 border-amber-300"
                            icon_name, icon_col = "warning", "text-amber-700"
                        elif has_high_scrub_age:
                            triage_msg = f"ATTENTION: Pool '{p.name}' last completed a scrub {p.last_scrub_age_days} days ago. A routine scrub is recommended to verify parity."
                            card_theme = "bg-blue-50 border-blue-200"
                            icon_name, icon_col = "schedule", "text-blue-700"
                        else:
                            triage_msg = f"HEALTHY: Pool '{p.name}' parity is intact. All vdevs online with zero read, write, or checksum faults."
                            card_theme = "bg-slate-50 border-slate-200"
                            icon_name, icon_col = "verified", "text-green-700"

                        with ui.card().classes(f"w-full p-4 {card_theme} border mb-2"):
                            with ui.row().classes("justify-between items-center w-full"):
                                with ui.row().classes("items-center gap-3"):
                                    ui.icon(icon_name, size="1.6rem").classes(icon_col)
                                    ui.label(f"Pool: {p.name} [{p.health}]").classes("font-bold text-base text-slate-800")
                                ui.label(f"Capacity: {p.used_human} / {p.size_human} ({p.used_percent}%)").classes("text-sm text-slate-600 font-medium")

                            ui.label(triage_msg).classes("text-xs text-slate-700 mt-2 font-medium")

                            with ui.row().classes("justify-end w-full gap-2 mt-3"):
                                async def trigger_scrub(pool_name=p.name):
                                    proc = await asyncio.create_subprocess_exec("zpool", "scrub", pool_name)
                                    await proc.wait()
                                    ui.notify(f"Initiated pool scrub on '{pool_name}'", type="info")
                                    render_zfs_wizard.refresh()

                                async def trigger_clear(pool_name=p.name):
                                    proc = await asyncio.create_subprocess_exec("zpool", "clear", pool_name)
                                    await proc.wait()
                                    ui.notify(f"Cleared transient error counters on '{pool_name}'", type="positive")
                                    render_zfs_wizard.refresh()

                                ui.button("Initiate Pool Scrub", icon="cleaning_services", on_click=trigger_scrub).props("dense flat color=primary text-xs")
                                ui.button("Clear Transient Errors", icon="clear_all", on_click=trigger_clear).props("dense flat color=secondary text-xs")

            # Safe initial execution within client slot context
            ui.timer(0.2, render_zfs_wizard, once=True)

        # =========================================================
        # SECTION 5: ONE-CLICK SANITIZED DIAGNOSTIC SUPPORT DUMP
        # =========================================================
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.column():
                    ui.label("One-Click Sanitized Diagnostic Support Dump").classes("font-bold text-base text-slate-800")
                    ui.label(
                        "Aggregates zpool status, smartctl for all 18 drives, kernel storage dmesg logs, "
                        "and scrubs passwords into a forum-ready .tar.gz bundle."
                    ).classes("text-xs text-slate-600")

                async def generate_support_dump():
                    dump_btn.props("loading")
                    try:
                        archive_path = await SystemDumpGenerator.create_dump(config_mgr, hal)
                        dump_btn.props(remove="loading")
                        ui.notify(f"Support bundle generated: {archive_path.name}", type="positive")
                        # Download directly via the registered FastAPI report endpoint
                        ui.download(f"/api/reports/{archive_path.name}", filename=archive_path.name)
                    except Exception as e:
                        dump_btn.props(remove="loading")
                        ui.notify(f"Dump generation error: {e}", type="negative")

                dump_btn = ui.button(
                    "Generate & Download Support Bundle",
                    icon="archive",
                    on_click=generate_support_dump
                ).props("color=primary dense")
