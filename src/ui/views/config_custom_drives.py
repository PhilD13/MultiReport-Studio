"""
src/ui/views/config_custom_drives.py
Custom drive defect baselines and offsets for Reallocated Sectors (05)
and Command Timeouts (188). Allows acknowledging historical quirks without triggering false alarms.
"""

from nicegui import ui
from src.config.manager import ConfigManager
from src.config.models import CustomDriveOverride
from src.hal.base import StorageHardwareBackend, DiskTelemetry


def render_custom_drives_view(config_mgr: ConfigManager, hal: StorageHardwareBackend):
    config = config_mgr.config

    state = {
        "disks": [],
        "query": "",
        "show_all_healthy": False,
    }

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar Card
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("storage", size="1.8rem").classes("text-slate-800")
                    ui.label("Custom Drive Overrides & Defect Baselines").classes("text-xl font-bold text-slate-800")

                with ui.row().classes("items-center gap-2"):
                    async def force_hardware_rescan():
                        rescan_btn.props("loading")
                        state["disks"] = await hal.get_disks()
                        rescan_btn.props(remove="loading")
                        ui.notify("Hardware re-scan complete.", type="info")
                        render_cards()

                    rescan_btn = ui.button("Re-Scan Hardware", icon="refresh", on_click=force_hardware_rescan).props("dense flat color=secondary")

                    ui.button(
                        "Save Overrides",
                        icon="save",
                        on_click=lambda: (
                            config_mgr.save(),
                            ui.notify("Custom drive overrides saved and synchronized!", type="positive")
                        )
                    ).props("dense color=primary")

            with ui.column().classes("w-full mt-2"):
                ui.label(
                    "Offsets acknowledge known past sector defects (Attribute 05) or historical command timeouts (Attribute 188) "
                    "so Multi-Report tracks future increases without triggering false alarms."
                ).classes("text-xs text-slate-600 mb-2")

                with ui.row().classes("w-full items-center justify-between gap-4 flex-wrap"):
                    search_input = ui.input(placeholder="Search serial, device (/dev/sda), or model...").classes("w-80").props("dense outlined clearable")
                    search_input.on_value_change(lambda e: (state.update(query=(e.value or "").strip().lower()), render_cards()))

                    show_all_cb = ui.checkbox("Show all drives (including 0 defects)", value=False).props("dense")
                    show_all_cb.on_value_change(lambda e: (state.update(show_all_healthy=e.value), render_cards()))

        # Cards Display Container
        cards_container = ui.column().classes("w-full gap-4")

        def render_cards():
            cards_container.clear()
            q = state["query"]
            show_all = state["show_all_healthy"]

            problem_or_matching = []
            for d in state["disks"]:
                sn = d.serial
                raw_realloc = d.reallocated_sectors
                raw_to = getattr(d, "command_timeouts", 0)

                override_entry = config.custom_drives.get(sn)
                realloc_offset = override_entry.reallocated_sectors_offset if override_entry else 0
                to_offset = override_entry.command_timeouts_offset if override_entry else 0

                has_realloc_issues = raw_realloc > 0 or realloc_offset > 0
                has_to_issues = raw_to > 0 or to_offset > 0
                has_any_issues = has_realloc_issues or has_to_issues

                if not show_all and not has_any_issues:
                    continue

                if q and not (q in sn.lower() or q in d.name.lower() or q in d.model.lower()):
                    continue

                problem_or_matching.append(d)

            with cards_container:
                if not state["disks"]:
                    with ui.card().classes("w-full p-6 text-slate-500 italic text-center"):
                        ui.label("Scanning hardware disks...").classes("text-sm")
                    return

                if not problem_or_matching:
                    with ui.card().classes("w-full p-6 bg-green-50 border border-green-200 text-center"):
                        with ui.row().classes("justify-center items-center gap-2 text-green-800"):
                            ui.icon("check_circle", size="1.6rem")
                            ui.label("All monitored drives have zero defects and zero command timeouts. No baselines needed.").classes("font-bold text-sm")
                    return

                for disk in problem_or_matching:
                    sn = disk.serial
                    raw_realloc = disk.reallocated_sectors
                    raw_to = getattr(disk, "command_timeouts", 0)

                    if sn not in config.custom_drives:
                        config.custom_drives[sn] = CustomDriveOverride(
                            reallocated_sectors_offset=0,
                            command_timeouts_offset=0,
                        )

                    override_obj = config.custom_drives[sn]
                    init_realloc_offset = override_obj.reallocated_sectors_offset
                    init_to_offset = override_obj.command_timeouts_offset

                    net_realloc = max(0, raw_realloc - init_realloc_offset)
                    net_to = max(0, raw_to - init_to_offset)

                    # Determine initial card border styling
                    if net_realloc > 0:
                        border_cls = "border-red-500 border-2"
                        badge_text = f"UNACKNOWLEDGED SECTORS (+{net_realloc} NET)"
                        badge_color = "negative"
                    elif net_to > (getattr(config.global_drive_settings.hdd, "cmd_timeout_warn", 5) or 1):
                        border_cls = "border-amber-500 border-2"
                        badge_text = f"TIMEOUT WARNING (+{net_to} NET)"
                        badge_color = "warning"
                    elif (raw_realloc > 0 and net_realloc == 0) or (raw_to > 0 and net_to == 0):
                        border_cls = "border-amber-400 border-2"
                        badge_text = "ACKNOWLEDGED BASELINE"
                        badge_color = "warning"
                    else:
                        border_cls = "border-slate-200"
                        badge_text = "HEALTHY"
                        badge_color = "positive"

                    card = ui.card().classes(f"w-full p-4 bg-white border {border_cls} shadow-sm transition-all duration-200 gap-3")
                    with card:
                        # Header Row
                        with ui.row().classes("justify-between items-center w-full border-b pb-2"):
                            with ui.row().classes("items-center gap-3"):
                                ui.icon("hard_drive", size="1.6rem").classes("text-blue-700")
                                with ui.column().classes("gap-0"):
                                    ui.label(f"/dev/{disk.name} — {disk.model}").classes("font-bold text-base text-slate-800")
                                    ui.label(f"Serial: {disk.serial} | Capacity: {disk.capacity_human} | Pool: {disk.pool or 'No Pool'}").classes("font-mono text-xs text-slate-500")

                            status_badge = ui.badge(badge_text, color=badge_color).props("text-color=white text-xs")

                        # Reallocated Sectors (Attribute 05) Section
                        with ui.row().classes("w-full items-center justify-between p-3 bg-slate-50 rounded border border-slate-200 flex-wrap gap-4"):
                            with ui.column().classes("gap-0 w-64"):
                                ui.label("Reallocated Sector Offset (05)").classes("font-bold text-sm text-slate-800")
                                ui.label(f"Live S.M.A.R.T. Raw: {raw_realloc} Sectors").classes("text-xs text-slate-500 font-mono")

                            def update_realloc_visuals(new_val, r_cnt=raw_realloc, obj=override_obj):
                                try:
                                    val_int = int(new_val or 0)
                                except (ValueError, TypeError):
                                    val_int = 0
                                obj.reallocated_sectors_offset = val_int
                                net = max(0, r_cnt - val_int)

                                if net == 0 and r_cnt > 0:
                                    realloc_net_ui.set_text(f"0 Sectors [Ack {r_cnt}]")
                                    realloc_net_ui.classes(replace="text-sm font-mono text-amber-700 font-bold")
                                elif net > 0:
                                    realloc_net_ui.set_text(f"+{net} Sectors")
                                    realloc_net_ui.classes(replace="text-sm font-mono text-red-700 font-bold")
                                else:
                                    realloc_net_ui.set_text("0 Sectors (Clean)")
                                    realloc_net_ui.classes(replace="text-sm font-mono text-green-700 font-bold")

                            with ui.row().classes("items-center gap-3"):
                                ui.label("Offset:").classes("text-xs font-semibold text-slate-700")
                                realloc_input = ui.number(
                                    value=init_realloc_offset,
                                    min=0,
                                    max=10000,
                                    on_change=lambda e: update_realloc_visuals(e.value)
                                ).classes("w-24").props("dense outlined text-xs")

                                def set_realloc_raw(r_cnt=raw_realloc, inp=realloc_input):
                                    inp.value = r_cnt
                                    update_realloc_visuals(r_cnt)

                                ui.button(
                                    f"Set Offset = Raw ({raw_realloc})",
                                    icon="check_circle",
                                    on_click=set_realloc_raw
                                ).props("dense flat color=amber-9 text-xs").tooltip("Acknowledge known bad sectors")

                                def clear_realloc(inp=realloc_input):
                                    inp.value = 0
                                    update_realloc_visuals(0)

                                ui.button("Reset", icon="refresh", on_click=clear_realloc).props("dense flat color=slate text-xs")

                            with ui.column().classes("items-end gap-0 min-w-[140px]"):
                                ui.label("Net Monitored Defect:").classes("text-xs text-slate-500")
                                r_net_col = "text-amber-700 font-bold" if (raw_realloc > 0 and net_realloc == 0) else ("text-red-700 font-bold" if net_realloc > 0 else "text-green-700 font-bold")
                                r_net_disp = f"0 Sectors [Ack {raw_realloc}]" if (raw_realloc > 0 and net_realloc == 0) else (f"+{net_realloc} Sectors" if net_realloc > 0 else "0 Sectors (Clean)")
                                realloc_net_ui = ui.label(r_net_disp).classes(f"text-sm font-mono {r_net_col}")

                        # Command Timeouts (Attribute 188) Section
                        with ui.row().classes("w-full items-center justify-between p-3 bg-slate-50 rounded border border-slate-200 flex-wrap gap-4"):
                            with ui.column().classes("gap-0 w-64"):
                                ui.label("Command Timeout Offset (188)").classes("font-bold text-sm text-slate-800")
                                ui.label(f"Live S.M.A.R.T. Raw: {raw_to} Timeouts").classes("text-xs text-slate-500 font-mono")

                            def update_to_visuals(new_val, to_cnt=raw_to, obj=override_obj):
                                try:
                                    val_int = int(new_val or 0)
                                except (ValueError, TypeError):
                                    val_int = 0
                                obj.command_timeouts_offset = val_int
                                net = max(0, to_cnt - val_int)

                                if net == 0 and to_cnt > 0:
                                    to_net_ui.set_text(f"0 Timeouts [Ack {to_cnt}]")
                                    to_net_ui.classes(replace="text-sm font-mono text-amber-700 font-bold")
                                elif net > 0:
                                    to_net_ui.set_text(f"+{net} Timeouts")
                                    to_net_ui.classes(replace="text-sm font-mono text-amber-800 font-bold")
                                else:
                                    to_net_ui.set_text("0 Timeouts (Clean)")
                                    to_net_ui.classes(replace="text-sm font-mono text-green-700 font-bold")

                            with ui.row().classes("items-center gap-3"):
                                ui.label("Offset:").classes("text-xs font-semibold text-slate-700")
                                to_input = ui.number(
                                    value=init_to_offset,
                                    min=0,
                                    max=10000,
                                    on_change=lambda e: update_to_visuals(e.value)
                                ).classes("w-24").props("dense outlined text-xs")

                                def set_to_raw(to_cnt=raw_to, inp=to_input):
                                    inp.value = to_cnt
                                    update_to_visuals(to_cnt)

                                ui.button(
                                    f"Set Offset = Raw ({raw_to})",
                                    icon="check_circle",
                                    on_click=set_to_raw
                                ).props("dense flat color=amber-9 text-xs").tooltip("Acknowledge historical timeouts from previous chassis")

                                def clear_to(inp=to_input):
                                    inp.value = 0
                                    update_to_visuals(0)

                                ui.button("Reset", icon="refresh", on_click=clear_to).props("dense flat color=slate text-xs")

                            with ui.column().classes("items-end gap-0 min-w-[140px]"):
                                ui.label("Net Monitored Timeouts:").classes("text-xs text-slate-500")
                                to_net_col = "text-amber-700 font-bold" if (raw_to > 0 and net_to == 0) else ("text-amber-800 font-bold" if net_to > 0 else "text-green-700 font-bold")
                                to_net_disp = f"0 Timeouts [Ack {raw_to}]" if (raw_to > 0 and net_to == 0) else (f"+{net_to} Timeouts" if net_to > 0 else "0 Timeouts (Clean)")
                                to_net_ui = ui.label(to_net_disp).classes(f"text-sm font-mono {to_net_col}")

        async def initial_hardware_probe():
            state["disks"] = await hal.get_disks()
            render_cards()

        ui.timer(0.1, initial_hardware_probe, once=True)
