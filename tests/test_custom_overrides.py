"""
tests/test_custom_overrides.py
Verification suite for expanded CustomDriveOverride offsets (Attributes 05, 197, 198, 199, 188).
Directly models:
  1. Owen's /dev/sdm drive (90,084 POH, 8 pending sectors, 0 reallocated).
  2. Owen's /dev/sdae drive (3.64TB, 2,336 UltraDMA CRC errors).
Verifies:
  1. Default without offset -> 8 pending sectors exceeds warn (1) but is below crit (10), triggering WARN.
  2. With pending_sectors_offset=8 -> evaluates as OVERRIDE ('8 [Ack]'), report subject is healthy ('All is Good').
  3. Incremental delta (+1 sector to 9) -> triggers warning delta alert ('9 (+1)'), delta >= 10 triggers CRIT.
  4. With udma_crc_offset=2336 -> transitions from CRITICAL (CRC:2336, red) to OVERRIDE (amber).
  5. Chassis bay LED color reflects amber for acknowledged baseline vs red for unacknowledged.
"""

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.config.models import MasterConfig, CustomDriveOverride
from src.hal.base import DiskTelemetry
from src.core.reporting.evaluator import ThresholdEvaluator
from src.core.reporting.models import AlertLevel
from src.core.chassis.models import ChassisConfig, Compartment, BaySlot
from src.core.chassis.engine import ChassisEngine
from src.ui.views.config_custom_drives import evaluate_card_status


