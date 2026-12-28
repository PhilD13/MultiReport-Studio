import unittest
from html.parser import HTMLParser

from src.core.reporting.compiler import ReportCompiler
from src.core.reporting.generator import ReportGenerator
from src.core.reporting.models import (
    DriveReportItem,
    MetricValue,
    PoolReportItem,
    ReportTestResult,
    StorageReportSnapshot,
    SystemReportMeta,
)


def _metric(value=0):
    return MetricValue.create(value)


def _pool(name, **overrides):
    data = {
        "name": name,
        "status": _metric("ONLINE"),
        "size": "10 TB",
        "allocated": "5 TB",
        "free": "5 TB",
        "used_percent": _metric(50),
        "frag_percent": _metric(0),
        "read_errors": _metric(0),
        "write_errors": _metric(0),
        "cksum_errors": _metric(0),
        "last_scrub_age_days": _metric(2),
        "last_scrub_date": "2d ago",
        "scrub_repaired_bytes": _metric(0),
        "scrub_errors": _metric(0),
    }
    data.update(overrides)
    return PoolReportItem(**data)


def _drive():
    return DriveReportItem(
        device="sda",
        serial="SERIAL-A",
        model="Example HDD",
        capacity="10 TB",
        drive_type="HDD",
        tech="CMR",
        smart_status=_metric("PASSED"),
        temp=_metric(35),
        realloc_sectors=_metric(0),
        pending_sectors=_metric(0),
        uncorrectable=_metric(0),
        udma_crc=_metric(0),
        tler=_metric("—"),
        last_test_age_days=_metric(0),
    )


