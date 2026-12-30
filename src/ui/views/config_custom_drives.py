"""
src/ui/views/config_custom_drives.py
Custom drive defect baselines and offsets for Reallocated Sectors (05),
Current Pending Sectors (197), Offline Uncorrectables (198),
UltraDMA CRC Errors (199), and Command Timeouts (188).
Allows acknowledging historical hardware quirks without triggering false alarms.
Uses isolated stack frames per card to eliminate closure leaks and variable clobbering.
Filters cards based on actual global warning thresholds so healthy drives below threshold are omitted.
Renders healthy drives using transient non-mutating placeholders so viewing never populates phantom entries.
"""

from typing import Tuple, Dict, Any, Callable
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
    warn_to = getattr(config.global_drive_settings.hdd, "cmd_timeout_warn", 5) or 5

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


def render_single_drive_card(
    disk: DiskTelemetry,
    config: Any,
    config_mgr: ConfigManager,
    on_re_render: Callable[[], None],
):
    """
    Renders an isolated drive card inside its own stack frame.
    Guarantees that closures and UI bindings are strictly private to this specific drive.
    Does NOT mutate config.custom_drives unless an offset is actively modified by the user.
    """
    sn = normalize_serial(disk.serial)
    if not sn:
        return

    raw_realloc = disk.reallocated_sectors
    raw_pending = disk.current_pending_sectors
    raw_unc = disk.offline_uncorrectable
    raw_udma = disk.udma_crc_errors
    raw_to = getattr(disk, "command_timeouts", 0)

    # Use existing override or transient placeholder without mutating config.custom_drives
    if sn in config.custom_drives:
        override_obj: CustomDriveOverride = config.custom_drives[sn]
    else:
        override_obj = CustomDriveOverride()

    init_realloc_offset = int(getattr(override_obj, "reallocated_sectors_offset", 0) or 0)
    init_pending_offset = int(getattr(override_obj, "pending_sectors_offset", 0) or 0)
    init_unc_offset = int(getattr(override_obj, "offline_unc_offset", 0) or 0)
    init_udma_offset = int(getattr(override_obj, "udma_crc_offset", 0) or 0)
    init_to_offset = int(getattr(override_obj, "command_timeouts_offset", 0) or 0)

    # Strictly isolated saved snapshot for this card to track localized dirty state
    card_snapshot: Dict[str, int] = {
        "reallocated_sectors_offset": init_realloc_offset,
        "pending_sectors_offset": init_pending_offset,
        "offline_unc_offset": init_unc_offset,
        "udma_crc_offset": init_udma_offset,
        "command_timeouts_offset": init_to_offset,
    }

    badge_text, badge_color, border_cls = evaluate_card_status(disk, override_obj, config)

    card = ui.card().classes(f"w-full p-4 bg-white border {border_cls} shadow-sm transition-all duration-200 gap-3")
    with card:
        # Header Row with localized Save Button
        with ui.row().classes("justify-between items-center w-full border-b pb-2 flex-wrap gap-2"):
            with ui.row().classes("items-center gap-3"):
                ui.icon("hard_drive", size="1.6rem").classes("text-blue-700")
                with ui.column().classes("gap-0"):
                    ui.label(f"/dev/{disk.name} — {disk.model}").classes("font-bold text-base text-slate-800")
                    ui.label(f"Serial: {sn} | Capacity: {disk.capacity_human} | Pool: {disk.pool or 'No Pool'}").classes("font-mono text-xs text-slate-500")

            with ui.row().classes("items-center gap-2"):
                header_badge = ui.badge(badge_text, color=badge_color).props("text-color=white text-xs")

                def sync_override_to_config():
                    """Inserts override into config if non-zero, otherwise prunes it."""
                    has_any_nonzero = any(
                        (getattr(override_obj, f, 0) or 0) > 0
                        for f in (
                            "reallocated_sectors_offset",
                            "pending_sectors_offset",
                            "offline_unc_offset",
                            "udma_crc_offset",
                            "command_timeouts_offset",
                        )
                    )
                    if has_any_nonzero:
                        config.custom_drives[sn] = override_obj
                    else:
                        config.custom_drives.pop(sn, None)

                def save_card_action():
                    card_save_btn.props("loading")
                    sync_override_to_config()
                    ok = config_mgr.save()
                    card_save_btn.props(remove="loading")
                    if ok:
                        # Sync snapshot to current values
                        for k in card_snapshot:
                            card_snapshot[k] = int(getattr(override_obj, k, 0) or 0)
                        card_save_btn.set_visibility(False)
                        ui.notify(f"Saved overrides for /dev/{disk.name} ({sn}) directly to disk!", type="positive")
                    else:
                        ui.notify(f"Failed to save overrides for /dev/{disk.name}! Check permissions.", type="negative")

                card_save_btn = ui.button(
                    "Save Drive",
                    icon="save",
                    on_click=save_card_action,
                ).props("dense color=positive text-xs text-color=white").tooltip(
                    f"Save modified offsets for /dev/{disk.name} immediately without scrolling"
                )
                card_save_btn.set_visibility(False)  # Clean on mount

        def update_card_header():
            # 1. Update Badge and Border
            b_text, b_color, b_border = evaluate_card_status(disk, override_obj, config)
            header_badge.set_text(b_text)
            header_badge.props(f"color={b_color}")
            card.classes(replace=b_border)

            # 2. Check localized dirty state against private snapshot
            is_dirty = any(
                int(getattr(override_obj, k, 0) or 0) != int(card_snapshot.get(k, 0) or 0)
                for k in card_snapshot
            )
            card_save_btn.set_visibility(is_dirty)

        def render_row(
            title: str,
            attr_field: str,
            raw_val: int,
            init_offset: int,
            unit_label: str = "Defects",
            warn_limit: int = 1,
        ):
            with ui.row().classes("w-full items-center justify-between p-2.5 bg-slate-50 rounded border border-slate-200 flex-wrap gap-3"):
                with ui.column().classes("gap-0 w-64"):
                    ui.label(title).classes("font-bold text-xs text-slate-800")
                    ui.label(f"Live S.M.A.R.T. Raw: {raw_val} {unit_label}").classes("text-[11px] text-slate-500 font-mono")

                def on_offset_changed(new_val):
                    try:
                        val_int = int(new_val or 0)
                    except (ValueError, TypeError):
                        val_int = 0

                    setattr(override_obj, attr_field, val_int)
                    net = max(0, raw_val - val_int)

                    if net == 0 and raw_val > 0:
                        net_ui.set_text(f"0 {unit_label} [Ack {raw_val}]")
                        net_ui.classes(replace="text-xs font-mono text-amber-700 font-bold")
                    elif net >= warn_limit:
                        net_ui.set_text(f"+{net} {unit_label}")
                        net_ui.classes(replace="text-xs font-mono text-red-700 font-bold")
                    else:
                        net_ui.set_text(f"0 {unit_label} (Clean)")
                        net_ui.classes(replace="text-xs font-mono text-green-700 font-bold")

                    # Keep config dictionary in sync conditionally
                    sync_override_to_config()
                    update_card_header()

                with ui.row().classes("items-center gap-2"):
                    ui.label("Offset:").classes("text-xs font-semibold text-slate-700")
                    num_input = ui.number(
                        value=init_offset,
                        min=0,
                        max=100000,
                        on_change=lambda e: on_offset_changed(e.value),
                    ).classes("w-24").props("dense outlined text-xs")

                    def set_raw_action():
                        num_input.value = raw_val
                        on_offset_changed(raw_val)

                    ui.button(
                        f"Set Offset = Raw ({raw_val})",
                        icon="check_circle",
                        on_click=set_raw_action,
                    ).props("dense flat color=amber-9 text-xs").tooltip(f"Acknowledge {raw_val} baseline {unit_label.lower()}")

                    def reset_offset_action():
                        num_input.value = 0
                        on_offset_changed(0)

                    ui.button("Reset", icon="refresh", on_click=reset_offset_action).props("dense flat color=slate text-xs")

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

        warn_to_limit = getattr(config.global_drive_settings.hdd, "cmd_timeout_warn", 5) or 5

        # 1. Reallocated Sectors (Attribute 05)
        render_row("Reallocated Sector Offset (05)", "reallocated_sectors_offset", raw_realloc, init_realloc_offset, "Sectors", 1)
        # 2. Current Pending Sectors (Attribute 197)
        render_row("Current Pending Sector Offset (197)", "pending_sectors_offset", raw_pending, init_pending_offset, "Sectors", 1)
        # 3. Offline Uncorrectable Sectors (Attribute 198)
        render_row("Offline Uncorrectable Offset (198)", "offline_unc_offset", raw_unc, init_unc_offset, "Sectors", 1)
        # 4. UltraDMA CRC Errors (Attribute 199 - Cables)
        render_row("UltraDMA CRC Error Offset (199)", "udma_crc_offset", raw_udma, init_udma_offset, "Errors", 1)
        # 5. Command Timeouts (Attribute 188)
        render_row("Command Timeout Offset (188)", "command_timeouts_offset", raw_to, init_to_offset, "Timeouts", warn_to_limit)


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

                with ui.row().classes("items-center gap-2 flex-wrap"):
                    async def force_hardware_rescan():
                        rescan_btn.props("loading")
                        state["disks"] = await hal.get_disks()
                        rescan_btn.props(remove="loading")
                        ui.notify("Hardware re-scan complete.", type="info")
                        render_cards()

                    rescan_btn = ui.button("Re-Scan Hardware", icon="refresh", on_click=force_hardware_rescan).props("dense flat color=secondary text-xs")

                    def prune_phantom_overrides():
                        """Prunes redundant offsets where raw values are within healthy thresholds or all offsets are zero."""
                        pruned_count = 0
                        warn_to = getattr(config.global_drive_settings.hdd, "cmd_timeout_warn", 5) or 5
                        live_map = {normalize_serial(d.serial): d for d in state["disks"] if d.serial}
                        for sn, override in list(config.custom_drives.items()):
                            d = live_map.get(sn)
                            if d:
                                r_to = getattr(d, "command_timeouts", 0)
                                if r_to < warn_to and getattr(override, "command_timeouts_offset", 0) > 0:
                                    override.command_timeouts_offset = 0

                            # If all offsets are 0, purge the dictionary entry
                            all_zero = (
                                (getattr(override, "reallocated_sectors_offset", 0) or 0) == 0
                                and (getattr(override, "pending_sectors_offset", 0) or 0) == 0
                                and (getattr(override, "offline_unc_offset", 0) or 0) == 0
                                and (getattr(override, "udma_crc_offset", 0) or 0) == 0
                                and (getattr(override, "command_timeouts_offset", 0) or 0) == 0
                            )
                            if all_zero:
                                del config.custom_drives[sn]
                                pruned_count += 1

                        if pruned_count > 0:
                            config_mgr.save()
                            ui.notify(f"Pruned {pruned_count} phantom/all-zero drive override entries from configuration!", type="positive", persist=True)
                            render_cards()
                        else:
                            ui.notify("Configuration is clean. Zero phantom overrides found.", type="info", persist=True)

                    ui.button("Prune Phantom Overrides", icon="cleaning_services", on_click=prune_phantom_overrides).props("dense flat color=amber-9 text-xs").tooltip(
                        "Cleans up accidental offsets on drives that have 0 raw defects or are below warning thresholds"
                    )

                    def save_all_overrides():
                        save_btn.props("loading")
                        ok = config_mgr.save()
                        save_btn.props(remove="loading")
                        if ok:
                            ui.notify("All custom drive overrides saved to disk!", type="positive")
                            render_cards()
                        else:
                            ui.notify("Failed to save master_config.json! Check file permissions.", type="negative")

                    save_btn = ui.button("Save All Overrides", icon="save", on_click=save_all_overrides).props("dense color=primary text-xs").tooltip("Saves all drive overrides across the entire page")

            with ui.column().classes("w-full mt-2"):
                ui.label(
                    "Offsets acknowledge known past sector defects (05, 197, 198), historical cable errors (199), "
                    "or previous controller command timeouts (188) so Multi-Report tracks future increases without triggering false alarms."
                ).classes("text-xs text-slate-600 mb-2")

                with ui.row().classes("w-full items-center justify-between gap-4 flex-wrap"):
                    search_input = ui.input(placeholder="Search serial, device (/dev/sda), or model...").classes("w-80").props("dense outlined clearable text-xs")
                    search_input.on_value_change(lambda e: (state.update(query=(e.value or "").strip().lower()), render_cards()))

                    show_all_cb = ui.checkbox("Show all drives (including 0 defects)", value=False).props("dense text-xs")
                    show_all_cb.on_value_change(lambda e: (state.update(show_all_healthy=e.value), render_cards()))

        # Cards Display Container
        cards_container = ui.column().classes("w-full gap-4")

        def render_cards():
            cards_container.clear()
            q = state["query"]
            show_all = state["show_all_healthy"]

            # Query global drive warning thresholds
            warn_realloc = getattr(config.global_drive_settings.hdd, "realloc_sect_warn", 1) or 1
            warn_pending = getattr(config.global_drive_settings.hdd, "pending_sect_warn", 1) or 1
            warn_unc = getattr(config.global_drive_settings.hdd, "offline_unc_warn", 1) or 1
            warn_udma = getattr(config.global_drive_settings.hdd, "udma_crc_warn", 1) or 1
            warn_to = getattr(config.global_drive_settings.hdd, "cmd_timeout_warn", 5) or 5

            problem_or_matching = []
            for d in state["disks"]:
                sn_clean = normalize_serial(d.serial)
                if not sn_clean:
                    continue

                raw_realloc = d.reallocated_sectors
                raw_pending = d.current_pending_sectors
                raw_unc = d.offline_uncorrectable
                raw_udma = d.udma_crc_errors
                raw_to = getattr(d, "command_timeouts", 0)

                override_entry = config.custom_drives.get(sn_clean)

                # Drive only belongs in the defect list if it EXCEEDS warning thresholds
                exceeds_thresholds = (
                    raw_realloc >= warn_realloc
                    or raw_pending >= warn_pending
                    or raw_unc >= warn_unc
                    or raw_udma >= warn_udma
                    or raw_to >= warn_to
                )

                # Or if the user actively configured a non-zero baseline offset
                has_active_baseline = bool(
                    override_entry
                    and (
                        (getattr(override_entry, "reallocated_sectors_offset", 0) or 0) > 0
                        or (getattr(override_entry, "pending_sectors_offset", 0) or 0) > 0
                        or (getattr(override_entry, "offline_unc_offset", 0) or 0) > 0
                        or (getattr(override_entry, "udma_crc_offset", 0) or 0) > 0
                        or (
                            (getattr(override_entry, "command_timeouts_offset", 0) or 0) >= warn_to
                            and raw_to >= warn_to
                        )
                    )
                )

                if not show_all and not (exceeds_thresholds or has_active_baseline):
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
                            ui.label("All monitored drives have zero defects, zero pending sectors, and are within healthy thresholds.").classes("font-bold text-sm")
                    return

                for disk in problem_or_matching:
                    # Each drive card renders strictly in its own isolated stack frame
                    render_single_drive_card(disk, config, config_mgr, on_re_render=render_cards)

        async def initial_hardware_probe():
            state["disks"] = await hal.get_disks()
            render_cards()

        ui.timer(0.1, initial_hardware_probe, once=True)
