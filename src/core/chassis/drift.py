"""
src/core/chassis/drift.py
Audits physical controller slots against saved layouts using immutable hardware addresses
and drive serial numbers. Includes live-drive sanity checks for external expansion shelves,
serial-matching fallback for onboard/laptop systems, and 0-indexed sequential caddy resolution.
"""

import sys
import re
import logging
from pathlib import Path
from enum import Enum
from typing import List, Dict, Tuple, Optional
from dataclasses import dataclass, field

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.core.chassis.models import ChassisConfig, Compartment, BaySlot
from src.core.chassis.locator import ChassisLocator, DiscoveredHardwareSlot, normalize_serial, serials_match

logger = logging.getLogger("multireport.chassis.drift")


class DriftType(str, Enum):
    ALIGNED = "ALIGNED"                    # Drive is physically in the expected hardware address
    MOVED = "MOVED"                        # Drive was physically moved to another address/slot
    REPLACED = "REPLACED"                  # A different drive serial is in this hardware address
    MISSING = "MISSING"                    # The drive expected at this address is missing/pulled
    NEW_UNASSIGNED = "NEW_UNASSIGNED"      # A drive is detected in a previously unassigned address
    UNRESOLVED = "UNRESOLVED"              # Current and saved locations cannot be reliably compared
    LOCATION_UNVERIFIED = "LOCATION_UNVERIFIED"  # Drive is present; its physical bay cannot be verified
    STANDBY_SHELF = "STANDBY_SHELF"        # External shelf is powered off (audit skipped)


@dataclass
class SlotDriftReport:
    compartment_id: str
    compartment_name: str
    slot_id: str
    drift_type: DriftType
    expected_serial: str = ""
    detected_serial: str = ""
    address: str = ""
    detected_address: str = ""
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
    unresolved_count: int = 0
    standby_shelves_count: int = 0
    standby_shelves: List[str] = field(default_factory=list)
    reports: List[SlotDriftReport] = field(default_factory=list)
    location_unverified_count: int = 0


def normalize_address(addr: str) -> str:
    """Normalizes whitespace and case for hardware address comparisons."""
    if not addr:
        return ""
    return re.sub(r'\s+', ' ', addr.strip().upper())


def normalize_wwn(wwn: str) -> str:
    """Normalizes WWN strings by stripping 0x prefixes, colons, hyphens, and whitespace."""
    if not wwn:
        return ""
    clean = re.sub(r'^(0x|0X)', '', str(wwn).strip())
    clean = re.sub(r'[^0-9a-fA-F]', '', clean).upper()
    return clean


def addresses_match(addr1: str, addr2: str) -> bool:
    """
    Determines whether two hardware addresses point to the exact same electrical location.
    Handles exact matches, normalized WWN equivalences, and enclosure ID fallbacks.
    """
    n1 = normalize_address(addr1)
    n2 = normalize_address(addr2)

    if not n1 or not n2:
        return False
    if n1 == n2:
        return True

    # 1. Compare SES Enclosure Addresses: Enc:<ID_or_WWN> Slot:<NUM>
    if "ENC:" in n1 and "ENC:" in n2:
        m1_slot = re.search(r'SLOT:(\d+)', n1)
        m2_slot = re.search(r'SLOT:(\d+)', n2)
        if m1_slot and m2_slot and m1_slot.group(1) == m2_slot.group(1):
            m1_enc = re.search(r'ENC:([^\s]+)', n1)
            m2_enc = re.search(r'ENC:([^\s]+)', n2)
            if m1_enc and m2_enc:
                e1 = m1_enc.group(1)
                e2 = m2_enc.group(1)
                w1 = normalize_wwn(e1)
                w2 = normalize_wwn(e2)
                if (w1 and w2 and w1 == w2) or e1 == e2 or e1 in e2 or e2 in e1:
                    return True

    # 2. Compare AHCI SATA Port Addresses: AHCI:<BDF> Port:<NUM>
    if "AHCI:" in n1 and "AHCI:" in n2:
        m1_port = re.search(r'PORT:(\d+)', n1)
        m2_port = re.search(r'PORT:(\d+)', n2)
        if m1_port and m2_port and m1_port.group(1) == m2_port.group(1):
            return True

    # 3. Compare Direct HBA Target Addresses: HBA:<BDF> Target:<NUM>
    if "HBA:" in n1 and "HBA:" in n2:
        m1_tgt = re.search(r'TARGET:(\d+)', n1)
        m2_tgt = re.search(r'TARGET:(\d+)', n2)
        if m1_tgt and m2_tgt and m1_tgt.group(1) == m2_tgt.group(1):
            return True

    # 4. Compare PCIe NVMe Addresses: NVME:<BDF> NS:<NUM>
    if "NVME:" in n1 and "NVME:" in n2:
        m1_ns = re.search(r'NS:(\d+)', n1)
        m2_ns = re.search(r'NS:(\d+)', n2)
        if m1_ns and m2_ns and m1_ns.group(1) == m2_ns.group(1):
            m1_bdf = re.search(r'NVME:([0-9a-fA-F:\.]+)', n1)
            m2_bdf = re.search(r'NVME:([0-9a-fA-F:\.]+)', n2)
            if m1_bdf and m2_bdf and m1_bdf.group(1) == m2_bdf.group(1):
                return True

    return False


