import random
from typing import List, Dict, Any
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry, VdevNode


class SimulatorBackend(StorageHardwareBackend):
    def __init__(self):
        # Base synthetic state
        self._temp_offsets = {}

    async def get_disks(self) -> List[DiskTelemetry]:
        # Inject dynamic thermal jitter (±1°C) to simulate continuous telemetry
        def jitter(sn: str, base_temp: int) -> int:
            current_delta = self._temp_offsets.get(sn, 0)
            new_delta = max(-3, min(3, current_delta + random.choice([-1, 0, 1])))
            self._temp_offsets[sn] = new_delta
            return base_temp + new_delta

        return [
            DiskTelemetry(
                name="sda",
                device_path="/dev/sda",
                serial="2F4920060284",
                model="ADATA SP550",
                drive_type="SSD",
                capacity_bytes=512110190592,
                capacity_human="512 GB",
                temperature_c=jitter("2F4920060284", 32),
                smart_status="PASSED",
                reallocated_sectors=0,
                current_pending_sectors=0,
                offline_uncorrectable=0,
                udma_crc_errors=23,
                power_on_hours=12670,
                wear_level_remaining=100,
                last_test_age_days=0,
            ),
            DiskTelemetry(
                name="nvme3",
                device_path="/dev/nvme3",
                serial="5112308181500000051",
                model="Nextorage SSD NEM-PA4TB",
                drive_type="NVME",
                capacity_bytes=4000787030016,
                capacity_human="4.0 TB",
                temperature_c=jitter("5112308181500000051", 26),
                smart_status="PASSED",
                power_on_hours=15784,
                wear_level_remaining=1,
                media_errors=0,
                last_test_age_days=0,
            ),
            DiskTelemetry(
                name="sdb",
                device_path="/dev/sdb",
                serial="WDC-WCC4N1234567",
                model="WDC WD40EFRX-68N32N0",
                drive_type="HDD",
                capacity_bytes=4000787030016,
                capacity_human="4.0 TB",
                temperature_c=jitter("WDC-WCC4N1234567", 44),
                smart_status="FAILED",
                reallocated_sectors=14,
                current_pending_sectors=8,
                offline_uncorrectable=2,
                udma_crc_errors=0,
                power_on_hours=42190,
                last_test_age_days=5,
            ),
            DiskTelemetry(
                name="sdc",
                device_path="/dev/sdc",
                serial="ZL20ABCD1234",
                model="Seagate Exos X16",
                drive_type="HDD",
                capacity_bytes=16000900661248,
                capacity_human="16.0 TB",
                temperature_c=jitter("ZL20ABCD1234", 36),
                smart_status="PASSED",
                reallocated_sectors=0,
                current_pending_sectors=0,
                offline_uncorrectable=0,
                udma_crc_errors=0,
                power_on_hours=18200,
                last_test_age_days=2,
            ),
        ]

    async def get_zpools(self) -> List[PoolTelemetry]:
        return [
            PoolTelemetry(
                name="tank",
                health="ONLINE",
                size_human="64 TB",
                free_human="23 TB",
                used_human="41 TB",
                used_percent=64.0,
                frag_percent=18.0,
                read_errors=0,
                write_errors=0,
                checksum_errors=0,
                scrub_repaired_bytes=0,
                scrub_errors=0,
                last_scrub_age_days=14,
                last_scrub_duration="04:12:30",
                vdevs=[
                    VdevNode(name="raidz2-0", status="ONLINE"),
                    VdevNode(name="sda", status="ONLINE"),
                    VdevNode(name="sdb", status="ONLINE"),
                ],
            ),
            PoolTelemetry(
                name="backup-pool",
                health="DEGRADED",
                size_human="4 TB",
                free_human="600 GB",
                used_human="3.4 TB",
                used_percent=85.0,
                frag_percent=42.0,
                read_errors=12,
                write_errors=0,
                checksum_errors=4,
                scrub_repaired_bytes=1048576,
                scrub_errors=4,
                last_scrub_age_days=45,
                last_scrub_duration="06:40:12",
                vdevs=[
                    VdevNode(name="sdb", status="DEGRADED", read_errors=12, checksum_errors=4)
                ],
            ),
        ]

    async def get_raw_smart(self, device_path: str) -> Dict[str, Any]:
        return {
            "device": {"name": device_path, "type": "simulated"},
            "smart_status": {"passed": device_path != "/dev/sdb"},
            "temperature": {"current": 34},
            "power_on_time": {"hours": 15000},
        }