class _TableCells(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cells = []
        self._cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "td":
            self._cell = (dict(attrs), [])

    def handle_data(self, data):
        if self._cell is not None:
            self._cell[1].append(data)

    def handle_endtag(self, tag):
        if tag == "td" and self._cell is not None:
            attrs, text = self._cell
            self.cells.append((attrs, " ".join("".join(text).split())))
            self._cell = None


class TestReportRendering(unittest.TestCase):
    def test_drive_test_result_and_progress_render_in_smart_status_cell(self):
        drive = _drive()
        snapshot = StorageReportSnapshot(
            meta=SystemReportMeta(
                hostname="nas",
                test_execution_time="3 Minutes : 20 Seconds",
                report_generation_time="0 Minutes : 6 Seconds",
            ),
            hdds=[drive],
            pools=[
                _pool(
                    "active",
                    scan_status_known=True,
                    is_scan_active=True,
                    scan_type="SCRUB",
                    scan_progress_percent=27.5,
                    scan_rate_human="1G/s",
                    scan_eta_human="5m",
                ),
                _pool(
                    "complete",
                    scan_status_known=True,
                    last_scrub_duration="0 days 01:23:45",
                ),
                _pool("unknown"),
            ],
        )
        results = [
            ReportTestResult(
                device="sda",
                serial="SERIAL-A",
                model="Example HDD",
                test_type="short",
                status="IN_PROGRESS",
                progress_percent=42,
            )
        ]

        ReportGenerator._attach_self_test_results(snapshot, results)
        html = ReportCompiler().compile_html(snapshot)

        self.assertIn("SMART Status", html)
        self.assertIn("SHORT", html)
        self.assertNotIn(">PASSED<", html)
        self.assertIn("IN_PROGRESS (42%)", html)
        self.assertNotIn("S.M.A.R.T. Self-Test Results", html)
        self.assertIn("SMART Test Execution Time: 3 Minutes : 20 Seconds", html)
        self.assertIn("Report Generation Time: 0 Minutes : 6 Seconds", html)
        self.assertIn("SCRUB: 27.5%", html)
        self.assertIn("Last scrub duration: 0 days 01:23:45", html)
        self.assertIn("Scan status unavailable", html)

    def test_passed_self_test_replaces_duplicate_overall_passed(self):
        drive = _drive()
        snapshot = StorageReportSnapshot(meta=SystemReportMeta(hostname="nas"), hdds=[drive])
        result = ReportTestResult(
            device="sda",
            serial="SERIAL-A",
            model="Example HDD",
            test_type="short",
            status="PASSED",
        )

        ReportGenerator._attach_self_test_results(snapshot, [result])
        html = ReportCompiler().compile_html(snapshot)

        self.assertEqual(html.count("PASSED"), 1)
        self.assertIn("PASSED (100%)", html)

    def test_unverified_self_test_falls_back_to_overall_smart_status(self):
        drive = _drive()
        snapshot = StorageReportSnapshot(meta=SystemReportMeta(hostname="nas"), hdds=[drive])
        result = ReportTestResult(
            device="sda",
            serial="SERIAL-A",
            model="Example HDD",
            test_type="short",
            status="UNVERIFIED",
        )

        ReportGenerator._attach_self_test_results(snapshot, [result])
        html = ReportCompiler().compile_html(snapshot)

        self.assertEqual(drive.test_status, "")
        self.assertIn("PASSED", html)
        self.assertNotIn("UNVERIFIED", html)

    def test_zfs_section_is_hidden_without_pools(self):
        snapshot = StorageReportSnapshot(meta=SystemReportMeta(hostname="nas"))

        html = ReportCompiler().compile_html(snapshot)

        self.assertNotIn("ZFS Storage Pools", html)
        self.assertNotIn("Scrub / Scan Status", html)
        self.assertNotIn("Errors (R/W/Ck)", html)

    def test_completed_status_stays_together_in_each_drive_table(self):
        hdd = _drive()
        hdd.test_status = "PASSED"
        hdd.test_progress_percent = 100
        ssd = _drive()
        ssd.test_status = "FAILED"
        ssd.test_progress_percent = 37
        snapshot = StorageReportSnapshot(
            meta=SystemReportMeta(hostname="nas"), hdds=[hdd], ssds=[ssd]
        )

        cells = _TableCells()
        cells.feed(ReportCompiler().compile_html(snapshot))

        for expected in ("PASSED (100%)", "FAILED (37%)"):
            with self.subTest(status=expected):
                matches = [attrs for attrs, text in cells.cells if text == expected]
                self.assertEqual(len(matches), 1)
                self.assertIn("nowrap", matches[0])
                self.assertIn("white-space: nowrap", matches[0]["style"])

    def test_long_drive_identifiers_can_wrap_in_their_own_cells(self):
        drive = _drive()
        drive.serial = "VERY-LONG-SERIAL-IDENTIFIER"
        drive.model = "A-VERY-LONG-MODEL-IDENTIFIER"
        drive.assigned_pool = "A-VERY-LONG-POOL-NAME"
        snapshot = StorageReportSnapshot(meta=SystemReportMeta(hostname="nas"), hdds=[drive])

        cells = _TableCells()
        cells.feed(ReportCompiler().compile_html(snapshot))

        for expected in (drive.serial, drive.model, drive.assigned_pool):
            with self.subTest(value=expected):
                matches = [attrs for attrs, text in cells.cells if text == expected]
                self.assertEqual(len(matches), 1)
                self.assertIn("overflow-wrap: anywhere", matches[0]["style"])
                self.assertLess(
                    matches[0]["style"].index("word-wrap: break-word"),
                    matches[0]["style"].index("overflow-wrap: anywhere"),
                )

    def test_drive_capacity_and_tler_units_stay_with_their_values(self):
        hdd = _drive()
        hdd.capacity = "7.28 TB"
        hdd.tler = _metric("ACTIVE (7.0s R / 12.5s W)")
        ssd = _drive()
        ssd.capacity = "931.5 GB"
        snapshot = StorageReportSnapshot(
            meta=SystemReportMeta(hostname="nas"), hdds=[hdd], ssds=[ssd]
        )

        html = ReportCompiler().compile_html(snapshot)
        cells = _TableCells()
        cells.feed(html)

        for capacity in (hdd.capacity, ssd.capacity):
            with self.subTest(capacity=capacity):
                matches = [attrs for attrs, text in cells.cells if text == capacity]
                self.assertEqual(len(matches), 1)
                self.assertIn("nowrap", matches[0])
                self.assertIn("white-space: nowrap", matches[0]["style"])
        self.assertIn("ACTIVE (7.0s&nbsp;R / 12.5s&nbsp;W)", html)


if __name__ == "__main__":
    unittest.main()
