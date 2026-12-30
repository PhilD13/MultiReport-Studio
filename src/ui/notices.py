"""
src/ui/notices.py
One set of rules for every on-screen pop-up, plus the header's recent-notifications bell.

install() routes ui.notify through notify(). Pass persist=True for the result of a
check the user asked for: green results get longer on screen, others stay until dismissed.
"""

from datetime import datetime
from typing import Any, MutableMapping, Optional

from nicegui import app, ui

# Milliseconds before closing; types not listed (warnings, errors) stay until dismissed.
AUTO_CLOSE_MS = {"positive": 6000, "info": 10000}
GREEN_RESULT_MS = 10000
HISTORY_LIMIT = 50

KEEP_ALL_KEY = "notices_keep_all"
HISTORY_KEY = "notices_history"
UNREAD_KEY = "notices_unread"

STYLES = {
    "positive": ("check_circle", "text-green-700"),
    "info": ("info", "text-blue-700"),
    "warning": ("warning", "text-amber-700"),
    "negative": ("error", "text-red-700"),
}

_show = ui.notify


def _storage() -> Optional[MutableMapping[str, Any]]:
    """Per-browser storage, or None outside a page context."""
    try:
        return app.storage.user
    except (RuntimeError, AssertionError, KeyError):
        return None


def notify(message: Any, *, type: Optional[str] = None, persist: bool = False, **kwargs: Any) -> None:
    kind = type or "info"
    store = _storage()
    if store and store.get(KEEP_ALL_KEY):
        timeout = 0
    elif persist:
        timeout = GREEN_RESULT_MS if kind == "positive" else 0
    else:
        timeout = AUTO_CLOSE_MS.get(kind, 0)
    kwargs.setdefault("timeout", timeout)
    # Quasar's own close button is blue, which is hard to read on the coloured backgrounds.
    kwargs.setdefault("actions", [{"label": "OK", "color": "black" if kind == "warning" else "white"}])

    if store is not None:
        entry = {"time": datetime.now().strftime("%b %d %H:%M:%S"), "type": kind, "message": str(message)}
        store[HISTORY_KEY] = [entry, *store.get(HISTORY_KEY, [])][:HISTORY_LIMIT]
        if kind in ("warning", "negative"):
            store[UNREAD_KEY] = store.get(UNREAD_KEY, 0) + 1

    _show(message, type=kind, **kwargs)


def install() -> None:
    ui.notify = notify


def render_bell() -> None:
    """Header button listing recent pop-ups; the badge counts unread warnings and errors."""
    store = app.storage.user
    store.setdefault(KEEP_ALL_KEY, False)
    store.setdefault(UNREAD_KEY, 0)

    @ui.refreshable
    def history() -> None:
        entries = store.get(HISTORY_KEY, [])
        if not entries:
            ui.label("No recent notifications.").classes("text-xs text-slate-500 italic p-2")
        for entry in entries:
            icon, colour = STYLES.get(entry["type"], STYLES["info"])
            with ui.row().classes("w-full items-start gap-2 flex-nowrap border-b border-slate-100 pb-1"):
                ui.icon(icon, size="1.1rem").classes(colour)
                with ui.column().classes("gap-0 min-w-0"):
                    ui.label(entry["message"]).classes("text-xs text-slate-800 break-words")
                    ui.label(entry["time"]).classes("text-[10px] text-slate-400")

    def clear() -> None:
        store[HISTORY_KEY] = []
        store[UNREAD_KEY] = 0
        history.refresh()

    def opened(event: Any) -> None:
        if event.value:
            store[UNREAD_KEY] = 0
            history.refresh()

    with ui.button(icon="notifications").props('flat round dense color=white aria-label="Recent notifications"'):
        ui.tooltip("Recent notifications")
        ui.badge(color="red").props("floating").bind_text_from(
            store, UNREAD_KEY, backward=str
        ).bind_visibility_from(store, UNREAD_KEY, backward=bool)
        with ui.menu().on_value_change(opened):
            with ui.column().classes("w-96 max-w-full p-3 gap-2"):
                ui.switch("Keep all pop-ups until dismissed").bind_value(store, KEEP_ALL_KEY).props("dense")
                with ui.row().classes("w-full justify-between items-center border-t pt-2"):
                    ui.label("Recent notifications").classes("font-bold text-sm text-slate-800")
                    ui.button("Clear", on_click=clear).props("flat dense text-xs")
                with ui.column().classes("w-full max-h-96 overflow-y-auto flex-nowrap gap-1"):
                    history()
