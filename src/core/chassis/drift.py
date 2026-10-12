import sys
import logging
from pathlib import Path
from enum import Enum
from typing import List, Dict, Tuple, Optional
from dataclasses import dataclass, field

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.core.chassis.models import ChassisConfig, Compartment, BaySlot
from src.core.chassis.locator import ChassisLocator, DiscoveredHardwareSlot

logger = logging.getLogger("multireport.chassis.drift")


class DriftType(str, Enum):
    ALIGNED = "ALIGNED"                    # Drive is physically in the expected bay
    MOVED = "MOVED"                        # Drive was physically moved to another bay/slot
    REPLACED = "REPLACED"                  # A different drive serial is in this bay
    MISSING = "MISSING"                    # The drive expected in this bay is gone/pulled
    NEW_UNASSIGNED = "NEW_UNASSIGNED"      # A drive is in a bay that was thought to be empty


@dataclass
class SlotDriftReport:
    compartment_id: str
    compartment_name: str
    slot_id: str
    drift_type: DriftType
    expected_serial: str = ""
    detected_serial: str = ""
    details: str = ""


@dataclass
class ChassisDriftSummary:
    has_drift: bool = False
    total_slots_audited: int = 0
    aligned_count: int = 0
    moved_count: int = 0
    replaced_count: int = 0
    missing_count: int = 0
    new_count: int = 0
    reports: List[SlotDriftReport] = field(default_factory=list)


class ChassisDriftAuditor:
    """Compares saved layout configurations against live physical backplane scans."""

    @classmethod
    def audit_drift(
        cls,
        saved_config: ChassisConfig,
        live_slots: List[DiscoveredHardwareSlot]
    ) -> ChassisDriftSummary:
        """Audits every saved slot against live hardware controller locations using serial numbers."""
        summary = ChassisDriftSummary()

        # Build live lookup maps keyed by physical serial number and bay location
        live_by_serial: Dict[str, DiscoveredHardwareSlot] = {
            s.serial.strip().upper(): s for s in live_slots if s.serial
        }
        live_by_bay: Dict[Tuple[str, str], DiscoveredHardwareSlot] = {
            (s.compartment_id, s.bay_label): s for s in live_slots
        }

        for comp in saved_config.compartments:
            for slot in comp.slots:
                summary.total_slots_audited += 1
                exp_sn = slot.serial.strip().upper() if slot.serial else ""
                slot_key = (comp.id, slot.slot_id)
                live_in_this_bay = live_by_bay.get(slot_key)
                dev_tag = f"(/dev/{slot.device_path.replace('/dev/', '')})" if slot.device_path else ""

                # Case 1: Slot was saved with a drive serial
                if exp_sn:
                    # Check where this specific serial number physically lives right now
                    live_location_of_drive = live_by_serial.get(exp_sn)

                    if live_location_of_drive:
                        if (live_location_of_drive.compartment_id == comp.id and
                                live_location_of_drive.bay_label == slot.slot_id):
                            # Perfectly aligned
                            summary.aligned_count += 1
                        else:
                            # Drive has physically moved!
                            summary.has_drift = True
                            summary.moved_count += 1
                            summary.reports.append(
                                SlotDriftReport(
                                    compartment_id=comp.id,
                                    compartment_name=comp.name,
                                    slot_id=slot.slot_id,
                                    drift_type=DriftType.MOVED,
                                    expected_serial=exp_sn,
                                    detected_serial=exp_sn,
                                    details=(
                                        f"Drive S/N: {exp_sn} {dev_tag} moved from {slot.slot_id} "
                                        f"to {live_location_of_drive.bay_label} in {live_location_of_drive.compartment_name}"
                                    )
                                )
                            )
                    else:
                        # Drive is completely missing from hardware scan
                        summary.has_drift = True
                        summary.missing_count += 1
                        summary.reports.append(
                            SlotDriftReport(
                                compartment_id=comp.id,
                                compartment_name=comp.name,
                                slot_id=slot.slot_id,
                                drift_type=DriftType.MISSING,
                                expected_serial=exp_sn,
                                details=f"Drive S/N: {exp_sn} {dev_tag} is missing from {slot.slot_id} (offline, failed, or pulled)"
                            )
                        )

                    # Check if a DIFFERENT drive is now in this slot
                    if live_in_this_bay and live_in_this_bay.serial and live_in_this_bay.serial.upper() != exp_sn:
                        summary.has_drift = True
                        summary.replaced_count += 1
                        summary.reports.append(
                            SlotDriftReport(
                                compartment_id=comp.id,
                                compartment_name=comp.name,
                                slot_id=slot.slot_id,
                                drift_type=DriftType.REPLACED,
                                expected_serial=exp_sn,
                                detected_serial=live_in_this_bay.serial,
                                details=(
                                    f"Slot {slot.slot_id} drive replaced: "
                                    f"was S/N: {exp_sn}, now S/N: {live_in_this_bay.serial} (/dev/{live_in_this_bay.device_name})"
                                )
                            )
                        )

                # Case 2: Slot was saved as empty, but hardware reports a drive is present
                else:
                    if live_in_this_bay and live_in_this_bay.serial:
                        summary.has_drift = True
                        summary.new_count += 1
                        summary.reports.append(
                            SlotDriftReport(
                                compartment_id=comp.id,
                                compartment_name=comp.name,
                                slot_id=slot.slot_id,
                                drift_type=DriftType.NEW_UNASSIGNED,
                                detected_serial=live_in_this_bay.serial,
                                details=(
                                    f"New drive S/N: {live_in_this_bay.serial} (/dev/{live_in_this_bay.device_name}) "
                                    f"detected in previously empty {slot.slot_id}"
                                )
                            )
                        )
                    else:
                        summary.aligned_count += 1

        return summary

    @classmethod
    def apply_drift_resolution(
        cls,
        saved_config: ChassisConfig,
        live_slots: List[DiscoveredHardwareSlot]
    ) -> bool:
        """Updates the saved configuration to match actual live hardware locations."""
        live_by_bay = {
            (s.compartment_id, s.bay_label): s for s in live_slots
        }

        for comp in saved_config.compartments:
            for slot in comp.slots:
                key = (comp.id, slot.slot_id)
                if key in live_by_bay:
                    live_slot = live_by_bay[key]
                    slot.serial = live_slot.serial
                    slot.model = live_slot.model
                    slot.device_path = live_slot.device_path
                    slot.address = f"Enc:{live_slot.enclosure_id} Slot:{live_slot.slot_raw}"
                    slot.slot_type = live_slot.slot_type

        return True


