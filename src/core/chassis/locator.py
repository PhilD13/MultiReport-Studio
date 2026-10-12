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
    """Represents a physical backplane slot mapped directly from hardware controllers."""
    serial: str
    model: str
    sas_address: str = ""
    controller_index: int = 0
    enclosure_id: str = ""       # e.g., "1", "2", "3", "onboard"
    slot_raw: int = 0            # Controller reported slot
    slot_normalized: int = 0     # 0-indexed slot within its compartment
    bay_label: str = ""          # e.g., "Slot 00", "Inside 01", "Rear Boot-L"
    compartment_id: str = "front"
    compartment_name: str = "Front Hot-Swap Bays"
    is_internal: bool = False
    slot_type: SlotType = SlotType.HOTSWAP_BAY
    source: str = "lsi"


class ChassisLocator:
    """Scans LSI SAS controllers and motherboard ports with enclosure-aware routing."""

    SEARCH_PATHS = [
        "/usr/sbin",
        "/usr/local/sbin",
        "/usr/bin",
        "/usr/local/bin",
        "/host/sbin",
        "/host/local_sbin",
    ]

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

        tools = [p for p in (cls.find_tool("sas3ircu"), cls.find_tool("sas2ircu")) if p]
        if not tools:
            return discovered, hba_serials

        seen_keys: Set[str] = set()

        for tool_bin in tools:
            tool_name = Path(tool_bin).name
            try:
                list_proc = subprocess.run([tool_bin, "list"], capture_output=True, text=True, timeout=10)
                if list_proc.returncode != 0:
                    continue

                indexes = re.findall(r'^\s*(\d+)\s+', list_proc.stdout, re.MULTILINE)

                for idx in indexes:
                    disp_proc = subprocess.run([tool_bin, idx, "display"], capture_output=True, text=True, timeout=15)
                    if disp_proc.returncode != 0 or "Serial" not in disp_proc.stdout:
                        continue

                    stdout_text = disp_proc.stdout
                    is_large_backplane = any(int(s) > 11 for s in re.findall(r'Slot\s*#\s*:\s*(\d+)', stdout_text))
                    ctrl_num = int(idx)

                    blocks = re.split(r'(Device is a Hard disk|Enclosure information)', stdout_text)

                    for i in range(1, len(blocks), 2):
                        block_content = blocks[i + 1] if (i + 1) < len(blocks) else ""

                        enc_m = re.search(r'Enclosure\s*#\s*:\s*(\d+)', block_content)
                        slot_m = re.search(r'Slot\s*#\s*:\s*(\d+)', block_content)
                        model_m = re.search(r'Model Number\s*:\s*(.*)', block_content)
                        serial_m = re.search(r'Serial (?:No|Number)\s*:\s*(.*)', block_content)
                        sas_addr_m = re.search(r'SAS Address\s*:\s*([0-9a-fA-F-]+)', block_content)

                        if enc_m and slot_m and model_m and serial_m:
                            enc = enc_m.group(1).strip()
                            raw_slot = int(slot_m.group(1).strip())
                            model = model_m.group(1).strip()
                            serial = serial_m.group(1).strip()
                            sas_addr = sas_addr_m.group(1).strip() if sas_addr_m else ""

                            if not serial or serial == "N/A" or "SAS2X" in model or "SAS3x" in model:
                                continue

                            # Deduplicate dual-path SAS links
                            unique_key = f"{ctrl_num}_{enc}_{raw_slot}_{serial}"
                            if unique_key in seen_keys:
                                continue
                            seen_keys.add(unique_key)
                            hba_serials.add(serial)

                            # Enclosure-Aware Routing
                            if enc == "2":
                                # Enclosure 2: Front Backplane
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    sas_address=sas_addr,
                                    controller_index=ctrl_num,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    slot_normalized=raw_slot,
                                    bay_label=f"Slot {raw_slot:02d}",
                                    compartment_id="front",
                                    compartment_name="Front Hot-Swap (12 Bays)" if not is_large_backplane else "Front Hot-Swap (24 Bays)",
                                    is_internal=False,
                                    slot_type=SlotType.HOTSWAP_BAY,
                                    source=tool_name,
                                )
                            elif enc == "1":
                                # Enclosure 1: Inside Mid/Top 4-Bay Sleds (Raw slots 4, 5, 6, 7 -> 0, 1, 2, 3)
                                internal_idx = (raw_slot - 4) if raw_slot >= 4 else raw_slot
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    sas_address=sas_addr,
                                    controller_index=ctrl_num,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    slot_normalized=internal_idx,
                                    bay_label=f"Inside {internal_idx:02d}",
                                    compartment_id="internal",
                                    compartment_name="Inside Top Sleds (4 Bays)",
                                    is_internal=True,
                                    slot_type=SlotType.INTERNAL_SLED,
                                    source=tool_name,
                                )
                            elif enc == "3":
                                # Enclosure 3: Rear Backplane (e.g. SC847 12-Bay Rear)
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    sas_address=sas_addr,
                                    controller_index=ctrl_num,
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
                                    sas_address=sas_addr,
                                    controller_index=ctrl_num,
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

            except Exception as e:
                logger.error(f"Error querying {tool_bin}: {e}")

        return discovered, hba_serials

    @classmethod
    def scan_motherboard_direct_drives(
        cls,
        hba_serials: Set[str],
        disks: List[DiskTelemetry]
    ) -> List[DiscoveredHardwareSlot]:
        """Scans strictly for non-HBA motherboard SATA/NVMe connections (ignores all HBA disks)."""
        discovered: List[DiscoveredHardwareSlot] = []
        block_dir = Path("/sys/block")
        if not block_dir.exists():
            return discovered

        satadom_idx = 1
        m2_idx = 1
        rear_boot_idx = 1

        # Quick map from disk name (e.g. 'sdn') to DiskTelemetry
        telemetry_by_dev = {Path(d.device_path).name: d for d in disks if d.device_path}

        for dev_entry in sorted(block_dir.iterdir()):
            dev_name = dev_entry.name
            if not (dev_name.startswith("sd") or dev_name.startswith("nvme")):
                continue
            if re.match(r'^(loop|dm-|md|sr|zram)', dev_name):
                continue
            if re.search(r'p\d+$', dev_name) or (dev_name.startswith("sd") and re.search(r'\d+$', dev_name)):
                continue

            # 1. HARDWARE BUS VERIFICATION
            # Inspect sysfs physical controller path
            dev_sysfs = (dev_entry / "device").resolve() if (dev_entry / "device").exists() else dev_entry.resolve()
            dev_path_str = str(dev_sysfs).lower()

            has_sas_address = (dev_entry / "device" / "sas_address").exists()
            is_hba = (
                has_sas_address
                or "mpt" in dev_path_str
                or "megaraid" in dev_path_str
                or "sas" in dev_path_str
                or ("scsi_host" in dev_path_str and "ata" not in dev_path_str)
            )

            is_nvme = "nvme" in dev_name

            # Skip all drives on SAS HBAs (they are handled by LSI backplane scanner)
            if is_hba and not is_nvme:
                continue

            # 2. Extract telemetry / serial
            d_obj = telemetry_by_dev.get(dev_name)
            serial = d_obj.serial if d_obj and d_obj.serial else ""
            model = d_obj.model if d_obj and d_obj.model else ""

            if not serial or not model:
                try:
                    p_lsblk = subprocess.run(
                        ["lsblk", "-d", "-n", "-J", "-o", "NAME,MODEL,SERIAL", f"/dev/{dev_name}"],
                        capture_output=True,
                        text=True,
                        timeout=3
                    )
                    if p_lsblk.returncode == 0:
                        import json
                        data = json.loads(p_lsblk.stdout)
                        devs = data.get("blockdevices", [])
                        if devs:
                            if not model:
                                model = devs[0].get("model", "").strip()
                            if not serial:
                                serial = devs[0].get("serial", "").strip()
                except Exception:
                    pass

            if not serial:
                continue

            clean_ser = re.sub(r'[^A-Za-z0-9]', '', serial).upper()
            if any(clean_ser and clean_ser in re.sub(r'[^A-Za-z0-9]', '', h_s).upper() for h_s in hba_serials if h_s):
                continue

            # 3. Classify slot type
            if is_nvme:
                s_type = SlotType.M2_NVME
                label = f"M.2 Slot {m2_idx}"
                c_id = "boot"
                c_name = "Motherboard NVMe"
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
                # Direct-attached motherboard SATA SSDs (e.g. Supermicro rear 2.5" boot caddies)
                s_type = SlotType.HOTSWAP_BAY
                label = f"Rear Boot-{('L' if rear_boot_idx == 1 else 'R')} (SATA)"
                c_id = "rear"
                c_name = "Rear Boot Sleds (Motherboard SATA)"
                is_int = False
                rear_boot_idx += 1

            slot_idx = len(discovered)
            discovered.append(
                DiscoveredHardwareSlot(
                    serial=serial,
                    model=model,
                    enclosure_id="onboard",
                    slot_raw=slot_idx,
                    slot_normalized=slot_idx,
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
    def build_disk_lookup(cls, disks: List[DiskTelemetry]) -> Dict[str, DiskTelemetry]:
        """Builds a multi-key lookup table covering ATA Serials, SAS WWNs, and block paths."""
        lookup: Dict[str, DiskTelemetry] = {}
        for d in disks:
            if not d.serial and not d.device_path:
                continue

            if d.serial:
                clean_s = re.sub(r'[^A-Za-z0-9]', '', d.serial).upper()
                lookup[clean_s] = d
                lookup[d.serial.strip().upper()] = d

            if d.device_path:
                dev_name = Path(d.device_path).name
                lookup[dev_name] = d
                lookup[d.device_path] = d

                # Read sysfs SAS Address if present
                sys_sas = Path(f"/sys/block/{dev_name}/device/sas_address")
                if sys_sas.exists():
                    try:
                        clean_sas = re.sub(r'[^A-Za-z0-9]', '', sys_sas.read_text().strip()).upper()
                        if clean_sas:
                            lookup[clean_sas] = d
                    except Exception:
                        pass

                # Read udev SCSI / WWN attributes
                try:
                    p_udev = subprocess.run(
                        ["udevadm", "info", "--query=property", "--name", d.device_path],
                        capture_output=True,
                        text=True,
                        timeout=2,
                    )
                    if p_udev.returncode == 0:
                        for line in p_udev.stdout.splitlines():
                            if "=" in line:
                                k, v = line.split("=", 1)
                                if k in ("ID_SCSI_SERIAL", "ID_SERIAL_SHORT", "ID_SERIAL", "ID_WWN"):
                                    v_clean = re.sub(r'[^A-Za-z0-9]', '', v).upper()
                                    if v_clean:
                                        lookup[v_clean] = d
                except Exception:
                    pass

        return lookup

    @classmethod
    def auto_detect_chassis(
        cls,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry],
        lsi_slots: Optional[List[DiscoveredHardwareSlot]] = None,
        onboard_slots: Optional[List[DiscoveredHardwareSlot]] = None,
    ) -> Tuple[Optional[ChassisConfig], str]:
        """Classifies hardware backplanes and returns the matching Supermicro layout."""
        if lsi_slots is None or onboard_slots is None:
            lsi_slots, hba_serials = cls.scan_lsi_controllers()
            onboard_slots = cls.scan_motherboard_direct_drives(hba_serials, disks)

        if not lsi_slots and not onboard_slots:
            return None, "No hardware controllers detected."

        enc2_slots = [s for s in lsi_slots if s.enclosure_id == "2"]
        enc1_slots = [s for s in lsi_slots if s.enclosure_id == "1"]
        enc3_slots = [s for s in lsi_slots if s.enclosure_id == "3"]

        max_enc2_slot = max((s.slot_raw for s in enc2_slots), default=-1)

        # Classification rule:
        # Supermicro SC847 36-Bay 4U: Has Enclosure 3 (Rear 12-bay) OR front slots exceed 11
        if len(enc3_slots) > 0 or max_enc2_slot > 11:
            new_cfg = ChassisPresets.supermicro_36bay_4u()
            count = cls.populate_chassis_with_hardware(new_cfg, lsi_slots, onboard_slots, disks)
            return new_cfg, f"Detected Supermicro 36-Bay 4U Chassis (SC847). Auto-mapped {count} physical bays!"

        # Supermicro 12+4+2: Has Enclosure 1 (Internal 4 Sleds) and front slots <= 11
        elif len(enc1_slots) > 0:
            new_cfg = ChassisPresets.supermicro_12_4_2()
            count = cls.populate_chassis_with_hardware(new_cfg, lsi_slots, onboard_slots, disks)
            return new_cfg, f"Detected Supermicro 12+4+2 Chassis. Auto-mapped {count} physical bays!"

        # Fallback based on total drives
        total_drives = len(lsi_slots) + len(onboard_slots)
        preset_func = ChassisPresets.supermicro_36bay_4u if total_drives > 18 else ChassisPresets.supermicro_12_4_2
        new_cfg = preset_func()
        count = cls.populate_chassis_with_hardware(new_cfg, lsi_slots, onboard_slots, disks)
        return new_cfg, f"Auto-configured layout. Mapped {count} physical bays!"

    @classmethod
    def populate_chassis_with_hardware(
        cls,
        chassis: ChassisConfig,
        lsi_slots: List[DiscoveredHardwareSlot],
        onboard_slots: List[DiscoveredHardwareSlot],
        disks: List[DiskTelemetry]
    ) -> int:
        """Maps discovered physical slots into the chassis compartments using relative indexes."""
        disk_lookup = cls.build_disk_lookup(disks)
        mapped_count = 0

        front_by_slot = {s.slot_normalized: s for s in lsi_slots if s.enclosure_id == "2"}
        top_by_slot = {s.slot_normalized: s for s in lsi_slots if s.enclosure_id == "1"}
        rear_by_slot = {s.slot_normalized: s for s in lsi_slots if s.enclosure_id == "3"}

        for comp in chassis.compartments:
            comp_id = comp.id.lower()
            comp_name = comp.name.lower()

            # 1. Front Backplane
            if comp_id == "front" or "front" in comp_name:
                for idx, slot in enumerate(comp.slots):
                    hw = front_by_slot.get(idx)
                    if hw:
                        cls._assign_slot(slot, hw, disk_lookup)
                        mapped_count += 1

            # 2. Inside Top/Mid Sleds
            elif comp_id in ("internal", "top", "mid", "sleds") or any(k in comp_name for k in ("inside", "top", "internal", "mid", "sled")):
                for idx, slot in enumerate(comp.slots):
                    hw = top_by_slot.get(idx)
                    if hw:
                        cls._assign_slot(slot, hw, disk_lookup)
                        mapped_count += 1

            # 3. Rear Compartment (Enclosure 3 HBA or Motherboard SATA Boot)
            elif comp_id in ("rear", "boot") or "rear" in comp_name:
                if rear_by_slot:
                    # Enclosure 3 (SC847 Rear 12-Bay Backplane)
                    for idx, slot in enumerate(comp.slots):
                        hw = rear_by_slot.get(idx)
                        if hw:
                            cls._assign_slot(slot, hw, disk_lookup)
                            mapped_count += 1
                else:
                    # Motherboard SATA Boot Drives (Neo 2.5" caddies)
                    for idx, ob in enumerate(onboard_slots):
                        if idx < len(comp.slots):
                            cls._assign_slot(comp.slots[idx], ob, disk_lookup)
                            mapped_count += 1

            # 4. Dedicated Boot / NVMe Compartment
            elif comp_id == "boot" or "boot" in comp_name:
                for idx, ob in enumerate(onboard_slots):
                    if idx < len(comp.slots):
                        cls._assign_slot(comp.slots[idx], ob, disk_lookup)
                        mapped_count += 1

        return mapped_count

    @classmethod
    def _assign_slot(
        cls,
        slot: BaySlot,
        hw: DiscoveredHardwareSlot,
        disk_lookup: Dict[str, DiskTelemetry]
    ):
        slot.serial = hw.serial
        slot.model = hw.model
        slot.address = f"Enc:{hw.enclosure_id} Slot:{hw.slot_raw}"

        # Clean search keys
        clean_ser = re.sub(r'[^A-Za-z0-9]', '', hw.serial).upper() if hw.serial else ""
        clean_sas = re.sub(r'[^A-Za-z0-9]', '', hw.sas_address).upper() if hw.sas_address else ""

        matched_d = (
            disk_lookup.get(clean_ser)
            or disk_lookup.get(hw.serial.strip().upper())
            or (disk_lookup.get(clean_sas) if clean_sas else None)
        )

        # Substring fallback for padded vendor serial strings
        if not matched_d and clean_ser:
            for k, d in disk_lookup.items():
                if len(k) >= 6 and (clean_ser in k or k in clean_ser):
                    matched_d = d
                    break

        if matched_d:
            slot.device_path = matched_d.device_path
            slot.capacity = matched_d.capacity_human
            slot.pool = matched_d.pool
            slot.temp = matched_d.temperature_c if matched_d.temperature_c > 0 else None
