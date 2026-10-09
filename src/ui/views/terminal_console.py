import os
from nicegui import ui
from src.process.supervisor import supervisor, TaskState
from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.core.reporting import ReportGenerator


def render_terminal_view(config_mgr: ConfigManager, hal: StorageHardwareBackend):
    config = config_mgr.config
    native_generator = ReportGenerator(config_mgr, hal)

    with ui.column().classes("w-full gap-4"):

        # Control Panel Card
        with ui.card().classes("w-full p-4 bg-slate-50 border border-slate-200 shadow-sm"):
            with ui.row().classes("justify-between items-center w-full"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("terminal", size="1.8rem").classes("text-slate-800")
                    ui.label("Task Execution & Live Logs").classes("text-lg font-bold text-slate-800")

                status_badge = ui.badge("IDLE", color="slate").props("text-color=white text-sm")

            ui.separator().classes("my-3")

            # Execution action buttons
            with ui.row().classes("gap-3 flex-wrap items-center"):

                # =========================================================
                # NATIVE PYTHON ENGINE RUNNER (1-2 Seconds Execution)
                # =========================================================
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
                    "Run Native Report (Fast)",
                    icon="bolt",
                    on_click=execute_native_report
                ).props("color=positive")

                # =========================================================
                # LEGACY BASH RUNNERS
                # =========================================================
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

                btn_run_legacy = ui.button(
                    "Run Legacy Script (7m)",
                    icon="play_arrow",
                    on_click=lambda: execute_multi_report([], "Legacy Multi-Report")
                ).props("color=primary")

                btn_abort = ui.button(
                    "Abort Task",
                    icon="stop",
                    on_click=lambda: supervisor.abort_task()
                ).props("color=red")

                ui.button("Clear Log", icon="delete_sweep", on_click=lambda: log_view.clear()).props("flat")

        # Live WebSockets Log Display
        log_view = ui.log(max_lines=2000).classes("w-full h-[550px] bg-slate-950 text-emerald-400 font-mono text-xs p-4 rounded-lg shadow-inner border border-slate-800")
        supervisor.register_listener(log_view.push)

        for line in supervisor.log_buffer:
            log_view.push(line)

        def update_ui_state():
            state = supervisor.state
            status_badge.text = f"{state} ({supervisor.active_task_name or 'None'})"
            is_running = state == TaskState.RUNNING
            btn_run_legacy.set_enabled(not is_running)
            btn_abort.set_enabled(is_running)

        ui.timer(0.5, update_ui_state)