# Standalone verification test using real enterprise serials
if __name__ == "__main__":
    from src.core.chassis.models import ChassisPresets

    print("Testing ChassisDriftAuditor Engine with Physical Serials...")

    # Build sample saved config with real serial numbers
    saved = ChassisPresets.standard_8bay_2u()
    saved.compartments[0].slots[0].serial = "ZA1JPHVQ"
    saved.compartments[0].slots[0].slot_id = "Bay 1"
    saved.compartments[0].slots[0].device_path = "/dev/sda"

    saved.compartments[0].slots[1].serial = "ZA1AC9AY"
    saved.compartments[0].slots[1].slot_id = "Bay 2"
    saved.compartments[0].slots[1].device_path = "/dev/sdb"

    # Simulate hardware scan where ZA1JPHVQ physically moved from Bay 1 to Bay 2
    mock_live = [
        DiscoveredHardwareSlot(
            serial="ZA1JPHVQ",
            model="ST8000NM0045-1RL112",
            bay_label="Bay 2",
            compartment_id="front",
            compartment_name="Front Hot-Swap Bays",
            slot_raw=1,
            col=2,
            row=1,
            device_name="sdb",
        ),
        DiscoveredHardwareSlot(
            serial="PHDV706505BF800CGN",
            model="SSDSC2BB800G7R",
            bay_label="Bay 1",
            compartment_id="front",
            compartment_name="Front Hot-Swap Bays",
            slot_raw=0,
            col=1,
            row=1,
            device_name="sda",
        )
    ]

    report = ChassisDriftAuditor.audit_drift(saved, mock_live)
    print(f"  [✓] Drift Detected: {report.has_drift}")
    print(f"  [✓] Moved Drives: {report.moved_count}")
    print(f"  [✓] Replaced/Swapped Drives: {report.replaced_count}")
    for r in report.reports:
        print(f"      -> [{r.drift_type.value}] {r.details}")

    assert report.has_drift is True
    assert report.moved_count > 0
    print("\nDrift auditor verification complete!")
