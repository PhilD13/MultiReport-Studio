"""
src/ui/layout.py
Top navigation header, application theme setup, and persistent settings save trigger.
Displays dynamic server hostname branding and simulator status badge.
"""

import socket
from nicegui import ui
from src.config.manager import ConfigManager
from src.ui.notices import render_bell


# Scoped to narrow portrait screens so landscape and desktop layouts are unaffected.
MOBILE_PORTRAIT_CSS = """
.report-frame { height: 82vh; min-height: 820px; }
@media (orientation: portrait) and (max-width: 600px) {
    .nicegui-content { padding: 4px; }
    .q-tab-panels.main-panels { padding: 4px; }
    .main-panels .q-tab-panel { padding: 8px 4px; }
    .main-tabs { padding: 0 32px; }
    .report-select { min-width: 0; flex-basis: 100%; }
    .report-select .q-field__native > span {
        overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }
    .report-select .q-field__native, .report-select .q-field__control-container {
        min-width: 0; flex-wrap: nowrap;
    }
    .report-frame { height: var(--report-height, 82vh); min-height: 0; }
}
"""

# Lets the page do the scrolling on a phone, not a box inside the page.
REPORT_AUTOSIZE_JS = """
<script>
(() => {
    const fit = (frame) => {
        const root = frame.contentDocument && frame.contentDocument.documentElement;
        const height = root ? Math.ceil(root.getBoundingClientRect().height) : 0;
        if (height) frame.style.setProperty('--report-height', (height + 2) + 'px');
    };
    const watch = (frame) => {
        fit(frame);
        if (frame.contentDocument) {
            new ResizeObserver(() => fit(frame)).observe(frame.contentDocument.documentElement);
        }
    };
    document.addEventListener('load', (event) => {
        if (event.target.classList && event.target.classList.contains('report-frame')) watch(event.target);
    }, true);
})();
</script>
"""


def setup_theme():
    """Applies clean, high-contrast primary/secondary colors and phone layout rules."""
    ui.colors(
        primary="#1976D2",
        secondary="#26A69A",
        accent="#9C27B0"
    )
    ui.add_css(MOBILE_PORTRAIT_CSS)
    ui.add_head_html(REPORT_AUTOSIZE_JS)


def render_header(config_mgr: ConfigManager):
    """Renders the top navigation header with host branding and explicit app settings save."""
    config = config_mgr.config
    host_name = config.system.host_display_name or socket.gethostname()
    is_sim = config.system.simulator_mode

    with ui.header().classes("bg-slate-900 text-white flex justify-between items-center px-4 py-2 border-b border-slate-800"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("storage", size="2rem").classes("text-blue-400")
            ui.label("MultiReport Studio").classes("text-xl font-bold tracking-wide")

            # Dynamic Server Hostname Badge
            host_badge_color = "amber-9" if is_sim else "indigo-7"
            host_label = f"{host_name} (Simulated)" if is_sim else host_name
            ui.badge(host_label, color=host_badge_color).props(
                "text-color=white text-xs font-bold font-mono"
            ).tooltip(f"Active Server Identity: {host_name}")

            ui.badge("v5.0", color="slate-700").props("text-color=white text-[10px]")

        with ui.row().classes("items-center gap-3"):
            # Ambient Simulator Notification
            if is_sim:
                ui.badge("⚠️ SIMULATOR ACTIVE", color="amber-9").props("text-color=white text-xs font-bold")

            render_bell()

            # Explicit Save Application Settings Button
            def save_app_settings():
                config_mgr.save()
                ui.notify(
                    "MultiReport application settings saved to master_config.json",
                    type="positive"
                )

            ui.button(
                "Save App Settings",
                icon="save",
                on_click=save_app_settings
            ).props("dense flat color=white text-xs").tooltip(
                "Saves MultiReport application preferences, schedules, and thresholds to persistent storage"
            )
