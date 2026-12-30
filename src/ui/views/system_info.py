"""
src/ui/views/system_info.py
Renders the System Information & TrueNAS Configuration Backup view.
Displays OpenZFS ABI parity, ARC statistics, all storage controllers (active/standby),
backplane expanders, bridge network mode, and host access URLs.
Dynamically conditions TrueNAS-specific features (such as Card 6 database backup
and middleware socket status) so generic Linux servers and developer laptops remain clean.
"""

from pathlib import Path
from typing import List
from nicegui import ui

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.core.chassis import ChassisEngine
from src.utils.system_info import SystemInfoCollector, StorageControllerInfo
from src.utils.report_files import open_report_text


def render_system_info_view(
    config_mgr: ConfigManager,
    hal: StorageHardwareBackend,
    chassis_engine: ChassisEngine,
):
    """Renders the comprehensive system information and configuration backup view."""

    state = {
        "include_secret": True,
        "last_backup_status": "No backup created this session.",
    }

    with ui.column().classes("w-full gap-4"):

        # =========================================================
        # MODAL: FORUM SPECIFICATIONS & DOWNLOAD DIALOG
        # =========================================================
        with ui.dialog() as forum_dialog, ui.card().classes(
            "w-[760px] max-w-full p-6 gap-3 border border-slate-300 shadow-2xl"
        ):
            with ui.row().classes("items-center justify-between w-full border-b pb-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("forum", size="1.6rem").classes("text-blue-700")
                    ui.label("Forum-Ready System Specifications").classes(
                        "text-lg font-bold text-slate-800"
                    )
                ui.button(icon="close", on_click=forum_dialog.close).props(
                    "flat dense round"
                )

            with ui.row().classes("items-center justify-between w-full"):
                ui.label(
                    "Formatted in Markdown for sharing on TrueNAS or Community forums:"
                ).classes("text-xs text-slate-500")

                ui.badge(
                    "Click in Box, Press Ctrl+A, then Ctrl+C to copy",
                    color="blue-8",
                ).props("text-color=white text-xs")

            forum_textarea = ui.textarea().classes(
                "w-full h-80 font-mono text-xs bg-slate-50"
            ).props("outlined readonly autofocus autogrow=false")

            with ui.row().classes("justify-between items-center w-full mt-2"):

                def download_specs_action():
                    if forum_textarea.value:
                        hostname = (
                            config_mgr.config.system.host_display_name or "truenas"
                        )
                        reports_dir = Path(
                            config_mgr.config.system.report_output_directory
                        )
                        reports_dir.mkdir(parents=True, exist_ok=True)
                        specs_file = reports_dir / f"system_specs_{hostname}.md"
                        with open_report_text(specs_file, reports_dir) as output:
                            output.write(forum_textarea.value)
                        ui.download(specs_file, filename=specs_file.name)
                        ui.notify(
                            f"Downloaded {specs_file.name} to your computer!",
                            type="positive",
                        )

                ui.button(
                    "Download Specs (.md)",
                    icon="download",
                    on_click=download_specs_action,
                ).props("dense color=primary text-xs")

                ui.button("Close", on_click=forum_dialog.close).props("flat dense")

        # =========================================================
        # TOP ACTION & STATUS BAR
        # =========================================================
        with ui.card().classes(
            "w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"
        ):
            with ui.row().classes(
                "justify-between items-center w-full flex-wrap gap-3"
            ):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("info", size="1.8rem").classes("text-slate-800")
                    with ui.column().classes("gap-0"):
                        ui.label(
                            "System Information & Environment Audit"
                        ).classes("text-xl font-bold text-slate-800")
                        ui.label(
                            "Platform telemetry, OpenZFS parity, and storage topology audit."
                        ).classes("text-xs text-slate-500")

                with ui.row().classes("items-center gap-2"):

                    async def open_forum_specs():
                        btn_specs.props("loading")
                        md_text = (
                            await SystemInfoCollector.build_forum_markdown_summary(
                                config_mgr, hal, chassis_engine
                            )
                        )
                        btn_specs.props(remove="loading")
                        forum_textarea.value = md_text
                        forum_dialog.open()

                    btn_specs = ui.button(
                        "Forum Specs (.md)",
                        icon="forum",
                        on_click=open_forum_specs,
                    ).props("dense flat color=secondary text-xs")

                    ui.button(
                        "Refresh Metrics",
                        icon="refresh",
                        on_click=lambda: render_metrics_cards.refresh(),
                    ).props("dense flat color=primary text-xs")

        # Dynamic Cards Container
        cards_container = ui.column().classes("w-full gap-4")

        @ui.refreshable
        async def render_metrics_cards():
            cards_container.clear()

            release, codename = SystemInfoCollector.get_truenas_release()
            is_truenas = "TrueNAS" in release
            kernel = SystemInfoCollector.get_kernel_info()
            uptime = SystemInfoCollector.get_uptime_string()
            cpu_model, cpu_cores = SystemInfoCollector.get_cpu_info()
            mem = SystemInfoCollector.get_memory_info()
            arc = SystemInfoCollector.get_zfs_arc_stats()
            zfs_parity = await SystemInfoCollector.get_zfs_parity_info()
            tools = await SystemInfoCollector.get_tool_versions()
            ctrls: List[
                StorageControllerInfo
            ] = await SystemInfoCollector.get_all_storage_controllers()
            container_env = SystemInfoCollector.get_container_environment()

            with cards_container:
                with ui.grid().classes(
                    "w-full grid-cols-1 md:grid-cols-2 gap-4 items-start"
                ):

                    # -------------------------------------------------------------
                    # CARD 1: HOST SYSTEM & PLATFORM
                    # -------------------------------------------------------------
                    with ui.card().classes(
                        "w-full p-4 bg-white border border-slate-300 shadow-sm"
                    ):
                        with ui.row().classes(
                            "items-center gap-2 mb-3 pb-2 border-b w-full"
                        ):
                            ui.icon("dns", size="1.4rem").classes("text-blue-700")
                            ui.label("Host System & Platform").classes(
                                "font-bold text-base text-slate-800"
                            )
                            ui.badge(codename, color="blue-8").props(
                                "text-color=white text-[10px] ml-auto"
                            )

                        def info_row(
                            label: str, val: str, is_mono: bool = False
                        ):
                            with ui.row().classes(
                                "justify-between items-center w-full py-1 text-xs border-b border-slate-100"
                            ):
                                ui.label(label).classes(
                                    "text-slate-600 font-semibold"
                                )
                                val_cls = (
                                    "font-mono font-bold text-blue-900"
                                    if is_mono
                                    else "font-semibold text-slate-800"
                                )
                                ui.label(val).classes(
                                    f"{val_cls} truncate max-w-[280px]"
                                )

                        info_row("Operating System", f"{release} ({codename})")
                        info_row("Host Linux Kernel", kernel, is_mono=True)
                        info_row(
                            "Processor (CPU)", f"{cpu_model} ({cpu_cores} Cores)"
                        )
                        info_row(
                            "Host System RAM",
                            f"{mem['total']} (Used: {mem['used']})",
                        )
                        info_row("System Uptime", uptime)

                    # -------------------------------------------------------------
                    # CARD 2: OPENZFS ABI & STORAGE PARITY
                    # -------------------------------------------------------------
                    with ui.card().classes(
                        "w-full p-4 bg-white border border-slate-300 shadow-sm"
                    ):
                        with ui.row().classes(
                            "items-center gap-2 mb-3 pb-2 border-b w-full"
                        ):
                            ui.icon("storage", size="1.4rem").classes(
                                "text-emerald-700"
                            )
                            ui.label("OpenZFS Storage Engine Parity").classes(
                                "font-bold text-base text-slate-800"
                            )

                            parity_col = (
                                "positive"
                                if zfs_parity["is_matched"]
                                else "warning"
                            )
                            ui.badge(
                                zfs_parity["status_text"], color=parity_col
                            ).props("text-color=white text-[10px] ml-auto")

                        info_row(
                            "ZFS Userspace Toolchain",
                            zfs_parity["userspace"],
                            is_mono=True,
                        )
                        info_row(
                            "ZFS Host Kernel Module",
                            zfs_parity["kernel"],
                            is_mono=True,
                        )
                        info_row(
                            "ABI Status",
                            "Zero Divergence (1:1 Matched)"
                            if zfs_parity["is_matched"]
                            else "Version Mismatch Detected",
                        )

                        if arc["available"]:
                            info_row(
                                "ZFS ARC Cache Size",
                                f"{arc['size']} (Target: {arc['max']})",
                                is_mono=True,
                            )
                            info_row(
                                "ARC Cache Hit Ratio",
                                arc["hit_ratio"],
                                is_mono=True,
                            )
                        else:
                            info_row(
                                "ZFS ARC Cache",
                                "Not available (/proc/spl unmounted)",
                            )

                    # -------------------------------------------------------------
                    # CARD 3: STORAGE DIAGNOSTICS TOOLCHAINS
                    # -------------------------------------------------------------
                    with ui.card().classes(
                        "w-full p-4 bg-white border border-slate-300 shadow-sm"
                    ):
                        with ui.row().classes(
                            "items-center gap-2 mb-3 pb-2 border-b w-full"
                        ):
                            ui.icon("build", size="1.4rem").classes(
                                "text-indigo-700"
                            )
                            ui.label("Storage Diagnostics Toolchains").classes(
                                "font-bold text-base text-slate-800"
                            )
                            ui.badge("Diagnostic Suite", color="indigo-8").props(
                                "text-color=white text-[10px] ml-auto"
                            )

                        info_row(
                            "smartmontools Version",
                            tools.get("smartmontools", "Unknown"),
                            is_mono=True,
                        )
                        info_row(
                            "nvme-cli Toolchain",
                            tools.get("nvme_cli", "Unknown"),
                            is_mono=True,
                        )
                        info_row(
                            "LSI SAS2 Controller Tool",
                            tools.get("sas2ircu", "Not present"),
                        )
                        info_row(
                            "LSI SAS3 Controller Tool",
                            tools.get("sas3ircu", "Not present"),
                        )
                        info_row(
                            "MegaRAID StorCLI Tool",
                            tools.get("storcli", "Not present"),
                        )

                    # -------------------------------------------------------------
                    # CARD 4: CONTAINER RUNTIME & SOCKETS
                    # -------------------------------------------------------------
                    with ui.card().classes(
                        "w-full p-4 bg-white border border-slate-300 shadow-sm"
                    ):
                        with ui.row().classes(
                            "items-center gap-2 mb-3 pb-2 border-b w-full"
                        ):
                            ui.icon("memory", size="1.4rem").classes(
                                "text-purple-700"
                            )
                            ui.label("Container Runtime & Sockets").classes(
                                "font-bold text-base text-slate-800"
                            )
                            ui.badge("Active Container", color="purple-8").props(
                                "text-color=white text-[10px] ml-auto"
                            )

                        info_row(
                            "Python Interpreter",
                            f"v{container_env['python_version']} (64-bit)",
                            is_mono=True,
                        )
                        info_row(
                            "Container Base Distribution",
                            container_env["debian_version"],
                        )
                        info_row(
                            "Container Network Mode",
                            container_env.get("network_mode", "Bridge (Port Mapped)"),
                        )
                        info_row(
                            "Host Web GUI URL",
                            container_env.get("web_url", "http://localhost:8085"),
                            is_mono=True,
                        )
                        if is_truenas:
                            info_row(
                                "TrueNAS Middleware Socket",
                                "Connected (/var/run/middleware)"
                                if container_env["middleware_socket"]
                                else "Disconnected",
                            )
                        info_row(
                            "Host Udev Database",
                            "Accessible (/run/udev)"
                            if container_env["udev_database"]
                            else "Unavailable",
                        )
                        info_row(
                            "RAM Scratch Directory (tmpfs)",
                            "512 MB Mounted (/tmp)",
                        )

                # =========================================================
                # CARD 5: DETECTED STORAGE CONTROLLERS & EXPANDER BACKPLANES
                # =========================================================
                with ui.card().classes(
                    "w-full p-5 bg-white border border-slate-300 shadow-sm gap-3"
                ):
                    with ui.row().classes(
                        "items-center justify-between w-full border-b pb-3"
                    ):
                        with ui.row().classes("items-center gap-2"):
                            ui.icon("developer_board", size="1.6rem").classes(
                                "text-blue-800"
                            )
                            with ui.column().classes("gap-0"):
                                ui.label(
                                    "Storage Controllers, Interfaces & Backplane Expanders"
                                ).classes("font-bold text-base text-slate-800")
                                ui.label(
                                    "All active and standby PCIe HBAs, motherboard SATA, NVMe, and SAS expanders."
                                ).classes("text-xs text-slate-500")

                        ui.badge(
                            f"{len(ctrls)} Controllers Discovered", color="blue-9"
                        ).props("text-color=white text-xs")

                    if not ctrls:
                        ui.label(
                            "No discrete storage controllers discovered."
                        ).classes("text-xs text-slate-500 italic")
                    else:
                        with ui.column().classes("w-full gap-2"):
                            for c in ctrls:
                                card_bg = (
                                    "bg-green-50 border-green-200"
                                    if c.is_active
                                    else "bg-slate-50 border-slate-200"
                                )
                                if c.is_active:
                                    stat_badge = f"Active ({c.drive_count} Drives)"
                                    stat_col = "positive"
                                elif (
                                    "nvme" in c.controller_type.lower()
                                    or "ahci" in c.controller_type.lower()
                                ):
                                    stat_badge = "Onboard Controller (Idle)"
                                    stat_col = "slate"
                                else:
                                    stat_badge = "Standby / External Card"
                                    stat_col = "slate"

                                with ui.card().classes(
                                    f"w-full p-3 border {card_bg} rounded shadow-2xs gap-1"
                                ):
                                    with ui.row().classes(
                                        "justify-between items-center w-full flex-wrap gap-2"
                                    ):
                                        with ui.row().classes(
                                            "items-center gap-2"
                                        ):
                                            icon_name = (
                                                "memory"
                                                if "nvme"
                                                in c.controller_type.lower()
                                                else "storage"
                                            )
                                            ui.icon(
                                                icon_name, size="1.2rem"
                                            ).classes("text-blue-700")
                                            ui.label(c.name).classes(
                                                "font-bold text-xs text-slate-800"
                                            )
                                            if c.pcie_slot:
                                                ui.badge(
                                                    f"PCIe {c.pcie_slot}",
                                                    color="slate",
                                                ).props(
                                                    "text-color=white text-[9px]"
                                                )

                                        ui.badge(
                                            stat_badge, color=stat_col
                                        ).props("text-color=white text-[10px]")

                                    with ui.row().classes(
                                        "w-full gap-4 text-[11px] text-slate-600 flex-wrap mt-1"
                                    ):
                                        ui.label(f"Type: {c.controller_type}")
                                        if c.firmware_version:
                                            ui.label(
                                                f"Firmware: {c.firmware_version}"
                                            ).classes("font-mono font-semibold")
                                        if c.bios_version:
                                            ui.label(
                                                f"BIOS: {c.bios_version}"
                                            ).classes("font-mono")
                                        if c.enclosures:
                                            ui.label(
                                                f"Enclosures: {', '.join(c.enclosures)}"
                                            ).classes(
                                                "font-semibold text-blue-900"
                                            )

                                    if c.expanders:
                                        with ui.row().classes(
                                            "w-full items-center gap-2 mt-1"
                                        ):
                                            ui.icon(
                                                "alt_route", size="1rem"
                                            ).classes("text-indigo-600")
                                            ui.label(
                                                f"Backplane Expanders: {', '.join(c.expanders)}"
                                            ).classes(
                                                "text-[10px] font-mono font-bold text-indigo-900 bg-indigo-50 px-2 py-0.5 rounded border border-indigo-200"
                                            )

                # =========================================================
                # CARD 6: TRUENAS CONFIGURATION & SECRET SEED BACKUP
                # (Rendered exclusively on TrueNAS hosts)
                # =========================================================
                if is_truenas:
                    with ui.card().classes(
                        "w-full p-5 bg-white border border-slate-300 shadow-sm gap-3 mt-2"
                    ):
                        with ui.row().classes(
                            "items-center justify-between w-full border-b pb-3"
                        ):
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("vpn_key", size="1.6rem").classes(
                                    "text-amber-600"
                                )
                                with ui.column().classes("gap-0"):
                                    ui.label(
                                        "TrueNAS Configuration & Security Keys Backup"
                                    ).classes("font-bold text-base text-slate-800")
                                    ui.label(
                                        "Disaster recovery archive containing database and encryption seed."
                                    ).classes("text-xs text-slate-500")

                            ui.badge("Disaster Recovery", color="amber-9").props(
                                "text-color=white text-xs"
                            )

                        ui.label(
                            "This tool packages your TrueNAS configuration database (/data/freenas-v1.db) and optionally "
                            "the master encryption seed (/data/pwenc_secret) into a compressed .tar.gz bundle. "
                            "The archive is prepared in memory for download and is not saved to the reports directory. "
                            "Verify the download and store it securely; the archive is not encrypted."
                        ).classes("text-xs text-slate-600 leading-relaxed")

                        with ui.row().classes(
                            "w-full items-center justify-between p-3 bg-slate-50 rounded border border-slate-200 mt-2 flex-wrap gap-4"
                        ):
                            with ui.column().classes("gap-0"):
                                ui.checkbox(
                                    "Include Password Encryption Seed (pwenc_secret)",
                                    value=state["include_secret"],
                                ).bind_value(state, "include_secret").props(
                                    "dense text-xs"
                                )

                                ui.label(
                                    "Warning: Including pwenc_secret contains keys that can decrypt passwords and datasets. Store safely."
                                ).classes("text-[11px] text-amber-800 italic mt-1")

                            async def trigger_backup_download():
                                btn_backup.props("loading")
                                success, msg, filename, backup_data = (
                                    await SystemInfoCollector.generate_truenas_backup(
                                        include_secret=state["include_secret"]
                                    )
                                )
                                btn_backup.props(remove="loading")

                                if success and filename and backup_data:
                                    ui.download(
                                        backup_data, filename=filename, media_type="application/gzip"
                                    )
                                    state["last_backup_status"] = "Download requested. Verify it was saved securely."
                                    status_label.set_text(state["last_backup_status"])
                                    ui.notify(state["last_backup_status"], type="info", persist=True)
                                else:
                                    state["last_backup_status"] = f"Failed: {msg}"
                                    status_label.set_text(f"Failed: {msg}")
                                    ui.notify(
                                        f"Backup Error: {msg}", type="negative"
                                    )

                            btn_backup = ui.button(
                                "Download TrueNAS Backup (.tar.gz)",
                                icon="download",
                                on_click=trigger_backup_download,
                            ).props("dense color=primary text-xs")

                        status_label = ui.label(
                            state["last_backup_status"]
                        ).classes("text-xs text-slate-500 font-mono italic mt-1")

        ui.timer(0.2, render_metrics_cards, once=True)
