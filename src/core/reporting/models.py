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


class DriveReportItem(BaseModel):
    # Core Identification
    device: str                  # e.g., sda
    serial: str
    model: str
    capacity: str
    drive_type: str              # HDD, SSD, NVME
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

    # Optional Extended Metrics (from master_config.json toggles)
    power_on_hours: str = "—"
    start_stop_count: str = "—"
    load_cycle_count: str = "—"
    spin_retry_count: Optional[MetricValue] = None
    realloc_events: Optional[MetricValue] = None
    raw_read_errors: Optional[MetricValue] = None
    seek_errors: Optional[MetricValue] = None
    multizone_errors: Optional[MetricValue] = None
    helium_level: Optional[MetricValue] = None
    wear_level: Optional[MetricValue] = None
    media_errors: Optional[MetricValue] = None
    last_test_age_days: MetricValue
    last_test_type: str = "—"
    data_written_30d: str = "—"

    # Raw SMART Attribute Excerpt (for diagnostic appendix)
    raw_smart_attributes_text: str = ""


class ColumnVisibilityConfig(BaseModel):
    """Controls which optional extended columns render in the HTML tables."""
    show_rpm: bool = True
    show_poh: bool = True
    show_load_cycles: bool = False
    show_spin_retry: bool = False
    show_helium: bool = True
    show_wear_level: bool = True
    show_data_written: bool = False


class DiagnosticAppendix(BaseModel):
    """Holds technical flight-recorder data rendered at the bottom of the report."""
    checklist_items: List[str] = Field(default_factory=list)
    zpool_status_raw: Dict[str, str] = Field(default_factory=dict)         # { "Pool1": "raw zpool status -v..." }
    flagged_drives_smart: Dict[str, str] = Field(default_factory=dict)     # { "/dev/sdb": "smartctl table..." }


class SystemReportMeta(BaseModel):
    hostname: str = "TrueNAS"
    app_name: str = "Multi-Report"
    app_version: str = "v4.5.0"
    dtd_date: str = "2026-09-23"
    os_name: str = "TrueNAS SCALE"
    os_release: str = "Fangtooth 25.04.2.6"
    uptime: str = ""
    report_timestamp: str = ""
    total_memory: str = ""
    used_memory: str = ""
    free_memory: str = ""
    execution_time: str = ""
    highest_alert: AlertLevel = AlertLevel.OK
    email_subject: str = ""


class StorageReportSnapshot(BaseModel):
    """Complete in-memory dataset required to compile the full report."""
    meta: SystemReportMeta
    columns_visible: ColumnVisibilityConfig = Field(default_factory=ColumnVisibilityConfig)
    pools: List[PoolReportItem] = Field(default_factory=list)
    hdds: List[DriveReportItem] = Field(default_factory=list)
    ssds: List[DriveReportItem] = Field(default_factory=list)
    nvmes: List[DriveReportItem] = Field(default_factory=list)
    chassis_html: str = ""       # Pre-rendered chassis table snippet
    appendix: DiagnosticAppendix = Field(default_factory=DiagnosticAppendix)
