from nicegui import ui
from src.config.manager import ConfigManager
from src.config.models import CustomDriveOverride
from src.hal.base import StorageHardwareBackend, DiskTelemetry


def render_custom_drives_view(config_mgr: ConfigManager, hal: StorageHardwareBackend):
    config = config_mgr.config

    # In-memory local state (prevents re-querying hardware on clicks or keystrokes)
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
                            ui.notify("Custom drive overrides saved and synchronized to multi_report_config.txt!", type="positive")
                        )
                    ).props("dense color=primary")

            with ui.column().classes("w-full mt-2"):
                ui.label(
                    "Offsets acknowledge known sector defects so your system tracks future increases without triggering false alarms. "
                    "Only drives with detected bad sectors or active baselines are shown below."
                ).classes("text-xs text-slate-600 mb-2")

                with ui.row().classes("w-full items-center justify-between gap-4 flex-wrap"):
                    search_input = ui.input(placeholder="Search serial, device (/dev/sda), or model...").classes("w-80").props("dense outlined clearable")
                    search_input.on_value_change(lambda e: (state.update(query=(e.value or "").strip().lower()), render_cards()))

                    show_all_cb = ui.checkbox("Show healthy drives (0 defects)", value=False).props("dense")
                    show_all_cb.on_value_change(lambda e: (state.update(show_all_healthy=e.value), render_cards()))

        # Cards Display Container
        cards_container = ui.column().classes("w-full gap-4")

        def render_cards():
            """Filters and renders cards completely in-memory (0ms hardware latency)."""
            cards_container.clear()
            q = state["query"]
            show_all = state["show_all_healthy"]

            # Filter drives
            problem_or_matching = []
            for d in state["disks"]:
                sn = d.serial
                raw_realloc = d.reallocated_sectors
                has_offset = sn in config.custom_drives and config.custom_drives[sn].reallocated_sectors_offset > 0
                has_defects = raw_realloc > 0 or has_offset

                # Only include problem drives unless user specifically checks "show all healthy"
                if not show_all and not has_defects:
                    continue

                # Apply text search filter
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
                            ui.label("All monitored drives have zero reallocated sectors. No defect baselines needed.").classes("font-bold text-sm")
                    return

                # Sort: Unacknowledged defects first, then acknowledged, then healthy
                for disk in problem_or_matching:
                    sn = disk.serial
                    raw_realloc = disk.reallocated_sectors

                    if sn not in config.custom_drives:
                        config.custom_drives[sn] = CustomDriveOverride(reallocated_sectors_offset=0)

                    override_obj = config.custom_drives[sn]
                    init_offset = override_obj.reallocated_sectors_offset
                    init_net = max(0, raw_realloc - init_offset)

                    # Determine initial visual style
                    if raw_realloc == 0:
                        border_cls = "border-slate-200"
                        init_badge = ("HEALTHY (0 DEFECTS)", "positive")
                    elif init_net == 0:
                        border_cls = "border-amber-400 border-2"
                        init_badge = (f"ACKNOWLEDGED BASELINE ({raw_realloc} SECTORS)", "warning")
                    else:
                        border_cls = "border-red-500 border-2"
                        init_badge = (f"UNACKNOWLEDGED DEFECTS (+{init_net} NET)", "negative")

                    # Individual Drive Card
                    card = ui.card().classes(f"w-full p-4 bg-white border {border_cls} shadow-sm transition-all duration-200")
                    with card:
                        # Header Row
                        with ui.row().classes("justify-between items-center w-full border-b pb-2 mb-3"):
                            with ui.row().classes("items-center gap-3"):
                                ui.icon("hard_drive", size="1.6rem").classes("text-blue-700")
                                with ui.column().classes("gap-0"):
                                    ui.label(f"/dev/{disk.name} — {disk.model}").classes("font-bold text-base text-slate-800")
                                    ui.label(f"Serial: {disk.serial} | Capacity: {disk.capacity_human} | Pool: {disk.pool or 'No Pool'}").classes("font-mono text-xs text-slate-500")

                            status_badge = ui.badge(init_badge[0], color=init_badge[1]).props("text-color=white text-xs")

                        # Baseline Control Row
                        with ui.row().classes("w-full items-center justify-between p-3 bg-slate-50 rounded border border-slate-200 flex-wrap gap-4"):
                            with ui.column().classes("gap-0"):
                                ui.label("Reallocated Sector Offset (05)").classes("font-bold text-sm text-slate-800")
                                ui.label("Current Live S.M.A.R.T. Raw Count:").classes("text-xs text-slate-500")
                                ui.label(f"{raw_realloc} Sectors").classes("text-sm font-mono font-bold text-slate-800")

                            # Reactive in-place UI updater (Zero reloads, 0ms latency)
                            def update_card_visuals(new_val, r_cnt=raw_realloc, obj=override_obj, b_ui=status_badge, c_ui=card):
                                try:
                                    val_int = int(new_val or 0)
                                except (ValueError, TypeError):
                                    val_int = 0
                                obj.reallocated_sectors_offset = val_int
                                net = max(0, r_cnt - val_int)

                                if r_cnt == 0:
                                    b_ui.set_text("HEALTHY (0 DEFECTS)")
                                    b_ui.props("color=positive text-color=white text-xs")
                                    net_ui.set_text("0 Sectors")
                                    net_ui.classes(replace="text-sm font-mono text-green-700")
                                    c_ui.classes(replace="w-full p-4 bg-white border border-slate-200 shadow-sm")
                                elif net == 0:
                                    b_ui.set_text(f"ACKNOWLEDGED BASELINE ({r_cnt} SECTORS)")
                                    b_ui.props("color=warning text-color=white text-xs")
                                    net_ui.set_text("0 Sectors (Clean)")
                                    net_ui.classes(replace="text-sm font-mono text-green-700 font-bold")
                                    c_ui.classes(replace="w-full p-4 bg-white border-2 border-amber-400 shadow-sm")
                                else:
                                    b_ui.set_text(f"UNACKNOWLEDGED DEFECTS (+{net} NET)")
                                    b_ui.props("color=negative text-color=white text-xs")
                                    net_ui.set_text(f"+{net} Sectors")
                                    net_ui.classes(replace="text-sm font-mono text-red-700 font-bold")
                                    c_ui.classes(replace="w-full p-4 bg-white border-2 border-red-500 shadow-sm")

                            with ui.row().classes("items-center gap-3"):
                                ui.label("Offset Value:").classes("text-xs font-semibold text-slate-700")
                                offset_input = ui.number(
                                    value=init_offset,
                                    min=0,
                                    max=10000,
                                    on_change=lambda e: update_card_visuals(e.value)
                                ).classes("w-24").props("dense outlined text-xs")

                                def set_raw_action(r_cnt=raw_realloc, inp=offset_input):
                                    inp.value = r_cnt
                                    update_card_visuals(r_cnt)

                                ui.button(
                                    f"Set Offset = Raw ({raw_realloc})",
                                    icon="check_circle",
                                    on_click=set_raw_action
                                ).props("dense flat color=amber-9 text-xs").tooltip("Zero out alarm by matching offset to current raw count")

                                def clear_action(inp=offset_input):
                                    inp.value = 0
                                    update_card_visuals(0)

                                ui.button("Reset", icon="refresh", on_click=clear_action).props("dense flat color=slate text-xs")

                            with ui.column().classes("items-end gap-0"):
                                ui.label("Monitored Net Alarm Value:").classes("text-xs text-slate-500")
                                net_init_col = "text-green-700 font-bold" if init_net == 0 else "text-red-700 font-bold"
                                net_ui = ui.label(f"{init_net} Sectors" if init_net > 0 else "0 Sectors (Clean)").classes(f"text-sm font-mono {net_init_col}")

        # Initial hardware probe once on mount
        async def initial_hardware_probe():
            state["disks"] = await hal.get_disks()
            render_cards()

        ui.timer(0.1, initial_hardware_probe, once=True)
