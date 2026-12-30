"""
tests/test_hardware_pipeline.py
Automated test suite verifying:
  1. SmartJsonDecoder across Seagate packed quirks, SAS SCSI logs, NVMe logs, and Owen sdm/sdae drives.
  2. Direct ingest of raw smartctl -x --json fixtures (including seagate_ironwolf_6tb_farm.json from multi_report.sh author).
  3. TopologyMapper multi-controller scoring, auto-detection (Owen SC847, Neo CSE829), and expansion shelves.
  4. Standby expansion shelf power-state lifecycle and zero-false-alarm drift handling.
  5. Canonical physical hardware address matching (Enc, HBA, AHCI, NVMe).
Runs offline with zero hardware dependencies on Fedora, TrueNAS, or CI.
"""

import sys
import json
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Any
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.hal.smart_decoder import SmartJsonDecoder, DecodedSmartTelemetry, normalize_serial
from src.core.chassis.models_hardware import (
    HardwareTopologySnapshot,
    ControllerDevice,
    EnclosureDevice,
    DiscoveredDrive,
    normalize_wwn,
)
from src.core.chassis.mapper import TopologyMapper, addresses_match
from src.core.chassis.scanner import HardwareScanner
from src.core.chassis.engine import ChassisEngine
from src.core.chassis.catalog import ChassisCatalog
from src.core.chassis.models import ChassisConfig, Compartment, BaySlot, SlotType, IlluminationMode
from src.core.chassis.drift import DriftType
from src.hal.base import DiskTelemetry, PoolTelemetry


class TestSmartJsonDecoder(unittest.TestCase):
    """Verifies pure-Python S.M.A.R.T. decoding across all drive manufacturer formats."""

    def test_available_metrics_distinguish_zero_from_missing(self):
        decoded = SmartJsonDecoder.decode({
            "smart_status": {"passed": True},
            "ata_smart_attributes": {"table": [
                {"id": 5, "raw": {"value": 0}},
                {"id": 197, "raw": {}},
            ]},
        })
        self.assertIn("reallocated_sectors", decoded.available_smart_metrics)
        self.assertIn("smart_status", decoded.available_smart_metrics)
        self.assertNotIn("current_pending_sectors", decoded.available_smart_metrics)
        self.assertNotIn("offline_uncorrectable", decoded.available_smart_metrics)

        nvme = SmartJsonDecoder.decode({"nvme_smart_health_information_log": {"media_errors": 0}}, "nvme0")
        self.assertIn("media_errors", nvme.available_smart_metrics)
        self.assertNotIn("wear_level_remaining", nvme.available_smart_metrics)
        self.assertNotIn("smart_status", nvme.available_smart_metrics)

    def test_01_seagate_attribute_188_timeout_packing(self):
        """Seagate Attribute 188 packs 3 16-bit words into a 48-bit integer. Must extract lower 16 bits."""
        raw_smart = {
            "serial_number": "ZA1AC6EM",
            "model_name": "ST8000NM0045",
            "smart_status": {"passed": True},
            "power_on_time": {"hours": 42150},
            "ata_smart_attributes": {
                "table": [
                    {"id": 5, "name": "Reallocated_Sector_Ct", "raw": {"value": 0}},
                    # Packed 48-bit value: 0x000100000001 (4295032833) -> actual count = 1 timeout
                    {"id": 188, "name": "Command_Timeout", "raw": {"value": 4295032833}},
                    {"id": 197, "name": "Current_Pending_Sector", "raw": {"value": 0}},
                    {"id": 199, "name": "UDMA_CRC_Error_Count", "raw": {"value": 0}},
                ]
            }
        }
        decoded: DecodedSmartTelemetry = SmartJsonDecoder.decode(raw_smart, dev_name="sda")
        self.assertEqual(decoded.serial, "ZA1AC6EM")
        self.assertEqual(decoded.protocol, "SATA")
        self.assertEqual(decoded.command_timeouts, 1)  # Must be masked to 1, NOT 4.29 billion!
        self.assertEqual(decoded.reallocated_sectors, 0)

    def test_02_seagate_attribute_9_power_on_hours_packing(self):
        """When smartctl power_on_time.hours is missing, Attribute 9 packed high-order words must be stripped."""
        raw_smart = {
            "serial_number": "ZA1JPHVQ000000000000",  # Seagate 20-byte VPD padding
            "model_name": "ST8000NM0055",
            "smart_status": {"passed": True},
            # No power_on_time.hours in JSON, forces fallback to Attribute 9
            "ata_smart_attributes": {
                "table": [
                    # Packed timestamp: 193273574345 (0x002D0000B3C9) -> clean lower word 0xB3C9 = 46025 hrs
                    {"id": 9, "name": "Power_On_Hours", "raw": {"value": 193273574345}},
                ]
            }
        }
        decoded: DecodedSmartTelemetry = SmartJsonDecoder.decode(raw_smart, dev_name="sdb")
        self.assertEqual(decoded.serial, "ZA1JPHVQ")     # Strips 20-byte VPD padding
        self.assertEqual(decoded.power_on_hours, 46025)  # Strips 193-billion timestamp artifact

    def test_03_owen_sdm_90000_poh_pending_8(self):
        """Directly models Owen's /dev/sdm: 90,084 POH, 8 pending sectors, 0 reallocated."""
        raw_smart = {
            "serial_number": "WDC_TEST_SDM_OWEN",
            "model_name": "WDC WD60EFRX-68MYMN1",
            "smart_status": {"passed": True},
            "power_on_time": {"hours": 90084},
            "temperature": {"current": 36},
            "ata_smart_attributes": {
                "table": [
                    {"id": 5, "name": "Reallocated_Sector_Ct", "raw": {"value": 0}},
                    {"id": 197, "name": "Current_Pending_Sector", "raw": {"value": 8}},
                    {"id": 198, "name": "Offline_Uncorrectable", "raw": {"value": 0}},
                    {"id": 199, "name": "UDMA_CRC_Error_Count", "raw": {"value": 0}},
                ]
            }
        }
        decoded: DecodedSmartTelemetry = SmartJsonDecoder.decode(raw_smart, dev_name="sdm")
        self.assertEqual(decoded.serial, "WDC_TEST_SDM_OWEN")
        self.assertEqual(decoded.power_on_hours, 90084)
        self.assertEqual(decoded.current_pending_sectors, 8)
        self.assertEqual(decoded.reallocated_sectors, 0)
        self.assertEqual(decoded.temperature_c, 36)

    def test_04_owen_sdae_hgst_udma_crc_2336(self):
        """Directly models Owen's /dev/sdae: HGST drive with 2,336 UltraDMA CRC cable errors."""
        raw_smart = {
            "serial_number": "PN2361PAGW620W",
            "model_name": "HGST HUS724040ALA640",
            "smart_status": {"passed": True},
            "power_on_time": {"hours": 65000},
            "temperature": {"current": 34},
            "ata_smart_attributes": {
                "table": [
                    {"id": 5, "name": "Reallocated_Sector_Ct", "raw": {"value": 0}},
                    {"id": 197, "name": "Current_Pending_Sector", "raw": {"value": 0}},
                    {"id": 199, "name": "UDMA_CRC_Error_Count", "raw": {"value": 2336}},
                ]
            }
        }
        decoded: DecodedSmartTelemetry = SmartJsonDecoder.decode(raw_smart, dev_name="sdae")
        self.assertEqual(decoded.serial, "PN2361PAGW620W")
        self.assertEqual(decoded.udma_crc_errors, 2336)
        self.assertEqual(decoded.reallocated_sectors, 0)

    def test_05_sas_scsi_grown_defect_list_and_error_counter_logs(self):
        """SAS drives have no ATA attributes; health is reported via SCSI Grown Defect List & Error Counters."""
        raw_smart = {
            "serial_number": "000849200602",
            "scsi_model_name": "ST1000NM0001",
            "scsi_temperature": {"current": 38},
            "scsi_grown_defect_list": 12,
            "scsi_error_counter_log": {
                "read": {"total_uncorrected_errors": 2},
                "write": {"total_uncorrected_errors": 1},
                "verify": {"total_uncorrected_errors": 0},
            }
        }
        decoded: DecodedSmartTelemetry = SmartJsonDecoder.decode(raw_smart, dev_name="sdc")
        self.assertEqual(decoded.protocol, "SAS")
        self.assertEqual(decoded.reallocated_sectors, 12)  # Reallocated is mapped from SCSI Grown Defect List
        self.assertEqual(decoded.scsi_grown_defects, 12)
        self.assertEqual(decoded.offline_uncorrectable, 3)  # Sum of uncorrected read + write + verify
        self.assertEqual(decoded.temperature_c, 38)

    def test_06_nvme_health_log_decoding(self):
        """NVMe drives use nvme_smart_health_information_log."""
        raw_smart = {
            "serial_number": "S676NF0T100123",
            "model_name": "SAMSUNG MZQL21T9HCJR-00A07",
            "nvme_smart_health_information_log": {
                "temperature": 42,
                "power_on_hours": 12500,
                "percentage_used": 4,
                "media_errors": 0,
                "critical_warning": 0,
            }
        }
        decoded: DecodedSmartTelemetry = SmartJsonDecoder.decode(raw_smart, dev_name="nvme0n1")
        self.assertEqual(decoded.protocol, "NVME")
        self.assertEqual(decoded.drive_type, "NVME")
        self.assertEqual(decoded.temperature_c, 42)
        self.assertEqual(decoded.wear_level_remaining, 96)  # 100 - percentage_used
        self.assertEqual(decoded.media_errors, 0)
        self.assertFalse(decoded.critical_warning)

    def test_07_seagate_ironwolf_farm_fixture(self):
        """Ingests raw smartctl JSON fixture from multi_report.sh author (Seagate IronWolf with FARM telemetry)."""
        fixture_path = PROJECT_ROOT / "tests" / "fixtures" / "smartctl" / "seagate_ironwolf_6tb_farm.json"
        if not fixture_path.exists():
            self.skipTest(f"Fixture not found at {fixture_path} (copy drive.json to run this test)")

        with open(fixture_path, "r", encoding="utf-8") as f:
            raw_data = json.load(f)

        decoded: DecodedSmartTelemetry = SmartJsonDecoder.decode(raw_data, dev_name="sdb")

        # 1. Identity & Protocol
        self.assertEqual(decoded.serial, "ZR13JRL0")
        self.assertEqual(decoded.model, "ST6000VN001-2BB186")
        self.assertEqual(decoded.protocol, "SATA")
        self.assertEqual(decoded.drive_type, "HDD")
        self.assertEqual(decoded.smart_status, "PASSED")

        # 2. Operating Runtime & Thermals
        self.assertEqual(decoded.power_on_hours, 30282)
        self.assertEqual(decoded.temperature_c, 34)

        # 3. 48-bit Command Timeout Unpacking (219046674483 -> 51)
        # Matches FARM Page 3: "command_time_out_count_total": 51
        self.assertEqual(decoded.command_timeouts, 51)

        # 4. Interface & Defect Registers
        self.assertEqual(decoded.udma_crc_errors, 58)
        self.assertEqual(decoded.reallocated_sectors, 0)
        self.assertEqual(decoded.current_pending_sectors, 0)
        self.assertEqual(decoded.offline_uncorrectable, 0)


