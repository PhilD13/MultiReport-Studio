"""
src/ui/views/terminal_console.py
Task execution console and live streaming logs view.
Features an integrated terminal card with scrollable history and live in-place active line.
"""

from nicegui import ui
from src.process.supervisor import supervisor, TaskState
from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.core.reporting import ReportGenerator


def render_terminal_view(config_mgr: ConfigManager, hal: StorageHardwareBackend):
    native_generator = ReportGenerator(config_mgr, hal)

    with ui.column().classes("w-full gap-4"):

        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("terminal", size="1.8rem").classes("text-slate-800")
                    ui.label("Task Execution & Live Logs").classes("text-lg font-bold text-slate-800")

                status_badge = ui.badge("IDLE", color="slate").props("text-color=white text-sm")

            ui.separator().classes("my-3")

            with ui.row().classes("gap-3 flex-wrap items-center"):

                async def execute_native_report():
                    btn_native.props("loading")
                    try:
                        ui.notify("Running Native Multi-Report Engine...", type="info")
                        report_path, snapshot, sent, status = await native_generator.generate_report(
                            send_email=True,
                            log_callback=log_view.push
                        )
                        btn_native.props(remove="loading")
                        ui.notify(f"Native report completed! {status}", type="positive" if sent else "info")
                    except Exception as e:
                        import traceback
                        btn_native.props(remove="loading")
                        log_view.push(f"\n[ERROR] Native Engine Error: {e}")
                        for line in traceback.format_exc().splitlines():
                            log_view.push(f"  {line}")
                        ui.notify(f"Native engine error: {e}", type="negative")

                btn_native = ui.button(
                    "Run Native Storage Report",
                    icon="bolt",
                    on_click=execute_native_report
                ).props("color=primary")

                btn_abort = ui.button(
                    "Abort Task",
                    icon="stop",
                    on_click=lambda: supervisor.abort_task()
                ).props("color=red")

                ui.button("Clear Log", icon="delete_sweep", on_click=lambda: log_view.clear()).props("flat")

        # Integrated Terminal Card with History and Live Prompt Line
        with ui.card().classes("w-full bg-slate-950 p-4 rounded-lg shadow-inner border border-slate-800"):
            log_view = ui.log(max_lines=2000).classes(
                "w-full h-[480px] bg-transparent text-emerald-400 font-mono text-xs p-0 border-none"
            )

            # Live In-Place Active Line Prompt
            with ui.row().classes("w-full items-center gap-2 text-emerald-300 font-mono text-xs border-t border-slate-800/80 pt-2 mt-2"):
                active_icon = ui.icon("terminal", size="1rem").classes("text-emerald-500")
                terminal_active_line = ui.label("Ready").classes("font-mono text-xs truncate flex-1")

        supervisor.register_listener(log_view.push)

        for line in supervisor.log_buffer:
            log_view.push(line)

        def update_ui_state():
            state = supervisor.state
            status_badge.text = f"{state} ({supervisor.active_task_name or 'None'})"
            is_running = state == TaskState.RUNNING
            btn_native.set_enabled(not is_running)
            btn_abort.set_enabled(is_running)

            if is_running:
                active_icon.classes(add="animate-pulse")
                if supervisor.active_line:
                    terminal_active_line.set_text(supervisor.active_line)
                else:
                    terminal_active_line.set_text("Executing...")
            else:
                active_icon.classes(remove="animate-pulse")
                terminal_active_line.set_text("Idle")

        ui.timer(0.5, update_ui_state)
