"""
src/ui/views/config_custom_drives.py
Custom drive defect baselines and offsets for Reallocated Sectors (05),
Current Pending Sectors (197), Offline Uncorrectables (198),
UltraDMA CRC Errors (199), and Command Timeouts (188).
Allows acknowledging historical hardware quirks without triggering false alarms.
"""

from typing import Tuple
from nicegui import ui
from src.config.manager import ConfigManager
from src.config.models import CustomDriveOverride
from src.hal.base import StorageHardwareBackend, DiskTelemetry
from src.core.chassis.locator import normalize_serial


def evaluate_card_status(disk: DiskTelemetry, override_obj: CustomDriveOverride, config) -> Tuple[str, str, str]:
    """
    Evaluates card header badge text, color, and border class based on net defects and thresholds.
    Differentiates between CRITICAL (red), WARNING (yellow), ACKNOWLEDGED (amber), and HEALTHY (green).
    """
    cur_realloc = disk.reallocated_sectors
    cur_pending = disk.current_pending_sectors
    cur_unc = disk.offline_uncorrectable
    cur_udma = disk.udma_crc_errors
    cur_to = getattr(disk, "command_timeouts", 0)

    n_realloc = max(0, cur_realloc - getattr(override_obj, "reallocated_sectors_offset", 0))
    n_pending = max(0, cur_pending - getattr(override_obj, "pending_sectors_offset", 0))
    n_unc = max(0, cur_unc - getattr(override_obj, "offline_unc_offset", 0))
    n_udma = max(0, cur_udma - getattr(override_obj, "udma_crc_offset", 0))
    n_to = max(0, cur_to - getattr(override_obj, "command_timeouts_offset", 0))

    ack_r = (cur_realloc > 0 and n_realloc == 0)
    ack_p = (cur_pending > 0 and n_pending == 0)
    ack_u = (cur_unc > 0 and n_unc == 0)
    ack_udma = (cur_udma > 0 and n_udma == 0)
    ack_to = (cur_to > 0 and n_to == 0)
    is_ack_any = ack_r or ack_p or ack_u or ack_udma or ack_to

    crit_udma = getattr(config.global_drive_settings.hdd, "udma_crc_crit", 10) or 10
    crit_to = getattr(config.global_drive_settings.hdd, "cmd_timeout_crit", 10) or 10
    warn_udma = getattr(config.global_drive_settings.hdd, "udma_crc_warn", 1) or 1
    warn_to = getattr(config.global_drive_settings.hdd, "cmd_timeout_warn", 5) or 1

    unack_faults = []
    if n_pending > 0:
        unack_faults.append(f"P:{n_pending}")
    if n_realloc > 0:
        unack_faults.append(f"R:{n_realloc}")
    if n_unc > 0:
        unack_faults.append(f"U:{n_unc}")
    if n_udma > 0:
        unack_faults.append(f"CRC:{n_udma}")
    if n_to > 0:
        unack_faults.append(f"TO:{n_to}")

    # Critical conditions: any unacknowledged sector defects, or CRC/Timeouts exceeding critical limit
    is_critical = (
        n_realloc > 0
        or n_pending > 0
        or n_unc > 0
        or n_udma >= crit_udma
        or n_to >= crit_to
    )

    is_warning = (
        not is_critical and (n_udma >= warn_udma or n_to >= warn_to)
    )

    if is_critical:
        fault_str = " / ".join(unack_faults)
        badge_text = f"CRITICAL HARDWARE FAULT ({fault_str})"
        badge_color = "negative"
        border_cls = "border-red-500 border-2"
    elif is_warning:
        fault_str = " / ".join(unack_faults)
        badge_text = f"HARDWARE WARNING ({fault_str})"
        badge_color = "warning"
        border_cls = "border-amber-500 border-2"
    elif is_ack_any:
        badge_text = "ACKNOWLEDGED BASELINE"
        badge_color = "warning"
        border_cls = "border-amber-400 border-2"
    else:
        badge_text = "HEALTHY"
        badge_color = "positive"
        border_cls = "border-slate-200"

    return badge_text, badge_color, border_cls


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

                    def save_all_overrides():
                        save_btn.props("loading")
                        ok = config_mgr.save()
                        save_btn.props(remove="loading")
                        if ok:
                            ui.notify("Custom drive overrides saved and synchronized to disk!", type="positive")
                            render_cards()
                        else:
                            ui.notify("Failed to save master_config.json! Check file permissions.", type="negative")

                    save_btn = ui.button("Save Overrides", icon="save", on_click=save_all_overrides).props("dense color=primary")

            with ui.column().classes("w-full mt-2"):
                ui.label(
                    "Offsets acknowledge known past sector defects (05, 197, 198), historical cable errors (199), "
                    "or previous controller command timeouts (188) so Multi-Report tracks future increases without triggering false alarms."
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
                sn_clean = normalize_serial(d.serial)
                raw_realloc = d.reallocated_sectors
                raw_pending = d.current_pending_sectors
                raw_unc = d.offline_uncorrectable
                raw_udma = d.udma_crc_errors
                raw_to = getattr(d, "command_timeouts", 0)

                override_entry = config.custom_drives.get(sn_clean)
                realloc_offset = getattr(override_entry, "reallocated_sectors_offset", 0) if override_entry else 0
                pending_offset = getattr(override_entry, "pending_sectors_offset", 0) if override_entry else 0
                unc_offset = getattr(override_entry, "offline_unc_offset", 0) if override_entry else 0
                udma_offset = getattr(override_entry, "udma_crc_offset", 0) if override_entry else 0
                to_offset = getattr(override_entry, "command_timeouts_offset", 0) if override_entry else 0

                has_realloc_issues = raw_realloc > 0 or realloc_offset > 0
                has_pending_issues = raw_pending > 0 or pending_offset > 0
                has_unc_issues = raw_unc > 0 or unc_offset > 0
                has_udma_issues = raw_udma > 0 or udma_offset > 0
                has_to_issues = raw_to > 0 or to_offset > 0

                has_any_issues = (
                    has_realloc_issues or has_pending_issues or has_unc_issues or has_udma_issues or has_to_issues
                )

                if not show_all and not has_any_issues:
                    continue

                if q and not (q in sn_clean.lower() or q in d.name.lower() or q in d.model.lower()):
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
                            ui.label("All monitored drives have zero defects, zero pending sectors, and zero timeouts. No baselines needed.").classes("font-bold text-sm")
                    return

                for disk in problem_or_matching:
                    sn = normalize_serial(disk.serial)
                    raw_realloc = disk.reallocated_sectors
                    raw_pending = disk.current_pending_sectors
                    raw_unc = disk.offline_uncorrectable
                    raw_udma = disk.udma_crc_errors
                    raw_to = getattr(disk, "command_timeouts", 0)

                    if sn not in config.custom_drives:
                        config.custom_drives[sn] = CustomDriveOverride(
                            reallocated_sectors_offset=0,
                            pending_sectors_offset=0,
                            offline_unc_offset=0,
                            udma_crc_offset=0,
                            command_timeouts_offset=0,
                        )

                    override_obj = config.custom_drives[sn]
                    init_realloc_offset = getattr(override_obj, "reallocated_sectors_offset", 0)
                    init_pending_offset = getattr(override_obj, "pending_sectors_offset", 0)
                    init_unc_offset = getattr(override_obj, "offline_unc_offset", 0)
                    init_udma_offset = getattr(override_obj, "udma_crc_offset", 0)
                    init_to_offset = getattr(override_obj, "command_timeouts_offset", 0)

                    # Initial card header evaluation
                    badge_text, badge_color, border_cls = evaluate_card_status(disk, override_obj, config)

                    card = ui.card().classes(f"w-full p-4 bg-white border {border_cls} shadow-sm transition-all duration-200 gap-3")
                    with card:
                        # Header Row
                        with ui.row().classes("justify-between items-center w-full border-b pb-2"):
                            with ui.row().classes("items-center gap-3"):
                                ui.icon("hard_drive", size="1.6rem").classes("text-blue-700")
                                with ui.column().classes("gap-0"):
                                    ui.label(f"/dev/{disk.name} — {disk.model}").classes("font-bold text-base text-slate-800")
                                    ui.label(f"Serial: {sn} | Capacity: {disk.capacity_human} | Pool: {disk.pool or 'No Pool'}").classes("font-mono text-xs text-slate-500")

                            header_badge = ui.badge(badge_text, color=badge_color).props("text-color=white text-xs")

                        def update_card_header_state(
                            current_disk=disk,
                            target_override=override_obj,
                            badge_ui=header_badge,
                            card_ui=card,
                        ):
                            b_text, b_color, b_border = evaluate_card_status(current_disk, target_override, config)
                            badge_ui.set_text(b_text)
                            badge_ui.props(f"color={b_color}")
                            card_ui.classes(replace=b_border)

                        # Explicitly bind target parameters into closure defaults to eliminate late-binding
                        def render_attribute_row(
                            title: str,
                            attr_field: str,
                            raw_val: int,
                            init_offset: int,
                            target_override=override_obj,
                            unit_label: str = "Defects",
                            warn_limit: int = 1,
                        ):
                            with ui.row().classes("w-full items-center justify-between p-2.5 bg-slate-50 rounded border border-slate-200 flex-wrap gap-3"):
                                with ui.column().classes("gap-0 w-64"):
                                    ui.label(title).classes("font-bold text-xs text-slate-800")
                                    ui.label(f"Live S.M.A.R.T. Raw: {raw_val} {unit_label}").classes("text-[11px] text-slate-500 font-mono")

                                def update_row_visuals(
                                    new_val,
                                    target_obj=target_override,
                                    field_name=attr_field,
                                    r_val=raw_val,
                                    u_label=unit_label,
                                    w_limit=warn_limit,
                                ):
                                    try:
                                        val_int = int(new_val or 0)
                                    except (ValueError, TypeError):
                                        val_int = 0
                                    setattr(target_obj, field_name, val_int)
                                    net = max(0, r_val - val_int)

                                    if net == 0 and r_val > 0:
                                        net_ui.set_text(f"0 {u_label} [Ack {r_val}]")
                                        net_ui.classes(replace="text-xs font-mono text-amber-700 font-bold")
                                    elif net >= w_limit:
                                        net_ui.set_text(f"+{net} {u_label}")
                                        net_ui.classes(replace="text-xs font-mono text-red-700 font-bold")
                                    else:
                                        net_ui.set_text(f"0 {u_label} (Clean)")
                                        net_ui.classes(replace="text-xs font-mono text-green-700 font-bold")

                                    update_card_header_state()

                                with ui.row().classes("items-center gap-2"):
                                    ui.label("Offset:").classes("text-xs font-semibold text-slate-700")
                                    num_input = ui.number(
                                        value=init_offset,
                                        min=0,
                                        max=100000,
                                        on_change=lambda e, fn=update_row_visuals: fn(e.value)
                                    ).classes("w-24").props("dense outlined text-xs")

                                    def set_raw(inp=num_input, r_val=raw_val, fn=update_row_visuals):
                                        inp.value = r_val
                                        fn(r_val)

                                    ui.button(
                                        f"Set Offset = Raw ({raw_val})",
                                        icon="check_circle",
                                        on_click=set_raw
                                    ).props("dense flat color=amber-9 text-xs").tooltip(f"Acknowledge {raw_val} baseline {unit_label.lower()}")

                                    def reset_offset(inp=num_input, fn=update_row_visuals):
                                        inp.value = 0
                                        fn(0)

                                    ui.button("Reset", icon="refresh", on_click=reset_offset).props("dense flat color=slate text-xs")

                                with ui.column().classes("items-end gap-0 min-w-[150px]"):
                                    ui.label("Net Monitored:").classes("text-[10px] text-slate-500")
                                    initial_net = max(0, raw_val - init_offset)
                                    if raw_val > 0 and initial_net == 0:
                                        initial_txt = f"0 {unit_label} [Ack {raw_val}]"
                                        initial_col = "text-amber-700 font-bold"
                                    elif initial_net >= warn_limit:
                                        initial_txt = f"+{initial_net} {unit_label}"
                                        initial_col = "text-red-700 font-bold"
                                    else:
                                        initial_txt = f"0 {unit_label} (Clean)"
                                        initial_col = "text-green-700 font-bold"
                                    net_ui = ui.label(initial_txt).classes(f"text-xs font-mono {initial_col}")

                        # 1. Reallocated Sectors (Attribute 05)
                        render_attribute_row(
                            title="Reallocated Sector Offset (05)",
                            attr_field="reallocated_sectors_offset",
                            raw_val=raw_realloc,
                            init_offset=init_realloc_offset,
                            target_override=override_obj,
                            unit_label="Sectors",
                            warn_limit=1,
                        )

                        # 2. Current Pending Sectors (Attribute 197)
                        render_attribute_row(
                            title="Current Pending Sector Offset (197)",
                            attr_field="pending_sectors_offset",
                            raw_val=raw_pending,
                            init_offset=init_pending_offset,
                            target_override=override_obj,
                            unit_label="Sectors",
                            warn_limit=1,
                        )

                        # 3. Offline Uncorrectable Sectors (Attribute 198)
                        render_attribute_row(
                            title="Offline Uncorrectable Offset (198)",
                            attr_field="offline_unc_offset",
                            raw_val=raw_unc,
                            init_offset=init_unc_offset,
                            target_override=override_obj,
                            unit_label="Sectors",
                            warn_limit=1,
                        )

                        # 4. UltraDMA CRC Errors (Attribute 199 - Cables)
                        render_attribute_row(
                            title="UltraDMA CRC Error Offset (199)",
                            attr_field="udma_crc_offset",
                            raw_val=raw_udma,
                            init_offset=init_udma_offset,
                            target_override=override_obj,
                            unit_label="Errors",
                            warn_limit=1,
                        )

                        # 5. Command Timeouts (Attribute 188)
                        render_attribute_row(
                            title="Command Timeout Offset (188)",
                            attr_field="command_timeouts_offset",
                            raw_val=raw_to,
                            init_offset=init_to_offset,
                            target_override=override_obj,
                            unit_label="Timeouts",
                            warn_limit=getattr(config.global_drive_settings.hdd, "cmd_timeout_warn", 5) or 1,
                        )

        async def initial_hardware_probe():
            state["disks"] = await hal.get_disks()
            render_cards()

        ui.timer(0.1, initial_hardware_probe, once=True)
