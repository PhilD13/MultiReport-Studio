"""
src/core/chassis/locator.py
Enterprise Hardware & Backplane Scanner matching map_disks.py logic.
Scans LSI/Broadcom controllers (sas2ircu, sas3ircu, storcli) and motherboard
storage (Direct SATA, SATADOM, NVMe) to discover physical bay layouts.
"""

import os
import re
import sys
import shutil
import subprocess
import logging
from pathlib import Path
from typing import List, Dict, Tuple, Optional, Set
from dataclasses import dataclass, field

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.core.chassis.models import (
    ChassisConfig,
    ChassisPresets,
    Compartment,
    BaySlot,
    SlotType,
)
from src.hal.base import DiskTelemetry, PoolTelemetry

logger = logging.getLogger("multireport.chassis.locator")


@dataclass
class DiscoveredHardwareSlot:
    """Represents a physical drive bay discovered via controller telemetry."""
    serial: str
    model: str
    controller_index: int = 0
    controller_tool: str = "sas2ircu"
    enclosure_id: str = ""
    slot_raw: int = 0
    slot_normalized: int = 0
    bay_label: str = ""
    compartment_id: str = "front"
    compartment_name: str = "Front Hot-Swap Bays"
    is_internal: bool = False
    slot_type: SlotType = SlotType.HOTSWAP_BAY
    source: str = "lsi"
    col: int = 0
    row: int = 0
    device_name: str = ""


@dataclass
class DiscoveredController:
    """Represents a physical storage controller on the host bus."""
    tool: str
    index: int
    name: str = ""
    is_active: bool = False
    drive_count: int = 0
    enclosures: Set[str] = field(default_factory=set)


