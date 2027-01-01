"""
src/hal/base.py
Hardware Abstraction Layer data contracts and base backend classes.
Defines telemetry schemas for physical disks, vdevs, and ZFS storage pools.
Includes partition mountpoint and filesystem mount status tracking.
"""

from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional, Tuple
from pydantic import BaseModel, Field


class DiskTelemetry(BaseModel):
    name: str              # e.g. sda, nvme0n1, vd0
    device_path: str       # e.g. /dev/sda
    serial: str            # e.g. 2F4920060284, ZA1JPHVQ
    model: str             # e.g. ST8000NM0045, SSDSC2BB800G7R
    drive_type: str        # HDD, SSD, NVME, RAM, VIRTUAL
    interface_type: str = "SATA"  # SAS, SATA, NVME, USB, VIRTIO, VIRTUAL, RAM
    pool: str = ""         # Active ZFS pool (e.g. "Pool1", "boot-pool")
    capacity_bytes: int
    capacity_human: str
    temperature_c: int
    smart_status: str
    reallocated_sectors: int = 0
    current_pending_sectors: int = 0
    offline_uncorrectable: int = 0
    udma_crc_errors: int = 0
    power_on_hours: int = 0
    wear_level_remaining: Optional[int] = None
    media_errors: Optional[int] = None
    last_test_age_days: int = 0
    critical_warning: bool = False
    available_smart_metrics: List[str] = Field(default_factory=list)
    smart_short_duration_min: Optional[int] = None
    smart_long_duration_min: Optional[int] = None
    smart_duration_source: str = "unknown"
    smart_short_duration_source: str = "unknown"
    scheduled_long_test_day: Optional[str] = None
    scheduled_long_test_date: Optional[str] = None

    # Mount State & Filesystem Telemetry
    is_mounted: bool = True
    mount_point: str = ""  # e.g. "/", "/mnt/data", "[SWAP]", "ZFS: tank"

    # Extended Diagnostic & Protocol Telemetry
    is_standby: bool = False
    smartctl_device_type: Optional[str] = None
    tler_status: str = "N/A"
    tler_read_seconds: Optional[float] = None
    tler_write_seconds: Optional[float] = None
    logical_sector_size: int = 512
    physical_sector_size: int = 512
    link_speed_current: Optional[str] = None
    link_speed_max: Optional[str] = None
    is_link_degraded: bool = False
    scsi_grown_defects: int = 0
    scsi_phy_errors: int = 0
    helium_level: Optional[int] = None
    command_timeouts: int = 0
    has_led: bool = False
    illumination_mode: str = "oob_ses"  # "oob_ses", "inband_pin11", or "none"


class VdevNode(BaseModel):
    name: str
    status: str
    read_errors: int = 0
    write_errors: int = 0
    checksum_errors: int = 0


class PoolTelemetry(BaseModel):
    name: str
    health: str            # ONLINE, DEGRADED, FAULTED
    size_human: str
    free_human: str
    used_human: str
    used_percent: float
    frag_percent: float
    read_errors: int = 0
    write_errors: int = 0
    checksum_errors: int = 0
    scrub_repaired_bytes: int = 0
    scrub_errors: int = 0
    last_scrub_age_days: int = 0
    last_scrub_duration: str = "—"
    last_scrub_timestamp: Optional[float] = None
    is_scan_active: bool = False
    scan_type: str = "NONE"
    scan_status_known: bool = False
    scan_paused: bool = False
    vdevs: List[VdevNode] = []


class StorageHardwareBackend(ABC):
    @abstractmethod
    async def get_disks(self) -> List[DiskTelemetry]:
        """Discovers all physical disks and scrapes immediate health telemetry."""
        pass

    @abstractmethod
    async def get_zpools(self) -> List[PoolTelemetry]:
        """Scrapes pool status, health, IO errors, and scrub telemetry."""
        pass

    async def get_scrub_schedules(
        self,
        pools: Optional[List[PoolTelemetry]] = None,
    ) -> Tuple[Dict[str, Dict[str, Any]], str]:
        """Returns normalized schedules and a status: available, unavailable, or not_applicable."""
        return {}, "not_applicable"

    async def get_array_layout(self) -> Tuple[Dict[str, Tuple[str, str]], Dict[str, str]]:
        """Returns disk name -> (array, vdev), and activity for arrays outside get_zpools()."""
        return {}, {}

    async def get_controller_id(self, disk_name: str) -> str:
        """Identifies the controller a disk without an array hangs off."""
        return disk_name

    @abstractmethod
    async def get_raw_smart(self, device_path: str) -> Dict[str, Any]:
        """Returns raw parsed JSON representation of smartctl output."""
        pass

    async def get_selftest_smart(self, disk: DiskTelemetry) -> Dict[str, Any]:
        """Return a fresh self-test snapshot without intentionally waking the drive."""
        raise RuntimeError("Standby-safe self-test status is not supported by this backend.")

    async def get_extended_selftest_log(
        self, device_path: str, device_type: str, serial: str,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Returns an ATA extended self-test log or an explanation if unavailable."""
        return None, "Extended self-test log is not supported by this backend."

    async def export_raw_smart(self, device_path: str, format_type: str = "json") -> Tuple[bool, str, bytes]:
        """
        Exports raw smartctl JSON or human-readable text output.
        Returns: (success: bool, status_message: str, payload_bytes: bytes)
        """
        return False, "Not implemented on base backend", b""
