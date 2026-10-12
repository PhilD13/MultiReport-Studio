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
    device_name: str = ""       # e.g., sda
    device_path: str = ""       # e.g., /dev/sda
    enclosure_id: str = ""      # e.g., "1", "2", "3", "onboard"
    slot_raw: int = 0           # Controller reported slot
    col: int = 1
    row: int = 1
    bay_label: str = ""         # e.g., "Bay 01", "Rear Bay 02", "SATADOM 1"
    compartment_id: str = "front"
    compartment_name: str = "Front Hot-Swap Bays"
    is_internal: bool = False
    slot_type: SlotType = SlotType.HOTSWAP_BAY
    source: str = "lsi"         # "lsi", "sysfs_scsi", "onboard"


class ChassisLocator:
    """
    Scans LSI HBAs (sas3ircu, sas2ircu, storcli) and SysFS SCSI topologies
    to map physical drive slots, enclosures, and motherboard boot devices.
    """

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
        """Locates tool in standard PATH or host mount points."""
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
        """
        Executes LSI SAS2/SAS3 utilities to scrape backplane enclosures and slot numbers.
        Returns: (discovered_slots, set_of_hba_serials)
        """
        discovered: List[DiscoveredHardwareSlot] = []
        hba_serials: Set[str] = set()

        tools = []
        for tool in ("sas3ircu", "sas2ircu"):
            p = cls.find_tool(tool)
            if p:
                tools.append(p)

        if not tools:
            logger.info("No sas3ircu/sas2ircu utilities located on system.")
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

                            # Multipath / dual-port deduplication
                            unique_key = f"{enc}_{raw_slot}_{serial}"
                            if unique_key in seen_keys:
                                continue
                            seen_keys.add(unique_key)
                            hba_serials.add(serial)

                            # Enclosure Geometry Logic
                            if enc == "2":
                                # Front Backplane: 6 rows on 24/36-bay; 3 rows on 12-bay (4 columns wide)
                                rows = 6 if is_large_backplane else 3
                                col = (raw_slot // rows) + 1
                                row = (raw_slot % rows) + 1
                                bay_num = raw_slot + 1
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    col=col,
                                    row=row,
                                    bay_label=f"Bay {bay_num:02d}",
                                    compartment_id="front",
                                    compartment_name="Front Hot-Swap Bays",
                                    is_internal=False,
                                    slot_type=SlotType.HOTSWAP_BAY,
                                    source=tool_name,
                                )
                            elif enc == "1":
                                # Internal Mid-Chassis 4-bay sleds
                                internal_slot = (raw_slot - 4 + 1) if raw_slot >= 4 else (raw_slot + 1)
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    col=internal_slot,
                                    row=1,
                                    bay_label=f"Inside Bay {internal_slot:02d}",
                                    compartment_id="top",
                                    compartment_name="Inside Top Sleds",
                                    is_internal=True,
                                    slot_type=SlotType.INTERNAL_SLED,
                                    source=tool_name,
                                )
                            elif enc == "3":
                                # Rear Backplane (12 bays or rear boot sleds)
                                rows = 3
                                col = (raw_slot // rows) + 1
                                row = (raw_slot % rows) + 1
                                bay_num = raw_slot + 1
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    col=col,
                                    row=row,
                                    bay_label=f"Rear Bay {bay_num:02d}",
                                    compartment_id="rear",
                                    compartment_name="Rear Hot-Swap Bays",
                                    is_internal=False,
                                    slot_type=SlotType.HOTSWAP_BAY,
                                    source=tool_name,
                                )
                            else:
                                bay_num = raw_slot + 1
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    enclosure_id=enc,
                                    slot_raw=raw_slot,
                                    col=1,
                                    row=bay_num,
                                    bay_label=f"Slot {bay_num:02d}",
                                    compartment_id=f"enc_{enc}",
                                    compartment_name=f"Enclosure {enc}",
                                    is_internal=False,
                                    slot_type=SlotType.HOTSWAP_BAY,
                                    source=tool_name,
                                )

                            discovered.append(slot_obj)

            except Exception as e:
                logger.error(f"Error querying LSI tool {tool_name}: {e}")

        return discovered, hba_serials

    @classmethod
    def scan_sysfs_scsi_fallback(cls) -> List[DiscoveredHardwareSlot]:
        """
        Tier 2 Fallback: Inspects SysFS Host:Bus:Target:Lun addresses.
        Target ID (T) on direct-wire breakout cables maps to physical backplane ports.
        """
        discovered = []
        block_dir = Path("/sys/class/block")
        if not block_dir.exists():
            return discovered

        for dev_path in sorted(block_dir.glob("sd*")):
            dev_name = dev_path.name
            if re.search(r'\d+$', dev_name):
                continue  # Skip partitions (e.g. sda1)

            # Look up SCSI H:C:T:L address
            scsi_dev_link = dev_path / "device" / "scsi_device"
            if scsi_dev_link.exists():
                try:
                    entries = list(scsi_dev_link.glob("*"))
                    if entries:
                        hctl = entries[0].name  # e.g. "8:0:4:0"
                        parts = hctl.split(":")
                        if len(parts) == 4:
                            target_id = int(parts[2])
                            slot_num = target_id + 1

                            # Query serial via smartctl
                            proc = subprocess.run(["smartctl", "-i", f"/dev/{dev_name}"], capture_output=True, text=True, timeout=5)
                            serial, model = "", ""
                            for line in proc.stdout.splitlines():
                                if "Serial Number:" in line:
                                    serial = line.split(":", 1)[1].strip()
                                elif "Device Model:" in line or "Model Number:" in line:
                                    model = line.split(":", 1)[1].strip()

                            if serial:
                                discovered.append(
                                    DiscoveredHardwareSlot(
                                        serial=serial,
                                        model=model,
                                        device_name=dev_name,
                                        device_path=f"/dev/{dev_name}",
                                        enclosure_id="scsi_target",
                                        slot_raw=target_id,
                                        col=1,
                                        row=slot_num,
                                        bay_label=f"Bay {slot_num:02d}",
                                        compartment_id="front",
                                        compartment_name="Front Hot-Swap Bays",
                                        is_internal=False,
                                        slot_type=SlotType.HOTSWAP_BAY,
                                        source="sysfs_scsi",
                                    )
                                )
                except Exception:
                    pass

        return discovered

    @classmethod
    def scan_motherboard_direct_drives(cls, hba_serials: Set[str]) -> List[DiscoveredHardwareSlot]:
        """
        Tier 3: Scans for non-HBA direct motherboard connections (SATADOM, M.2 NVMe).
        Uses world-readable SysFS first so it works without root/sudo on laptops.
        """
        discovered = []
        block_dir = Path("/sys/block")
        if not block_dir.exists():
            return discovered

        satadom_idx = 1
        m2_idx = 1

        for dev_entry in sorted(block_dir.iterdir()):
            dev_name = dev_entry.name
            if not (dev_name.startswith("sd") or dev_name.startswith("nvme")):
                continue
            if re.match(r'^(loop|dm-|md|sr|zram)', dev_name):
                continue
            # Skip partitions (e.g. sda1, nvme0n1p1)
            if re.search(r'p\d+$', dev_name) or (dev_name.startswith("sd") and re.search(r'\d+$', dev_name)):
                continue

            model = ""
            serial = ""

            # Method 1: Read SysFS directly (Works without root / sudo)
            sys_dev = dev_entry / "device"
            if sys_dev.exists():
                for s_file in (sys_dev / "serial", sys_dev / "device" / "serial"):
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

            # Method 2: lsblk query (Works without root)
            if not serial or not model:
                try:
                    p_lsblk = subprocess.run(
                        ["lsblk", "-d", "-n", "-o", "MODEL,SERIAL", f"/dev/{dev_name}"],
                        capture_output=True, text=True, timeout=3
                    )
                    if p_lsblk.returncode == 0 and p_lsblk.stdout.strip():
                        parts = p_lsblk.stdout.strip().split(None, 1)
                        if len(parts) >= 2:
                            if not model:
                                model = parts[0].strip()
                            if not serial:
                                serial = parts[1].strip()
                        elif len(parts) == 1:
                            if not model:
                                model = parts[0].strip()
                except Exception:
                    pass

            # Method 3: smartctl fallback (Used when running as root / in container)
            if not serial or not model:
                try:
                    proc = subprocess.run(
                        ["smartctl", "-i", f"/dev/{dev_name}"],
                        capture_output=True, text=True, timeout=5
                    )
                    for line in proc.stdout.splitlines():
                        if "Serial Number:" in line and not serial:
                            serial = line.split(":", 1)[1].strip()
                        elif ("Device Model:" in line or "Model Number:" in line) and not model:
                            model = line.split(":", 1)[1].strip()
                except Exception:
                    pass

            if not serial and not model:
                continue

            # Skip if already identified on an HBA backplane
            if serial and any(h_s in serial or serial in h_s for h_s in hba_serials):
                continue

            # Classify Onboard Storage Type (Detecting Rear Boot Sleds vs Motherboard DOMs)
            if "nvme" in dev_name:
                s_type = SlotType.M2_NVME
                label = f"M.2 NVMe Slot {m2_idx}"
                c_id = "onboard"
                c_name = "Motherboard & Internal NVMe"
                is_int = True
                m2_idx += 1
            elif "DOM" in model.upper() or "SATADOM" in model.upper():
                s_type = SlotType.SATADOM
                label = f"SATADOM {satadom_idx}"
                c_id = "onboard"
                c_name = "Motherboard Boot (SATADOM)"
                is_int = True
                satadom_idx += 1
            else:
                # Direct-attached motherboard SATA SSDs (e.g. rear 2.5" boot caddies on Supermicro)
                s_type = SlotType.HOTSWAP_BAY
                label = f"Rear Boot {satadom_idx}"
                c_id = "rear"
                c_name = "Rear Boot Sleds (Motherboard SATA)"
                is_int = False
                satadom_idx += 1

            discovered.append(
                DiscoveredHardwareSlot(
                    serial=serial or f"DEV-{dev_name}",
                    model=model or "Generic Block Device",
                    device_name=dev_name,
                    device_path=f"/dev/{dev_name}",
                    enclosure_id="onboard",
                    slot_raw=len(discovered) + 1,
                    col=len(discovered) + 1,
                    row=1,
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
        """
        Executes full discovery pipeline and generates a complete, populated ChassisConfig.
        Returns: (ChassisConfig or None, status_message)
        """
        # Tier 1: LSI Tools
        lsi_slots, hba_serials = cls.scan_lsi_controllers()

        # Tier 2: SysFS Fallback
        if not lsi_slots:
            logger.info("Falling back to SysFS SCSI Target ID discovery...")
            lsi_slots = cls.scan_sysfs_scsi_fallback()
            hba_serials = {s.serial for s in lsi_slots}

        if not lsi_slots and not hba_serials:
            return None, "No hardware backplane mapping could be detected on active controllers."

        # Tier 3: Motherboard Onboard Drives (SATADOM / M.2)
        onboard_slots = cls.scan_motherboard_direct_drives(hba_serials)
        all_hardware_slots = lsi_slots + onboard_slots

        # Match with HAL DiskTelemetry for device paths and pool names
        disk_map = {d.serial.strip().upper(): d for d in disks if d.serial}

        # Group into Compartments
        comp_groups: Dict[str, List[DiscoveredHardwareSlot]] = {}
        comp_meta: Dict[str, Tuple[str, bool]] = {}

        for slot in all_hardware_slots:
            c_id = slot.compartment_id
            if c_id not in comp_groups:
                comp_groups[c_id] = []
                comp_meta[c_id] = (slot.compartment_name, slot.is_internal)
            comp_groups[c_id].append(slot)

        generated_compartments: List[Compartment] = []

        for c_id, slots in comp_groups.items():
            c_name, is_internal = comp_meta[c_id]

            # Calculate rows and columns
            max_col = max((s.col for s in slots), default=4)
            max_row = max((s.row for s in slots), default=1)
            cols = max(4, max_col) if not is_internal else max(1, len(slots))
            rows = max(1, max_row) if not is_internal else 1

            bay_slots: List[BaySlot] = []
            for s in slots:
                # Find matching disk in HAL
                matched_d = disk_map.get(s.serial.strip().upper())
                dev_path = matched_d.device_path if matched_d else s.device_path
                pool_name = matched_d.pool if matched_d else ""
                cap = matched_d.capacity_human if matched_d else ""
                temp = matched_d.temperature_c if matched_d else None

                bay_slots.append(
                    BaySlot(
                        slot_id=s.bay_label,
                        slot_type=s.slot_type,
                        device_path=dev_path,
                        serial=s.serial,
                        model=s.model,
                        capacity=cap,
                        pool=pool_name,
                        temp=temp,
                        led_color="green" if matched_d and matched_d.reallocated_sectors == 0 else "amber",
                        address=f"Enc:{s.enclosure_id} Slot:{s.slot_raw}",
                    )
                )

            generated_compartments.append(
                Compartment(
                    id=c_id,
                    name=c_name,
                    is_internal=is_internal,
                    rows=rows,
                    cols=cols,
                    slots=bay_slots,
                )
            )

        new_config = ChassisConfig(
            name="Auto-Detected Storage Chassis",
            rack_location="",
            compartments=generated_compartments,
        )

        source_name = lsi_slots[0].source if lsi_slots else "hardware"
        msg = f"Successfully auto-detected {len(all_hardware_slots)} drives via {source_name} across {len(generated_compartments)} compartments."
        return new_config, msg


# Standalone CLI test
if __name__ == "__main__":
    print("Testing ChassisLocator Hardware Engine...")
    lsi_slots, hba_serials = ChassisLocator.scan_lsi_controllers()
    print(f"  [✓] LSI Backplane Discovered Slots: {len(lsi_slots)}")
    for s in lsi_slots[:5]:
        print(f"      -> {s.bay_label} [{s.compartment_name}] | Model: {s.model} | S/N: {s.serial}")

    mb_slots = ChassisLocator.scan_motherboard_direct_drives(hba_serials)
    print(f"  [✓] Motherboard Direct/Onboard Devices: {len(mb_slots)}")
    for s in mb_slots:
        print(f"      -> {s.bay_label} ({s.slot_type.value}) | Model: {s.model} | S/N: {s.serial}")

    print("\nLocator test complete!")
