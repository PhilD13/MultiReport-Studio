"""
src/ui/views/reports_viewer.py
Standalone viewer for compiled historical HTML storage reports, drive diagnostic sweeps,
and archived backups and support bundles.
Features top-anchored controls, multi-category report filtering, descriptive titles,
and a persistent toggle between auto-loading the latest report vs. manual refreshing.
"""

import os
import re
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional, Callable
from nicegui import ui, app

from src.config.manager import ConfigManager
from src.ui.views.retention_controls import render_retention_controls
from src.utils.report_files import delete_report_files, ensure_report_subdirectory

logger = logging.getLogger("multireport.ui.reports")


def _classify_archive(filename: str) -> tuple[str, str]:
    if "truenas_config" in filename:
        return "backups", "TrueNAS Configuration Backup"
    if filename.startswith(("truenas_storage_dump_", "diagnostic_support_dump_")):
        return "support", "Diagnostic Support Bundle"
    return "other_archives", "Other Archive"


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


def render_reports_view(config_mgr: ConfigManager) -> Callable[[], None]:
    config = config_mgr.config
    base_report_dir = _resolve_reports_dir(config.system.report_output_directory)

    # Ensure semantic subdirectories exist
    ensure_report_subdirectory(base_report_dir, "diagnostics")
    ensure_report_subdirectory(base_report_dir, "backups")

    # User preferences stored in session
    auto_load_pref = app.storage.user.get("reports_auto_load_latest", True)
    selected_report = app.storage.user.get("reports_selected_report")

    view_state: Dict[str, Any] = {
        "category": "all",
        "active_relative_path": selected_report if isinstance(selected_report, str) else None,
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
                elif "nvme_test" in p.name:
                    routine_label = "NVMe Self-Test"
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
                category, type_tag = _classify_archive(p.name)
                size_mb = round(p.stat().st_size / (1024 * 1024), 2)
                items.append({
                    "rel_path": rel,
                    "full_path": p,
                    "category": category,
                    "label": f"📦 [{type_tag}] {m_time} ({p.name}, {size_mb} MB)",
                    "mtime": p.stat().st_mtime,
                    "is_archive": True,
                })

        # Sort all items by modification time descending
        items.sort(key=lambda x: x["mtime"], reverse=True)
        return items

    def datetime_from_path(p: Path) -> str:
        """Extracts human-readable timestamp from filename or modification date."""
        m = re.search(r'(\d{4})[-_]?(\d{2})[-_]?(\d{2})[-_](\d{2,6})', p.name)
        if m:
            year, month, day, t_part = m.groups()
            t_fmt = f"{t_part[:2]}:{t_part[2:4]}:{t_part[4:6]}" if len(t_part) >= 6 else t_part
            return f"{year}-{month}-{day} {t_fmt}"
        return str(p.name)

    def get_filtered_items() -> List[Dict[str, Any]]:
        all_i = scan_all_reports()
        view_state["available_items"] = all_i
        cat = view_state["category"]
        if cat in ("backups", "support", "other_archives") and not any(
            item["category"] == cat for item in all_i
        ):
            cat = view_state["category"] = "all"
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
                        ui.label("Review MultiReport snapshots, diagnostics, and archived files.").classes("text-xs text-slate-500")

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
                        items = refresh_report_list()
                        if items:
                            ui.notify(f"Updated: {len(items)} report(s) available in this category.", type="info")
                        else:
                            ui.notify("No reports found in this category.", type="warning")

                    ui.button("Refresh List", icon="refresh", on_click=refresh_reports_in_place).props(
                        "flat dense color=indigo text-xs"
                    ).tooltip("Re-scans reports directory and updates list reactively")

                    def confirm_delete(items: List[Dict[str, Any]]) -> None:
                        with ui.dialog() as dialog, ui.card().classes("w-[700px] max-w-full p-5 gap-3"):
                            ui.label("Confirm Deletion").classes("text-lg font-bold")
                            ui.label(
                                f"Permanently delete the following {len(items)} file(s)? This cannot be undone."
                            ).classes("text-sm")
                            if any(item["category"] == "backups" for item in items):
                                ui.label("This includes TrueNAS configuration backups.").classes(
                                    "text-sm font-bold text-red-700"
                                )
                            with ui.scroll_area().classes("w-full h-64 border"):
                                for item in items:
                                    ui.label(item["rel_path"]).classes("text-xs font-mono")

                            def delete() -> None:
                                dialog.close()
                                try:
                                    deleted = delete_report_files(
                                        base_report_dir, [item["rel_path"] for item in items]
                                    )
                                except (OSError, ValueError) as exc:
                                    logger.warning("Could not delete reports: %s", exc)
                                    ui.notify(f"Could not delete reports: {exc}", type="negative")
                                else:
                                    ui.notify(f"Deleted {deleted} file(s).", type="positive")
                                refresh_report_list()

                            with ui.row().classes("w-full justify-end"):
                                ui.button("Cancel", on_click=dialog.close).props("flat")
                                ui.button("Delete", on_click=delete).props("color=negative")
                        dialog.open()

                    def delete_selected() -> None:
                        active = view_state["active_relative_path"]
                        items = [item for item in get_filtered_items() if item["rel_path"] == active]
                        if items:
                            confirm_delete(items)
                        else:
                            ui.notify("No report selected to delete.", type="warning")

                    def delete_several() -> None:
                        items = get_filtered_items()
                        if not items:
                            ui.notify("No reports to delete.", type="warning")
                            return
                        with ui.dialog() as dialog, ui.card().classes("w-[700px] max-w-full p-5 gap-3"):
                            ui.label("Select Reports to Delete").classes("text-lg font-bold")
                            with ui.scroll_area().classes("w-full h-80 border"):
                                boxes = [(ui.checkbox(item["label"]).props("dense").classes("text-xs"), item)
                                         for item in items]

                            def proceed() -> None:
                                chosen = [item for box, item in boxes if box.value]
                                if not chosen:
                                    ui.notify("Tick at least one report.", type="warning")
                                    return
                                dialog.close()
                                confirm_delete(chosen)

                            with ui.row().classes("w-full justify-end"):
                                ui.button("Cancel", on_click=dialog.close).props("flat")
                                ui.button("Continue", on_click=proceed).props("color=primary")
                        dialog.open()

                    def clear_category() -> None:
                        items = get_filtered_items()
                        if items:
                            confirm_delete(items)
                        else:
                            ui.notify("No reports to delete.", type="warning")

                    ui.button("Delete", icon="delete", on_click=delete_selected).props(
                        "flat dense color=negative text-xs"
                    ).tooltip("Delete the report shown below")
                    ui.button("Delete Several", icon="checklist", on_click=delete_several).props(
                        "flat dense color=negative text-xs"
                    )
                    ui.button("Clear Category", icon="delete_sweep", on_click=clear_category).props(
                        "flat dense color=negative text-xs"
                    ).tooltip("Delete every item in the selected category")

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
                        ]
                        archive_categories = (
                            ("backups", "TrueNAS Configuration Backups", "backup"),
                            ("support", "Diagnostic Support Bundles", "inventory_2"),
                            ("other_archives", "Other Archives", "archive"),
                        )
                        present_categories = {item["category"] for item in view_state["available_items"]}
                        categories.extend(category for category in archive_categories if category[0] in present_categories)
                        for c_key, c_label, c_icon in categories:
                            is_sel = view_state["category"] == c_key
                            btn_col = "bg-blue-600 text-white font-bold" if is_sel else "bg-slate-100 text-slate-700 hover:bg-slate-200"

                            def switch_cat(k=c_key):
                                view_state["category"] = k
                                refresh_report_list()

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
                            refresh_report_list()
                        ui.notify(f"Auto-load latest report {'enabled' if val else 'disabled'}.", type="info")

                    ui.checkbox(
                        "Auto-Load Latest Report",
                        value=view_state["auto_load_latest"],
                        on_change=on_auto_load_toggled
                    ).props("dense text-xs").tooltip(
                        "When enabled, opening or returning to this view automatically loads the newest document"
                    )

                if "backups" in {item["category"] for item in view_state["available_items"]}:
                    ui.label(
                        f"Warning: Existing TrueNAS configuration backups remain in {base_report_dir.resolve()} "
                        "or its backups subdirectory. They may contain credentials and encryption keys and may "
                        "be accessible through the reports service. Move them to secure storage and remove "
                        "unprotected server copies."
                    ).classes("text-xs text-amber-900 bg-amber-50 border border-amber-300 rounded p-2 w-full")

                # Report Dropdown Row
                with ui.row().classes("w-full items-center justify-between gap-4 flex-wrap pt-1"):
                    if items:
                        dropdown_options = {it["rel_path"]: it["label"] for it in items}

                        if view_state["active_relative_path"] not in dropdown_options:
                            view_state["active_relative_path"] = None

                        report_select = ui.select(
                            options=dropdown_options,
                            value=view_state["active_relative_path"],
                            label="Select Historical Report or Diagnostic Run",
                            on_change=lambda e: select_report(e.value)
                        ).classes("report-select flex-1 min-w-[320px]").props("dense outlined text-xs")

                        ui.badge(f"{len(items)} Items Available", color="slate").props("text-color=white text-xs")
                    else:
                        ui.label("No reports found in this category. Generate one via Console or Diagnostics.").classes("text-slate-400 italic text-xs")

        render_dropdown_card()

        with ui.expansion("Report Retention", icon="folder_zip").classes(
            "w-full bg-white border border-slate-300 shadow-sm"
        ):
            refresh_retention = render_retention_controls(config_mgr, on_pruned=lambda: refresh_report_list())

        # -------------------------------------------------------------
        # 3. REPORT DISPLAY CANVAS (MOUNTED BELOW CONTROLS)
        # -------------------------------------------------------------
        display_container = ui.column().classes("w-full")

        def select_report(rel_path: str):
            display_container.clear()
            view_state["active_relative_path"] = rel_path
            app.storage.user["reports_selected_report"] = rel_path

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
                category, type_tag = _classify_archive(full_path.name)
                with display_container:
                    with ui.card().classes("w-full p-8 bg-white border border-slate-300 rounded text-center gap-3 my-2 shadow-sm"):
                        ui.icon("archive", size="3rem").classes("text-purple-700")
                        ui.label(f"{type_tag}: {full_path.name}").classes("font-bold text-base text-slate-800")
                        ui.label(f"Compressed Archive Size: {size_mb} MB").classes("text-xs text-slate-500 font-mono")
                        if category == "backups":
                            description = "This existing archive may contain sensitive TrueNAS configuration and encryption keys."
                        elif category == "support":
                            description = "This archive contains diagnostic information. Review it before sharing."
                        else:
                            description = "This archive has an unrecognized type. Review its contents before sharing."
                        ui.label(description).classes("text-xs text-slate-600 max-w-lg mx-auto")

                        with ui.row().classes("justify-center w-full mt-2"):
                            ui.button(
                                "Download Archive (.tar.gz)",
                                icon="download",
                                on_click=lambda: ui.download(full_path, filename=full_path.name)
                            ).props("color=primary dense text-xs")
                return

            # Render HTML report inside responsive full-width iframe
            with display_container:
                ui.element("iframe").classes("report-frame").props(
                    f'id="report-frame" src="/api/reports/{rel_path}" '
                    'style="width: 100%; border: 1px solid #cbd5e1; border-radius: 8px; background: white; box-shadow: 0 4px 12px rgba(0,0,0,0.04);"'
                )

        def refresh_report_list() -> List[Dict[str, Any]]:
            items = get_filtered_items()
            item_paths = {item["rel_path"] for item in items}

            if view_state["auto_load_latest"] and items:
                select_report(items[0]["rel_path"])
            elif view_state["active_relative_path"] in item_paths:
                select_report(view_state["active_relative_path"])
            else:
                view_state["active_relative_path"] = None
                app.storage.user["reports_selected_report"] = None
                display_container.clear()
                with display_container:
                    message = (
                        "No reports found in this category."
                        if not items
                        else "Select a report to view."
                    )
                    ui.label(message).classes("text-slate-400 italic p-4 text-center")

            render_dropdown_card.refresh()
            return items

        def refresh_reports_on_page_entry() -> None:
            refresh_retention()
            refresh_report_list()

        refresh_report_list()
        return refresh_reports_on_page_entry
