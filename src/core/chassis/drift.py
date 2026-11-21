"""
src/core/chassis/drift.py
Audits physical controller slots against saved layouts using drive serial numbers.
Includes positional fallback in apply_drift_resolution to resolve swapped boot drives.
"""

import sys
import logging
from pathlib import Path
from enum import Enum
from typing import List, Dict, Tuple, Optional
from dataclasses import dataclass, field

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
    STANDBY_SHELF = "STANDBY_SHELF"        # External shelf is powered off (audit skipped)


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
    standby_shelves_count: int = 0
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

        live_by_serial: Dict[str, DiscoveredHardwareSlot] = {
            s.serial.strip().upper(): s for s in live_slots if s.serial
        }
        live_by_bay: Dict[Tuple[str, str], DiscoveredHardwareSlot] = {
            (s.compartment_id, s.bay_label): s for s in live_slots
        }

        active_enclosure_ids = {s.enclosure_id for s in live_slots if s.enclosure_id}

        for comp in saved_config.compartments:
            is_shelf_offline = False
            if comp.is_external:
                if comp.enclosure_wwn and comp.enclosure_wwn not in active_enclosure_ids:
                    is_shelf_offline = True
                elif not any(s.compartment_id == comp.id for s in live_slots):
                    is_shelf_offline = True

            comp.is_powered_on = not is_shelf_offline

            if is_shelf_offline:
                summary.standby_shelves_count += 1
                logger.info(f"Skipping drift audit for external shelf '{comp.name}' (Powered Off / Standby)")
                continue

            for slot in comp.slots:
                summary.total_slots_audited += 1
                exp_sn = slot.serial.strip().upper() if slot.serial else ""
                slot_key = (comp.id, slot.slot_id)
                live_in_this_bay = live_by_bay.get(slot_key)
                dev_tag = f"(/dev/{slot.device_path.replace('/dev/', '')})" if slot.device_path else ""

                # Case 1: Slot was saved with a drive serial
                if exp_sn:
                    live_location_of_drive = live_by_serial.get(exp_sn)

                    if live_location_of_drive:
                        if (live_location_of_drive.compartment_id == comp.id and
                                live_location_of_drive.bay_label == slot.slot_id):
                            summary.aligned_count += 1
                        else:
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

                # Case 2: Slot was saved as empty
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

        # Build fallback list of live slots per compartment ordered by slot_raw
        live_by_comp: Dict[str, List[DiscoveredHardwareSlot]] = {}
        for s in live_slots:
            live_by_comp.setdefault(s.compartment_id, []).append(s)
        for c_id in live_by_comp:
            live_by_comp[c_id].sort(key=lambda x: x.slot_raw)

        for comp in saved_config.compartments:
            comp_candidates = live_by_comp.get(comp.id, [])

            for slot_idx, slot in enumerate(comp.slots):
                key = (comp.id, slot.slot_id)
                live_slot = live_by_bay.get(key)

                # Positional fallback if bay names differ (e.g. Rear Boot-L vs Rear Boot-0)
                if not live_slot and slot_idx < len(comp_candidates):
                    live_slot = comp_candidates[slot_idx]

                if live_slot:
                    slot.serial = live_slot.serial
                    slot.model = live_slot.model
                    slot.device_path = live_slot.device_path
                    slot.address = f"Enc:{live_slot.enclosure_id} Slot:{live_slot.slot_raw}"
                    slot.slot_type = live_slot.slot_type
                    slot.has_led = live_slot.has_led
                    slot.illumination_mode = live_slot.illumination_mode

        return True
