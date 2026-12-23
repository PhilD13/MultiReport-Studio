"""
src/hal/simulator.py
Simulated hardware storage backend for offline UI development and automated testing.
Provides mock disks, thermal jitter, degraded pool states, and simulated SMART exports.
"""

import json
import random
from typing import List, Dict, Any, Tuple
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry, VdevNode


class SimulatorBackend(StorageHardwareBackend):
    def __init__(self):
        self._temp_offsets = {}

    async def get_disks(self) -> List[DiskTelemetry]:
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
                available_smart_metrics=["smart_status", "reallocated_sectors", "current_pending_sectors",
                                         "offline_uncorrectable", "udma_crc_errors", "power_on_hours",
                                         "wear_level_remaining"],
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
                available_smart_metrics=["smart_status", "power_on_hours", "wear_level_remaining", "media_errors"],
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
                available_smart_metrics=["smart_status", "reallocated_sectors", "current_pending_sectors",
                                         "offline_uncorrectable", "udma_crc_errors", "power_on_hours"],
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
                available_smart_metrics=["smart_status", "reallocated_sectors", "current_pending_sectors",
                                         "offline_uncorrectable", "udma_crc_errors", "power_on_hours"],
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
                scan_status_known=True,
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
                scan_status_known=True,
                vdevs=[
                    VdevNode(name="sdb", status="DEGRADED", read_errors=12, checksum_errors=4)
                ],
            ),
        ]

    async def get_raw_smart(self, device_path: str) -> Dict[str, Any]:
        dev_clean = device_path.replace("/dev/", "").strip()
        return {
            "device": {"name": device_path, "type": "simulated"},
            "model_name": f"Simulated Device ({dev_clean})",
            "serial_number": f"SIM_{dev_clean.upper()}_123",
            "smart_status": {"passed": device_path != "/dev/sdb"},
            "temperature": {"current": 34},
            "power_on_time": {"hours": 15000},
            "ata_smart_attributes": {
                "table": [
                    {"id": 5, "name": "Reallocated_Sector_Ct", "raw": {"value": 14 if "sdb" in device_path else 0}},
                    {"id": 197, "name": "Current_Pending_Sector", "raw": {"value": 8 if "sdb" in device_path else 0}},
                    {"id": 199, "name": "UDMA_CRC_Error_Count", "raw": {"value": 23 if "sda" in device_path else 0}},
                ]
            }
        }

    async def export_raw_smart(self, device_path: str, format_type: str = "json") -> Tuple[bool, str, bytes]:
        dev_clean = device_path.replace("/dev/", "").strip()
        if format_type.lower() == "json":
            raw_data = await self.get_raw_smart(device_path)
            return True, f"Simulated JSON for {device_path}", json.dumps(raw_data, indent=2).encode("utf-8")
        else:
            sample_txt = (
                f"smartctl 7.5 2026-02-15 r5678 [x86_64-linux] (simulated)\n"
                f"=== START OF INFORMATION SECTION ===\n"
                f"Device Model:     Simulated Device ({dev_clean})\n"
                f"Serial Number:    SIM_{dev_clean.upper()}_123\n"
                f"Firmware Version: SIM_100\n"
                f"User Capacity:    4,000,787,030,016 bytes [4.00 TB]\n"
                f"SMART overall-health self-assessment test result: PASSED\n\n"
                f"=== START OF READ SMART DATA SECTION ===\n"
                f"ID# ATTRIBUTE_NAME          RAW_VALUE\n"
                f"  5 Reallocated_Sector_Ct   0\n"
                f"197 Current_Pending_Sector  0\n"
                f"199 UDMA_CRC_Error_Count    0\n"
            )
            return True, f"Simulated text for {device_path}", sample_txt.encode("utf-8")
