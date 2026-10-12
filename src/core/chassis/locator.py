import os
import re
import sys
import shutil
import subprocess
import logging
from pathlib import Path
from typing import List, Dict, Tuple, Optional, Set
from dataclasses import dataclass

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
    serial: str
    model: str
    controller_index: int = 0
    enclosure_id: str = ""
    slot_raw: int = 0
    slot_normalized: int = 0
    bay_label: str = ""
    compartment_id: str = "front"
    compartment_name: str = "Front Hot-Swap Bays"
    is_internal: bool = False
    slot_type: SlotType = SlotType.HOTSWAP_BAY
    source: str = "lsi"


class ChassisLocator:
    """Universal HBA & Backplane Scanner matching enterprise map_disks.py logic."""

    SEARCH_PATHS = [
        "/usr/sbin",
        "/usr/local/sbin",
        "/usr/bin",
        "/usr/local/bin",
        "/host/sbin",
        "/host/local_sbin",
    ]

    @classmethod
    def scan_sysfs_scsi_fallback(cls) -> List[DiscoveredHardwareSlot]:
        """SysFS SCSI fallback wrapper pointing to motherboard direct scans."""
        return cls.scan_motherboard_direct_drives(set())

    @classmethod
    def find_tool(cls, tool_name: str) -> Optional[str]:
        cmd = shutil.which(tool_name)
        if cmd and os.access(cmd, os.X_OK):
            return cmd
        for base in cls.SEARCH_PATHS:
            candidate = Path(base) / tool_name
            if candidate.exists() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None

    @classmethod
    def scan_lsi_controllers(cls) -> Tuple[List[DiscoveredHardwareSlot], Set[str]]:
        discovered: List[DiscoveredHardwareSlot] = []
        hba_serials: Set[str] = set()

        # Prioritize sas2ircu then sas3ircu (checking both)
        tools = []
        for t in ("sas2ircu", "sas3ircu", "storcli"):
            path = cls.find_tool(t)
            if path:
                tools.append(path)

        if not tools:
            return discovered, hba_serials

        seen_keys: Set[str] = set()

        for tool_bin in tools:
            tool_name = Path(tool_bin).name
            for ctrl_idx in range(4):  # Check controller indexes 0, 1, 2, 3
                try:
                    disp_proc = subprocess.run(
                        [tool_bin, str(ctrl_idx), "display"],
                        capture_output=True, text=True, timeout=15
                    )
                    if disp_proc.returncode != 0 or "Serial" not in disp_proc.stdout:
                        continue

                    stdout_text = disp_proc.stdout
                    is_large_backplane = any(int(s) > 11 for s in re.findall(r'Slot\s*#\s*:\s*(\d+)', stdout_text))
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

                            if not serial or serial == "N/A" or "SAS2X" in model or "SAS3x" in model:
                                continue

                            unique_key = f"{ctrl_idx}_{enc}_{raw_slot}_{serial}"
                            if unique_key in seen_keys:
                                continue
                            seen_keys.add(unique_key)
                            hba_serials.add(serial)

                            # Enclosure-Aware Routing matching map_disks.py
                            if enc == "2":
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    controller_index=ctrl_idx,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    slot_normalized=raw_slot,
                                    bay_label=f"Slot {raw_slot:02d}",
                                    compartment_id="front",
                                    compartment_name="Front Hot-Swap Bays",
                                    is_internal=False,
                                    slot_type=SlotType.HOTSWAP_BAY,
                                    source=tool_name,
                                )
                            elif enc == "1":
                                internal_idx = (raw_slot - 4) if raw_slot >= 4 else raw_slot
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    controller_index=ctrl_idx,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    slot_normalized=internal_idx,
                                    bay_label=f"Inside {internal_idx:02d}",
                                    compartment_id="top",
                                    compartment_name="Inside Top Sleds (4 Bays)",
                                    is_internal=True,
                                    slot_type=SlotType.INTERNAL_SLED,
                                    source=tool_name,
                                )
                            elif enc == "3":
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    controller_index=ctrl_idx,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    slot_normalized=raw_slot,
                                    bay_label=f"Rear {raw_slot:02d}",
                                    compartment_id="rear",
                                    compartment_name="Rear Hot-Swap (12 Bays)",
                                    is_internal=False,
                                    slot_type=SlotType.HOTSWAP_BAY,
                                    source=tool_name,
                                )
                            else:
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    controller_index=ctrl_idx,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    slot_normalized=raw_slot,
                                    bay_label=f"Slot {raw_slot:02d}",
                                    compartment_id=f"enc_{enc}",
                                    compartment_name=f"Enclosure {enc}",
                                    is_internal=False,
                                    slot_type=SlotType.HOTSWAP_BAY,
                                    source=tool_name,
                                )

                            discovered.append(slot_obj)
                except Exception:
                    pass

        return discovered, hba_serials

    @classmethod
    def scan_motherboard_direct_drives(cls, hba_serials: Set[str]) -> List[DiscoveredHardwareSlot]:
        discovered = []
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
            if sys_dev.exists():
                for s_file in (sys_dev / "serial", sys_dev / "device" / "serial"):
                    if s_file.exists():
                        try:
                            val = s_file.read_text(encoding="utf-8", errors="replace").strip()
                            if val: serial = val; break
                        except Exception:
                            pass
                for m_file in (sys_dev / "model", sys_dev / "device" / "model"):
                    if m_file.exists():
                        try:
                            val = m_file.read_text(encoding="utf-8", errors="replace").strip()
                            if val: model = val; break
                        except Exception:
                            pass

            if not serial:
                try:
                    p_lsblk = subprocess.run(["lsblk", "-d", "-n", "-o", "MODEL,SERIAL", f"/dev/{dev_name}"], capture_output=True, text=True, timeout=3)
                    if p_lsblk.returncode == 0 and p_lsblk.stdout.strip():
                        parts = p_lsblk.stdout.strip().split(None, 1)
                        if len(parts) >= 2:
                            if not model: model = parts[0].strip()
                            if not serial: serial = parts[1].strip()
                except Exception:
                    pass

            if not serial or any(h_s in serial or serial in h_s for h_s in hba_serials):
                continue

            if "nvme" in dev_name:
                s_type, label, c_id, c_name, is_int = SlotType.M2_NVME, f"M.2 Slot {m2_idx}", "boot", "Motherboard NVMe", True
                m2_idx += 1
            elif "DOM" in model.upper() or "SATADOM" in model.upper():
                s_type, label, c_id, c_name, is_int = SlotType.SATADOM, f"SATADOM {satadom_idx}", "boot", "Motherboard Boot (SATADOM)", True
                satadom_idx += 1
            else:
                s_type, label, c_id, c_name, is_int = SlotType.HOTSWAP_BAY, f"Rear Boot-{rear_boot_idx} (SATA)", "rear", "Rear Boot Sleds (Motherboard SATA)", False
                rear_boot_idx += 1

            discovered.append(
                DiscoveredHardwareSlot(
                    serial=serial,
                    model=model,
                    enclosure_id="onboard",
                    slot_raw=len(discovered),
                    slot_normalized=len(discovered),
                    bay_label=label,
                    compartment_id=c_id,
                    compartment_name=c_name,
                    is_internal=is_int,
                    slot_type=s_type,
                    source="onboard_direct",
                )
            )

        return discovered

    @classmethod
    def auto_detect_chassis(
        cls,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry]
    ) -> Tuple[Optional[ChassisConfig], str]:
        lsi_slots, hba_serials = cls.scan_lsi_controllers()
        onboard_slots = cls.scan_motherboard_direct_drives(hba_serials)

        if not lsi_slots and not onboard_slots:
            return None, "No hardware controllers detected."

        enc2_count = sum(1 for s in lsi_slots if s.enclosure_id == "2")
        enc3_count = sum(1 for s in lsi_slots if s.enclosure_id == "3")

        if enc3_count >= 12 or len(lsi_slots) >= 30:
            new_cfg = ChassisPresets.supermicro_36bay_4u()
            cls.populate_chassis_with_hardware(new_cfg, lsi_slots, onboard_slots, disks)
            return new_cfg, "Detected Supermicro 36-Bay 4U Chassis (24 Front + 12 Rear)."
        elif enc2_count == 12:
            new_cfg = ChassisPresets.supermicro_12_4_2()
            cls.populate_chassis_with_hardware(new_cfg, lsi_slots, onboard_slots, disks)
            return new_cfg, "Detected Supermicro 12+4+2 Chassis."

        count = len(lsi_slots) + len(onboard_slots)
        preset_name = "supermicro_12_4_2" if count <= 18 else "supermicro_36bay_4u"
        new_cfg = getattr(ChassisPresets, preset_name)()
        cls.populate_chassis_with_hardware(new_cfg, lsi_slots, onboard_slots, disks)
        return new_cfg, f"Auto-configured layout with {count} hardware bays."

    @classmethod
    def populate_chassis_with_hardware(
        cls,
        chassis: ChassisConfig,
        lsi_slots: List[DiscoveredHardwareSlot],
        onboard_slots: List[DiscoveredHardwareSlot],
        disks: List[DiskTelemetry]
    ) -> int:
        disk_map = {d.serial.strip().upper(): d for d in disks if d.serial}
        mapped_count = 0

        front_by_slot = {s.slot_normalized: s for s in lsi_slots if s.enclosure_id == "2"}
        top_by_slot = {s.slot_normalized: s for s in lsi_slots if s.enclosure_id == "1"}
        rear_by_slot = {s.slot_normalized: s for s in lsi_slots if s.enclosure_id == "3"}

        for comp in chassis.compartments:
            if comp.id == "front":
                for slot in comp.slots:
                    m = re.search(r'\d+', slot.slot_id)
                    if m:
                        slot_num = int(m.group(0))
                        if slot_num in front_by_slot:
                            cls._assign_slot(slot, front_by_slot[slot_num], disk_map)
                            mapped_count += 1
            elif comp.id == "top":
                for slot in comp.slots:
                    m = re.search(r'\d+', slot.slot_id)
                    if m:
                        slot_num = int(m.group(0))
                        if slot_num in top_by_slot:
                            cls._assign_slot(slot, top_by_slot[slot_num], disk_map)
                            mapped_count += 1
            elif comp.id in ("rear", "boot"):
                if rear_by_slot:
                    for slot in comp.slots:
                        m = re.search(r'\d+', slot.slot_id)
                        if m:
                            slot_num = int(m.group(0))
                            if slot_num in rear_by_slot:
                                cls._assign_slot(slot, rear_by_slot[slot_num], disk_map)
                                mapped_count += 1
                else:
                    for idx, ob in enumerate(onboard_slots):
                        if idx < len(comp.slots):
                            cls._assign_slot(comp.slots[idx], ob, disk_map)
                            mapped_count += 1

        return mapped_count

    @staticmethod
    def _assign_slot(slot: BaySlot, hw: DiscoveredHardwareSlot, disk_map: Dict[str, DiskTelemetry]):
        slot.serial = hw.serial
        slot.model = hw.model
        slot.address = f"Enc:{hw.enclosure_id} Slot:{hw.slot_raw}"
        matched_d = disk_map.get(hw.serial.strip().upper())
        if matched_d:
            slot.device_path = matched_d.device_path
            slot.capacity = matched_d.capacity_human
            slot.pool = matched_d.pool
            slot.temp = matched_d.temperature_c if matched_d.temperature_c > 0 else None
