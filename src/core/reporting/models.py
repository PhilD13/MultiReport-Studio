"""
src/core/reporting/models.py
Data models representing in-memory report snapshots, metric triage states, and micro-badges.
"""

from enum import Enum
from typing import List, Dict, Optional, Any
from pydantic import BaseModel, Field


class AlertLevel(str, Enum):
    OK = "OK"              # Normal / Healthy
    OVERRIDE = "OVERRIDE"  # Acknowledged Baseline (Yellow / Amber)
    WARN = "WARN"          # Exceeds warning setpoint
    CRIT = "CRIT"          # Exceeds critical setpoint


class MetricValue(BaseModel):
    """Holds a metric value alongside its display string and evaluated alert level."""
    val: Any
    display: str = ""
    status: AlertLevel = AlertLevel.OK

    @classmethod
    def create(cls, val: Any, display: str = "", status: AlertLevel = AlertLevel.OK):
        return cls(val=val, display=display or str(val), status=status)


class MicroBadge(BaseModel):
    """Pill badge displayed in tables for noteworthy diagnostic exceptions."""
    text: str
    severity: str = "info"  # "info", "warn", "crit", "ok"
    tooltip: str = ""


class PoolReportItem(BaseModel):
    name: str
    status: MetricValue
    size: str
    allocated: str
    free: str
    used_percent: MetricValue
    frag_percent: MetricValue
    read_errors: MetricValue
    write_errors: MetricValue
    cksum_errors: MetricValue
    last_scrub_age_days: MetricValue
    last_scrub_date: str
    scrub_repaired_bytes: MetricValue
    scrub_errors: MetricValue

    # Live Scrub / Resilver Telemetry
    scan_status_known: bool = False
    is_scan_active: bool = False
    scan_type: str = "NONE"                      # "SCRUB", "RESILVER", or "NONE"
    scan_progress_percent: float = 0.0
    scan_rate_human: str = "—"
    scan_eta_human: str = "—"
    last_scrub_duration: str = "—"

    # Sector Alignment & Parity
    ashift: Optional[int] = None
    ashift_mismatch: bool = False
    trim_status: str = "—"


class DriveReportItem(BaseModel):
    # Core Identification
    device: str                  # e.g., sda
    serial: str
    model: str
    capacity: str
    drive_type: str              # HDD, SSD, NVME
    interface_type: str = "SATA" # SATA, SAS, NVME
    tech: str                    # CMR, SMR (RISK), FLASH
    rpm: str = "—"
    assigned_pool: str = "No Pool"

    # Core Health & Triage
    smart_status: MetricValue
    temp: MetricValue
    realloc_sectors: MetricValue
    pending_sectors: MetricValue
    uncorrectable: MetricValue
    udma_crc: MetricValue

    # Firmware & Interface Rules
    tler: MetricValue
    link_speed: str = "—"
    is_link_degraded: bool = False
    sector_format: str = "512"
    is_standby: bool = False

    # Exception Micro-Badges (Dynamically populated)
    micro_badges: List[MicroBadge] = Field(default_factory=list)

    # Extended Diagnostics
    power_on_hours: str = "—"
    test_type: str = "—"
    test_status: str = ""
    test_progress_percent: Optional[float] = None
    helium_level: Optional[MetricValue] = None
    wear_level: Optional[MetricValue] = None
    media_errors: Optional[MetricValue] = None
    last_test_age_days: MetricValue
    last_test_type: str = "—"
    command_timeouts: int = 0
    scsi_grown_defects: int = 0
    scsi_phy_errors: int = 0

    # Raw SMART Attribute Excerpt (for diagnostic appendix)
    raw_smart_attributes_text: str = ""


class ColumnVisibilityConfig(BaseModel):
    show_rpm: bool = True
    show_poh: bool = True
    show_load_cycles: bool = False
    show_spin_retry: bool = False
    show_helium: bool = True
    show_wear_level: bool = True
    show_data_written: bool = False


class DiagnosticAppendix(BaseModel):
    checklist_items: List[str] = Field(default_factory=list)
    zpool_status_raw: Dict[str, str] = Field(default_factory=dict)
    flagged_drives_smart: Dict[str, str] = Field(default_factory=dict)


class ReportTestResult(BaseModel):
    device: str
    serial: str
    model: str
    test_type: str
    status: str
    message: str = ""
    progress_percent: Optional[float] = None


class SystemReportMeta(BaseModel):
    hostname: str = "TrueNAS"
    app_name: str = "Multi-Report"
    app_version: str = "v5.0.0"
    dtd_date: str = "2026-11-17"
    os_name: str = "TrueNAS SCALE"
    os_release: str = "Fangtooth 25.04.2"
    uptime: str = ""
    report_timestamp: str = ""
    total_memory: str = ""
    used_memory: str = ""
    free_memory: str = ""
    test_execution_time: str = "—"
    report_generation_time: str = "—"
    highest_alert: AlertLevel = AlertLevel.OK
    email_subject: str = ""


class StorageReportSnapshot(BaseModel):
    meta: SystemReportMeta
    columns_visible: ColumnVisibilityConfig = Field(default_factory=ColumnVisibilityConfig)
    pools: List[PoolReportItem] = Field(default_factory=list)
    hdds: List[DriveReportItem] = Field(default_factory=list)
    ssds: List[DriveReportItem] = Field(default_factory=list)
    nvmes: List[DriveReportItem] = Field(default_factory=list)
    self_test_results: List[ReportTestResult] = Field(default_factory=list)
    self_test_notes: List[str] = Field(default_factory=list)
    chassis_html: str = ""
    appendix: DiagnosticAppendix = Field(default_factory=DiagnosticAppendix)