def get_hw_slot_from_slot(slot: BaySlot, fallback: int = 0) -> int:
    """Extracts numeric hardware slot number from slot address or slot_id."""
    if slot.address:
        m_slot = re.search(r'Slot:(\d+)', slot.address, re.IGNORECASE)
        if m_slot:
            return int(m_slot.group(1))
        m_port = re.search(r'Port:(\d+)', slot.address, re.IGNORECASE)
        if m_port:
            return int(m_port.group(1))
        m_tgt = re.search(r'Target:(\d+)', slot.address, re.IGNORECASE)
        if m_tgt:
            return int(m_tgt.group(1))
        m_ns = re.search(r'NS:(\d+)', slot.address, re.IGNORECASE)
        if m_ns:
            return int(m_ns.group(1))

    m_id = re.search(r'\d+', slot.slot_id)
    if m_id:
        return int(m_id.group(0))
    return fallback


class ChassisDriftAuditor:
    """Compares saved layout configurations against live physical backplane scans via hardware addresses."""

    @classmethod
    def audit_drift(
        cls,
        saved_config: ChassisConfig,
        live_slots: List[DiscoveredHardwareSlot]
    ) -> ChassisDriftSummary:
        """Audits every saved slot against live hardware controller locations using physical addresses and serials."""
        summary = ChassisDriftSummary()

        # Build address and serial lookup maps for live hardware
        live_by_address: Dict[str, DiscoveredHardwareSlot] = {}
        live_by_serial: Dict[str, DiscoveredHardwareSlot] = {}

        for s in live_slots:
            if s.address:
                live_by_address[normalize_address(s.address)] = s
            if s.serial:
                clean_sn = normalize_serial(s.serial)
                if clean_sn:
                    live_by_serial[clean_sn] = s

        active_enclosure_wwns = {normalize_wwn(s.enclosure_wwn) for s in live_slots if s.enclosure_wwn}
        has_discrete_hba = any(s.controller_tool in ("sas2ircu", "sas3ircu", "storcli") for s in live_slots)
        is_onboard_system = (not has_discrete_hba and not any(bool(s.enclosure_wwn) for s in live_slots))

        for comp in saved_config.compartments:
            is_shelf_offline = False

            if comp.is_external:
                comp_wwn = normalize_wwn(comp.enclosure_wwn)

                # Ground Truth Check: Are any of this shelf's saved drives actively reporting on the bus?
                has_live_drives = any(
                    s.serial and normalize_serial(s.serial) in live_by_serial
                    for s in comp.slots
                )

                if has_live_drives:
                    is_shelf_offline = False
                elif comp_wwn:
                    is_shelf_offline = (comp_wwn not in active_enclosure_wwns)
                else:
                    is_shelf_offline = not any(s.compartment_id == comp.id for s in live_slots)

            comp.is_powered_on = not is_shelf_offline

            if is_shelf_offline:
                summary.standby_shelves_count += 1
                summary.standby_shelves.append(comp.name)
                logger.info(f"Skipping drift audit for external shelf '{comp.name}' (Powered Off / Standby)")
                summary.reports.append(
                    SlotDriftReport(
                        compartment_id=comp.id,
                        compartment_name=comp.name,
                        slot_id="All Bays",
                        drift_type=DriftType.STANDBY_SHELF,
                        details=f"External shelf '{comp.name}' is currently powered off or disconnected (Standby shelf, audit skipped)."
                    )
                )
                continue

            for slot in comp.slots:
                summary.total_slots_audited += 1
                exp_sn = normalize_serial(slot.serial) if slot.serial else ""
                slot_addr = slot.address.strip()
                dev_tag = f"(/dev/{slot.device_path.replace('/dev/', '')})" if slot.device_path else ""

                live_in_this_address: Optional[DiscoveredHardwareSlot] = live_by_address.get(normalize_address(slot_addr))
                if not live_in_this_address and slot_addr:
                    for l_addr, l_slot in live_by_address.items():
                        if addresses_match(slot_addr, l_addr):
                            live_in_this_address = l_slot
                            break

                # Case 1: Slot was saved with a drive serial
                if exp_sn:
                    live_location_of_drive = live_by_serial.get(exp_sn)
                    if not live_location_of_drive:
                        for k, v in live_by_serial.items():
                            if serials_match(exp_sn, k):
                                live_location_of_drive = v
                                break

                    if live_location_of_drive:
                        if slot_addr:
                            is_same_address = addresses_match(live_location_of_drive.address, slot_addr)
                        else:
                            # Slot has no address stamped yet: check if compartment matches
                            # or if the machine is an onboard/laptop system where the drive is present and accounted for
                            is_same_address = (
                                live_location_of_drive.compartment_id == comp.id
                                or (is_onboard_system and not any(s.serial == exp_sn for c in saved_config.compartments for s in c.slots if s != slot))
                            )

                        if is_same_address:
                            summary.aligned_count += 1
                        else:
                            summary.has_drift = True
                            summary.moved_count += 1
                            curr_addr = live_location_of_drive.address or live_location_of_drive.bay_label
                            prev_addr = slot_addr or slot.slot_id
                            summary.reports.append(
                                SlotDriftReport(
                                    compartment_id=comp.id,
                                    compartment_name=comp.name,
                                    slot_id=slot.slot_id,
                                    drift_type=DriftType.MOVED,
                                    expected_serial=exp_sn,
                                    detected_serial=exp_sn,
                                    address=slot_addr,
                                    detected_address=live_location_of_drive.address,
                                    details=(
                                        f"Drive S/N: {exp_sn} {dev_tag} physically moved from {prev_addr} "
                                        f"to {curr_addr} in {live_location_of_drive.compartment_name}"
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
                                address=slot_addr,
                                details=f"Drive S/N: {exp_sn} {dev_tag} is missing from {slot.slot_id} ({slot_addr or 'No address'}) (offline, failed, or pulled)"
                            )
                        )

                    # Check if a different drive is occupying this address
                    if live_in_this_address and live_in_this_address.serial:
                        live_sn_clean = normalize_serial(live_in_this_address.serial)
                        if live_sn_clean and not serials_match(exp_sn, live_sn_clean):
                            summary.has_drift = True
                            summary.replaced_count += 1
                            summary.reports.append(
                                SlotDriftReport(
                                    compartment_id=comp.id,
                                    compartment_name=comp.name,
                                    slot_id=slot.slot_id,
                                    drift_type=DriftType.REPLACED,
                                    expected_serial=exp_sn,
                                    detected_serial=live_sn_clean,
                                    address=slot_addr,
                                    detected_address=live_in_this_address.address,
                                    details=(
                                        f"Slot {slot.slot_id} ({slot_addr}) drive replaced: "
                                        f"was S/N: {exp_sn}, now S/N: {live_sn_clean} (/dev/{live_in_this_address.device_name})"
                                    )
                                )
                            )

                # Case 2: Slot was saved as empty
                else:
                    if live_in_this_address and live_in_this_address.serial:
                        summary.has_drift = True
                        summary.new_count += 1
                        summary.reports.append(
                            SlotDriftReport(
                                compartment_id=comp.id,
                                compartment_name=comp.name,
                                slot_id=slot.slot_id,
                                drift_type=DriftType.NEW_UNASSIGNED,
                                detected_serial=live_in_this_address.serial,
                                address=slot_addr,
                                detected_address=live_in_this_address.address,
                                details=(
                                    f"New drive S/N: {live_in_this_address.serial} (/dev/{live_in_this_address.device_name}) "
                                    f"detected in previously unassigned {slot.slot_id} ({slot_addr})"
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
        """
        Updates the saved configuration to match actual live hardware locations using physical addresses.
        Matches by canonical address, drive serial, and sequential position within compartments.
        """
        live_by_address = {normalize_address(s.address): s for s in live_slots if s.address}
        live_by_serial = {normalize_serial(s.serial): s for s in live_slots if s.serial}
        live_by_comp_and_idx: Dict[Tuple[str, int], DiscoveredHardwareSlot] = {
            (s.compartment_id, s.slot_normalized): s for s in live_slots
        }

        for comp in saved_config.compartments:
            if comp.is_external and not comp.is_powered_on:
                continue

            for slot_pos, slot in enumerate(comp.slots):
                matched_live: Optional[DiscoveredHardwareSlot] = None

                # 1. Match by physical address
                if slot.address:
                    norm_addr = normalize_address(slot.address)
                    matched_live = live_by_address.get(norm_addr)
                    if not matched_live:
                        for l_addr, l_slot in live_by_address.items():
                            if addresses_match(slot.address, l_addr):
                                matched_live = l_slot
                                break

                # 2. Match by serial if slot was assigned a serial
                if not matched_live and slot.serial:
                    clean_sn = normalize_serial(slot.serial)
                    matched_live = live_by_serial.get(clean_sn)
                    if not matched_live:
                        for k, v in live_by_serial.items():
                            if serials_match(clean_sn, k):
                                matched_live = v
                                break

                # 3. Sequential fallback within compartment (resolves rear boot caddies 0 and 1)
                if not matched_live:
                    matched_live = live_by_comp_and_idx.get((comp.id, slot_pos))

                # 4. Numeric slot index fallback
                if not matched_live:
                    hw_num = get_hw_slot_from_slot(slot, fallback=slot_pos)
                    matched_live = live_by_comp_and_idx.get((comp.id, hw_num))

                if matched_live:
                    slot.serial = matched_live.serial
                    slot.model = matched_live.model
                    slot.device_path = matched_live.device_path
                    slot.address = matched_live.address or slot.address
                    slot.slot_type = matched_live.slot_type
                    slot.has_led = matched_live.has_led
                    slot.illumination_mode = matched_live.illumination_mode
                    if matched_live.location_guide:
                        slot.location_guide = matched_live.location_guide

        return True