class TestAhciTopologyScan(unittest.TestCase):
    def test_scanner_reports_only_observed_ports_on_their_own_controllers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            sysfs = root / "sys"
            block = sysfs / "block"
            block.mkdir(parents=True)
            drivers = sysfs / "bus/pci/drivers/ahci"
            drivers.mkdir(parents=True)
            for name, pci, ata, port, is_ahci in (
                ("sda", "0000:02:00.0", "7", "1", True),
                ("sdb", "0000:03:00.0", "8", "1", True),
                ("sdc", "0000:03:00.0", "9", None, True),
                ("sdd", "0000:04:00.0", "10", "3", False),
            ):
                if is_ahci:
                    (drivers / pci).mkdir(exist_ok=True)
                device = sysfs / f"devices/pci0000:00/0000:00:1c.0/{pci}/ata{ata}/host{ata}/target{ata}:0:0/{ata}:0:0:0"
                device.mkdir(parents=True)
                (block / name).mkdir()
                (block / name / "device").symlink_to(device)
                if port is not None:
                    port_file = sysfs / f"class/ata_port/ata{ata}/port_no"
                    port_file.parent.mkdir(parents=True)
                    port_file.write_text(port)

            def local_path(path):
                path = str(path)
                return root / path.lstrip("/") if path.startswith("/sys/") else Path(path)

            with (
                patch("src.core.chassis.scanner.Path", side_effect=local_path),
                patch.object(HardwareScanner, "build_lsscsi_enclosure_map", return_value={}),
                patch.object(HardwareScanner, "find_tool", return_value=None),
                patch.object(HardwareScanner, "resolve_block_serial", side_effect=lambda name: f"SERIAL-{name}"),
            ):
                snapshot = HardwareScanner.scan_sync()

        drives = {drive.name: drive for drive in snapshot.drives}
        self.assertEqual(drives["sda"].canonical_address, "AHCI:0000:02:00.0 Port:1")
        self.assertEqual(drives["sdb"].canonical_address, "AHCI:0000:03:00.0 Port:1")
        self.assertEqual(drives["sdc"].canonical_address, "")
        self.assertEqual(drives["sdc"].controller_pci_bdf, "0000:03:00.0")
        self.assertEqual(drives["sdc"].slot_raw, -1)
        self.assertEqual(drives["sdd"].canonical_address, "")
        self.assertEqual(drives["sdd"].controller_pci_bdf, "")
        self.assertTrue(all(d.compartment_id == "sata_unassigned" for d in drives.values()))
        controllers = {controller.pci_bdf: controller for controller in snapshot.controllers if controller.tool == "ahci"}
        self.assertEqual(set(controllers), {"0000:02:00.0", "0000:03:00.0"})
        self.assertEqual(controllers["0000:02:00.0"].drive_count, 1)
        self.assertEqual(controllers["0000:03:00.0"].drive_count, 2)


