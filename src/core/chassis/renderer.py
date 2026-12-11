"""
src/core/chassis/renderer.py
Renders enterprise chassis layouts into inline-styled email tables or locked-geometry UI grids.
Features 210px grid column dimensions for complete address and serial number visibility,
dynamic [UNMOUNTED] visual indicators, and standby shelf lifecycle collapsing.
"""

import sys
from pathlib import Path
from typing import Optional, Callable
from html import escape

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.core.chassis.models import (
    ChassisConfig,
    Compartment,
    BaySlot,
    SlotType,
)


class ChassisRenderer:
    """Renders enterprise chassis layouts into inline-styled email tables or locked-geometry UI grids."""

    COLOR_HEADER_BG = "#0f172a"
    COLOR_COMPARTMENT_BG = "#1e1b4b"
    COLOR_INTERNAL_BG = "#312e81"
    COLOR_EXTERNAL_BG = "#1e293b"
    COLOR_HC_HEADER = "#334155"
    COLOR_EMPTY_BAY = "#f8fafc"
    COLOR_BORDER = "#cbd5e1"

    LED_COLORS = {
        "green": "#16a34a",
        "amber": "#d97706",
        "yellow": "#ca8a04",
        "red": "#dc2626",
        "grey": "#94a3b8",
    }

    SLOT_TYPE_BADGES = {
        SlotType.SATADOM: ("SATADOM", "#b45309"),
        SlotType.M2_NVME: ("M.2 NVMe", "#4338ca"),
        SlotType.INTERNAL_SLED: ("INTERNAL", "#475569"),
        SlotType.USB_BOOT: ("USB BOOT", "#0284c7"),
        SlotType.PCIE_AIC: ("PCIe AIC", "#6d28d9"),
    }

    @classmethod
    def render_email_table(cls, config: ChassisConfig, high_contrast: bool = False) -> str:
        """Generates an email-safe table strictly adhering to physical column counts, unmounted states, and shelf power states."""
        max_cols = max((c.cols for c in config.compartments if not (c.is_external and not c.is_powered_on)), default=4)
        rack_tag = f" — {escape(config.rack_location)}" if config.rack_location else ""
        header_title = f"{escape(config.name)}{rack_tag}"

        html = [
            '<table style="border-collapse: collapse; margin: 15px auto; font-family: -apple-system, BlinkMacSystemFont, Arial, sans-serif; font-size: 11px; text-align: center; max-width: 960px; width: 100%; table-layout: fixed;">',
            f'  <tr><th colspan="{max_cols}" style="background-color: {cls.COLOR_HEADER_BG}; color: #ffffff; padding: 12px 10px; font-size: 14px; font-weight: bold; border: 1px solid #334155; text-align: center;">{header_title}</th></tr>',
        ]

        for comp in config.compartments:
            is_standby = comp.is_external and not comp.is_powered_on

            comp_bg = cls.COLOR_HC_HEADER if high_contrast else (
                cls.COLOR_EXTERNAL_BG if comp.is_external else (cls.COLOR_INTERNAL_BG if comp.is_internal else cls.COLOR_COMPARTMENT_BG)
            )

            if comp.is_external:
                type_tag = "[STANDBY SHELF]" if is_standby else "[EXTERNAL JBOD SHELF]"
            elif comp.is_internal:
                type_tag = "[INTERNAL LID / MOTHERBOARD]"
            else:
                type_tag = "[HOT-SWAP]"

            rack_unit_tag = f" ({escape(comp.rack_unit)})" if comp.rack_unit else ""
            comp_title = f"{escape(comp.name)}{rack_unit_tag} — {type_tag}"

            html.append(
                f'  <tr><td colspan="{max_cols}" style="background-color: {comp_bg}; color: #ffffff; padding: 6px 10px; font-weight: bold; font-size: 12px; border: 1px solid #334155; text-align: left;">{comp_title}</td></tr>'
            )

            if is_standby:
                wwn_tag = f" (WWN: {escape(comp.enclosure_wwn)})" if comp.enclosure_wwn else ""
                html.append(
                    f'  <tr><td colspan="{max_cols}" style="background-color: #f8fafc; color: #64748b; padding: 12px 10px; font-size: 11px; border: 1px dashed {cls.COLOR_BORDER}; text-align: center; font-style: italic;">'
                    f'    📦 External expansion shelf is currently powered off / disconnected{wwn_tag}. Audit skipped.'
                    f'  </td></tr>'
                )
                html.append(f'  <tr><td colspan="{max_cols}" style="height: 10px; padding: 0; border: none;"></td></tr>')
                continue

            total_slots = len(comp.slots)
            slot_idx = 0

            for r in range(comp.rows):
                html.append("  <tr>")
                for c in range(comp.cols):
                    if slot_idx < total_slots:
                        slot = comp.slots[slot_idx]
                        slot_idx += 1

                        if slot.is_occupied:
                            led_color = cls.LED_COLORS.get(slot.led_color.lower(), cls.LED_COLORS["green"])
                            temp_str = f"{slot.temp}°C" if slot.temp is not None else "—"
                            dev_str = f"/dev/{slot.device_path.replace('/dev/', '')}" if slot.device_path else ("Offline (Standby)" if slot.serial else "—")

                            # Format pool or mount state
                            is_mounted = getattr(slot, "is_mounted", True)
                            if slot.pool:
                                pool_str = slot.pool
                            elif not is_mounted:
                                pool_str = "Unmounted"
                            elif slot.serial and not slot.device_path:
                                pool_str = "Offline"
                            else:
                                pool_str = "No Pool"

                            slot_badge_html = ""
                            if slot.slot_type in cls.SLOT_TYPE_BADGES:
                                b_text, b_col = cls.SLOT_TYPE_BADGES[slot.slot_type]
                                slot_badge_html = f'<div style="display: inline-block; background-color: {b_col}; color: #ffffff; font-size: 9px; font-weight: bold; padding: 1px 4px; border-radius: 3px; margin-top: 2px;">{b_text}</div>'

                            unmounted_badge_html = ""
                            if not is_mounted and slot.is_occupied:
                                unmounted_badge_html = '<div style="display: inline-block; background-color: #64748b; color: #ffffff; font-size: 8px; font-weight: bold; padding: 1px 4px; border-radius: 3px; margin-top: 2px; margin-left: 2px;">UNMOUNTED</div>'

                            html.append(
                                f'    <td style="border: 1px solid {cls.COLOR_BORDER}; background-color: #ffffff; padding: 6px 8px; vertical-align: top; width: 140px;">'
                                f'      <div style="display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #f1f5f9; padding-bottom: 2px; margin-bottom: 4px;">'
                                f'        <span style="font-weight: bold; color: #334155;">{escape(slot.slot_id)}</span>'
                                f'        <span style="display: inline-block; width: 8px; height: 8px; border-radius: 50%; background-color: {led_color};"></span>'
                                f'      </div>'
                                f'      <div style="font-family: monospace; font-weight: bold; color: #0284c7;">{escape(dev_str)}</div>'
                                f'      <div style="color: #64748b; font-size: 10px;">{escape(slot.capacity or "—")}</div>'
                                f'      <div style="font-weight: bold; color: #0f172a; margin-top: 2px;">{escape(pool_str)}</div>'
                                f'      <div style="color: #475569; font-size: 10px;">{escape(temp_str)}</div>'
                                f'      <div>{slot_badge_html}{unmounted_badge_html}</div>'
                                f'    </td>'
                            )
                        else:
                            html.append(
                                f'    <td style="border: 1px dashed {cls.COLOR_BORDER}; background-color: {cls.COLOR_EMPTY_BAY}; padding: 6px; width: 140px; color: #94a3b8; vertical-align: middle;">'
                                f'      <div>{escape(slot.slot_id)}</div>'
                                f'      <div style="font-size: 10px; font-style: italic;">Available</div>'
                            )
                    else:
                        html.append('    <td style="border: none; background-color: transparent;"></td>')
                html.append("  </tr>")

            html.append(f'  <tr><td colspan="{max_cols}" style="height: 10px; padding: 0; border: none;"></td></tr>')

        html.append("</table>")
        return "\n".join(html)

    @classmethod
    def render_gui_chassis(
        cls,
        config: ChassisConfig,
        on_bay_click: Optional[Callable[[BaySlot], None]] = None
    ):
        """Renders the chassis in NiceGUI with strict physical grid geometry (210px), [UNMOUNTED] badges, and standby shelf support."""
        from nicegui import ui

        with ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full mb-4 flex-wrap gap-2"):
                with ui.row().classes("items-center gap-3"):
                    ui.icon("inventory_2", size="1.8rem").classes("text-slate-800")
                    with ui.column().classes("gap-0"):
                        ui.label(config.name).classes("font-bold text-lg text-slate-800")
                        if config.rack_location:
                            ui.label(f"Rack Location: {config.rack_location}").classes("text-xs text-slate-500 font-semibold")

                ui.badge(
                    f"{config.total_occupied_drives} / {config.total_drives_capacity} Bays Occupied",
                    color="blue-8"
                ).props("text-color=white text-xs")

            for comp in config.compartments:
                is_standby = comp.is_external and not comp.is_powered_on

                with ui.column().classes("w-full mb-4 gap-2"):
                    if is_standby:
                        bar_bg = "bg-slate-700"
                    elif comp.is_external:
                        bar_bg = "bg-slate-900"
                    elif comp.is_internal:
                        bar_bg = "bg-indigo-950"
                    else:
                        bar_bg = "bg-indigo-900"

                    with ui.row().classes(f"w-full {bar_bg} text-white font-bold px-3 py-2 rounded text-xs items-center justify-between shadow-xs"):
                        with ui.row().classes("items-center gap-2"):
                            icon_name = "power_off" if is_standby else ("dns" if not comp.is_internal else "memory")
                            ui.icon(icon_name, size="1.2rem")
                            ui.label(comp.name).classes("tracking-wide font-bold")
                            if comp.rack_unit:
                                ui.badge(comp.rack_unit, color="indigo-7").props("text-color=white text-xs")

                        if is_standby:
                            status_tag = "STANDBY SHELF (POWERED OFF)"
                            tag_color = "slate"
                        elif comp.is_external:
                            status_tag = "EXTERNAL JBOD SHELF"
                            tag_color = "purple-8"
                        elif comp.is_internal:
                            status_tag = "INTERNAL STORAGE (LID REQUIRED)"
                            tag_color = "amber-9"
                        else:
                            status_tag = "HOT-SWAP"
                            tag_color = "blue-6"

                        ui.badge(status_tag, color=tag_color).props("text-color=white text-xs")

                    if is_standby:
                        with ui.card().classes("w-full p-3 bg-slate-50 border border-dashed border-slate-300 rounded text-center my-1"):
                            with ui.row().classes("justify-between items-center w-full"):
                                with ui.row().classes("items-center gap-2 text-slate-500 text-xs"):
                                    ui.icon("power_off", size="1.2rem").classes("text-slate-400")
                                    ui.label(f"Expansion shelf '{comp.name}' is currently powered off / in standby.")
                                    if comp.enclosure_wwn:
                                        ui.label(f"(WWN: {comp.enclosure_wwn})").classes("font-mono text-[10px]")
                                ui.badge("Offline", color="slate").props("text-color=white text-[10px]")
                        continue

                    # Strictly Locked Physical Grid Geometry (210px per column prevents text truncation)
                    with ui.column().classes("w-full overflow-x-auto pb-2"):
                        with ui.element("div").style(
                            f"display: grid; grid-template-columns: repeat({comp.cols}, 210px); gap: 8px; justify-content: center; min-width: fit-content; margin: 0 auto;"
                        ):
                            for slot in comp.slots:
                                if slot.is_occupied:
                                    led_col = cls.LED_COLORS.get(slot.led_color.lower(), cls.LED_COLORS["green"])
                                    temp_disp = f"{slot.temp}°C" if slot.temp is not None else "—"
                                    dev_disp = f"/dev/{slot.device_path.replace('/dev/', '')}" if slot.device_path else ("Offline (Standby)" if slot.serial else "—")

                                    is_mounted = getattr(slot, "is_mounted", True)
                                    if slot.pool:
                                        pool_disp = slot.pool
                                    elif not is_mounted:
                                        pool_disp = "Unmounted"
                                    elif slot.serial and not slot.device_path:
                                        pool_disp = "Offline"
                                    else:
                                        pool_disp = "No Pool"

                                    card_cls = "w-[210px] p-2 bg-slate-50 border border-slate-200 rounded shadow-xs hover:border-blue-500 cursor-pointer transition-all"
                                    with ui.card().classes(card_cls) as bay_card:
                                        if on_bay_click:
                                            bay_card.on("click", lambda _, s=slot: on_bay_click(s))

                                        with ui.row().classes("justify-between items-center w-full text-xs border-b border-slate-200 pb-1"):
                                            ui.label(slot.slot_id).classes("font-bold text-slate-700")
                                            with ui.row().classes("items-center gap-1"):
                                                if not is_mounted and slot.is_occupied:
                                                    ui.badge("UNMOUNTED", color="slate").props("text-color=white text-[8px] px-1")
                                                ui.html(f'<span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:{led_col};"></span>')

                                        with ui.row().classes("justify-between items-center w-full mt-1"):
                                            ui.label(dev_disp).classes("font-mono font-bold text-blue-700 text-xs truncate")
                                            ui.label(temp_disp).classes("text-xs font-semibold text-slate-600")

                                        with ui.row().classes("justify-between items-center w-full text-[11px] text-slate-500 mt-1"):
                                            ui.label(pool_disp).classes("font-semibold text-slate-800 truncate")
                                            ui.label(slot.capacity or "").classes("text-slate-500")

                                        if slot.slot_type in cls.SLOT_TYPE_BADGES:
                                            b_text, b_col = cls.SLOT_TYPE_BADGES[slot.slot_type]
                                            ui.badge(b_text, color="indigo-9").classes("w-full text-center text-[10px] mt-1").props("text-color=white")
                                else:
                                    with ui.card().classes("w-[210px] p-2 bg-slate-100 border border-dashed border-slate-300 rounded text-xs text-center text-slate-400 justify-center min-h-[82px]"):
                                        ui.label(slot.slot_id).classes("font-semibold text-slate-400")
                                        ui.label("Available").classes("text-[10px] italic")
