from abc import ABC, abstractmethod
from typing import List, Dict, Any, Optional
from pydantic import BaseModel


class DiskTelemetry(BaseModel):
    name: str              # e.g. sda, nvme0n1
    device_path: str       # e.g. /dev/sda
    serial: str            # e.g. 2F4920060284
    model: str             # e.g. ST8000NM0045
    drive_type: str        # HDD, SSD, NVME
    interface_type: str = "SATA"  # SAS, SATA, NVME, USB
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
    last_scrub_duration: str = "00:00:00"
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

    @abstractmethod
    async def get_raw_smart(self, device_path: str) -> Dict[str, Any]:
        """Returns raw parsed JSON representation of smartctl output."""
        pass
