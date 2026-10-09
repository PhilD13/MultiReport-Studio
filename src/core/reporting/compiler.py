import sys
import logging
from pathlib import Path
from jinja2 import Environment, FileSystemLoader

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.core.reporting.models import StorageReportSnapshot, AlertLevel

logger = logging.getLogger("multireport.reporting.compiler")

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"


def alert_cell_filter(status) -> str:
    """Jinja filter returning inline CSS styles for table cells based on alert level."""
    val = getattr(status, "value", str(status))
    if val == "CRIT":
        return "background-color: #fee2e2; color: #991b1b; font-weight: bold;"
    elif val == "WARN":
        return "background-color: #fef3c7; color: #92400e; font-weight: bold;"
    elif val == "OVERRIDE":
        return "background-color: #fef08a; color: #854d0e; font-weight: bold;"
    return ""


def alert_badge_filter(status: AlertLevel) -> str:
    """Jinja filter returning inline CSS styles for status badges."""
    if status == AlertLevel.CRIT:
        return "background-color: #dc2626; color: #ffffff;"
    elif status == AlertLevel.WARN:
        return "background-color: #d97706; color: #ffffff;"
    return "background-color: #16a34a; color: #ffffff;"


class ReportCompiler:
    """Renders StorageReportSnapshot into email-safe standalone HTML using Jinja2."""

    def __init__(self):
        self.env = Environment(
            loader=FileSystemLoader(str(TEMPLATE_DIR)),
            autoescape=False
        )
        # Register custom styling filters
        self.env.filters["alert_cell"] = alert_cell_filter
        self.env.filters["alert_badge"] = alert_badge_filter

    def compile_html(self, snapshot: StorageReportSnapshot) -> str:
        """Compiles the report snapshot into an HTML email document."""
        template = self.env.get_template("email_report.html.j2")
        return template.render(snapshot=snapshot)


# Standalone verification runner
if __name__ == "__main__":
    import asyncio
    from src.config.manager import ConfigManager
    from src.hal.simulator import SimulatorBackend
    from src.core.reporting.collector import ReportDataCollector

    async def test_compiler():
        print("Testing ReportCompiler against Simulator dataset...")
        cfg_mgr = ConfigManager()
        hal = SimulatorBackend()

        collector = ReportDataCollector(cfg_mgr, hal)
        snapshot = await collector.collect_snapshot()

        compiler = ReportCompiler()
        html_out = compiler.compile_html(snapshot)

        out_path = Path("test_compiled_report.html")
        out_path.write_text(html_out, encoding="utf-8")

        print(f"  [✓] Report compiled successfully ({len(html_out)} bytes) -> saved to {out_path}")
        print(f"  [✓] Subject Line: {snapshot.meta.email_subject}")
        print("\nCompiler verification complete!")

    asyncio.run(test_compiler())
