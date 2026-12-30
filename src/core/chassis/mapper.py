"""
src/core/chassis/mapper.py
Topology Mapper & Hardware Reconciliation Engine.
Reconciles HardwareTopologySnapshot objects against ChassisConfig layouts.
Audits hardware drift, manages expansion shelf lifecycles, and auto-detects chassis geometry.
Supports enterprise servers (Supermicro, Dell, QNAP), user-saved custom presets,
and onboard-only systems (laptops, NUCs, desktops) with pre-stamped canonical addresses.
Zero UI code, zero blocking subprocess calls.
"""

import re
import logging
from typing import List, Dict, Tuple, Optional, Set, Any

from src.core.chassis.models_hardware import (
    HardwareTopologySnapshot,
    ControllerDevice,
    EnclosureDevice,
    DiscoveredDrive,
    normalize_serial,
    normalize_wwn,
    shelf_label,
)
from src.core.chassis.models import (
    ChassisConfig,
    Compartment,
    BaySlot,
    SlotType,
    IlluminationMode,
)
from src.core.chassis.drift import (
    ChassisDriftSummary,
    SlotDriftReport,
    DriftType,
)
from src.core.chassis.catalog import ChassisCatalog
from src.hal.base import DiskTelemetry, PoolTelemetry

logger = logging.getLogger("multireport.chassis.mapper")
ShelfGroupKey = Tuple[str, int, str]


def normalize_address(addr: str) -> str:
    """Normalizes whitespace and case for hardware address comparisons."""
    if not addr:
        return ""
    return re.sub(r'\s+', ' ', addr.strip().upper())


def enclosure_wwn_from_address(address: str) -> str:
    match = re.search(r'\bENC:((?:0X)?[0-9A-F]{12,})\b', normalize_address(address))
    return normalize_wwn(match.group(1)) if match else ""


def identified_enclosure_bay(address: str) -> Optional[Tuple[str, int]]:
    wwn = enclosure_wwn_from_address(address)
    slot = re.search(r'\bSLOT:(\d+)\b', normalize_address(address))
    if wwn and any(ch != "0" for ch in wwn) and slot:
        return wwn, int(slot.group(1))
    return None


def physical_port_controller(address: str) -> Optional[Tuple[str, str]]:
    """(kind, PCI address) when an address names a SATA port, direct SAS phy or NVMe position."""
    match = re.fullmatch(
        r'(?:(AHCI):(\S+) PORT|(HBA):(\S+) PHY|(NVME):(\S+) NS):\d+', normalize_address(address)
    )
    if not match:
        return None
    kind, bdf = [group for group in match.groups() if group]
    # Fallback names such as "ctrl0" are not PCI addresses and can change between boots.
    return (kind, bdf) if re.fullmatch(r'(?:[0-9A-F]{4}:)?[0-9A-F]{2}:[0-9A-F]{2}\.[0-9A-F]', bdf) else None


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
                w1 = normalize_wwn(e1) if re.fullmatch(r'(?:0X)?[0-9A-F]{12,}', e1) else ""
                w2 = normalize_wwn(e2) if re.fullmatch(r'(?:0X)?[0-9A-F]{12,}', e2) else ""
                def enclosure_alias(value: str) -> str:
                    match = re.fullmatch(r'HOST(\d+)_(\d+:\d+:\d+:\d+)', value)
                    return match.group(2) if match and match.group(2).split(":")[0] == match.group(1) else value

                e1_alias = enclosure_alias(e1)
                e2_alias = enclosure_alias(e2)
                if (w1 and w2 and w1 == w2) or e1_alias == e2_alias:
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


