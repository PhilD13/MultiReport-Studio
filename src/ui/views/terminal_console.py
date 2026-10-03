import os
from nicegui import ui
from src.process.supervisor import supervisor, TaskState
from src.config.manager import ConfigManager


def render_terminal_view(config_mgr: ConfigManager):
    config = config_mgr.config

    with ui.column().classes("w-full gap-4"):

        # Control Panel Card
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("terminal", size="1.8rem").classes("text-slate-800")
                    ui.label("Task Execution & Live Logs").classes("text-lg font-bold text-slate-800")

                # Dynamic status badge
                status_badge = ui.badge("IDLE", color="slate").props("text-color=white text-sm")

            ui.separator().classes("my-3")

            # Execution action buttons
            with ui.row().classes("gap-3 flex-wrap items-center"):

                async def execute_multi_report(flags: list[str], label: str):
                    script_path = "/app/legacy/multi_report.sh"
                    if not os.path.exists(script_path) and not config.system.simulator_mode:
                        ui.notify(f"Script not found at {script_path}", type="negative")
                        return

                    cmd = ["bash", script_path] + flags
                    env = config_mgr.export_legacy_environment()

                    started = await supervisor.run_task(
                        task_name=f"multi_report.sh {' '.join(flags)}".strip(),
                        cmd=cmd,
                        env=env,
                        cwd="/app/legacy",
                        is_simulated=config.system.simulator_mode
                    )
                    if started:
                        ui.notify(f"Dispatched task: {label}", type="positive")
                    else:
                        ui.notify("Another task is currently running!", type="warning")

                async def execute_selftest(flags: list[str], label: str):
                    script_path = "/app/legacy/drive_selftest.sh"
                    if not os.path.exists(script_path) and not config.system.simulator_mode:
                        ui.notify(f"Script not found at {script_path}", type="negative")
                        return

                    cmd = ["bash", script_path] + flags
                    started = await supervisor.run_task(
                        task_name=f"drive_selftest.sh {' '.join(flags)}".strip(),
                        cmd=cmd,
                        is_simulated=config.system.simulator_mode
                    )
                    if started:
                        ui.notify(f"Dispatched task: {label}", type="positive")
                    else:
                        ui.notify("Another task is currently running!", type="warning")

                btn_run = ui.button(
                    "Run Multi-Report",
                    icon="play_arrow",
                    on_click=lambda: execute_multi_report([], "Standard Report")
                ).props("color=primary")

                btn_force = ui.button(
                    "Force Run (-force)",
                    icon="bolt",
                    on_click=lambda: execute_multi_report(["-force"], "Force Run")
                ).props("color=deep-orange")

                btn_dev = ui.button(
                    "Dev Mode (-dev)",
                    icon="bug_report",
                    on_click=lambda: execute_multi_report(["-dev"], "Dev Mode")
                ).props("color=purple")

                btn_demo = ui.button(
                    "Self-Test Forecast (-demo)",
                    icon="preview",
                    on_click=lambda: execute_selftest(["-demo"], "Self-Test Demo")
                ).props("color=teal")

                btn_abort = ui.button(
                    "Abort Running Task",
                    icon="stop",
                    on_click=lambda: supervisor.abort_task()
                ).props("color=red")

                ui.button(
                    "Clear Log",
                    icon="delete_sweep",
                    on_click=lambda: log_view.clear()
                ).props("flat")

        # Live WebSockets Log Display
        log_view = ui.log(max_lines=2000).classes("w-full h-[550px] bg-slate-950 text-emerald-400 font-mono text-xs p-4 rounded-lg shadow-inner border border-slate-800")

        # Stream lines directly into the log_view widget
        supervisor.register_listener(log_view.push)

        # Pre-fill log with existing buffer on view render
        for line in supervisor.log_buffer:
            log_view.push(line)

        # Periodic timer to update status badge & button enable/disable states
        def update_ui_state():
            state = supervisor.state
            status_badge.text = f"{state} ({supervisor.active_task_name or 'None'})"

            color_map = {
                TaskState.IDLE: "slate",
                TaskState.RUNNING: "blue-8",
                TaskState.COMPLETED: "positive",
                TaskState.FAILED: "negative",
                TaskState.ABORTED: "amber-9"
            }
            status_badge.props(f"color={color_map.get(state, 'slate')}")

            is_running = state == TaskState.RUNNING
            btn_run.set_enabled(not is_running)
            btn_force.set_enabled(not is_running)
            btn_dev.set_enabled(not is_running)
            btn_demo.set_enabled(not is_running)
            btn_abort.set_enabled(is_running)

        ui.timer(0.5, update_ui_state)