class TestCustomDriveOverrides(unittest.TestCase):

    def setUp(self):
        self.config = MasterConfig()
        self.evaluator = ThresholdEvaluator(self.config)

        # Replicate Owen /dev/sdm drive telemetry
        self.owen_sdm = DiskTelemetry(
            name="sdm",
            device_path="/dev/sdm",
            serial="WDC_TEST_SDM_OWEN",
            model="WDC WD60EFRX-68MYMN1",
            drive_type="HDD",
            interface_type="SATA",
            pool="StoragePool",
            capacity_bytes=6001175121920,
            capacity_human="6.0 TB",
            temperature_c=36,
            smart_status="PASSED",
            reallocated_sectors=0,
            current_pending_sectors=8,  # Exactly 8 pending sectors from Owen
            offline_uncorrectable=0,
            udma_crc_errors=0,
            power_on_hours=90084,       # 10.3 years
            command_timeouts=0,
        )

        # Replicate Owen /dev/sdae drive telemetry (2,336 CRC cable errors)
        self.owen_sdae = DiskTelemetry(
            name="sdae",
            device_path="/dev/sdae",
            serial="PN2361PAGW620W",
            model="HGST HUS724040ALA640",
            drive_type="HDD",
            interface_type="SATA",
            pool="",
            capacity_bytes=4000787030016,
            capacity_human="3.64 TB",
            temperature_c=34,
            smart_status="PASSED",
            reallocated_sectors=0,
            current_pending_sectors=0,
            offline_uncorrectable=0,
            udma_crc_errors=2336,       # 2,336 UltraDMA CRC errors
            power_on_hours=65000,
            command_timeouts=0,
        )

    def test_01_unacknowledged_pending_sectors_triggers_warning_or_crit(self):
        """Without offset, 8 pending sectors exceeds warn (1) but is below crit (10) -> WARN."""
        res = self.evaluator.evaluate_pending_sectors(self.owen_sdm.current_pending_sectors, offset=0)
        self.assertEqual(res.status, AlertLevel.WARN)
        self.assertEqual(res.display, "8")

        subject = self.evaluator.generate_subject_line(res.status, "Owen")
        self.assertIn("*WARNING*", subject)

        # If pending sectors reach or exceed critical threshold (>= 10) -> CRIT
        res_crit = self.evaluator.evaluate_pending_sectors(12, offset=0)
        self.assertEqual(res_crit.status, AlertLevel.CRIT)
        self.assertIn("*CRITICAL ERROR*", self.evaluator.generate_subject_line(res_crit.status, "Owen"))

    def test_02_acknowledged_pending_sectors_recovers_to_override_and_healthy(self):
        """With offset=8, 8 pending sectors must display as '8 [Ack]' in OVERRIDE status."""
        res = self.evaluator.evaluate_pending_sectors(self.owen_sdm.current_pending_sectors, offset=8)
        self.assertEqual(res.status, AlertLevel.OVERRIDE)
        self.assertEqual(res.display, "8 [Ack]")

        # With the baseline acknowledged, overall report subject must be clean
        subject = self.evaluator.generate_subject_line(AlertLevel.OK, "Owen")
        self.assertIn("All is Good", subject)
        self.assertNotIn("CRITICAL", subject)

    def test_03_incremental_pending_defect_triggers_delta_alert(self):
        """If a drive with offset=8 increases to 9 pending sectors, net delta (+1) triggers alert."""
        res = self.evaluator.evaluate_pending_sectors(9, offset=8)
        self.assertEqual(res.status, AlertLevel.WARN)
        self.assertEqual(res.display, "9 (+1)")

        # If net delta reaches or exceeds critical threshold (e.g. 18 with offset 8 -> net 10) -> CRIT
        res_crit = self.evaluator.evaluate_pending_sectors(18, offset=8)
        self.assertEqual(res_crit.status, AlertLevel.CRIT)
        self.assertEqual(res_crit.display, "18 (+10)")

    def test_04_chassis_led_turns_amber_when_acknowledged_and_red_when_unacknowledged(self):
        """Chassis bay LED turns amber for acknowledged baseline and red for unacknowledged."""
        test_bay = BaySlot(
            slot_id="Slot 12",
            serial=self.owen_sdm.serial,
            device_path=self.owen_sdm.device_path,
        )
        test_comp = Compartment(
            id="front",
            name="Front Hot-Swap (24 Bays)",
            rows=6,
            cols=4,
            slots=[test_bay],
        )
        chassis_cfg = ChassisConfig(name="Owen SC847", compartments=[test_comp])
        engine = ChassisEngine()
        engine.config = chassis_cfg

        # Case A: Without override -> RED LED
        engine.enrich_with_telemetry([self.owen_sdm], [], custom_drives={})
        self.assertEqual(test_bay.led_color, "red")

        # Case B: With offset=8 -> AMBER LED (Acknowledged Baseline)
        overrides = {
            self.owen_sdm.serial: CustomDriveOverride(pending_sectors_offset=8)
        }
        engine.enrich_with_telemetry([self.owen_sdm], [], custom_drives=overrides)
        self.assertEqual(test_bay.led_color, "amber")

    def test_05_udma_crc_cable_offset_handling_and_sdae_behavior(self):
        """Verifies /dev/sdae 2,336 CRC errors transitions from RED CRITICAL to AMBER BASELINE."""
        # 1. Evaluator check
        res_unack = self.evaluator.evaluate_udma_crc(self.owen_sdae.udma_crc_errors, offset=0)
        self.assertEqual(res_unack.status, AlertLevel.CRIT)

        res_ack = self.evaluator.evaluate_udma_crc(self.owen_sdae.udma_crc_errors, offset=2336)
        self.assertEqual(res_ack.status, AlertLevel.OVERRIDE)
        self.assertEqual(res_ack.display, "2336 [Ack]")

        # 2. Card header badge check (sdae scenario)
        empty_override = CustomDriveOverride()
        badge_txt, badge_col, border_cls = evaluate_card_status(self.owen_sdae, empty_override, self.config)
        self.assertEqual(badge_col, "negative")  # MUST be RED when unacknowledged
        self.assertIn("CRITICAL HARDWARE FAULT", badge_txt)
        self.assertIn("CRC:2336", badge_txt)
        self.assertIn("border-red-500", border_cls)

        ack_override = CustomDriveOverride(udma_crc_offset=2336)
        badge_txt2, badge_col2, border_cls2 = evaluate_card_status(self.owen_sdae, ack_override, self.config)
        self.assertEqual(badge_col2, "warning")   # Transitions to AMBER / YELLOW
        self.assertEqual(badge_txt2, "ACKNOWLEDGED BASELINE")
        self.assertIn("border-amber-400", border_cls2)

        # 3. Chassis bay LED check for sdae
        test_bay = BaySlot(
            slot_id="Slot 18",
            serial=self.owen_sdae.serial,
            device_path=self.owen_sdae.device_path,
        )
        test_comp = Compartment(id="front", name="Front", rows=1, cols=1, slots=[test_bay])
        engine = ChassisEngine()
        engine.config = ChassisConfig(name="Owen SC847", compartments=[test_comp])

        # Without offset: LED is RED
        engine.enrich_with_telemetry([self.owen_sdae], [], custom_drives={})
        self.assertEqual(test_bay.led_color, "red")

        # With offset=2336: LED is AMBER
        engine.enrich_with_telemetry([self.owen_sdae], [], custom_drives={self.owen_sdae.serial: ack_override})
        self.assertEqual(test_bay.led_color, "amber")


if __name__ == "__main__":
    unittest.main()