class TopologyMapper:
    """
    Pure-Python reconciler that compares HardwareTopologySnapshot against ChassisConfig.
    Maps physical disks to chassis bays, audits drift, and synthesizes expansion shelves.
    """

    @classmethod
    def audit_drift(
        cls,
        saved_config: ChassisConfig,
        snapshot: HardwareTopologySnapshot
    ) -> ChassisDriftSummary:
        """Audits every saved bay against live hardware snapshot using canonical physical addresses."""
        summary = ChassisDriftSummary()

        live_by_serial: Dict[str, List[DiscoveredDrive]] = {}

        for d in snapshot.drives:
            if d.serial:
                clean_sn = normalize_serial(d.serial)
                if clean_sn:
                    live_by_serial.setdefault(clean_sn, []).append(d)

        active_enclosure_wwns = {normalize_wwn(enc.wwn) for enc in snapshot.enclosures if enc.wwn}

        def shelf_is_offline(comp: Compartment) -> bool:
            if comp.is_external:
                comp_wwn = normalize_wwn(comp.enclosure_wwn)
                if len(comp_wwn) >= 12 and any(ch != "0" for ch in comp_wwn):
                    return (
                        comp_wwn not in active_enclosure_wwns
                        and not any(
                            (normalize_wwn(d.enclosure_wwn) or enclosure_wwn_from_address(d.canonical_address)) == comp_wwn
                            for d in snapshot.drives
                        )
                    )
                return not any(d.compartment_id == comp.id for d in snapshot.drives)
            return False

        offline_states = [shelf_is_offline(comp) for comp in saved_config.compartments]
        saved_serial_counts: Dict[str, int] = {}
        saved_bay_counts: Dict[Tuple[str, int], int] = {}
        saved_port_counts: Dict[str, int] = {}
        for comp, offline in zip(saved_config.compartments, offline_states):
            if offline:
                continue
            for slot in comp.slots:
                serial = normalize_serial(slot.serial)
                if serial:
                    saved_serial_counts[serial] = saved_serial_counts.get(serial, 0) + 1
                bay = identified_enclosure_bay(slot.address)
                if bay:
                    saved_bay_counts[bay] = saved_bay_counts.get(bay, 0) + 1
                if physical_port_controller(slot.address):
                    port = normalize_address(slot.address)
                    saved_port_counts[port] = saved_port_counts.get(port, 0) + 1

        for comp, is_shelf_offline in zip(saved_config.compartments, offline_states):
            comp.is_powered_on = not is_shelf_offline

            if is_shelf_offline:
                summary.standby_shelves_count += 1
                summary.standby_shelves.append(comp.name)
                logger.info(f"External shelf '{comp.name}' is in standby/powered off. Skipping slot drift audit.")
                summary.reports.append(
                    SlotDriftReport(
                        compartment_id=comp.id,
                        compartment_name=comp.name,
                        slot_id="All Bays",
                        drift_type=DriftType.STANDBY_SHELF,
                        details=f"External shelf '{comp.name}' is currently powered off / in standby (Audit skipped)."
                    )
                )
                continue

            for slot in comp.slots:
                summary.total_slots_audited += 1
                exp_sn = normalize_serial(slot.serial) if slot.serial else ""
                slot_addr = slot.address.strip()
                dev_tag = f"(/dev/{slot.device_path.replace('/dev/', '')})" if slot.device_path else ""

                address_matches = [
                    drive for drive in snapshot.drives
                    if slot_addr and addresses_match(slot_addr, drive.canonical_address)
                ]
                serial_matches = live_by_serial.get(exp_sn, []) if exp_sn else []
                live_in_this_address = address_matches[0] if len(address_matches) == 1 else None
                occupant_serial = normalize_serial(live_in_this_address.serial) if live_in_this_address else ""
                bay = identified_enclosure_bay(slot_addr)
                serial_address_matches = [
                    drive for drive in snapshot.drives
                    if serial_matches and serial_matches[0].canonical_address
                    and addresses_match(serial_matches[0].canonical_address, drive.canonical_address)
                ]
                port = physical_port_controller(slot_addr)
                live_address = serial_matches[0].canonical_address if len(serial_matches) == 1 else ""
                live_port = physical_port_controller(live_address)
                # A changed PCI address alone may just be bus renumbering, unless it is another saved bay.
                comparable_ports = bool(
                    port and live_port
                    and (port == live_port or normalize_address(live_address) in saved_port_counts)
                )
                comparable_bays = bool(bay and identified_enclosure_bay(live_address))
                location_unverified = bool(
                    exp_sn and len(serial_matches) == 1 and not (comparable_bays or comparable_ports)
                )
                conflicting_occupant = bool(live_in_this_address and occupant_serial != exp_sn)
                if (
                    len(address_matches) > 1 or len(serial_matches) > 1
                    or len(serial_address_matches) > 1
                    or (exp_sn and saved_serial_counts.get(exp_sn, 0) > 1)
                    or (bay and saved_bay_counts.get(bay, 0) > 1)
                    or (port and saved_port_counts.get(normalize_address(slot_addr), 0) > 1)
                    or (occupant_serial and len(live_by_serial.get(occupant_serial, [])) > 1)
                    or (live_in_this_address and not occupant_serial)
                    or (address_matches and not bay and not port and not location_unverified)
                    or (location_unverified and conflicting_occupant)
                ):
                    summary.has_drift = True
                    summary.unresolved_count += 1
                    summary.reports.append(SlotDriftReport(
                        compartment_id=comp.id,
                        compartment_name=comp.name,
                        slot_id=slot.slot_id,
                        drift_type=DriftType.UNRESOLVED,
                        expected_serial=exp_sn,
                        detected_serial=occupant_serial,
                        address=slot_addr,
                        detected_address=serial_matches[0].canonical_address if len(serial_matches) == 1 else "",
                        details=f"{comp.name} / {slot.slot_id} ({slot_addr or 'No address'}) has ambiguous drive or bay identity; physical verification is needed."
                    ))
                    continue

                if location_unverified:
                    summary.location_unverified_count += 1
                    summary.reports.append(SlotDriftReport(
                        compartment_id=comp.id,
                        compartment_name=comp.name,
                        slot_id=slot.slot_id,
                        drift_type=DriftType.LOCATION_UNVERIFIED,
                        expected_serial=exp_sn,
                        address=slot_addr,
                        detected_address=serial_matches[0].canonical_address,
                        details=f"{comp.name} / {slot.slot_id}: assigned drive is present; its physical location cannot be verified automatically."
                    ))
                    continue

                # Case 1: Slot was saved with a drive serial
                if exp_sn:
                    live_location_of_drive = serial_matches[0] if serial_matches else None
                    if live_location_of_drive:
                        is_same_address = addresses_match(live_location_of_drive.canonical_address, slot_addr)

                        if is_same_address:
                            summary.aligned_count += 1
                        else:
                            summary.has_drift = True
                            summary.moved_count += 1
                            curr_addr = live_location_of_drive.canonical_address or live_location_of_drive.bay_label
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
                                    detected_address=live_location_of_drive.canonical_address,
                                    details=f"Drive S/N: {exp_sn} {dev_tag} moved from {prev_addr} to {curr_addr} ({live_location_of_drive.compartment_name})"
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
                                details=f"Drive S/N: {exp_sn} {dev_tag} missing from {slot.slot_id} ({slot_addr or 'No address'}) (offline or pulled)"
                            )
                        )

                    # Check if a different drive occupies this address
                    if live_in_this_address and live_in_this_address.serial:
                        live_sn_clean = normalize_serial(live_in_this_address.serial)
                        if live_sn_clean and live_sn_clean != exp_sn:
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
                                    detected_address=live_in_this_address.canonical_address,
                                    details=f"Slot {slot.slot_id} ({slot_addr}) drive replaced: was S/N: {exp_sn}, now S/N: {live_sn_clean} (/dev/{live_in_this_address.name})"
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
                                detected_address=live_in_this_address.canonical_address,
                                details=f"New drive S/N: {live_in_this_address.serial} (/dev/{live_in_this_address.name}) detected in empty {slot.slot_id} ({slot_addr})"
                            )
                        )
                    else:
                        summary.aligned_count += 1

        return summary

    @classmethod
    def unidentified_shelf_groups(
        cls, snapshot: HardwareTopologySnapshot
    ) -> Dict[ShelfGroupKey, List[DiscoveredDrive]]:
        """Return unambiguous controller-local groups that have no enclosure WWN."""
        grouped: Dict[ShelfGroupKey, List[DiscoveredDrive]] = {}
        for drive in snapshot.drives:
            if drive.is_external and drive.enclosure_id:
                key = (drive.compartment_id, drive.controller_index, drive.enclosure_id)
                grouped.setdefault(key, []).append(drive)

        result: Dict[ShelfGroupKey, List[DiscoveredDrive]] = {}
        for key, drives in grouped.items():
            _, index, enclosure = key
            controllers = [
                controller for controller in snapshot.controllers
                if controller.tool in ("sas2ircu", "sas3ircu", "storcli")
                and controller.index == index
                and (enclosure in controller.enclosure_ids or (controller.is_active and not controller.enclosure_ids))
            ]
            if len(controllers) != 1 or enclosure not in controllers[0].enclosure_ids:
                continue
            raw_slots: Set[int] = set()
            for drive in drives:
                expected = f"ENC:CTRL{index}_ENC{enclosure} SLOT:{drive.slot_raw}"
                if (
                    drive.enclosure_wwn or not normalize_serial(drive.serial)
                    or drive.slot_raw < 0 or drive.slot_raw in raw_slots
                    or normalize_address(drive.canonical_address) != expected
                ):
                    break
                raw_slots.add(drive.slot_raw)
            else:
                result[key] = drives
        return result

    @classmethod
    def propose_drift_resolution(
        cls,
        saved_config: ChassisConfig,
        snapshot: HardwareTopologySnapshot,
        manual_shelf_groups: Optional[Dict[str, ShelfGroupKey]] = None,
    ) -> Tuple[ChassisConfig, List[Tuple[str, str, str, str, str, str]], List[str]]:
        """Build a reviewable proposal; manual group associations apply only to this snapshot."""
        proposed = saved_config.model_copy(deep=True)
        changes: List[Tuple[str, str, str, str, str, str]] = []
        warnings: List[str] = []
        links = manual_shelf_groups or {}
        groups = cls.unidentified_shelf_groups(snapshot) if links else {}
        unknown_links = set(links) - {comp.id for comp in proposed.compartments}
        for comp_id in sorted(unknown_links):
            warnings.append(f"{comp_id}: the selected compartment is no longer available.")
        serial_counts: Dict[str, int] = {}
        for drive in snapshot.drives:
            serial = normalize_serial(drive.serial)
            if serial:
                serial_counts[serial] = serial_counts.get(serial, 0) + 1

        for comp in proposed.compartments:
            saved_wwns = {enclosure_wwn_from_address(slot.address) for slot in comp.slots}
            saved_wwns.discard("")
            if comp.enclosure_wwn:
                saved_wwns.add(normalize_wwn(comp.enclosure_wwn))
            if len(saved_wwns) != 1:
                if saved_wwns:
                    warnings.append(f"{comp.name}: enclosure identity is ambiguous. Use the bay editor to review assignments.")
                else:
                    warnings.append(f"{comp.name}: automatic corrections are unavailable without an enclosure identity. Use the bay editor to assign drives manually.")
                continue
            wwn = next(iter(saved_wwns))
            drives = [
                d for d in snapshot.drives
                if (normalize_wwn(d.enclosure_wwn) if d.enclosure_wwn else enclosure_wwn_from_address(d.canonical_address)) == wwn
            ]
            if comp.id in links:
                selected = links[comp.id]
                matching_enclosures = [
                    enc for enc in snapshot.enclosures
                    if enc.is_powered_on and normalize_wwn(enc.wwn) == wwn
                ]
                if (
                    not comp.is_external
                    or len([c for c in proposed.compartments if c.id == comp.id]) != 1
                    or list(links.values()).count(selected) != 1
                    or len(matching_enclosures) != 1
                    or len(wwn) < 12 or not any(ch != "0" for ch in wwn)
                    or selected not in groups or drives
                ):
                    warnings.append(f"{comp.name}: the selected group or enclosure identity is unavailable or ambiguous.")
                    continue
                drives = groups[selected]
            if not drives:
                if not comp.is_external or any(d.is_external for d in snapshot.drives):
                    warnings.append(f"{comp.name}: no drives with a matching enclosure identity were found.")
                continue
            numbered_slots: Dict[int, BaySlot] = {}
            for slot in comp.slots:
                numbers = re.findall(r'\d+', slot.slot_id)
                if len(numbers) != 1:
                    break
                number = int(numbers[0])
                if "QNAP" in comp.name.upper() or "REXP" in comp.name.upper():
                    number -= 1
                if number in numbered_slots:
                    break
                numbered_slots[number] = slot
            else:
                live_by_slot: Dict[int, DiscoveredDrive] = {}
                for drive in drives:
                    match = re.search(r'\bSLOT:(\d+)\b', normalize_address(drive.canonical_address))
                    serial = normalize_serial(drive.serial)
                    if (
                        not match or int(match.group(1)) != drive.slot_raw
                        or drive.slot_raw in live_by_slot or not serial
                        or serial_counts.get(serial) != 1
                        or drive.slot_raw not in numbered_slots
                    ):
                        break
                    live_by_slot[drive.slot_raw] = drive
                else:
                    other_serials = {
                        normalize_serial(s.serial)
                        for other in proposed.compartments if other is not comp
                        for s in other.slots if s.serial
                    }
                    if any(normalize_serial(d.serial) in other_serials for d in drives):
                        warnings.append(f"{comp.name}: a detected drive is assigned to another compartment.")
                        continue
                    live_serials = {normalize_serial(d.serial) for d in drives}
                    for number, slot in numbered_slots.items():
                        drive = live_by_slot.get(number)
                        old_serial = normalize_serial(slot.serial)
                        if drive:
                            new_serial = normalize_serial(drive.serial)
                            new_address = (
                                f"Enc:0x{wwn.lower()} Slot:{number}"
                                if comp.id in links else drive.canonical_address
                            )
                            if old_serial != new_serial or not addresses_match(slot.address, new_address):
                                changes.append((comp.name, slot.slot_id, old_serial, new_serial, slot.address, new_address))
                                slot.serial = new_serial
                                slot.address = new_address
                                slot.model = drive.model
                                slot.device_path = drive.device_path
                                slot.capacity = drive.capacity_human
                                slot.pool = ""
                                slot.temp = drive.temperature_c
                                slot.led_color = "grey"
                                slot.is_mounted = False
                                slot.mount_point = ""
                                slot.slot_type = drive.slot_type
                                slot.has_led = drive.has_led
                                slot.illumination_mode = drive.illumination_mode
                                slot.location_guide = drive.location_guide
                        elif old_serial and old_serial in live_serials:
                            changes.append((comp.name, slot.slot_id, old_serial, "", slot.address, f"Enc:0x{wwn.lower()} Slot:{number}"))
                            slot.serial = ""
                            slot.device_path = ""
                            slot.model = ""
                            slot.capacity = ""
                            slot.pool = ""
                            slot.temp = None
                            slot.led_color = "grey"
                            slot.address = f"Enc:0x{wwn.lower()} Slot:{number}"
                            slot.is_mounted = False
                            slot.mount_point = ""
                    continue
                warnings.append(f"{comp.name}: live slot or drive identity is incomplete or ambiguous.")
                continue
            warnings.append(f"{comp.name}: bay labels do not uniquely identify hardware slots.")
        return proposed, changes, warnings

    @classmethod
    def detect_unmapped_shelves(
        cls,
        saved_config: ChassisConfig,
        snapshot: HardwareTopologySnapshot
    ) -> List[Dict[str, Any]]:
        """
        Identifies active external controller enclosures not yet added to the layout.
        Guarantees that drives already mapped to the head unit's front compartment are never flagged.
        """
        existing_comp_ids = {c.id for c in saved_config.compartments}
        existing_wwns = {normalize_wwn(c.enclosure_wwn) for c in saved_config.compartments if c.enclosure_wwn}
        existing_front_serials = {
            normalize_serial(s.serial) for c in saved_config.compartments if not c.is_external for s in c.slots if s.serial
        }

        unmapped_by_id: Dict[str, List[DiscoveredDrive]] = {}
        for d in snapshot.drives:
            if d.serial and normalize_serial(d.serial) in existing_front_serials:
                continue

            is_shelf_slot = (d.is_external or d.compartment_id.startswith("shelf_"))
            if is_shelf_slot and d.compartment_id not in existing_comp_ids:
                if not d.enclosure_wwn or normalize_wwn(d.enclosure_wwn) not in existing_wwns:
                    unmapped_by_id.setdefault(d.compartment_id, []).append(d)

        results = []
        for comp_id, drives in unmapped_by_id.items():
            ctrl_idx = drives[0].controller_index if drives else 0
            shelf_name = drives[0].compartment_name if drives else "External JBOD"
            group_serials = {normalize_serial(d.serial) for d in drives if d.serial}
            possible_saved_shelves = [
                comp.name for comp in saved_config.compartments if comp.is_external
                and any(normalize_serial(slot.serial) in group_serials for slot in comp.slots if slot.serial)
            ]

            enc_dev = next((e for e in snapshot.enclosures if e.enclosure_id == drives[0].enclosure_id), None)
            detected_cap = enc_dev.components_count if enc_dev and enc_dev.components_count > 0 else 0

            if "REXP" in shelf_name or "QNAP" in shelf_name or (enc_dev and "REXP" in enc_dev.model):
                est_capacity = 12
                display_title = "QNAP REXP-1220U-RP"
                rows, cols = 3, 4
                layout_type = "qnap_row_major"
            elif detected_cap == 16 or "836" in shelf_name or (enc_dev and "836" in enc_dev.model):
                est_capacity = 16
                display_title = "Supermicro SC836 16-Bay 3U"
                rows, cols = 4, 4
                layout_type = "supermicro_col_major"
            elif detected_cap >= 24 or "846" in shelf_name or "847" in shelf_name:
                est_capacity = 24
                display_title = "Supermicro SC846 24-Bay 4U"
                rows, cols = 6, 4
                layout_type = "supermicro_col_major"
            elif detected_cap == 12 or "826" in shelf_name:
                est_capacity = 12
                display_title = "Supermicro SC826 12-Bay 2U"
                rows, cols = 3, 4
                layout_type = "supermicro_col_major"
            elif detected_cap > 0:
                est_capacity = detected_cap
                display_title = "External JBOD"
                rows = 4 if est_capacity >= 24 else (3 if est_capacity >= 12 else 1)
                cols = (est_capacity // rows) if rows > 1 else max(1, est_capacity)
                layout_type = "standard_row_major"
            else:
                est_capacity = 12
                display_title = "External JBOD"
                rows, cols = 3, 4
                layout_type = "standard_row_major"

            display_title = shelf_label(display_title, drives[0].enclosure_wwn)
            taken = [c.name for c in saved_config.compartments] + [r["shelf_name"] for r in results]
            base_title, copy_number = display_title, 2
            while display_title in taken:
                display_title = f"{base_title} #{copy_number}"
                copy_number += 1

            results.append({
                "comp_id": comp_id,
                "ctrl_idx": ctrl_idx,
                "shelf_name": display_title,
                "drives": drives,
                "drive_count": len(drives),
                "est_capacity": est_capacity,
                "rows": rows,
                "cols": cols,
                "layout_type": layout_type,
                "wwn": drives[0].enclosure_wwn,
                "sg_node": drives[0].sg_node,
                "model": enc_dev.model if enc_dev else "",
                "possible_saved_shelves": possible_saved_shelves,
            })

        return results

    @classmethod
    def auto_detect_layout(
        cls,
        snapshot: HardwareTopologySnapshot,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry]
    ) -> Tuple[Optional[ChassisConfig], str]:
        """
        Auto-detects the server chassis layout based on physical bus reality.
        Checks custom user presets, distinguishes rackmount backplanes from onboard/laptops,
        and appends discovered expansion shelves.
        """
        if not snapshot.drives:
            return None, "No hardware storage controllers or drives detected."

        primary_drives = [d for d in snapshot.drives if not d.is_external]
        front_count = sum(1 for d in primary_drives if d.compartment_id == "front")
        rear_count = sum(1 for d in primary_drives if d.compartment_id == "rear")
        top_count = sum(1 for d in primary_drives if d.compartment_id == "top")
        nvme_count = sum(1 for d in primary_drives if d.slot_type == SlotType.M2_NVME)

        has_discrete_hba = any(c.tool in ("sas2ircu", "sas3ircu", "storcli") for c in snapshot.controllers)
        has_enclosures = bool(snapshot.enclosures)
        is_onboard_only = (not has_discrete_hba and not has_enclosures)

        cfg: Optional[ChassisConfig] = None
        rec_msg = ""

        # -------------------------------------------------------------
        # STEP 1: Check Custom User Presets (/config/user/presets/)
        # -------------------------------------------------------------
        all_presets = ChassisCatalog.list_presets()
        custom_presets = [p for p in all_presets if p.is_custom]

        if custom_presets:
            total_prim = len(primary_drives)
            # Find closest user preset matching drive count
            matching_custom = next((p for p in custom_presets if p.total_drives_capacity == total_prim), None)
            if not matching_custom and is_onboard_only:
                matching_custom = custom_presets[0]

            if matching_custom:
                cfg = matching_custom.model_copy(deep=True)
                rec_msg = f"Matched saved Custom User Preset: '{cfg.model_name}' ({cfg.total_drives_capacity} Bays)."

        # -------------------------------------------------------------
        # STEP 2: Onboard-Only Systems (Laptops, NUCs, Custom Desktops)
        # -------------------------------------------------------------
        if not cfg and is_onboard_only:
            num_drives = len(primary_drives)
            cols = min(num_drives, 4) if num_drives > 0 else 1
            rows = (num_drives + cols - 1) // cols if cols > 0 else 1

            is_all_nvme = all(d.slot_type == SlotType.M2_NVME for d in primary_drives)
            comp_name = "Motherboard Storage (M.2 NVMe)" if is_all_nvme else "Onboard System Storage"
            default_slot_type = SlotType.M2_NVME if is_all_nvme else SlotType.HOTSWAP_BAY

            slots = []
            for idx in range(rows * cols):
                if idx < len(primary_drives):
                    d = primary_drives[idx]
                    slot_name = f"M.2 Slot {idx + 1}" if is_all_nvme else f"Bay {idx + 1}"
                    slots.append(
                        BaySlot(
                            slot_id=slot_name,
                            slot_type=d.slot_type or default_slot_type,
                            serial=d.serial,
                            model=d.model,
                            device_path=d.device_path,
                            address=d.canonical_address,
                            has_led=False,
                            illumination_mode=IlluminationMode.NONE,
                        )
                    )
                else:
                    slots.append(
                        BaySlot(
                            slot_id=f"Slot {idx + 1}",
                            slot_type=default_slot_type,
                            has_led=False,
                            illumination_mode=IlluminationMode.NONE,
                        )
                    )

            cfg = ChassisConfig(
                id="onboard_system_layout",
                name="Onboard System Storage",
                vendor="Custom",
                model_name=f"Onboard Storage ({num_drives} Drives)",
                form_factor="Desktop / Laptop",
                description=f"Auto-generated onboard layout for {num_drives} drive(s) with pre-stamped hardware addresses.",
                compartments=[
                    Compartment(
                        id="onboard",
                        name=comp_name,
                        rows=rows,
                        cols=cols,
                        slots=slots,
                        illumination_mode=IlluminationMode.NONE,
                    )
                ]
            )
            rec_msg = f"Detected Onboard Storage System with {num_drives} drive(s) (M.2 NVMe / Motherboard SATA)."

        # -------------------------------------------------------------
        # STEP 3: Enterprise Rackmount Servers (Supermicro, Dell, QNAP)
        # -------------------------------------------------------------
        if not cfg:
            if front_count > 12 and rear_count > 0:
                cfg = ChassisCatalog.get_preset_by_id("supermicro_sc847_36bay")
                rec_msg = "Detected Supermicro 36-Bay 4U Chassis (SC847: 24 Front + 12 Rear)."
            elif top_count > 0 or (front_count <= 12 and rear_count >= 2):
                cfg = ChassisCatalog.get_preset_by_id("supermicro_cse829_12_4_2")
                rec_msg = "Detected Supermicro CSE829 2U Chassis (12 Front + 4 Mid Sleds + 2 Rear Boot)."
            else:
                total = len(primary_drives)
                if total <= 8:
                    cfg = ChassisCatalog.get_preset_by_id("generic_8bay_2u")
                elif total <= 16:
                    cfg = ChassisCatalog.get_preset_by_id("generic_16bay_3u")
                else:
                    cfg = ChassisCatalog.get_preset_by_id("generic_24bay_4u")
                rec_msg = f"Matched layout for {total} physical drives ({cfg.model_name if cfg else 'Generic'})."

        if not cfg:
            cfg = ChassisCatalog.get_preset_by_id("generic_8bay_2u")

        if cfg is None:
            return None, "No chassis preset is available for the detected hardware."

        # Populate Head Unit with Pre-stamped Addresses
        cls.populate_chassis_from_snapshot(cfg, snapshot, disks)

        # Append Expansion Shelves if Detected
        unmapped = cls.detect_unmapped_shelves(cfg, snapshot)
        for s_info in unmapped:
            shelf_name = s_info["shelf_name"]
            cap = s_info["est_capacity"]
            r, c = s_info["rows"], s_info["cols"]
            orient = s_info["layout_type"]

            if orient == "qnap_row_major":
                shelf_slots = [
                    BaySlot(
                        slot_id=f"Bay {(row_idx * c) + col_idx + 1:02d}",
                        slot_type=SlotType.HOTSWAP_BAY,
                        has_led=True,
                        illumination_mode=IlluminationMode.OOB_SES,
                    )
                    for row_idx in reversed(range(r))
                    for col_idx in range(c)
                ]
            elif orient == "supermicro_col_major":
                shelf_slots = [
                    BaySlot(
                        slot_id=f"Slot {(col_idx * r) + row_idx:02d}",
                        slot_type=SlotType.HOTSWAP_BAY,
                        has_led=True,
                        illumination_mode=IlluminationMode.OOB_SES,
                    )
                    for row_idx in reversed(range(r))
                    for col_idx in range(c)
                ]
            else:
                shelf_slots = [
                    BaySlot(
                        slot_id=f"Bay {idx:02d}",
                        slot_type=SlotType.HOTSWAP_BAY,
                        has_led=True,
                        illumination_mode=IlluminationMode.OOB_SES,
                    )
                    for idx in range(cap)
                ]

            ext_comp = Compartment(
                id=s_info["comp_id"],
                name=shelf_name,
                is_external=True,
                is_powered_on=True,
                enclosure_wwn=s_info["wwn"],
                rows=r,
                cols=c,
                slots=shelf_slots,
                illumination_mode=IlluminationMode.OOB_SES,
            )
            cfg.compartments.append(ext_comp)
            rec_msg += f" + Added {shelf_name} ({cap} Bays)."

        cls.populate_chassis_from_snapshot(cfg, snapshot, disks)
        cls._propose_sata_rear_bays(cfg, snapshot, disks)
        cls.record_missing_addresses(cfg, snapshot)
        return cfg, rec_msg

    @classmethod
    def record_missing_addresses(cls, chassis: ChassisConfig, snapshot: HardwareTopologySnapshot) -> None:
        """Custom presets may name a drive without its address; record where that drive is now."""
        slots = [slot for comp in chassis.compartments for slot in comp.slots if slot.serial]
        serials = [normalize_serial(slot.serial) for slot in slots]
        for slot, serial in zip(slots, serials):
            matches = [d for d in snapshot.drives if normalize_serial(d.serial) == serial]
            if not slot.address and serials.count(serial) == 1 and len(matches) == 1:
                slot.address = matches[0].canonical_address
                slot.device_path = matches[0].device_path or slot.device_path

    @classmethod
    def _propose_sata_rear_bays(
        cls,
        chassis: ChassisConfig,
        snapshot: HardwareTopologySnapshot,
        disks: List[DiskTelemetry]
    ) -> None:
        """
        Suggests rear boot bays in SATA port order (lower port on the left) for the user to review.
        Only used for new recommendations; saved layouts are never filled this way.
        """
        bays = [s for c in chassis.compartments if c.id == "rear" for s in c.slots if "SATA" in s.slot_id.upper()]
        assigned = {normalize_serial(s.serial) for c in chassis.compartments for s in c.slots if s.serial}
        drives = sorted(
            (
                d for d in snapshot.drives
                if d.compartment_id == "sata_unassigned" and d.canonical_address
                and d.serial and normalize_serial(d.serial) not in assigned
            ),
            key=lambda d: d.slot_raw,
        )
        if (
            len(bays) != 2 or any(s.serial for s in bays) or len(drives) != 2
            or drives[0].controller_pci_bdf != drives[1].controller_pci_bdf
            or normalize_serial(drives[0].serial) == normalize_serial(drives[1].serial)
        ):
            return

        telemetry = {normalize_serial(d.serial): d for d in disks if d.serial}
        for slot, drive in zip(bays, drives):
            slot.serial = normalize_serial(drive.serial)
            slot.model = drive.model
            slot.address = drive.canonical_address
            slot.device_path = drive.device_path
            disk = telemetry.get(slot.serial)
            if disk:
                slot.model = disk.model
                slot.device_path = disk.device_path
                slot.capacity = disk.capacity_human
                slot.pool = disk.pool

    @classmethod
    def populate_chassis_from_snapshot(
        cls,
        chassis: ChassisConfig,
        snapshot: HardwareTopologySnapshot,
        disks: List[DiskTelemetry]
    ) -> int:
        """Binds drives from HardwareTopologySnapshot to ChassisConfig bays with pre-stamped canonical addresses."""
        disk_map = {normalize_serial(d.serial): d for d in disks if d.serial}
        mapped_count = 0

        serial_counts: Dict[str, int] = {}
        for drive in snapshot.drives:
            serial = normalize_serial(drive.serial)
            if serial:
                serial_counts[serial] = serial_counts.get(serial, 0) + 1
        assigned_serials: Set[str] = set()
        existing_serial_slots: Dict[str, List[BaySlot]] = {}
        for compartment in chassis.compartments:
            for existing_slot in compartment.slots:
                serial = normalize_serial(existing_slot.serial)
                if serial:
                    existing_serial_slots.setdefault(serial, []).append(existing_slot)

        for comp in chassis.compartments:
            if not comp.enclosure_wwn and not any(slot.serial for slot in comp.slots):
                matching_wwns = {
                    normalize_wwn(enc.wwn) for enc in snapshot.enclosures
                    if enc.enclosure_id == comp.id and enc.wwn
                }
                if len(matching_wwns) == 1:
                    comp.enclosure_wwn = f"0x{next(iter(matching_wwns)).lower()}"

            if comp.is_external and not comp.is_powered_on:
                continue

            comp_wwn = normalize_wwn(comp.enclosure_wwn)
            comp_drives = [
                d for d in snapshot.drives
                if (
                    (comp_wwn and (normalize_wwn(d.enclosure_wwn) or enclosure_wwn_from_address(d.canonical_address)) == comp_wwn)
                    or (not comp_wwn and d.compartment_id == comp.id)
                )
            ]
            enclosure_groups = set()
            for drive in comp_drives:
                address_match = re.search(r'\bENC:([^\s]+)', normalize_address(drive.canonical_address))
                drive_wwn = normalize_wwn(drive.enclosure_wwn) or enclosure_wwn_from_address(drive.canonical_address)
                identity = drive_wwn or (address_match.group(1) if address_match else drive.enclosure_id)
                if identity:
                    enclosure_groups.add((identity, drive.controller_index if not drive_wwn else None))
            if len(enclosure_groups) > 1:
                continue
            for slot in comp.slots:
                numbers = re.findall(r'\d+', slot.slot_id)
                if comp.id == "onboard" and slot.address:
                    candidates = [
                        d for d in snapshot.drives
                        if normalize_address(d.canonical_address) == normalize_address(slot.address)
                    ]
                elif len(numbers) == 1:
                    number = int(numbers[0])
                    if "QNAP" in comp.name.upper() or "REXP" in comp.name.upper():
                        number -= 1
                    candidates = [
                        d for d in comp_drives
                        if (
                            comp.is_internal and d.slot_normalized == number
                            and normalize_address(d.canonical_address).startswith("HBA:")
                        ) or (
                            d.slot_raw == number and re.search(
                                rf'\bSLOT:{number}\b', normalize_address(d.canonical_address)
                            )
                        )
                    ]
                else:
                    candidates = []

                matched_d = candidates[0] if len(candidates) == 1 else None
                if matched_d:
                    serial = normalize_serial(matched_d.serial)
                    if (
                        not serial or serial_counts.get(serial) != 1 or serial in assigned_serials
                        or (slot.serial and normalize_serial(slot.serial) != serial)
                        or any(existing is not slot for existing in existing_serial_slots.get(serial, []))
                    ):
                        matched_d = None

                if matched_d:
                    clean_sn = normalize_serial(matched_d.serial)
                    assigned_serials.add(clean_sn)
                    slot.serial = clean_sn
                    slot.model = matched_d.model
                    slot.address = matched_d.canonical_address or slot.address
                    slot.slot_type = matched_d.slot_type
                    slot.has_led = matched_d.has_led
                    slot.illumination_mode = matched_d.illumination_mode
                    if matched_d.location_guide:
                        slot.location_guide = matched_d.location_guide

                    telemetry_d = disk_map.get(clean_sn)
                    if telemetry_d:
                        slot.device_path = telemetry_d.device_path
                        slot.model = telemetry_d.model
                        slot.capacity = telemetry_d.capacity_human
                        slot.pool = telemetry_d.pool
                        slot.temp = telemetry_d.temperature_c if telemetry_d.temperature_c > 0 else None
                        slot.led_color = "amber" if telemetry_d.reallocated_sectors > 0 or telemetry_d.temperature_c >= 45 else "green"
                    else:
                        slot.device_path = matched_d.device_path
                        slot.led_color = "grey"

                    mapped_count += 1
        return mapped_count