class ChassisLocator:
    """
    Universal HBA & Backplane Scanner matching enterprise map_disks.py logic.
    Handles multi-controller LSI SAS2/SAS3 topologies, expander chips,
    and motherboard-attached storage.
    """

    SEARCH_PATHS = [
        "/usr/sbin",
        "/usr/local/sbin",
        "/usr/bin",
        "/usr/local/bin",
        "/sbin",
        "/bin",
        "/host/sbin",
        "/host/local_sbin",
        "/host/bin",
        "/host/local_bin",
        "/opt/lsi/bin",
        "/opt/MegaRAID/storcli",
        "/app/legacy",
        "/app",
    ]

    EXPANDER_PATTERNS = ["SAS2X", "SAS3X", "EXPANDER", "ENCLOSURE"]

    @classmethod
    def scan_sysfs_scsi_fallback(cls) -> List[DiscoveredHardwareSlot]:
        """SysFS SCSI fallback wrapper pointing to motherboard direct scans."""
        logger.info("Using SysFS SCSI direct device fallback scan.")
        return cls.scan_motherboard_direct_drives(set())

    @classmethod
    def find_tool(cls, tool_name: str) -> Optional[str]:
        """Locates binary in system PATH, host mounts, or application directories."""
        cmd = shutil.which(tool_name)
        if cmd and os.access(cmd, os.X_OK):
            return cmd
        for base in cls.SEARCH_PATHS:
            candidate = Path(base) / tool_name
            if candidate.exists() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None

    @classmethod
    def is_expander_device(cls, model: str) -> bool:
        """Determines if a discovered device is an expander management chip."""
        m_upper = model.upper()
        return any(p in m_upper for p in cls.EXPANDER_PATTERNS)

    @classmethod
    def get_controller_indexes(cls, tool_bin: str) -> List[int]:
        """
        Dynamically extracts all numeric controller indexes using '<tool> list',
        matching map_disks.py regex extraction.
        """
        indexes: List[int] = []
        try:
            proc = subprocess.run(
                [tool_bin, "list"],
                capture_output=True,
                text=True,
                timeout=10
            )
            if proc.stdout:
                matches = re.findall(r'^\s*(\d+)\s+', proc.stdout, re.MULTILINE)
                for m in matches:
                    try:
                        indexes.append(int(m))
                    except ValueError:
                        pass
        except Exception as e:
            logger.warning(f"Could not execute '{tool_bin} list': {e}")

        # Fallback to checking indices 0, 1, 2, 3 if tool list returned no parseable lines
        return indexes if indexes else [0, 1, 2, 3]

    @classmethod
    def scan_lsi_controllers(cls) -> Tuple[List[DiscoveredHardwareSlot], Set[str], List[DiscoveredController]]:
        """
        Scans all available LSI controllers using sas2ircu and sas3ircu.
        Returns:
            - List of DiscoveredHardwareSlot (physical drives in bays)
            - Set of HBA-managed physical drive serial numbers
            - List of DiscoveredController status objects (active & empty)
        """
        discovered: List[DiscoveredHardwareSlot] = []
        hba_serials: Set[str] = set()
        controllers: List[DiscoveredController] = []

        tools_to_check = []
        for t in ("sas2ircu", "sas3ircu", "storcli"):
            path = cls.find_tool(t)
            if path:
                tools_to_check.append(path)
                logger.info(f"Discovered HBA management tool: {path}")

        if not tools_to_check:
            logger.warning("No LSI HBA tools found (sas2ircu/sas3ircu/storcli) in search paths.")
            return discovered, hba_serials, controllers

        seen_keys: Set[str] = set()

        for tool_bin in tools_to_check:
            tool_name = Path(tool_bin).name
            indexes = cls.get_controller_indexes(tool_bin)

            for ctrl_idx in indexes:
                try:
                    disp_proc = subprocess.run(
                        [tool_bin, str(ctrl_idx), "display"],
                        capture_output=True,
                        text=True,
                        timeout=15
                    )

                    stdout_text = disp_proc.stdout or ""
                    has_serial = "Serial" in stdout_text

                    ctrl_obj = DiscoveredController(
                        tool=tool_name,
                        index=ctrl_idx,
                        is_active=has_serial,
                    )

                    # Skip empty controllers or standby JBOD cards
                    if not has_serial:
                        controllers.append(ctrl_obj)
                        continue

                    raw_slots_found = []
                    for match in re.finditer(r'Slot\s*#\s*:\s*(\d+)', stdout_text):
                        raw_slots_found.append(int(match.group(1)))

                    blocks = re.split(r'(Device is a Hard disk|Enclosure information)', stdout_text)

                    for i in range(1, len(blocks), 2):
                        block_content = blocks[i + 1] if (i + 1) < len(blocks) else ""

                        enc_m = re.search(r'Enclosure\s*#\s*:\s*(\d+)', block_content)
                        slot_m = re.search(r'Slot\s*#\s*:\s*(\d+)', block_content)
                        model_m = re.search(r'Model Number\s*:\s*(.*)', block_content)
                        serial_m = re.search(r'Serial (?:No|Number)\s*:\s*(.*)', block_content)

                        if enc_m and slot_m and model_m and serial_m:
                            enc = enc_m.group(1).strip()
                            raw_slot = int(slot_m.group(1).strip())
                            model = model_m.group(1).strip()
                            serial = serial_m.group(1).strip()

                            # Exclude expander management chips
                            if cls.is_expander_device(model):
                                logger.debug(f"Ignoring expander node: Model={model}, Slot={raw_slot}, Enc={enc}")
                                continue

                            if not serial or serial.upper() == "N/A":
                                continue

                            # De-duplicate dual-path SAS links to the exact same physical drive bay
                            unique_key = f"{ctrl_idx}_{enc}_{raw_slot}_{serial}"
                            if unique_key in seen_keys:
                                continue
                            seen_keys.add(unique_key)

                            hba_serials.add(serial)
                            ctrl_obj.drive_count += 1
                            ctrl_obj.enclosures.add(enc)

                            # -------------------------------------------------------------
                            # Enclosure-Aware Routing Semantics (matching map_disks.py)
                            # -------------------------------------------------------------
                            if enc == "2":
                                # Enc: 2 is Front backplane
                                # Determine if 24-bay large backplane (Owen) vs 12-bay (Neo)
                                is_24bay = any(s > 11 for s in raw_slots_found if s != 24)
                                rows = 6 if is_24bay else 3
                                col_num = (raw_slot // rows) + 1
                                row_num = (raw_slot % rows) + 1

                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    controller_index=ctrl_idx,
                                    controller_tool=tool_name,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    slot_normalized=raw_slot,
                                    bay_label=f"Slot {raw_slot:02d}",
                                    compartment_id="front",
                                    compartment_name="Front Hot-Swap Bays",
                                    is_internal=False,
                                    slot_type=SlotType.HOTSWAP_BAY,
                                    source=tool_name,
                                    col=col_num,
                                    row=row_num,
                                )

                            elif enc == "1":
                                # Enc: 1 is Supermicro internal 4-bay mid-chassis bracket
                                internal_idx = (raw_slot - 4) if raw_slot >= 4 else raw_slot
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    controller_index=ctrl_idx,
                                    controller_tool=tool_name,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    slot_normalized=internal_idx,
                                    bay_label=f"Inside {internal_idx:02d}",
                                    compartment_id="top",
                                    compartment_name="Inside Top Sleds (4 Bays)",
                                    is_internal=True,
                                    slot_type=SlotType.INTERNAL_SLED,
                                    source=tool_name,
                                    col=internal_idx + 1,
                                    row=1,
                                )

                            elif enc == "3":
                                # Enc: 3 is Supermicro rear hot-swap backplane
                                rows = 3
                                col_num = (raw_slot // rows) + 1
                                row_num = (raw_slot % rows) + 1

                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    controller_index=ctrl_idx,
                                    controller_tool=tool_name,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    slot_normalized=raw_slot,
                                    bay_label=f"Rear {raw_slot:02d}",
                                    compartment_id="rear",
                                    compartment_name="Rear Hot-Swap (12 Bays)",
                                    is_internal=False,
                                    slot_type=SlotType.HOTSWAP_BAY,
                                    source=tool_name,
                                    col=col_num,
                                    row=row_num,
                                )

                            else:
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    controller_index=ctrl_idx,
                                    controller_tool=tool_name,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    slot_normalized=raw_slot,
                                    bay_label=f"Slot {raw_slot:02d}",
                                    compartment_id=f"enc_{enc}",
                                    compartment_name=f"Enclosure {enc}",
                                    is_internal=False,
                                    slot_type=SlotType.HOTSWAP_BAY,
                                    source=tool_name,
                                    col=raw_slot + 1,
                                    row=1,
                                )

                            discovered.append(slot_obj)

                    controllers.append(ctrl_obj)

                except Exception as e:
                    logger.error(f"Error inspecting {tool_name} controller index {ctrl_idx}: {e}")

        return discovered, hba_serials, controllers

    @classmethod
    def scan_motherboard_direct_drives(cls, hba_serials: Set[str]) -> List[DiscoveredHardwareSlot]:
        """
        Discovers drives attached directly to motherboard SATA ports, SATADOM headers,
        or M.2 NVMe slots, deduplicating them against any serial already found on an HBA.
        """
        discovered: List[DiscoveredHardwareSlot] = []
        block_dir = Path("/sys/block")
        if not block_dir.exists():
            return discovered

        satadom_idx = 1
        m2_idx = 1
        rear_boot_idx = 1

        for dev_entry in sorted(block_dir.iterdir()):
            dev_name = dev_entry.name
            if not (dev_name.startswith("sd") or dev_name.startswith("nvme")):
                continue
            if re.match(r'^(loop|dm-|md|sr|zram)', dev_name):
                continue
            if re.search(r'p\d+$', dev_name) or (dev_name.startswith("sd") and re.search(r'\d+$', dev_name)):
                continue

            model, serial = "", ""
            sys_dev = dev_entry / "device"

            # 1. Direct sysfs fast read
            if sys_dev.exists():
                for s_file in (sys_dev / "serial", sys_dev / "device" / "serial", sys_dev / "vpd_pg80"):
                    if s_file.exists():
                        try:
                            val = s_file.read_text(encoding="utf-8", errors="replace").strip()
                            if val:
                                serial = val
                                break
                        except Exception:
                            pass
                for m_file in (sys_dev / "model", sys_dev / "device" / "model"):
                    if m_file.exists():
                        try:
                            val = m_file.read_text(encoding="utf-8", errors="replace").strip()
                            if val:
                                model = val
                                break
                        except Exception:
                            pass

            # 2. smartctl fallback
            if not serial or not model:
                try:
                    smart_proc = subprocess.run(
                        ["smartctl", "-i", f"/dev/{dev_name}"],
                        capture_output=True,
                        text=True,
                        timeout=4
                    )
                    if smart_proc.returncode == 0:
                        for line in smart_proc.stdout.splitlines():
                            if "Device Model:" in line or "Model Number:" in line:
                                model = line.split(":", 1)[1].strip()
                            elif "Serial Number:" in line:
                                serial = line.split(":", 1)[1].strip()
                except Exception:
                    pass

            if not serial:
                continue

            # Deduplicate against drives already accounted for on HBA backplanes
            if any(h_s in serial or serial in h_s for h_s in hba_serials):
                continue

            # Drive type and compartment classification
            if "nvme" in dev_name:
                s_type = SlotType.M2_NVME
                label = f"M.2 Slot {m2_idx}"
                c_id = "boot"
                c_name = "Motherboard Boot (M.2 NVMe)"
                is_int = True
                m2_idx += 1
            elif "DOM" in model.upper() or "SATADOM" in model.upper():
                s_type = SlotType.SATADOM
                label = f"SATADOM {satadom_idx}"
                c_id = "boot"
                c_name = "Motherboard Boot (SATADOM)"
                is_int = True
                satadom_idx += 1
            else:
                # Direct Motherboard SATA (e.g. Neo rear boot SSDs: sdn and sdr)
                s_type = SlotType.HOTSWAP_BAY
                label = f"Rear Boot-{rear_boot_idx} (SATA)"
                c_id = "rear"
                c_name = "Rear Boot Sleds (Motherboard SATA)"
                is_int = False
                rear_boot_idx += 1

            discovered.append(
                DiscoveredHardwareSlot(
                    serial=serial,
                    model=model,
                    controller_index=99,
                    controller_tool="onboard",
                    enclosure_id="onboard",
                    slot_raw=len(discovered),
                    slot_normalized=len(discovered),
                    bay_label=label,
                    compartment_id=c_id,
                    compartment_name=c_name,
                    is_internal=is_int,
                    slot_type=s_type,
                    source="onboard_direct",
                    device_name=dev_name,
                )
            )

        return discovered

    @classmethod
    def auto_detect_chassis(
        cls,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry]
    ) -> Tuple[Optional[ChassisConfig], str]:
        """
        Determines the optimal server chassis layout from discovered controllers,
        enclosures, and disks. Used on first setup or when reset to defaults.
        """
        scan_res = cls.scan_lsi_controllers()
        lsi_slots = scan_res[0]
        hba_serials = scan_res[1]
        onboard_slots = cls.scan_motherboard_direct_drives(hba_serials)

        if not lsi_slots and not onboard_slots:
            return None, "No hardware storage controllers or drives detected."

        enc2_count = sum(1 for s in lsi_slots if s.enclosure_id == "2")
        enc3_count = sum(1 for s in lsi_slots if s.enclosure_id == "3")
        enc1_count = sum(1 for s in lsi_slots if s.enclosure_id == "1")

        # 1. Supermicro SC847 36-Bay (24 Front + 12 Rear)
        if enc3_count > 0 or enc2_count > 12:
            new_cfg = ChassisPresets.supermicro_36bay_4u()
            cls.populate_chassis_with_hardware(new_cfg, lsi_slots, onboard_slots, disks)
            return new_cfg, "Detected Supermicro 36-Bay 4U Chassis (SC847: 24 Front + 12 Rear)."

        # 2. Supermicro CSE829 / SC829 12+4+2 (12 Front + 4 Mid-Chassis Internal + 2 Rear Boot)
        elif enc1_count > 0 or (enc2_count <= 12 and len(onboard_slots) >= 2):
            new_cfg = ChassisPresets.supermicro_12_4_2()
            cls.populate_chassis_with_hardware(new_cfg, lsi_slots, onboard_slots, disks)
            return new_cfg, "Detected Supermicro 12+4+2 Chassis (12 Front + 4 Internal + 2 Rear Boot)."

        # 3. Standard Fallback Presets
        total_drives = len(lsi_slots) + len(onboard_slots)
        if total_drives <= 8:
            new_cfg = ChassisPresets.standard_8bay_2u()
        elif total_drives <= 16:
            new_cfg = ChassisPresets.standard_16bay_3u()
        else:
            new_cfg = ChassisPresets.standard_24bay_4u()

        cls.populate_chassis_with_hardware(new_cfg, lsi_slots, onboard_slots, disks)
        return new_cfg, f"Auto-configured standard layout for {total_drives} drives."

    @classmethod
    def populate_chassis_with_hardware(
        cls,
        chassis: ChassisConfig,
        lsi_slots: List[DiscoveredHardwareSlot],
        onboard_slots: List[DiscoveredHardwareSlot],
        disks: List[DiskTelemetry]
    ) -> int:
        """
        Populates an existing chassis layout with live hardware, binding strictly
        by 1:1 normalized slot index. Prevents drive duplication and clears empty bays.
        """
        disk_map = {d.serial.strip().upper(): d for d in disks if d.serial}
        mapped_count = 0

        # Group hardware slots strictly by enclosure
        front_by_slot = {s.slot_normalized: s for s in lsi_slots if s.enclosure_id == "2"}
        top_by_slot = {s.slot_normalized: s for s in lsi_slots if s.enclosure_id == "1"}
        rear_by_slot = {s.slot_normalized: s for s in lsi_slots if s.enclosure_id == "3"}

        for comp in chassis.compartments:
            # Determine if this compartment's slot names are 0-indexed or 1-indexed
            all_nums = []
            for s in comp.slots:
                m = re.search(r'\d+', s.slot_id)
                if m:
                    all_nums.append(int(m.group(0)))
            is_zero_indexed = (min(all_nums) == 0) if all_nums else True

            # -------------------------------------------------------------
            # 1. FRONT COMPARTMENT (Enc: 2)
            # -------------------------------------------------------------
            if comp.id == "front":
                for slot_pos, slot in enumerate(comp.slots):
                    m = re.search(r'\d+', slot.slot_id)
                    slot_target_idx = (int(m.group(0)) if is_zero_indexed else int(m.group(0)) - 1) if m else slot_pos

                    target_hw = front_by_slot.get(slot_target_idx)
                    if target_hw:
                        cls._assign_slot(slot, target_hw, disk_map)
                        mapped_count += 1
                    else:
                        cls._clear_slot(slot)

            # -------------------------------------------------------------
            # 2. MID-CHASSIS INTERNAL COMPARTMENT (Enc: 1)
            # -------------------------------------------------------------
            elif comp.id == "top":
                for slot_pos, slot in enumerate(comp.slots):
                    m = re.search(r'\d+', slot.slot_id)
                    slot_target_idx = (int(m.group(0)) if is_zero_indexed else int(m.group(0)) - 1) if m else slot_pos

                    target_hw = top_by_slot.get(slot_target_idx)
                    if target_hw:
                        cls._assign_slot(slot, target_hw, disk_map)
                        mapped_count += 1
                    else:
                        cls._clear_slot(slot)

            # -------------------------------------------------------------
            # 3. REAR HOT-SWAP COMPARTMENT (Enc: 3 or Onboard SATA)
            # -------------------------------------------------------------
            elif comp.id == "rear":
                if rear_by_slot:
                    # Enclosure 3 SAS/SATA backplane (e.g. SC847 rear 12 bays)
                    for slot_pos, slot in enumerate(comp.slots):
                        m = re.search(r'\d+', slot.slot_id)
                        slot_target_idx = (int(m.group(0)) if is_zero_indexed else int(m.group(0)) - 1) if m else slot_pos

                        target_hw = rear_by_slot.get(slot_target_idx)
                        if target_hw:
                            cls._assign_slot(slot, target_hw, disk_map)
                            mapped_count += 1
                        else:
                            cls._clear_slot(slot)
                else:
                    # Onboard SATA rear boot kit (e.g. Neo CSE829 rear 2 SSDs)
                    onboard_rear = [ob for ob in onboard_slots if ob.compartment_id == "rear"]
                    for idx, slot in enumerate(comp.slots):
                        if idx < len(onboard_rear):
                            cls._assign_slot(slot, onboard_rear[idx], disk_map)
                            mapped_count += 1
                        else:
                            cls._clear_slot(slot)

            # -------------------------------------------------------------
            # 4. INTERNAL BOOT COMPARTMENT (SATADOM / M.2 NVMe)
            # -------------------------------------------------------------
            elif comp.id in ("boot", "dom"):
                onboard_boot = [ob for ob in onboard_slots if ob.compartment_id == "boot"]
                for idx, slot in enumerate(comp.slots):
                    if idx < len(onboard_boot):
                        cls._assign_slot(slot, onboard_boot[idx], disk_map)
                        mapped_count += 1
                    else:
                        cls._clear_slot(slot)

        return mapped_count

    @staticmethod
    def _assign_slot(slot: BaySlot, hw: DiscoveredHardwareSlot, disk_map: Dict[str, DiskTelemetry]):
        """Injects hardware telemetry into an occupied BaySlot."""
        slot.serial = hw.serial.strip()
        slot.model = hw.model.strip()
        slot.address = f"Enc:{hw.enclosure_id} Slot:{hw.slot_raw}"
        slot.slot_type = hw.slot_type

        clean_sn = hw.serial.strip().upper()
        matched_d = disk_map.get(clean_sn)
        if matched_d:
            slot.device_path = matched_d.device_path
            slot.capacity = matched_d.capacity_human
            slot.pool = matched_d.pool
            slot.temp = matched_d.temperature_c if matched_d.temperature_c > 0 else None
            slot.led_color = "amber" if matched_d.reallocated_sectors > 0 or matched_d.temperature_c >= 45 else "green"
        else:
            slot.device_path = ""
            slot.capacity = ""
            slot.pool = ""
            slot.temp = None
            slot.led_color = "grey"

    @staticmethod
    def _clear_slot(slot: BaySlot):
        """Resets an unpopulated slot to a clean available state."""
        slot.serial = ""
        slot.model = ""
        slot.device_path = ""
        slot.capacity = ""
        slot.pool = ""
        slot.temp = None
        slot.address = ""
        slot.led_color = "grey"
