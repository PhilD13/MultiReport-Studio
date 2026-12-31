"""
src/config/models.py
Pydantic data models for configuration schemas, thresholds, notifications,
system logging policies, and per-drive defect/timeout baseline overrides.
"""

from typing import Dict, List, Optional
from datetime import datetime
from pydantic import BaseModel, Field


class SystemConfig(BaseModel):
    simulator_mode: bool = False
    log_level: str = "INFO"
    telemetry_poll_interval_seconds: int = 3
    skip_standby_polling: bool = True
    trend_collection_enabled: bool = True
    trend_hourly_retention_days: int = Field(default=30, ge=1, le=365)
    trend_daily_retention_days: int = Field(default=365, ge=1, le=3650)
    report_output_directory: str = "/reports"
    report_retention_count: int = 60     # 0 = Keep All, otherwise prune older reports
    report_retention_approved_directory: str = ""
    report_retention_approved_count: int = -1
    lock_file_path: str = "/tmp/multi_report.lock"
    host_display_name: str = "TrueNAS"
    theme: str = "light"
    reporting_engine: str = "native"     # "native" (fast ~9s) or "legacy" (multi_report.sh ~7m)
    schedule_mode: str = "Daily"
    automatic_tests_enabled: bool = True
    schedule_time: str = "08:00"
    schedule_days: List[str] = Field(default_factory=lambda: ["1", "2", "3", "4", "5", "6", "7"])
    schedule_cron: str = "0 8 * * *"
    schedule_auto_email: bool = True
    schedule_catchup_missed: bool = False  # False = Container restarts never send emails unexpectedly


class NotificationConfig(BaseModel):
    email_enabled: bool = True
    smtp_server: str = ""
    smtp_port: int = 587
    use_tls: bool = True
    use_auth: bool = True
    smtp_username: str = ""
    smtp_password: str = ""
    from_address: str = "email@example.com"
    to_addresses: List[str] = Field(default_factory=lambda: ["email@example.com"])
    alert_email: str = "email@example.com"
    alert_on_warning_temp: bool = True
    alert_on_warning_error: bool = True
    alert_on_critical_error: bool = True
    email_on_long_test_failure: bool = True
    email_on_alarm_only: bool = False
    subject_critical: str = "*CRITICAL ERROR* SMART Testing Results for {hostname} *CRITICAL ERROR*"
    subject_warning: str = "*WARNING* SMART Testing Results for {hostname} *WARNING*"
    subject_normal: str = "SMART Testing Results for {hostname} - All is Good"


class ThresholdMetric(BaseModel):
    show: bool = True
    alarm: bool = False
    warn: Optional[float] = None
    crit: Optional[float] = None


class ZpoolSettings(BaseModel):
    show_report: bool = True
    used_warn_percent: int = 80
    scrub_age_warn_days: int = 37
    frag_warn_percent: int = 80
    metrics: Dict[str, ThresholdMetric] = Field(default_factory=dict)


class HDDGlobalSettings(BaseModel):
    report_title: str = "Spinning Rust Summary Report"
    temp_warn: int = 45
    temp_crit: int = 50
    spin_retry_warn: int = 5
    spin_retry_crit: int = 10
    sectors_warn: int = 1
    sectors_crit: int = 10
    realloc_sect_warn: int = 1
    realloc_sect_crit: int = 10
    realloc_warn: int = 0
    realloc_evnt_warn: int = 1
    realloc_evnt_crit: int = 10
    pending_sect_warn: int = 1
    pending_sect_crit: int = 10
    offline_unc_warn: int = 1
    offline_unc_crit: int = 10
    udma_crc_warn: int = 1
    udma_crc_crit: int = 10
    cmd_timeout_warn: int = 5
    cmd_timeout_crit: int = 10
    raw_read_warn: int = 5
    raw_read_crit: int = 100
    seek_errors_warn: int = 5
    seek_errors_crit: int = 100
    multizone_warn: int = 1
    multizone_crit: int = 5
    helium_min: int = 99
    helium_crit: int = 90
    test_age_warn_days: int = 3
    test_age_crit_days: int = 7


class SSDGlobalSettings(BaseModel):
    report_title: str = "SSD Summary Report"
    temp_warn: int = 50
    temp_crit: int = 60
    wear_level_warn: int = 30
    wear_level_crit: int = 5
    realloc_sect_warn: int = 1
    realloc_sect_crit: int = 10
    realloc_evnt_warn: int = 1
    realloc_evnt_crit: int = 10
    pending_sect_warn: int = 1
    pending_sect_crit: int = 10
    offline_unc_warn: int = 5
    offline_unc_crit: int = 10
    udma_crc_warn: int = 5
    udma_crc_crit: int = 100
    test_age_warn_days: int = 3
    test_age_crit_days: int = 7


class NVMeGlobalSettings(BaseModel):
    report_title: str = "NVMe Summary Report"
    temp_warn: int = 55
    temp_crit: int = 60
    media_errors_warn: int = 1
    media_errors_crit: int = 1
    wear_level_warn: int = 30
    wear_level_crit: int = 5
    test_age_warn_days: int = 3
    test_age_crit_days: int = 7


class GlobalDriveSettings(BaseModel):
    hdd: HDDGlobalSettings = Field(default_factory=HDDGlobalSettings)
    ssd: SSDGlobalSettings = Field(default_factory=SSDGlobalSettings)
    nvme: NVMeGlobalSettings = Field(default_factory=NVMeGlobalSettings)


class CustomDriveOverride(BaseModel):
    reallocated_sectors_offset: int = 0
    command_timeouts_offset: int = 0
    pending_sectors_offset: int = 0
    offline_unc_offset: int = 0
    udma_crc_offset: int = 0


class SmartSelftestConfig(BaseModel):
    short_test_mode: int = 2
    short_test_paused_until: Optional[datetime] = None
    short_delay_between_drives: int = 0
    short_test_delay_seconds: int = 180
    long_test_mode: int = 1
    long_delay_between_drives: int = 1
    long_testing_order: str = "Serial"
    long_drives_per_day: int = 1
    long_test_period: str = "Month"
    long_days_of_week: str = "1,2,3,4,5,6"
    short_days_of_week: str = "1,2,3,4,5,6,7"


class TLERConfig(BaseModel):
    auto_enforce_enabled: bool = False
    enforce_on_boot: bool = True
    enforce_on_schedule: bool = True
    read_timeout_seconds: float = 7.0
    write_timeout_seconds: float = 7.0
    skip_standby_drives: bool = True
    alert_on_disabled: bool = True


class AddonsConfig(BaseModel):
    smr_enable: bool = True
    smr_update: bool = False
    smr_ignore_alarm: bool = True
    partition_check: bool = True
    partition_backup: bool = True
    spencer_enable: bool = False
    high_contrast: bool = False


class MasterConfig(BaseModel):
    version: str = "5.0.0-beta.2"
    system: SystemConfig = Field(default_factory=SystemConfig)
    notifications: NotificationConfig = Field(default_factory=NotificationConfig)
    zpool_settings: ZpoolSettings = Field(default_factory=ZpoolSettings)
    global_drive_settings: GlobalDriveSettings = Field(default_factory=GlobalDriveSettings)
    custom_drives: Dict[str, CustomDriveOverride] = Field(default_factory=dict)
    raw_custom_drives_list: str = ""
    smart_selftest: SmartSelftestConfig = Field(default_factory=SmartSelftestConfig)
    tler: TLERConfig = Field(default_factory=TLERConfig)
    addons: AddonsConfig = Field(default_factory=AddonsConfig)