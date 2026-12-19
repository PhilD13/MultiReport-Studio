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


def normalize_address(addr: str) -> str:
    """Normalizes whitespace and case for hardware address comparisons."""
    if not addr:
        return ""
    return re.sub(r'\s+', ' ', addr.strip().upper())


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

        live_by_address: Dict[str, DiscoveredDrive] = {}
        live_by_serial: Dict[str, DiscoveredDrive] = {}

        for d in snapshot.drives:
            if d.canonical_address:
                live_by_address[normalize_address(d.canonical_address)] = d
            if d.serial:
                clean_sn = normalize_serial(d.serial)
                if clean_sn:
                    live_by_serial[clean_sn] = d

        active_enclosure_wwns = {normalize_wwn(enc.wwn) for enc in snapshot.enclosures if enc.wwn}
        has_discrete_hba = any(c.tool in ("sas2ircu", "sas3ircu", "storcli") for c in snapshot.controllers)
        is_onboard_system = (not has_discrete_hba and not snapshot.enclosures)

        for comp in saved_config.compartments:
            is_shelf_offline = False

            if comp.is_external:
                comp_wwn = normalize_wwn(comp.enclosure_wwn)

                # Ground-Truth Check: Are any drives in this shelf actively spinning on the bus?
                has_live_drives = any(
                    s.serial and normalize_serial(s.serial) in live_by_serial
                    for s in comp.slots
                )

                if has_live_drives:
                    is_shelf_offline = False
                elif comp_wwn:
                    is_shelf_offline = (comp_wwn not in active_enclosure_wwns)
                else:
                    is_shelf_offline = not any(d.compartment_id == comp.id for d in snapshot.drives)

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

                live_in_this_address: Optional[DiscoveredDrive] = live_by_address.get(normalize_address(slot_addr))
                if not live_in_this_address and slot_addr:
                    for l_addr, l_drive in live_by_address.items():
                        if addresses_match(slot_addr, l_addr):
                            live_in_this_address = l_drive
                            break

                # Case 1: Slot was saved with a drive serial
                if exp_sn:
                    live_location_of_drive = live_by_serial.get(exp_sn)
                    if live_location_of_drive:
                        if slot_addr:
                            is_same_address = addresses_match(live_location_of_drive.canonical_address, slot_addr)
                        else:
                            # If slot has no address stamped yet, check if it resides in the same compartment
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
    def apply_drift_resolution(
        cls,
        saved_config: ChassisConfig,
        snapshot: HardwareTopologySnapshot
    ) -> bool:
        """
        Updates saved configuration to match live snapshot hardware locations.
        Preserves user-customized bay names (slot_id) while stamping canonical addresses
        and aligning matching drive serials.
        """
        live_by_address = {normalize_address(d.canonical_address): d for d in snapshot.drives if d.canonical_address}
        live_by_serial = {normalize_serial(d.serial): d for d in snapshot.drives if d.serial}
        live_by_comp_and_idx: Dict[Tuple[str, int], DiscoveredDrive] = {
            (d.compartment_id, d.slot_normalized): d for d in snapshot.drives
        }

        for comp in saved_config.compartments:
            if comp.is_external and not comp.is_powered_on:
                continue

            for slot_pos, slot in enumerate(comp.slots):
                matched_live: Optional[DiscoveredDrive] = None

                # 1. Match by canonical address
                if slot.address:
                    norm_addr = normalize_address(slot.address)
                    matched_live = live_by_address.get(norm_addr)
                    if not matched_live:
                        for l_addr, l_drive in live_by_address.items():
                            if addresses_match(slot.address, l_addr):
                                matched_live = l_drive
                                break

                # 2. Match by serial if slot was assigned a serial
                if not matched_live and slot.serial:
                    matched_live = live_by_serial.get(normalize_serial(slot.serial))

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
                    slot.address = matched_live.canonical_address or slot.address
                    slot.slot_type = matched_live.slot_type
                    slot.has_led = matched_live.has_led
                    slot.illumination_mode = matched_live.illumination_mode
                    if matched_live.location_guide:
                        slot.location_guide = matched_live.location_guide

        return True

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
            shelf_name = drives[0].compartment_name if drives else f"External JBOD (Controller {ctrl_idx})"

            enc_dev = next((e for e in snapshot.enclosures if e.enclosure_id == drives[0].enclosure_id), None)
            detected_cap = enc_dev.components_count if enc_dev and enc_dev.components_count > 0 else 0

            if "REXP" in shelf_name or "QNAP" in shelf_name or (enc_dev and "REXP" in enc_dev.model):
                est_capacity = 12
                display_title = f"QNAP REXP-1220U-RP (Controller {ctrl_idx})"
                rows, cols = 3, 4
                layout_type = "qnap_row_major"
            elif detected_cap == 16 or "836" in shelf_name or (enc_dev and "836" in enc_dev.model):
                est_capacity = 16
                display_title = f"Supermicro SC836 16-Bay 3U (Controller {ctrl_idx})"
                rows, cols = 4, 4
                layout_type = "supermicro_col_major"
            elif detected_cap >= 24 or "846" in shelf_name or "847" in shelf_name:
                est_capacity = 24
                display_title = f"Supermicro SC846 24-Bay 4U (Controller {ctrl_idx})"
                rows, cols = 6, 4
                layout_type = "supermicro_col_major"
            elif detected_cap == 12 or "826" in shelf_name:
                est_capacity = 12
                display_title = f"Supermicro SC826 12-Bay 2U (Controller {ctrl_idx})"
                rows, cols = 3, 4
                layout_type = "supermicro_col_major"
            elif detected_cap > 0:
                est_capacity = detected_cap
                display_title = f"External JBOD (Controller {ctrl_idx})"
                rows = 4 if est_capacity >= 24 else (3 if est_capacity >= 12 else 1)
                cols = (est_capacity // rows) if rows > 1 else max(1, est_capacity)
                layout_type = "standard_row_major"
            else:
                est_capacity = 12
                display_title = f"External JBOD (Controller {ctrl_idx})"
                rows, cols = 3, 4
                layout_type = "standard_row_major"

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
        cfg.compartments = [c for c in cfg.compartments if not (c.is_internal and c.occupied_count == 0)]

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
        return cfg, rec_msg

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

        drives_by_address = {normalize_address(d.canonical_address): d for d in snapshot.drives if d.canonical_address}
        drives_by_serial = {normalize_serial(d.serial): d for d in snapshot.drives if d.serial}
        drives_by_comp_and_idx: Dict[Tuple[str, int], DiscoveredDrive] = {
            (d.compartment_id, d.slot_normalized): d for d in snapshot.drives
        }
        drives_by_comp_and_raw: Dict[Tuple[str, int], DiscoveredDrive] = {
            (d.compartment_id, d.slot_raw): d for d in snapshot.drives
        }

        has_discrete_hba = any(c.tool in ("sas2ircu", "sas3ircu", "storcli") for c in snapshot.controllers)

        for comp in chassis.compartments:
            # Bind compartment enclosure WWN if matching enclosure found
            for enc in snapshot.enclosures:
                if enc.enclosure_id == comp.id or (comp.enclosure_wwn and normalize_wwn(comp.enclosure_wwn) == normalize_wwn(enc.wwn)):
                    comp.enclosure_wwn = enc.wwn
                    break

            for slot_pos, slot in enumerate(comp.slots):
                matched_d: Optional[DiscoveredDrive] = None

                # 1. Match by canonical address
                if slot.address:
                    matched_d = drives_by_address.get(normalize_address(slot.address))

                # 2. Match by serial if slot was assigned a serial
                if not matched_d and slot.serial:
                    matched_d = drives_by_serial.get(normalize_serial(slot.serial))

                # 3. Match by normalized index in compartment
                if not matched_d:
                    matched_d = drives_by_comp_and_idx.get((comp.id, slot_pos))

                # 4. Match by raw slot number (for expansion shelves)
                if not matched_d:
                    s_num = get_hw_slot_from_slot(slot, fallback=slot_pos)
                    hw_target = (s_num - 1) if ("QNAP" in comp.name or "REXP" in comp.name) else s_num
                    matched_d = drives_by_comp_and_raw.get((comp.id, hw_target))

                # 5. Onboard fallback: for onboard/laptop systems without discrete HBAs
                if not matched_d and (not has_discrete_hba or comp.id in ("onboard", "boot")):
                    primary_unassigned = [d for d in snapshot.drives if not d.is_external]
                    if slot_pos < len(primary_unassigned):
                        matched_d = primary_unassigned[slot_pos]

                if matched_d:
                    clean_sn = normalize_serial(matched_d.serial)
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
                else:
                    slot.serial = ""
                    slot.model = ""
                    slot.device_path = ""
                    slot.capacity = ""
                    slot.pool = ""
                    slot.temp = None
                    slot.led_color = "grey"

        return mapped_count
