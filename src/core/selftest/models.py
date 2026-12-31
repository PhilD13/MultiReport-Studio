from datetime import datetime
from typing import List, Optional, Dict
from dataclasses import dataclass, field


@dataclass
class SelfTestConfig:
    """Config parameters mapped from MasterConfig / multi_report_config.txt."""
    short_test_mode: int = 2                       # 1=Daily N drives, 2=All drives, 3=Disabled
    short_delay_between_drives: int = 0            # Seconds delay between starting tests
    short_completion_delay_seconds: int = 180      # Default short-test report wait
    short_days_of_week: List[int] = field(default_factory=lambda: [1, 2, 3, 4, 5, 6, 7])

    long_test_mode: int = 1                        # 1=Daily N drives, 2=All drives, 3=Disabled
    long_delay_between_drives: int = 1             # Seconds delay between starting tests
    long_drives_per_day: int = 1                   # Drives to test per day (Mode 1)
    long_days_of_week: List[int] = field(default_factory=lambda: [1, 2, 3, 4, 5, 6])
    long_sort_order: str = "Serial"                # "Serial" or "DriveID"

    scrub_protection: bool = True                  # Don't start long test if pool is scrubbing
    resilver_protection: bool = True               # Cancel/skip long test if pool is resilvering
    ignore_drives: List[str] = field(default_factory=list)

    @classmethod
    def from_model(cls, model, ignore_drives: Optional[List[str]] = None) -> "SelfTestConfig":
        """Builds SelfTestConfig from MasterConfig's smart_selftest model."""
        def parse_days(value: str) -> List[int]:
            return [int(d.strip()) for d in value.split(",") if d.strip().isdigit()]

        return cls(
            short_days_of_week=parse_days(model.short_days_of_week),
            short_test_mode=model.short_test_mode,
            short_delay_between_drives=model.short_delay_between_drives,
            short_completion_delay_seconds=model.short_test_delay_seconds,
            long_test_mode=model.long_test_mode,
            long_delay_between_drives=model.long_delay_between_drives,
            long_drives_per_day=model.long_drives_per_day,
            long_days_of_week=parse_days(model.long_days_of_week),
            long_sort_order=model.long_testing_order,
            ignore_drives=ignore_drives or [],
        )


@dataclass
class DriveTestTarget:
    name: str                                      # e.g., sda
    device_path: str                               # e.g., /dev/sda
    serial: str
    model: str
    drive_type: str = "HDD"
    interface_type: str = "SATA"
    assigned_pool: Optional[str] = None
    capacity_bytes: int = 0
    smart_short_duration_min: Optional[int] = None
    smart_long_duration_min: Optional[int] = None
    scheduled_long_test_day: Optional[str] = None
    scheduled_long_test_date: Optional[str] = None


@dataclass
class DailyTestPlan:
    """The calculated test plan for today."""
    date_str: str                                  # YYYY-MM-DD
    day_name: str                                  # e.g., Monday
    day_of_week: int                               # 1 = Mon ... 7 = Sun
    short_test_drives: List[DriveTestTarget] = field(default_factory=list)
    long_test_drives: List[DriveTestTarget] = field(default_factory=list)
    skipped_drives: Dict[str, str] = field(default_factory=dict)  # { serial: "Reason" }


@dataclass
class TestResult:
    device: str
    serial: str
    test_type: str                                 # "short" or "long"
    status: str                                    # IN_PROGRESS, PASSED, FAILED, ABORTED, UNVERIFIED
    message: str = ""
    model: str = ""
    progress_percent: Optional[float] = None
    baseline_signature: str = ""
    started_at_monotonic: Optional[float] = None