class TestLsiTopologyScan(unittest.TestCase):
    def test_device_paths_are_matched_by_unique_serial_not_controller_index(self):
        display = """
Device is a Hard disk
  Enclosure # : 1
  Slot # : 4
  SAS Address : 1234567-8-9000-0000
  Model Number : TEST DISK
  Serial No : UNIQUE
Device is a Hard disk
  Enclosure # : 1
  Slot # : 5
  Model Number : TEST DISK
  Serial No : DUPLICATE
Device is a Enclosure services device
  Enclosure # : 1
  Slot # : 6
  SAS Address : 9999999-9-9999-9999
  Model Number : SAS3x28
  Serial No : EXPANDER
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            sysfs = root / "sys"
            block = sysfs / "block"
            block.mkdir(parents=True)
            for name, host, target in (("sda", 14, 0), ("sdb", 14, 1), ("sdc", 15, 0)):
                device = sysfs / f"devices/pci0000:00/0000:02:00.0/host{host}/target{host}:0:{target}/{host}:0:{target}:0"
                device.mkdir(parents=True)
                (block / name).mkdir()
                (block / name / "device").symlink_to(device)

            def local_path(path):
                path = str(path)
                return root / path.lstrip("/") if path.startswith("/sys/") else Path(path)

            def find_tool(name):
                return "/usr/bin/sas3ircu" if name == "sas3ircu" else None

            with (
                patch("src.core.chassis.scanner.Path", side_effect=local_path),
                patch.object(HardwareScanner, "build_lsscsi_enclosure_map", return_value={}),
                patch.object(HardwareScanner, "find_tool", side_effect=find_tool),
                patch.object(HardwareScanner, "get_controller_indexes", return_value=[0]),
                patch.object(HardwareScanner, "resolve_block_serial", side_effect=lambda name: {
                    "sda": "DUPLICATE", "sdb": "UNIQUE", "sdc": "DUPLICATE",
                }[name]),
                patch("src.core.chassis.scanner.subprocess.run") as run,
            ):
                run.return_value.stdout = display
                snapshot = HardwareScanner.scan_sync()

        drives = {drive.serial: drive for drive in snapshot.drives}
        self.assertEqual(drives["UNIQUE"].device_path, "/dev/sdb")
        self.assertEqual(drives["UNIQUE"].scsi_address, "14:0:1:0")
        self.assertEqual(drives["UNIQUE"].sas_address, "1234567-8-9000-0000")
        self.assertEqual(drives["UNIQUE"].canonical_address, "HBA:ctrl0 SAS:1234567-8-9000-0000")
        self.assertEqual(drives["DUPLICATE"].device_path, "")
        self.assertEqual(drives["DUPLICATE"].sas_address, "")
        self.assertEqual(drives["DUPLICATE"].canonical_address, "")


class TestMixedExpanderBreakoutAndJbodScan(unittest.TestCase):
    """Head unit with a 12-bay expander plus 4 breakout-cable sleds on one HBA, and a QNAP JBOD on another."""

    PHY_TO_SLED = {4: "sdb", 5: "sdc", 6: "sda", 7: "sdd"}

    def scan_and_detect(self, main_host, jbod_host, main_ctrl, jbod_ctrl):
        serials = {}

        def disk(enclosure, slot, serial):
            return (
                f"Device is a Hard disk\n  Enclosure # : {enclosure}\n  Slot # : {slot}\n"
                f"  Model Number : TEST DISK\n  Serial No : {serial}\n"
            )

        def ses_record(model):
            return (
                "Device is a Enclosure services device\n  Enclosure # : 2\n  Slot # : 12\n"
                f"  Model Number : {model}\n  Serial No : SES\n"
            )

        preset = ChassisCatalog.get_preset_by_id("supermicro_cse829_12_4_2")
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            sysfs = root / "sys"
            (sysfs / "block").mkdir(parents=True)
            (sysfs / "bus/pci/drivers/ahci/0000:00:1f.2").mkdir(parents=True)

            def add_block(name, serial, device_path):
                serials[name] = serial
                device = sysfs / "devices/pci0000:00" / device_path
                (device / "block" / name).mkdir(parents=True)
                (sysfs / "block" / name).mkdir()
                (sysfs / "block" / name / "device").symlink_to(device)
                return device

            def add_enclosure(host, vendor, model, wwn, prefix, names):
                enclosure = sysfs / f"class/enclosure/{host}:0:9:0"
                (enclosure / "device").mkdir(parents=True)
                (enclosure / "device/vendor").write_text(vendor)
                (enclosure / "device/model").write_text(model)
                (enclosure / "components").write_text("12")
                (enclosure / "id").write_text(wwn)
                for slot, name in enumerate(names):
                    device = add_block(
                        name, f"{prefix}{slot:02d}",
                        f"0000:02:00.0/host{host}/port-{host}:0/expander-{host}:0/port-{host}:0:{slot}/"
                        f"end_device-{host}:0:{slot}/target{host}:0:{slot}/{host}:0:{slot}:0",
                    )
                    (enclosure / f"Slot {slot}").mkdir()
                    (enclosure / f"Slot {slot}/slot").write_text(str(slot))
                    (enclosure / f"Slot {slot}/device").symlink_to(device)

            add_enclosure(main_host, "LSI", "SAS3x28", "0x5000000000000002", "FRONT",
                          [f"sd{letter}" for letter in "efghijklmnop"])
            add_enclosure(jbod_host, "QNAP", "REXP-1220U-RP", "0x5000000000000001", "QNAP",
                          [f"sdz{letter}" for letter in "abcdefgh"])
            for index, (phy, name) in enumerate(self.PHY_TO_SLED.items(), start=1):
                port = f"port-{main_host}:{index}"
                add_block(
                    name, f"SLED{phy}",
                    f"0000:02:00.0/host{main_host}/{port}/end_device-{main_host}:{index}/"
                    f"target{main_host}:0:{20 + index}/{main_host}:0:{20 + index}:0",
                )
                (sysfs / f"devices/pci0000:00/0000:02:00.0/host{main_host}/{port}/phy-{main_host}:{phy}").mkdir()
            for name, port in (("sdq", 1), ("sdr", 3)):
                add_block(name, f"BOOT{port}", f"0000:00:1f.2/ata{port}/host{port + 40}/target{port + 40}:0:0/{port + 40}:0:0:0")
                port_file = sysfs / f"class/ata_port/ata{port}/port_no"
                port_file.parent.mkdir(parents=True)
                port_file.write_text(str(port))

            # A previously adopted, reversed layout must not steer the next scan.
            (root / "config/user").mkdir(parents=True)
            (root / "config/user/chassis_layout.json").write_text(json.dumps({"compartments": [{
                "id": "front", "slots": [{"serial": f"QNAP{n:02d}"} for n in range(8)],
            }]}))

            outputs = {
                main_ctrl: "".join(
                    disk(1, slot, f"SLED{phy}") for slot, phy in {4: 6, 5: 7, 6: 5, 7: 4}.items()
                )
                + "".join(disk(2, slot, f"FRONT{slot:02d}") for slot in range(12))
                + ses_record("SAS3x28"),
                jbod_ctrl: ses_record("REXP-1220U-RP")
                + "".join(disk(2, slot, f"QNAP{slot:02d}") for slot in range(8)),
            }

            def local_path(path):
                path = str(path)
                return root / path.lstrip("/") if path.startswith(("/sys/", "/config/")) else Path(path)

            with (
                patch("src.core.chassis.scanner.Path", side_effect=local_path),
                patch("src.core.chassis.scanner.PROJECT_ROOT", root),
                patch.object(HardwareScanner, "build_lsscsi_enclosure_map", return_value={}),
                patch.object(HardwareScanner, "find_tool",
                             side_effect=lambda name: "/usr/bin/sas3ircu" if name == "sas3ircu" else None),
                patch.object(HardwareScanner, "get_controller_indexes", return_value=[0, 1]),
                patch.object(HardwareScanner, "resolve_block_serial", side_effect=lambda name: serials[name]),
                patch("src.core.chassis.scanner.subprocess.run",
                      side_effect=lambda cmd, **kwargs: type("Result", (), {"stdout": outputs[int(cmd[1])]})()),
            ):
                snapshot = HardwareScanner.scan_sync()

        with (
            patch.object(ChassisCatalog, "list_presets", return_value=[]),
            patch.object(ChassisCatalog, "get_preset_by_id", return_value=preset),
        ):
            layout, _ = TopologyMapper.auto_detect_layout(snapshot, [], [])
        assert layout is not None
        return snapshot, layout

    def test_drives_land_in_their_own_chassis_regardless_of_bus_numbering(self):
        for numbering in ((1, 14, 0, 1), (14, 1, 1, 0)):
            with self.subTest(main_host_jbod_host_main_ctrl_jbod_ctrl=numbering):
                snapshot, layout = self.scan_and_detect(*numbering)
                compartments = {comp.id: comp for comp in layout.compartments}
                self.assertEqual(
                    [comp.name for comp in layout.compartments if comp.is_external],
                    ["QNAP REXP-1220U-RP (ID 0001)"],
                )
                front = {slot.serial for slot in compartments["front"].slots}
                self.assertEqual(front, {f"FRONT{n:02d}" for n in range(12)})
                self.assertEqual(
                    [slot.serial for slot in compartments["top"].slots], ["SLED4", "SLED5", "SLED6", "SLED7"]
                )
                self.assertEqual([slot.serial for slot in compartments["rear"].slots], ["BOOT1", "BOOT3"])
                shelves = [comp for comp in layout.compartments if comp.is_external]
                self.assertEqual(len(shelves), 1)
                self.assertIn("QNAP", shelves[0].name)
                self.assertEqual(
                    {slot.serial for slot in shelves[0].slots if slot.serial}, {f"QNAP{n:02d}" for n in range(8)}
                )
                assigned = [slot.serial for comp in layout.compartments for slot in comp.slots if slot.serial]
                self.assertEqual(len(assigned), 26)
                self.assertEqual(len(set(assigned)), 26)
                self.assertFalse(TopologyMapper.audit_drift(layout, snapshot).has_drift)


class TestTopologyAndChassisReconciliation(unittest.TestCase):
    """Verifies multi-controller HBA detection, expansion shelves, and drift auditing."""

    def test_01_canonical_address_matching(self):
        """Verifies addresses_match across Enc, HBA, AHCI, and NVMe paths."""
        # SES Enclosures
        self.assertTrue(addresses_match("Enc:0x5003048001dc1a3f Slot:0", "ENC:0X5003048001DC1A3F SLOT:0"))
        self.assertTrue(addresses_match("Enc:host14_14:0:9:0 Slot:5", "Enc:14:0:9:0 Slot:5"))
        self.assertFalse(addresses_match("Enc:0x5003048001dc1a3f Slot:0", "Enc:0x5003048001dc1a3f Slot:1"))

        # HBA Direct Targets
        self.assertTrue(addresses_match("HBA:0000:02:00.0 Target:2", "hba:0000:02:00.0 target:2"))
        self.assertFalse(addresses_match("HBA:0000:02:00.0 Target:2", "HBA:0000:02:00.0 Target:3"))

        # Motherboard AHCI SATA
        self.assertTrue(addresses_match("AHCI:0000:00:1f.2 Port:1", "ahci:0000:00:1f.2 port:1"))

        # NVMe
        self.assertTrue(addresses_match("NVMe:0000:01:00.0 NS:1", "nvme:0000:01:00.0 ns:1"))

    def test_02_owen_multi_controller_auto_detection(self):
        """Owen SC847: Primary Controller 2 has 24 Front + 12 Rear. Secondary Controller 0 has SC836 16-bay."""
        ctrl_primary = ControllerDevice(
            tool="sas2ircu",
            index=2,
            name="Controller 2 (SAS2IRCU)",
            is_active=True,
            drive_count=36,
            enclosure_ids=["2", "3"],
        )
        ctrl_secondary = ControllerDevice(
            tool="sas2ircu",
            index=0,
            name="Controller 0 (SAS2IRCU)",
            is_active=True,
            drive_count=16,
            enclosure_ids=["1"],
        )

        drives = []
        # 24 Front drives on Primary Controller 2, Enclosure 2
        for s in range(24):
            drives.append(
                DiscoveredDrive(
                    name=f"sd{chr(97+s)}",
                    device_path=f"/dev/sd{chr(97+s)}",
                    serial=f"OWEN_FRONT_{s:02d}",
                    canonical_address=f"Enc:0x5003048000000002 Slot:{s}",
                    controller_index=2,
                    enclosure_id="2",
                    slot_raw=s,
                    slot_normalized=s,
                    compartment_id="front",
                    compartment_name="Front Hot-Swap Bays",
                )
            )

        # 12 Rear drives on Primary Controller 2, Enclosure 3
        for s in range(12):
            drives.append(
                DiscoveredDrive(
                    name=f"sdrear_{s}",
                    device_path=f"/dev/sdrear_{s}",
                    serial=f"OWEN_REAR_{s:02d}",
                    canonical_address=f"Enc:0x5003048000000003 Slot:{s}",
                    controller_index=2,
                    enclosure_id="3",
                    slot_raw=s,
                    slot_normalized=s,
                    compartment_id="rear",
                    compartment_name="Rear Hot-Swap (12 Bays)",
                )
            )

        # 16 External JBOD drives on Secondary Controller 0
        for s in range(16):
            drives.append(
                DiscoveredDrive(
                    name=f"sdext_{s}",
                    device_path=f"/dev/sdext_{s}",
                    serial=f"OWEN_SC836_{s:02d}",
                    canonical_address=f"Enc:0x5003048000000001 Slot:{s}",
                    controller_index=0,
                    enclosure_id="1",
                    enclosure_wwn="0x5003048000000001",
                    slot_raw=s,
                    slot_normalized=s,
                    compartment_id="shelf_ctrl0_enc1",
                    compartment_name="Supermicro SC836 16-Bay (Controller 0)",
                    is_external=True,
                )
            )

        snapshot = HardwareTopologySnapshot(
            hostname="owen",
            controllers=[ctrl_primary, ctrl_secondary],
            drives=drives,
        )

        cfg, msg = TopologyMapper.auto_detect_layout(snapshot, disks=[], pools=[])
        self.assertIsNotNone(cfg)
        assert cfg is not None
        self.assertIn("SC847", msg)

        # Verify compartments exist
        comp_ids = [c.id for c in cfg.compartments]
        self.assertIn("front", comp_ids)
        self.assertIn("rear", comp_ids)
        self.assertIn("shelf_ctrl0_enc1", comp_ids)

        # Verify SC836 shelf geometry
        sc836_comp = next(c for c in cfg.compartments if c.id == "shelf_ctrl0_enc1")
        self.assertTrue(sc836_comp.is_external)
        self.assertEqual(len(sc836_comp.slots), 16)
        self.assertEqual(sc836_comp.rows, 4)
        self.assertEqual(sc836_comp.cols, 4)

    def test_03_standby_shelf_power_state_skips_drift_audit(self):
        """When an external expansion shelf is powered off, TopologyMapper must skip slot drift audit."""
        slot_front = BaySlot(
            slot_id="Slot 00",
            serial="FRONT_DRIVE_01",
            device_path="/dev/sda",
            address="Enc:0x5003048000000002 Slot:0",
        )
        slot_shelf = BaySlot(
            slot_id="Shelf Slot 00",
            serial="SHELF_DRIVE_01",
            device_path="/dev/sdb",
            address="Enc:0x5003048000000099 Slot:0",
        )

        comp_front = Compartment(id="front", name="Front", rows=1, cols=1, slots=[slot_front])
        comp_shelf = Compartment(
            id="shelf_qnap",
            name="QNAP Shelf",
            is_external=True,
            is_powered_on=True,
            enclosure_wwn="0x5003048000000099",
            rows=1,
            cols=1,
            slots=[slot_shelf],
        )

        saved_chassis = ChassisConfig(name="Storage Server", compartments=[comp_front, comp_shelf])

        # Live snapshot has FRONT drive online, but QNAP shelf is POWERED OFF (absent from bus)
        live_snapshot = HardwareTopologySnapshot(
            hostname="neo",
            controllers=[ControllerDevice(tool="ses", index=0, is_active=True, drive_count=1)],
            enclosures=[EnclosureDevice(enclosure_id="front", wwn="0x5003048000000002")],
            drives=[
                DiscoveredDrive(
                    name="sda",
                    device_path="/dev/sda",
                    serial="FRONT_DRIVE_01",
                    canonical_address="Enc:0x5003048000000002 Slot:0",
                    compartment_id="front",
                )
            ],
        )

        summary = TopologyMapper.audit_drift(saved_chassis, live_snapshot)

        # Shelf must be marked as STANDBY and slot audit skipped (no false alarms)
        self.assertFalse(comp_shelf.is_powered_on)
        self.assertEqual(summary.standby_shelves_count, 1)
        self.assertIn("QNAP Shelf", summary.standby_shelves)

        # Front drive is aligned, no missing drive alarms for the powered off shelf
        self.assertEqual(summary.aligned_count, 1)
        self.assertEqual(summary.missing_count, 0)
        self.assertFalse(summary.has_drift)

    def test_04_hardware_drift_detection_types(self):
        """Verifies detection of MOVED, REPLACED, and MISSING drives."""
        slot0 = BaySlot(slot_id="Slot 00", serial="SERIAL_DRIVE_A", address="Enc:0x5000000000001111 Slot:0")
        slot1 = BaySlot(slot_id="Slot 01", serial="SERIAL_DRIVE_B", address="Enc:0x5000000000001111 Slot:1")
        slot2 = BaySlot(slot_id="Slot 02", serial="SERIAL_DRIVE_C", address="Enc:0x5000000000001111 Slot:2")

        comp = Compartment(id="front", name="Front", rows=3, cols=1, slots=[slot0, slot1, slot2])
        saved_chassis = ChassisConfig(name="Server", compartments=[comp])

        # Live situation:
        # Drive A moved from Slot 0 to Slot 1
        # Drive B is replaced by Drive X in Slot 0
        # Drive C is missing
        live_snapshot = HardwareTopologySnapshot(
            hostname="test",
            drives=[
                DiscoveredDrive(name="sda", device_path="/dev/sda", serial="SERIAL_DRIVE_X", canonical_address="Enc:0x5000000000001111 Slot:0"),
                DiscoveredDrive(name="sdb", device_path="/dev/sdb", serial="SERIAL_DRIVE_A", canonical_address="Enc:0x5000000000001111 Slot:1"),
            ]
        )

        summary = TopologyMapper.audit_drift(saved_chassis, live_snapshot)
        self.assertTrue(summary.has_drift)

        drift_types = [r.drift_type for r in summary.reports]
        self.assertIn(DriftType.MOVED, drift_types)      # Drive A moved
        self.assertIn(DriftType.REPLACED, drift_types)   # Slot 0 has Drive X
        self.assertIn(DriftType.MISSING, drift_types)    # Drive C missing


class TestChassisLayoutRegression(unittest.TestCase):
    def test_auto_recommendation_retains_empty_internal_sleds(self):
        preset = ChassisCatalog.get_preset_by_id("supermicro_cse829_12_4_2")
        self.assertIsNotNone(preset)
        assert preset is not None
        snapshot = HardwareTopologySnapshot(
            controllers=[
                ControllerDevice(tool="sas3ircu", index=0, is_active=True),
                ControllerDevice(tool="sas3ircu", index=1, is_active=True),
            ],
            enclosures=[
                EnclosureDevice(
                    enclosure_id="14:0:9:0", host_num=14, model="REXP-1220U-RP",
                    wwn="0x5000000000000001", components_count=12,
                ),
                EnclosureDevice(
                    enclosure_id="1:0:16:0", host_num=1, model="SAS3x28",
                    wwn="0x5000000000000002", components_count=12, is_external=True,
                ),
            ],
            drives=[
                DiscoveredDrive(
                    serial=f"QNAP{number:02}", compartment_id="front", slot_raw=number,
                    enclosure_id="14:0:9:0", enclosure_wwn="0x5000000000000001",
                    canonical_address=f"Enc:0x5000000000000001 Slot:{number}",
                )
                for number in range(8)
            ] + [
                DiscoveredDrive(
                    serial=f"FRONT{number:02}", compartment_id="shelf_host1",
                    is_external=True, controller_index=1, slot_raw=number,
                    enclosure_id="1:0:16:0", enclosure_wwn="0x5000000000000002",
                    canonical_address=f"Enc:0x5000000000000002 Slot:{number}",
                )
                for number in range(12)
            ] + [
                DiscoveredDrive(
                    serial=f"SLED{number:02}", compartment_id="top", is_internal=True,
                    slot_raw=number + 4, slot_normalized=number, slot_type=SlotType.INTERNAL_SLED,
                    canonical_address="",
                )
                for number in range(4)
            ] + [
                DiscoveredDrive(
                    serial=f"BOOT{port}", compartment_id="sata_unassigned",
                    canonical_address=f"AHCI:0000:00:1f.2 Port:{port}",
                )
                for port in (1, 3)
            ],
        )
        with (
            patch.object(ChassisCatalog, "list_presets", return_value=[]),
            patch.object(ChassisCatalog, "get_preset_by_id", return_value=preset.model_copy(deep=True)),
        ):
            result, _ = TopologyMapper.auto_detect_layout(snapshot, [], [])

        self.assertIsNotNone(result)
        assert result is not None
        internal = next(comp for comp in result.compartments if comp.id == "top")
        self.assertEqual(len(internal.slots), 4)
        rear = next(comp for comp in result.compartments if comp.id == "rear")
        self.assertEqual(len(rear.slots), 2)
        self.assertFalse(any(slot.serial for slot in internal.slots))
        self.assertEqual([slot.serial for slot in rear.slots], ["BOOT1", "BOOT3"])
        assigned = [slot.serial for comp in result.compartments for slot in comp.slots if slot.serial]
        self.assertEqual(len(assigned), len(set(assigned)))

    def test_manufacturer_presets_keep_physical_display_order(self):
        examples = (
            ("supermicro_sc847_36bay", ["Slot 05", "Slot 11", "Slot 17", "Slot 23"]),
            ("dell_r740xd_12lff_2rear", ["Bay 00", "Bay 01", "Bay 02", "Bay 03"]),
            ("qnap_12bay_2u", ["Bay 09", "Bay 10", "Bay 11", "Bay 12"]),
        )
        for preset_id, expected in examples:
            with self.subTest(preset=preset_id):
                chassis = ChassisCatalog.get_preset_by_id(preset_id)
                self.assertIsNotNone(chassis)
                assert chassis is not None
                self.assertEqual([s.slot_id for s in chassis.compartments[0].slots[:4]], expected)

    def test_offline_shelf_retains_assignments_and_is_excluded_from_drift(self):
        slot = BaySlot(
            slot_id="Bay 00", serial="SHELF001",
            address="Enc:0x5000000000000002 Slot:0",
        )
        shelf = Compartment(
            id="shelf", name="JBOD", is_external=True,
            enclosure_wwn="0x5000000000000002", slots=[slot],
        )
        config = ChassisConfig(compartments=[shelf])
        offline = HardwareTopologySnapshot()

        summary = TopologyMapper.audit_drift(config, offline)

        self.assertFalse(shelf.is_powered_on)
        self.assertFalse(summary.has_drift)
        self.assertEqual(slot.serial, "SHELF001")
        self.assertEqual(slot.address, "Enc:0x5000000000000002 Slot:0")

        online = HardwareTopologySnapshot(
            enclosures=[EnclosureDevice(enclosure_id="19:0:2:0", wwn="0x5000000000000002")],
            drives=[DiscoveredDrive(
                serial="SHELF001", compartment_id="shelf",
                canonical_address="Enc:0x5000000000000002 Slot:0",
            )],
        )
        summary = TopologyMapper.audit_drift(config, online)
        self.assertTrue(shelf.is_powered_on)
        self.assertFalse(summary.has_drift)
        self.assertEqual(slot.serial, "SHELF001")

    def test_front_drive_duplicated_in_offline_shelf_does_not_make_shelf_online(self):
        serial = "DRIVE001"
        front = Compartment(id="front", name="Front", slots=[
            BaySlot(slot_id="Slot 00", serial=serial, address="Enc:0x5000000000000001 Slot:0")
        ])
        shelf = Compartment(id="shelf", name="Shelf", is_external=True,
                            enclosure_wwn="0x5000000000000002", slots=[
                                BaySlot(slot_id="Slot 00", serial=serial, device_path="/dev/sda",
                                        address="Enc:0x5000000000000002 Slot:0")
                            ])
        config = ChassisConfig(compartments=[front, shelf])
        snapshot = HardwareTopologySnapshot(
            enclosures=[EnclosureDevice(enclosure_id="front", wwn="0x5000000000000001")],
            drives=[DiscoveredDrive(serial=serial, compartment_id="front",
                                    canonical_address="Enc:0x5000000000000001 Slot:0")],
        )

        summary = TopologyMapper.audit_drift(config, snapshot)
        self.assertFalse(shelf.is_powered_on)
        self.assertFalse(summary.has_drift)
        self.assertEqual(shelf.slots[0].serial, serial)

        online_snapshot = snapshot.model_copy(deep=True)
        online_snapshot.enclosures.append(EnclosureDevice(enclosure_id="19:0:2:0", wwn=shelf.enclosure_wwn))
        TopologyMapper.audit_drift(config, online_snapshot)
        self.assertTrue(shelf.is_powered_on)

        shelf.is_powered_on = True
        engine = object.__new__(ChassisEngine)
        engine.config = config
        disk = DiskTelemetry(
            name="sda", device_path="/dev/sda", serial=serial, model="test",
            drive_type="HDD", capacity_bytes=1, capacity_human="1 B",
            temperature_c=25, smart_status="PASSED",
        )
        with tempfile.TemporaryDirectory() as temp_dir, patch("src.core.chassis.engine.Path", return_value=Path(temp_dir)):
            engine.enrich_with_telemetry([disk], [])
        self.assertFalse(shelf.is_powered_on)
        self.assertEqual(shelf.slots[0].serial, serial)
        self.assertEqual(shelf.slots[0].device_path, "")

        with tempfile.TemporaryDirectory() as temp_dir:
            enclosure_dir = Path(temp_dir) / "19:0:2:0"
            enclosure_dir.mkdir()
            (enclosure_dir / "id").write_text("0x0000000000000000")
            (enclosure_dir / "device").mkdir()
            (enclosure_dir / "device" / "sas_address").write_text("0x5000000000000002")
            with patch("src.core.chassis.engine.Path", return_value=Path(temp_dir)):
                engine.enrich_with_telemetry([disk], [])
        self.assertTrue(shelf.is_powered_on)
        self.assertEqual(shelf.slots[0].serial, serial)

        shelf.enclosure_wwn = ""
        TopologyMapper.audit_drift(config, snapshot)
        self.assertFalse(shelf.is_powered_on)
        with tempfile.TemporaryDirectory() as temp_dir, patch("src.core.chassis.engine.Path", return_value=Path(temp_dir)):
            engine.enrich_with_telemetry([disk], [])
        self.assertFalse(shelf.is_powered_on)

    def test_ses_drives_do_not_fill_empty_rear_or_external_bays(self):
        config = ChassisConfig(compartments=[
            Compartment(id="front", name="Front", slots=[BaySlot(slot_id="Slot 00")]),
            Compartment(id="rear", name="Rear", slots=[BaySlot(slot_id="Slot 00")]),
            Compartment(id="shelf", name="JBOD", is_external=True, slots=[BaySlot(slot_id="Bay 00")]),
        ])
        snapshot = HardwareTopologySnapshot(
            enclosures=[EnclosureDevice(enclosure_id="front", wwn="0x5000000000000001")],
            drives=[DiscoveredDrive(
                serial="FRONT001", device_path="/dev/sda", compartment_id="front",
                canonical_address="Enc:0x5000000000000001 Slot:0",
            )],
        )

        TopologyMapper.populate_chassis_from_snapshot(config, snapshot, [])

        self.assertEqual([c.slots[0].serial for c in config.compartments], ["FRONT001", "", ""])

    def test_reordered_bays_use_hardware_slot_not_display_position(self):
        slots = [BaySlot(slot_id="Slot 01"), BaySlot(slot_id="Slot 00")]
        config = ChassisConfig(compartments=[Compartment(id="front", name="Front", slots=slots)])
        snapshot = HardwareTopologySnapshot(
            controllers=[ControllerDevice(tool="sas2ircu")],
            drives=[DiscoveredDrive(
                serial="FRONT001", compartment_id="front", slot_raw=1, slot_normalized=1,
                canonical_address="Enc:0x5000000000000001 Slot:1",
            )],
        )

        TopologyMapper.populate_chassis_from_snapshot(config, snapshot, [])

        self.assertEqual([slot.serial for slot in slots], ["FRONT001", ""])

    def test_sc847_sparse_drives_follow_hardware_bay_labels(self):
        config = ChassisCatalog.get_preset_by_id("supermicro_sc847_36bay")
        self.assertIsNotNone(config)
        assert config is not None
        snapshot = HardwareTopologySnapshot(
            controllers=[ControllerDevice(tool="sas2ircu")],
            drives=[
                DiscoveredDrive(
                    serial=f"FRONT{number:02}", compartment_id="front",
                    slot_raw=number, slot_normalized=number,
                    canonical_address=f"Enc:0x5000000000000001 Slot:{number}",
                )
                for number in (0, 5)
            ],
        )

        TopologyMapper.populate_chassis_from_snapshot(config, snapshot, [])

        front = next(c for c in config.compartments if c.id == "front")
        occupied = {slot.slot_id: slot.serial for slot in front.slots if slot.serial}
        self.assertEqual(occupied, {"Slot 00": "FRONT00", "Slot 05": "FRONT05"})

    def test_controller_and_enclosure_ids_do_not_match_by_partial_address(self):
        self.assertFalse(addresses_match("HBA:01:00.0 Target:0", "HBA:02:00.0 Target:0"))
        self.assertFalse(addresses_match("AHCI:00:17.0 Port:1", "AHCI:00:1f.2 Port:1"))
        self.assertFalse(addresses_match("Enc:ctrl0_enc1 Slot:0", "Enc:ctrl0_enc10 Slot:0"))
        self.assertFalse(addresses_match("Enc:host1_ctrl0_enc1 Slot:0", "Enc:host2_ctrl0_enc1 Slot:0"))

    def test_controller_address_change_does_not_prove_movement(self):
        config = ChassisConfig(compartments=[Compartment(
            id="front", name="Front",
            slots=[BaySlot(slot_id="Slot 00", serial="A", address="HBA:01:00.0 Target:0")],
        )])
        snapshot = HardwareTopologySnapshot(drives=[
            DiscoveredDrive(serial="A", canonical_address="HBA:02:00.0 Target:0"),
        ])
        summary = TopologyMapper.audit_drift(config, snapshot)
        self.assertEqual(summary.moved_count, 0)
        self.assertFalse(summary.has_drift)
        self.assertEqual(summary.location_unverified_count, 1)
        self.assertEqual(summary.reports[0].drift_type, DriftType.LOCATION_UNVERIFIED)

    def test_reused_controller_address_does_not_prove_bay_identity(self):
        address = "Enc:ctrl0_enc1 Slot:0"
        for expected, observed in (("A", "A"), ("A", "B"), ("", "B")):
            with self.subTest(expected=expected, observed=observed):
                config = ChassisConfig(compartments=[Compartment(
                    id="front", name="Front",
                    slots=[BaySlot(slot_id="Slot 00", serial=expected, address=address)],
                )])
                snapshot = HardwareTopologySnapshot(drives=[
                    DiscoveredDrive(serial=observed, canonical_address=address),
                ])
                summary = TopologyMapper.audit_drift(config, snapshot)
                self.assertEqual(summary.aligned_count, 0)
                self.assertEqual(summary.replaced_count, 0)
                self.assertEqual(summary.new_count, 0)
                self.assertEqual(summary.unresolved_count, int(expected != observed))
                self.assertEqual(summary.location_unverified_count, int(expected == observed))

    def test_motherboard_nvme_drives_are_present_without_claiming_physical_bays(self):
        config = ChassisConfig(compartments=[Compartment(
            id="internal", name="Internal", is_internal=True, slots=[
                BaySlot(slot_id="Slot 00", serial="NVME_A"),
                BaySlot(slot_id="Slot 01", serial="NVME_B"),
            ],
        )])
        before = config.model_dump_json()
        snapshot = HardwareTopologySnapshot(drives=[
            DiscoveredDrive(serial="NVME_A", drive_type="NVME", interface_type="NVME",
                            is_internal=True, compartment_id="boot", canonical_address="NVMe:0000:01:00.0 NS:1"),
            DiscoveredDrive(serial="NVME_B", drive_type="NVME", interface_type="NVME",
                            is_internal=True, compartment_id="boot", canonical_address="NVMe:0000:02:00.0 NS:1"),
        ])

        summary = TopologyMapper.audit_drift(config, snapshot)

        self.assertFalse(summary.has_drift)
        self.assertEqual(summary.unresolved_count, 0)
        self.assertEqual(summary.location_unverified_count, 2)
        self.assertEqual(summary.aligned_count, 0)
        self.assertEqual(config.model_dump_json(), before)

    def test_saved_port_addresses_verify_direct_attached_bays(self):
        ports = ["HBA:02:00.0 PHY:4", "AHCI:0000:00:1f.2 Port:1", "NVMe:0000:00:1b.0 NS:1"]
        config = ChassisConfig(compartments=[Compartment(id="top", name="Sleds", slots=[
            BaySlot(slot_id=f"Slot {n:02d}", serial=f"S{n}", address=address) for n, address in enumerate(ports)
        ] + [BaySlot(slot_id="Slot 03")])])

        def audit(addresses):
            return TopologyMapper.audit_drift(config, HardwareTopologySnapshot(drives=[
                DiscoveredDrive(serial=f"S{n}", canonical_address=address) for n, address in enumerate(addresses)
            ]))

        summary = audit(ports)
        self.assertFalse(summary.has_drift)
        self.assertEqual((summary.aligned_count, summary.location_unverified_count), (4, 0))

        swapped = audit([ports[1], ports[0], ports[2]])
        self.assertEqual((swapped.moved_count, swapped.replaced_count), (2, 2))

        recabled = audit(["HBA:02:00.0 PHY:6", *ports[1:]])
        self.assertEqual(recabled.moved_count, 1)

        renumbered = audit(["HBA:03:00.0 PHY:4", *ports[1:]])
        self.assertFalse(renumbered.has_drift)
        self.assertEqual(renumbered.location_unverified_count, 1)

    def test_recommended_custom_preset_records_where_its_drives_are(self):
        preset = ChassisConfig(is_custom=True, compartments=[Compartment(id="c", name="Internal", slots=[
            BaySlot(slot_id=f"Slot {n:02d}", serial=f"NVME{n}") for n in range(2)
        ])])
        snapshot = HardwareTopologySnapshot(drives=[
            DiscoveredDrive(serial=f"NVME{n}", compartment_id="boot", slot_type=SlotType.M2_NVME,
                            canonical_address=f"NVMe:0000:00:1{n}.0 NS:1")
            for n in range(2)
        ])
        with patch.object(ChassisCatalog, "list_presets", return_value=[preset]):
            layout, _ = TopologyMapper.auto_detect_layout(snapshot, [], [])

        assert layout is not None
        summary = TopologyMapper.audit_drift(layout, snapshot)
        self.assertEqual((summary.aligned_count, summary.location_unverified_count), (2, 0))

    def test_conflicting_controller_observation_still_requires_review(self):
        config = ChassisConfig(compartments=[Compartment(
            id="internal", name="Internal", is_internal=True, slots=[
                BaySlot(slot_id="Slot 00", serial="A", address="NVMe:0000:01:00.0 NS:1"),
            ],
        )])
        snapshot = HardwareTopologySnapshot(drives=[
            DiscoveredDrive(serial="A", canonical_address="NVMe:0000:02:00.0 NS:1"),
            DiscoveredDrive(serial="B", canonical_address="NVMe:0000:01:00.0 NS:1"),
        ])

        summary = TopologyMapper.audit_drift(config, snapshot)

        self.assertTrue(summary.has_drift)
        self.assertEqual(summary.unresolved_count, 1)
        self.assertEqual(summary.location_unverified_count, 0)
        self.assertEqual(summary.moved_count, 0)
        self.assertEqual(summary.replaced_count, 0)

    def test_detected_drive_without_serial_requires_review(self):
        address = "Enc:0x5000000000000001 Slot:0"
        for expected in ("A", ""):
            with self.subTest(expected=expected):
                config = ChassisConfig(compartments=[Compartment(
                    id="front", name="Front",
                    slots=[BaySlot(slot_id="Slot 00", serial=expected, address=address)],
                )])
                snapshot = HardwareTopologySnapshot(drives=[DiscoveredDrive(canonical_address=address)])
                summary = TopologyMapper.audit_drift(config, snapshot)
                self.assertEqual(summary.aligned_count, 0)
                self.assertEqual(summary.missing_count, 0)
                self.assertEqual(summary.unresolved_count, 1)

    def test_duplicate_live_addresses_do_not_prove_occupancy(self):
        address = "Enc:0x5000000000000001 Slot:0"
        config = ChassisConfig(compartments=[Compartment(
            id="front", name="Front", slots=[BaySlot(slot_id="Slot 00", serial="A", address=address)],
        )])
        snapshot = HardwareTopologySnapshot(drives=[
            DiscoveredDrive(serial="A", canonical_address=address),
            DiscoveredDrive(serial="B", canonical_address=address),
        ])
        for drives in (snapshot.drives, list(reversed(snapshot.drives))):
            summary = TopologyMapper.audit_drift(config, snapshot.model_copy(update={"drives": drives}))
            self.assertEqual(summary.aligned_count, 0)
            self.assertEqual(summary.replaced_count, 0)
            self.assertEqual(summary.unresolved_count, 1)

        moved = snapshot.model_copy(deep=True)
        moved.drives[0].canonical_address = "Enc:0x5000000000000002 Slot:1"
        moved.drives[1].canonical_address = "Enc:0x5000000000000002 Slot:1"
        summary = TopologyMapper.audit_drift(config, moved)
        self.assertEqual(summary.moved_count, 0)
        self.assertEqual(summary.unresolved_count, 1)

    def test_duplicate_live_serials_do_not_prove_drive_location(self):
        address = "Enc:0x5000000000000001 Slot:0"
        config = ChassisConfig(compartments=[Compartment(
            id="front", name="Front", slots=[BaySlot(slot_id="Slot 00", serial="A", address=address)],
        )])
        snapshot = HardwareTopologySnapshot(drives=[
            DiscoveredDrive(serial="A", canonical_address=address),
            DiscoveredDrive(serial="A", canonical_address="Enc:0x5000000000000002 Slot:0"),
        ])
        for drives in (snapshot.drives, list(reversed(snapshot.drives))):
            summary = TopologyMapper.audit_drift(config, snapshot.model_copy(update={"drives": drives}))
            self.assertEqual(summary.aligned_count, 0)
            self.assertEqual(summary.moved_count, 0)
            self.assertEqual(summary.unresolved_count, 1)

    def test_duplicate_saved_bays_do_not_both_appear_aligned(self):
        address = "Enc:0x5000000000000001 Slot:0"
        config = ChassisConfig(compartments=[
            Compartment(id="front", name="Front", slots=[BaySlot(slot_id="Slot 00", serial="A", address=address)]),
            Compartment(id="rear", name="Rear", slots=[BaySlot(slot_id="Slot 00", serial="A", address=address)]),
        ])
        snapshot = HardwareTopologySnapshot(drives=[DiscoveredDrive(serial="A", canonical_address=address)])
        summary = TopologyMapper.audit_drift(config, snapshot)
        self.assertEqual(summary.aligned_count, 0)
        self.assertEqual(summary.unresolved_count, 2)

    def test_population_does_not_guess_between_enclosures_or_missing_slot_addresses(self):
        config = ChassisConfig(compartments=[
            Compartment(id="front", name="Front", slots=[BaySlot(slot_id="Slot 00"), BaySlot(slot_id="Slot 01")]),
        ])
        snapshot = HardwareTopologySnapshot(drives=[
            DiscoveredDrive(serial="A", compartment_id="front", slot_raw=0, canonical_address="Enc:ctrl0_enc1 Slot:0"),
            DiscoveredDrive(serial="B", compartment_id="front", slot_raw=1, canonical_address="Enc:ctrl1_enc1 Slot:1"),
        ])
        TopologyMapper.populate_chassis_from_snapshot(config, snapshot, [])
        self.assertEqual([s.serial for s in config.compartments[0].slots], ["", ""])

        snapshot.drives = [DiscoveredDrive(serial="A", compartment_id="front")]
        TopologyMapper.populate_chassis_from_snapshot(config, snapshot, [])
        self.assertEqual([s.serial for s in config.compartments[0].slots], ["", ""])

        config.compartments[0].slots = [BaySlot(slot_id="Left sled")]
        snapshot.drives = [DiscoveredDrive(
            serial="A", compartment_id="front", slot_normalized=0,
            canonical_address="AHCI:0000:00:1f.2 Port:1",
        )]
        TopologyMapper.populate_chassis_from_snapshot(config, snapshot, [])
        self.assertEqual(config.compartments[0].slots[0].serial, "")

    def test_population_preserves_saved_assignments_and_does_not_duplicate_them(self):
        config = ChassisConfig(compartments=[
            Compartment(id="front", name="Front", slots=[
                BaySlot(slot_id="Slot 00"), BaySlot(slot_id="Slot 01", serial="A"),
            ]),
        ])
        snapshot = HardwareTopologySnapshot(drives=[
            DiscoveredDrive(serial="A", compartment_id="front", slot_raw=0,
                            canonical_address="Enc:0x5000000000000001 Slot:0"),
        ])
        TopologyMapper.populate_chassis_from_snapshot(config, snapshot, [])
        self.assertEqual([s.serial for s in config.compartments[0].slots], ["", "A"])

    def test_review_proposes_reordered_bays_and_duplicate_removal_without_mutating_saved_layout(self):
        wwn = "0x5000000000000001"
        slots = [
            BaySlot(slot_id="Slot 00", serial="B", address=f"Enc:{wwn} Slot:1"),
            BaySlot(slot_id="Slot 01", serial="A", address=f"Enc:{wwn} Slot:0"),
            BaySlot(slot_id="Slot 02", serial="A", address=f"Enc:{wwn} Slot:0"),
        ]
        config = ChassisConfig(compartments=[Compartment(id="front", name="Front", slots=slots)])
        before = config.model_dump_json()
        snapshot = HardwareTopologySnapshot(drives=[
            DiscoveredDrive(serial="A", slot_raw=0, canonical_address=f"Enc:{wwn} Slot:0"),
            DiscoveredDrive(serial="B", slot_raw=1, canonical_address=f"Enc:{wwn} Slot:1"),
        ])

        proposed, changes, warnings = TopologyMapper.propose_drift_resolution(config, snapshot)

        self.assertEqual(config.model_dump_json(), before)
        self.assertEqual([s.serial for s in proposed.compartments[0].slots], ["A", "B", ""])
        self.assertEqual(proposed.compartments[0].slots[2].address, f"Enc:{wwn} Slot:2")
        self.assertEqual(len(changes), 3)
        self.assertEqual(warnings, [])

    def test_review_preserves_ambiguous_and_offline_assignments(self):
        config = ChassisConfig(compartments=[
            Compartment(id="front", name="Front", slots=[BaySlot(slot_id="Slot 00", serial="A")]),
            Compartment(id="shelf", name="Shelf", is_external=True, is_powered_on=False,
                        enclosure_wwn="0x5000000000000002",
                        slots=[BaySlot(slot_id="Slot 00", serial="B")]),
        ])
        before = config.model_dump_json()
        proposed, changes, warnings = TopologyMapper.propose_drift_resolution(config, HardwareTopologySnapshot())
        self.assertEqual(proposed.model_dump_json(), before)
        self.assertEqual(changes, [])
        self.assertTrue(any("Front" in warning for warning in warnings))

    def test_jbod_group_requires_explicit_reviewed_link_and_does_not_change_saved_layout(self):
        wwn = "0x5000000000000002"
        slots = [
            BaySlot(slot_id=f"Slot {index:02d}", serial=serial,
                    address=f"Enc:{wwn} Slot:{index % 2}")
            for index, serial in enumerate(("A", "B", "A", "B"))
        ]
        shelf = Compartment(id="saved-shelf", name="External shelf", is_external=True,
                            enclosure_wwn=wwn, rows=2, cols=2, slots=slots)
        config = ChassisConfig(compartments=[shelf])
        before = config.model_dump_json()
        group = ("shelf_ctrl0_enc2", 0, "2")
        snapshot = HardwareTopologySnapshot(
            controllers=[
                ControllerDevice(tool="sas2ircu", index=0, enclosure_ids=["2"]),
                ControllerDevice(tool="sas3ircu", index=0, is_active=False),
            ],
            enclosures=[EnclosureDevice(enclosure_id="19:0:2:0", wwn=wwn, is_external=True)],
            drives=[
                DiscoveredDrive(serial=serial, compartment_id=group[0], controller_index=0,
                                enclosure_id="2", is_external=True, slot_raw=index,
                                canonical_address=f"Enc:ctrl0_enc2 Slot:{index}")
                for index, serial in enumerate(("A", "B"))
            ],
        )

        proposed, changes, warnings = TopologyMapper.propose_drift_resolution(config, snapshot)
        self.assertEqual(changes, [])
        self.assertTrue(warnings)
        self.assertEqual(proposed.model_dump_json(), before)
        detected = TopologyMapper.detect_unmapped_shelves(config, snapshot)
        self.assertEqual(len(detected), 1)
        self.assertEqual(detected[0]["possible_saved_shelves"], ["External shelf"])

        renumbered = snapshot.model_copy(deep=True)
        renumbered.controllers[0].index = 7
        for drive in renumbered.drives:
            drive.controller_index = 7
            drive.compartment_id = "shelf_ctrl7_enc2"
            drive.canonical_address = f"Enc:ctrl7_enc2 Slot:{drive.slot_raw}"
        proposed, changes, _ = TopologyMapper.propose_drift_resolution(config, renumbered)
        self.assertEqual(changes, [])
        self.assertEqual(proposed.model_dump_json(), before)
        proposed, changes, warnings = TopologyMapper.propose_drift_resolution(
            config, renumbered, manual_shelf_groups={"saved-shelf": ("shelf_ctrl7_enc2", 7, "2")}
        )
        self.assertEqual([slot.serial for slot in proposed.compartments[0].slots], ["A", "B", "", ""])
        self.assertTrue(changes)
        self.assertEqual(warnings, [])

        other_shelf = Compartment(id="other-shelf", name="Other shelf", is_external=True,
                                  enclosure_wwn="0x5000000000000003",
                                  slots=[BaySlot(slot_id="Slot 00")])
        multi_config = ChassisConfig(compartments=[shelf.model_copy(deep=True), other_shelf])
        multi_snapshot = snapshot.model_copy(deep=True)
        multi_snapshot.enclosures.append(EnclosureDevice(enclosure_id="20:0:2:0", wwn=other_shelf.enclosure_wwn))
        proposed, changes, warnings = TopologyMapper.propose_drift_resolution(
            multi_config, multi_snapshot, manual_shelf_groups={"saved-shelf": group, "other-shelf": group}
        )
        self.assertEqual(changes, [])
        self.assertEqual(proposed.model_dump_json(), multi_config.model_dump_json())
        self.assertEqual(len(warnings), 2)

        proposed, changes, warnings = TopologyMapper.propose_drift_resolution(
            config, snapshot, manual_shelf_groups={"saved-shelf": group}
        )
        self.assertEqual(config.model_dump_json(), before)
        self.assertEqual([slot.serial for slot in proposed.compartments[0].slots], ["A", "B", "", ""])
        self.assertEqual(
            [slot.address for slot in proposed.compartments[0].slots],
            [f"Enc:{wwn} Slot:{index}" for index in range(4)],
        )
        self.assertEqual(proposed.compartments[0].enclosure_wwn, wwn)
        self.assertEqual([slot.slot_id for slot in proposed.compartments[0].slots], [slot.slot_id for slot in slots])
        self.assertEqual(len(changes), 2)
        self.assertEqual(warnings, [])

        _, repeat_changes, repeat_warnings = TopologyMapper.propose_drift_resolution(
            proposed, snapshot, manual_shelf_groups={"saved-shelf": group}
        )
        self.assertEqual(repeat_changes, [])
        self.assertEqual(repeat_warnings, [])

        offline = snapshot.model_copy(deep=True)
        offline.enclosures.clear()
        proposed, changes, warnings = TopologyMapper.propose_drift_resolution(
            config, offline, manual_shelf_groups={"saved-shelf": group}
        )
        self.assertEqual(changes, [])
        self.assertTrue(warnings)
        self.assertEqual(proposed.model_dump_json(), before)

    def test_jbod_link_rejects_ambiguous_controller_namespaces(self):
        group = ("shelf_ctrl0_enc2", 0, "2")
        snapshot = HardwareTopologySnapshot(
            controllers=[
                ControllerDevice(tool="sas2ircu", index=0, enclosure_ids=["2"]),
                ControllerDevice(tool="sas3ircu", index=0, enclosure_ids=["2"]),
            ],
            drives=[DiscoveredDrive(serial="A", compartment_id=group[0], controller_index=0,
                                    enclosure_id="2", is_external=True, slot_raw=0,
                                    canonical_address="Enc:ctrl0_enc2 Slot:0")],
        )
        self.assertNotIn(group, TopologyMapper.unidentified_shelf_groups(snapshot))

        snapshot.controllers[1].enclosure_ids = []
        snapshot.controllers[1].is_active = True
        self.assertNotIn(group, TopologyMapper.unidentified_shelf_groups(snapshot))


if __name__ == "__main__":
    unittest.main()
