"""
src/ui/views/reports_viewer.py
Standalone viewer for compiled historical HTML storage reports, drive diagnostic sweeps,
and disaster recovery backup bundles.
Features top-anchored controls, multi-category report filtering, descriptive titles,
and a persistent toggle between auto-loading the latest report vs. manual refreshing.
"""

import os
import re
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional
from nicegui import ui, app

from src.config.manager import ConfigManager

logger = logging.getLogger("multireport.ui.reports")


def _resolve_reports_dir(configured_dir: str) -> Path:
    target = Path(configured_dir)
    if target.exists() and os.access(target, os.W_OK):
        return target
    try:
        target.mkdir(parents=True, exist_ok=True)
        return target
    except PermissionError:
        fallback = Path("reports")
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def render_reports_view(config_mgr: ConfigManager):
    config = config_mgr.config
    base_report_dir = _resolve_reports_dir(config.system.report_output_directory)

    # Ensure semantic subdirectories exist
    (base_report_dir / "diagnostics").mkdir(parents=True, exist_ok=True)
    (base_report_dir / "backups").mkdir(parents=True, exist_ok=True)

    # User preferences stored in session
    auto_load_pref = app.storage.user.get("reports_auto_load_latest", True)

    view_state: Dict[str, Any] = {
        "category": "all",              # "all", "storage", "diagnostics", "backups"
        "active_relative_path": None,   # Relative path e.g. "diagnostics/diag_..." or "multi_report_..."
        "auto_load_latest": auto_load_pref,
        "available_items": [],
    }

    def scan_all_reports() -> List[Dict[str, Any]]:
        """Scans /reports across base and subdirectories, returning formatted report items."""
        items: List[Dict[str, Any]] = []
        if not base_report_dir.exists():
            return items

        # 1. MultiReport Storage Snapshots (base dir and /storage_reports/)
        for p in sorted(base_report_dir.glob("multi_report_*.html"), key=lambda x: x.stat().st_mtime, reverse=True):
            m_time = datetime_from_path(p)
            items.append({
                "rel_path": p.name,
                "full_path": p,
                "category": "storage",
                "label": f"📊 [Storage Report] {m_time} ({p.name})",
                "mtime": p.stat().st_mtime,
                "is_archive": False,
            })

        # 2. Drive Diagnostics (in /reports/diagnostics/ and base)
        diag_dirs = [base_report_dir / "diagnostics", base_report_dir]
        seen_diag = set()
        for d_dir in diag_dirs:
            if not d_dir.exists():
                continue
            for p in sorted(d_dir.glob("diag_*.html"), key=lambda x: x.stat().st_mtime, reverse=True):
                if p.name in seen_diag:
                    continue
                seen_diag.add(p.name)

                # Format human-friendly routine title from filename
                routine_label = "Surface Sweep"
                if "rw_triage" in p.name:
                    routine_label = "In-Place Read-Write Triage"
                elif "read_sweep" in p.name:
                    routine_label = "Read Sweep"
                elif "burnin" in p.name:
                    routine_label = "Destructive Burn-In"
                elif "lba_slam" in p.name:
                    routine_label = "LBA Slam"
                elif "smart" in p.name:
                    routine_label = "SMART Test"

                # Extract device if present (e.g. diag_rw_triage_sdy_...)
                dev_m = re.search(r'_(sd[a-z]+|nvme\d+n\d+)_', p.name)
                dev_tag = f"/dev/{dev_m.group(1)} " if dev_m else ""

                m_time = datetime_from_path(p)
                rel = str(p.relative_to(base_report_dir))
                items.append({
                    "rel_path": rel,
                    "full_path": p,
                    "category": "diagnostics",
                    "label": f"🔧 [{routine_label}] {dev_tag}— {m_time}",
                    "mtime": p.stat().st_mtime,
                    "is_archive": False,
                })

        # 3. TrueNAS Config Backups & Support Dumps (*.tar.gz)
        for search_dir in (base_report_dir / "backups", base_report_dir):
            if not search_dir.exists():
                continue
            for p in sorted(search_dir.glob("*.tar.gz"), key=lambda x: x.stat().st_mtime, reverse=True):
                m_time = datetime_from_path(p)
                rel = str(p.relative_to(base_report_dir))
                type_tag = "TrueNAS Config Backup" if "truenas_config" in p.name else "Sanitized Storage Dump"
                size_mb = round(p.stat().st_size / (1024 * 1024), 2)
                items.append({
                    "rel_path": rel,
                    "full_path": p,
                    "category": "backups",
                    "label": f"📦 [{type_tag}] {m_time} ({size_mb} MB)",
                    "mtime": p.stat().st_mtime,
                    "is_archive": True,
                })

        # Sort all items by modification time descending
        items.sort(key=lambda x: x["mtime"], reverse=True)
        return items

    def datetime_from_path(p: Path) -> str:
        """Extracts human-readable timestamp from filename or modification date."""
        m = re.search(r'(\d{4}[-_]?\d{2}[-_]?\d{2}[-_]\d{2,6})', p.name)
        if m:
            clean = m.group(1).replace("-", " ").replace("_", " ")
            parts = clean.split()
            if len(parts) >= 2:
                d_part, t_part = parts[0], parts[1]
                t_fmt = f"{t_part[:2]}:{t_part[2:4]}:{t_part[4:6]}" if len(t_part) >= 6 else t_part
                return f"{d_part} {t_fmt}"
        return Path(p).stat().st_mtime_ns and Path(p).stat().st_mtime and str(Path(p).name)

    def get_filtered_items() -> List[Dict[str, Any]]:
        all_i = scan_all_reports()
        view_state["available_items"] = all_i
        cat = view_state["category"]
        if cat == "all":
            return all_i
        return [item for item in all_i if item["category"] == cat]

    # Main Top-to-Bottom Structure (Controls Mounted FIRST)
    with ui.column().classes("w-full gap-4"):

        # -------------------------------------------------------------
        # 1. TOP HEADER & ACTION BAR CARD (ANCHORED AT TOP OF PAGE)
        # -------------------------------------------------------------
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full flex-wrap gap-3"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("article", size="1.8rem").classes("text-slate-800")
                    with ui.column().classes("gap-0"):
                        ui.label("Generated Reports & Diagnostics Archive").classes("text-lg font-bold text-slate-800")
                        ui.label("Review automated MultiReport snapshots, surface sweeps, and disaster backups.").classes("text-xs text-slate-500")

                with ui.row().classes("items-center gap-2 flex-wrap"):
                    def trigger_print():
                        ui.run_javascript("const f = document.getElementById('report-frame'); if (f) f.contentWindow.print();")

                    def trigger_download():
                        active_rel = view_state["active_relative_path"]
                        if active_rel:
                            f_path = base_report_dir / active_rel
                            if f_path.exists():
                                ui.download(f_path, filename=f_path.name)
                                return
                        ui.notify("No active report selected to download.", type="warning")

                    ui.button("Print / Save as PDF", icon="print", on_click=trigger_print).props("flat dense color=primary text-xs")
                    ui.button("Download File", icon="download", on_click=trigger_download).props("flat dense color=secondary text-xs")

                    def refresh_reports_in_place():
                        items = get_filtered_items()
                        render_dropdown_card.refresh()
                        if items:
                            if view_state["auto_load_latest"] or not view_state["active_relative_path"]:
                                select_report(items[0]["rel_path"])
                            ui.notify(f"Updated: {len(items)} report(s) available in this category.", type="info")
                        else:
                            display_container.clear()
                            ui.notify("No reports found in this category.", type="warning")

                    ui.button("Refresh List", icon="refresh", on_click=refresh_reports_in_place).props(
                        "flat dense color=indigo text-xs"
                    ).tooltip("Re-scans reports directory and updates list reactively")

        # -------------------------------------------------------------
        # 2. CATEGORY TABS & REPORT SELECTOR CARD (DIRECTLY UNDER HEADER)
        # -------------------------------------------------------------
        selector_card = ui.card().classes("w-full p-4 bg-white border border-slate-300 shadow-sm gap-3")

        @ui.refreshable
        def render_dropdown_card():
            selector_card.clear()
            items = get_filtered_items()

            with selector_card:
                # Category Filter Buttons
                with ui.row().classes("w-full items-center justify-between border-b pb-2 flex-wrap gap-2"):
                    with ui.row().classes("items-center gap-1.5 flex-wrap"):
                        categories = [
                            ("all", "All Reports", "archive"),
                            ("storage", "Storage Summaries (MultiReport)", "article"),
                            ("diagnostics", "Drive Diagnostics (badblocks / triage)", "troubleshoot"),
                            ("backups", "Disaster Backups (.tar.gz)", "backup"),
                        ]
                        for c_key, c_label, c_icon in categories:
                            is_sel = view_state["category"] == c_key
                            btn_col = "bg-blue-600 text-white font-bold" if is_sel else "bg-slate-100 text-slate-700 hover:bg-slate-200"

                            def switch_cat(k=c_key):
                                view_state["category"] = k
                                cat_items = get_filtered_items()
                                render_dropdown_card.refresh()
                                if cat_items:
                                    select_report(cat_items[0]["rel_path"])
                                else:
                                    display_container.clear()
                                    with display_container:
                                        ui.label("No reports found in this category.").classes("text-slate-400 italic p-4 text-center")

                            ui.button(
                                c_label,
                                icon=c_icon,
                                on_click=lambda _, k=c_key: switch_cat(k)
                            ).classes(f"text-xs px-2.5 py-1 rounded {btn_col}").props("dense flat")

                    # Auto-Load Latest Toggle
                    def on_auto_load_toggled(e):
                        val = bool(e.value)
                        view_state["auto_load_latest"] = val
                        app.storage.user["reports_auto_load_latest"] = val
                        if val:
                            cat_items = get_filtered_items()
                            if cat_items:
                                select_report(cat_items[0]["rel_path"])
                        ui.notify(f"Auto-load latest report {'enabled' if val else 'disabled'}.", type="info")

                    ui.checkbox(
                        "Auto-Load Latest Report",
                        value=view_state["auto_load_latest"],
                        on_change=on_auto_load_toggled
                    ).props("dense text-xs").tooltip(
                        "When enabled, opening this view or compiling a new report automatically switches to the newest document"
                    )

                # Report Dropdown Row
                with ui.row().classes("w-full items-center justify-between gap-4 flex-wrap pt-1"):
                    if items:
                        dropdown_options = {it["rel_path"]: it["label"] for it in items}

                        if not view_state["active_relative_path"] or view_state["active_relative_path"] not in dropdown_options:
                            view_state["active_relative_path"] = items[0]["rel_path"]

                        report_select = ui.select(
                            options=dropdown_options,
                            value=view_state["active_relative_path"],
                            label="Select Historical Report or Diagnostic Run",
                            on_change=lambda e: select_report(e.value)
                        ).classes("flex-1 min-w-[320px]").props("dense outlined text-xs")

                        ui.badge(f"{len(items)} Items Available", color="slate").props("text-color=white text-xs")
                    else:
                        ui.label("No reports found in this category. Generate one via Console or Diagnostics.").classes("text-slate-400 italic text-xs")

        render_dropdown_card()

        # -------------------------------------------------------------
        # 3. REPORT DISPLAY CANVAS (MOUNTED BELOW CONTROLS)
        # -------------------------------------------------------------
        display_container = ui.column().classes("w-full")

        def select_report(rel_path: str):
            display_container.clear()
            view_state["active_relative_path"] = rel_path

            if not rel_path:
                with display_container:
                    ui.label("No report selected.").classes("text-slate-500 italic p-4 text-center")
                return

            full_path = base_report_dir / rel_path
            if not full_path.exists():
                with display_container:
                    ui.label(f"File not found: {rel_path}").classes("text-red-500 p-4")
                return

            # Check if this is a .tar.gz archive (TrueNAS config or system dump)
            if full_path.name.endswith(".tar.gz") or full_path.name.endswith(".tgz"):
                size_mb = round(full_path.stat().st_size / (1024 * 1024), 2)
                with display_container:
                    with ui.card().classes("w-full p-8 bg-white border border-slate-300 rounded text-center gap-3 my-2 shadow-sm"):
                        ui.icon("archive", size="3rem").classes("text-purple-700")
                        ui.label(f"Disaster Recovery Archive: {full_path.name}").classes("font-bold text-base text-slate-800")
                        ui.label(f"Compressed Archive Size: {size_mb} MB").classes("text-xs text-slate-500 font-mono")
                        ui.label("This file is a compressed .tar.gz bundle containing database keys or diagnostic system logs.").classes("text-xs text-slate-600 max-w-lg mx-auto")

                        with ui.row().classes("justify-center w-full mt-2"):
                            ui.button(
                                "Download Backup Archive (.tar.gz)",
                                icon="download",
                                on_click=lambda: ui.download(full_path, filename=full_path.name)
                            ).props("color=primary dense text-xs")
                return

            # Render HTML report inside responsive full-width iframe
            with display_container:
                ui.element("iframe").props(
                    f'id="report-frame" src="/api/reports/{rel_path}" '
                    'style="width: 100%; height: 82vh; min-height: 820px; border: 1px solid #cbd5e1; border-radius: 8px; background: white; box-shadow: 0 4px 12px rgba(0,0,0,0.04);"'
                )

        # Initial selection on mount
        initial_items = get_filtered_items()
        if initial_items:
            select_report(initial_items[0]["rel_path"])
