"""
src/ui/views/help_docs.py
Interactive Help & Documentation browser rendering live Markdown guides.
Features instantaneous full-text keyword search across chapter titles and document bodies.
"""

from typing import Dict, Any, List
from nicegui import ui
from src.ui.refresh import refresh_view

from src.utils.docs_manager import DocsManager


def render_help_view():
    """Renders the comprehensive documentation browser with live Markdown viewer."""

    docs_list = DocsManager.list_documents()
    active_doc = {"filename": docs_list[0]["filename"] if docs_list else ""}
    filter_state = {"query": ""}

    with ui.column().classes("w-full gap-4"):

        # Top Control Bar
        with ui.card().classes(
            "w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"
        ):
            with ui.row().classes(
                "justify-between items-center w-full flex-wrap gap-3"
            ):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("menu_book", size="1.8rem").classes("text-slate-800")
                    with ui.column().classes("gap-0"):
                        ui.label(
                            "Help & System Documentation"
                        ).classes("text-xl font-bold text-slate-800")
                        ui.label(
                            "Operational guides, storage diagnostics, and hardware topology runbooks."
                        ).classes("text-xs text-slate-500")

                with ui.row().classes("items-center gap-2"):
                    ui.badge(
                        f"{len(docs_list)} Guides Available",
                        color="blue-8",
                    ).props("text-color=white text-xs")

                    def trigger_print():
                        ui.run_javascript("window.print();")

                    ui.button(
                        "Print / Save PDF",
                        icon="print",
                        on_click=trigger_print,
                    ).props("dense flat color=secondary text-xs")

                    def refresh_all_docs():
                        nonlocal docs_list
                        docs_list = DocsManager.list_documents()
                        if docs_list and not active_doc["filename"]:
                            active_doc["filename"] = docs_list[0]["filename"]
                        render_toc.refresh()
                        refresh_view(render_article)
                        ui.notify("Documentation reloaded from disk.", type="info")

                    ui.button(
                        "Reload Docs",
                        icon="refresh",
                        on_click=refresh_all_docs,
                    ).props("dense flat color=primary text-xs")

        # Master-Detail Layout (1/3 Sidebar TOC + 2/3 Markdown Content)
        with ui.row().classes("w-full items-start gap-4 flex-nowrap"):

            # -------------------------------------------------------------
            # LEFT: TABLE OF CONTENTS WITH FULL-TEXT KEYWORD SEARCH
            # -------------------------------------------------------------
            with ui.card().classes(
                "w-full md:w-80 lg:w-96 p-3 bg-white border border-slate-300 shadow-sm shrink-0"
            ):
                search_input = ui.input(
                    placeholder="Search guides, keywords (e.g. 188, FARM, pwenc)...",
                ).classes("w-full mb-3").props("dense outlined clearable text-xs")

                def on_search_change(e):
                    filter_state["query"] = (e.value or "").strip().lower()
                    render_toc.refresh()

                search_input.on_value_change(on_search_change)

                toc_container = ui.column().classes("w-full gap-1")

                @ui.refreshable
                def render_toc():
                    toc_container.clear()
                    q = filter_state["query"]

                    filtered = []
                    for d in docs_list:
                        if not q:
                            filtered.append((d, "all"))
                        else:
                            in_title = q in d["title"].lower() or q in d["filename"].lower()
                            in_body = q in d.get("content", "").lower()
                            if in_title:
                                filtered.append((d, "title"))
                            elif in_body:
                                filtered.append((d, "body"))

                    with toc_container:
                        if not filtered:
                            ui.label("No matching documentation found.").classes(
                                "text-xs text-slate-400 italic p-2"
                            )
                            return

                        # If active document is not in the filtered search results, auto-select first match
                        filtered_filenames = [item[0]["filename"] for item in filtered]
                        if active_doc["filename"] not in filtered_filenames and filtered:
                            active_doc["filename"] = filtered[0][0]["filename"]
                            refresh_view(render_article)

                        for doc, match_type in filtered:
                            is_active = active_doc["filename"] == doc["filename"]

                            row_cls = (
                                "w-full items-center justify-between px-3 py-2.5 rounded-lg cursor-pointer transition-all "
                            )
                            if is_active:
                                row_cls += "bg-blue-50 border-l-4 border-blue-600 shadow-xs"
                            else:
                                row_cls += "hover:bg-slate-100 border-l-4 border-transparent"

                            def make_select(fname=doc["filename"]):
                                def on_click():
                                    active_doc["filename"] = fname
                                    render_toc.refresh()
                                    render_article.refresh()
                                return on_click

                            with ui.row().classes(row_cls).on("click", make_select()):
                                with ui.column().classes("gap-0 flex-1 min-w-0 pr-1"):
                                    title_col = (
                                        "text-blue-900 font-bold"
                                        if is_active
                                        else "text-slate-800 font-semibold"
                                    )
                                    ui.label(doc["title"]).classes(
                                        f"text-xs {title_col} truncate"
                                    )

                                    with ui.row().classes("items-center gap-1.5 mt-0.5"):
                                        doc_tag = (
                                            "Custom Runbook"
                                            if doc["is_custom"]
                                            else doc["filename"]
                                        )
                                        ui.label(doc_tag).classes(
                                            "text-[10px] text-slate-400"
                                        )

                                        if q and match_type == "body":
                                            ui.badge("Matched in text", color="indigo-7").props(
                                                "text-color=white text-[9px]"
                                            )

                                if is_active:
                                    ui.icon("chevron_right", size="1.1rem").classes(
                                        "text-blue-600 shrink-0"
                                    )

                render_toc()

            # -------------------------------------------------------------
            # RIGHT: LIVE MARKDOWN VIEWER CANVAS
            # -------------------------------------------------------------
            article_container = ui.column().classes("flex-1 min-w-0")

            @ui.refreshable
            def render_article():
                article_container.clear()
                fname = active_doc["filename"]

                with article_container:
                    if not fname:
                        with ui.card().classes(
                            "w-full p-8 text-center text-slate-400 bg-white border border-slate-300"
                        ):
                            ui.icon("article", size="3rem").classes("mb-2")
                            ui.label("Select a document from the left to view.").classes("text-sm")
                        return

                    content = DocsManager.get_document_content(fname)
                    if not content:
                        with ui.card().classes(
                            "w-full p-6 bg-red-50 border border-red-200"
                        ):
                            ui.label(f"Could not load '{fname}'").classes("text-red-700 font-bold")
                        return

                    with ui.card().classes(
                        "w-full p-6 md:p-8 bg-white border border-slate-300 shadow-sm leading-relaxed"
                    ):
                        with ui.row().classes(
                            "justify-between items-center w-full border-b pb-2 mb-4 text-xs text-slate-400"
                        ):
                            ui.label(f"File: docs/{fname}").classes("font-mono")
                            ui.badge("Markdown Guide", color="slate").props("text-color=white text-[9px]")

                        # Render Markdown with GitHub-flavored tables, code blocks & lists
                        ui.markdown(content).classes("w-full text-slate-800 text-sm")

            render_article()
