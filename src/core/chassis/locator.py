"""
src/core/chassis/locator.py
Enterprise Hardware & Backplane Scanner matching map_disks.py logic.
Scans SCSI Enclosure Services (SES), cascaded SAS2/SAS3 expanders,
internal sleds, direct motherboard storage, and manages physical bay LED blinking.
Updated to support Supermicro CSE829 top-lid indicators via ledctl/sas3ircu.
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

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from src.core.chassis.models import (
    ChassisConfig,
    Compartment,
    BaySlot,
    SlotType,
    IlluminationMode,
)
from src.hal.base import DiskTelemetry, PoolTelemetry

logger = logging.getLogger("multireport.chassis.locator")


def normalize_serial(serial: str) -> str:
    """Normalizes drive serials, stripping non-printable characters and Seagate 20-byte SAS VPD padding."""
    if not serial:
        return ""
    clean = re.sub(r'^[^\w]+', '', str(serial).strip())
    clean = re.sub(r'[^\w\-]', '', clean).upper()
    if len(clean) == 20:
        if clean[8:12] == "0000" or clean[8:13] == "00000":
            return clean[:8]
    return clean


def serials_match(sn1: str, sn2: str) -> bool:
    """Fuzzy-matches serial numbers to link 8-char SAS labels with 20-char VPD strings."""
    s1 = normalize_serial(sn1)
    s2 = normalize_serial(sn2)
    if not s1 or not s2:
        return False
    if s1 == s2:
        return True
    if len(s1) >= 8 and len(s2) >= 8:
        if s1[:8] == s2[:8]:
            return True
    return s1 in s2 or s2 in s1


def _read_scsi_vpd_page80(dev_name: str) -> Optional[str]:
    """Reads ASCII Unit Serial Number directly from kernel SCSI VPD Page 0x80, filtering non-printable bytes."""
    candidates = [
        Path(f"/sys/block/{dev_name}/device/vpd_pg80"),
        Path(f"/sys/class/block/{dev_name}/device/vpd_pg80"),
    ]
    for p in candidates:
        if p.exists():
            try:
                raw = p.read_bytes()
                if len(raw) >= 4 and raw[1] == 0x80:
                    length = int.from_bytes(raw[2:4], "big")
                    ascii_bytes = bytes([b for b in raw[4:4 + length] if 32 <= b <= 126])
                    sn = ascii_bytes.decode("ascii", errors="ignore").strip()
                    if sn:
                        return normalize_serial(sn)
            except Exception:
                pass
    return None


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
    has_led: bool = False
    illumination_mode: IlluminationMode = IlluminationMode.SES_LOCATE
    location_guide: str = ""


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
    Universal HBA & Backplane Scanner.
    Handles SCSI Enclosure Services (SES), cascaded SAS2/SAS3 expanders,
    internal direct sleds, and motherboard-attached storage.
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
        if tool_name in ("sg_ses", "ledctl"):
            cmd = shutil.which(tool_name)
            if cmd and os.access(cmd, os.X_OK) and not cmd.startswith("/host"):
                return cmd
            for base in ["/usr/bin", "/usr/sbin", "/usr/local/bin", "/usr/local/sbin", "/bin", "/sbin"]:
                cand = Path(base) / tool_name
                if cand.exists() and os.access(cand, os.X_OK):
                    return str(cand)
            return None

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
        """Dynamically extracts all numeric controller indexes using '<tool> list'."""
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

        return indexes if indexes else [0, 1, 2, 3]

    @classmethod
    def set_slot_led(cls, enclosure_id: str, slot_num: int, state: bool, device_name: str = "") -> Tuple[bool, str]:
        """
        Controls physical drive caddy identify/locate LED with strict enclosure isolation.
        Routes commands through:
          1. ledctl per-device (for mid-chassis sleds or AHCI/SAS drives)
          2. sas3ircu locate 1:<slot> (for LSI internal enclosures)
          3. Kernel sysfs /sys/class/enclosure/<enc>/<slot>/locate (for active SES backplanes)
          4. Container-native sg_ses --dev-slot-num=<slot>
        """
        val_str = "1" if state else "0"
        action_name = "ON" if state else "OFF"

        # -------------------------------------------------------------
        # PATH A: INTERNAL SLED / DEVICE-DIRECT TARGETING (NEO TOP LID)
        # -------------------------------------------------------------
        if enclosure_id in ("internal", "onboard_direct") or (device_name and not enclosure_id):
            # 1. Try ledctl (which knows how to command mpt3sas/AHCI drives individually)
            ledctl_bin = cls.find_tool("ledctl")
            if ledctl_bin and device_name:
                action_flag = f"{'locate' if state else 'locate_off'}=/dev/{device_name}"
                cmd = [ledctl_bin, action_flag]
                if os.geteuid() != 0 and shutil.which("sudo"):
                    cmd = ["sudo", "-n"] + cmd
                try:
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                    if proc.returncode == 0:
                        logger.info(f"Set ledctl locate {action_name} for /dev/{device_name}")
                        return True, f"Top-Lid / Caddy LED turned {action_name} for /dev/{device_name} (ledctl)"
                except Exception as e:
                    logger.debug(f"ledctl command failed for /dev/{device_name}: {e}")

            # 2. Try sas3ircu locate command for LSI controller
            for tool_name in ("sas3ircu", "sas2ircu"):
                tool_bin = cls.find_tool(tool_name)
                if tool_bin and slot_num >= 0:
                    sub_action = "ON" if state else "OFF"
                    # Enclosure 1 is the internal direct-attached port in LSI firmware
                    cmd = [tool_bin, "0", "locate", f"1:{slot_num}", sub_action]
                    if os.geteuid() != 0 and shutil.which("sudo"):
                        cmd = ["sudo", "-n"] + cmd
                    try:
                        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                        if proc.returncode == 0 and "successfully" in proc.stdout.lower():
                            logger.info(f"Set {tool_name} locate {action_name} for Sled 1:{slot_num}")
                            return True, f"Top-Lid LED turned {action_name} for Sled {slot_num:02d} ({tool_name})"
                    except Exception:
                        pass

            if not device_name:
                return False, "This slot is in an internal tray with no target device name to command."

        target_enc_id = enclosure_id
        target_slot_dir: Optional[Path] = None
        target_slot_num = slot_num

        # -------------------------------------------------------------
        # PATH B: RESOLVE ACTIVE BACKPLANE ENCLOSURE IN SYSFS
        # -------------------------------------------------------------
        if device_name:
            sys_dev = Path(f"/sys/block/{device_name}/device")
            if sys_dev.exists():
                for enc_link in sys_dev.glob("enclosure_device:*"):
                    try:
                        target_slot_dir = enc_link.resolve()
                        target_enc_id = target_slot_dir.parent.name
                        s_file = target_slot_dir / "slot"
                        if s_file.exists():
                            target_slot_num = int(s_file.read_text().strip())
                        break
                    except Exception:
                        pass

        if not target_slot_dir and target_enc_id and target_enc_id not in ("internal", "onboard_direct"):
            enc_p = Path(f"/sys/class/enclosure/{target_enc_id}")
            if enc_p.exists():
                for s_dir in enc_p.iterdir():
                    if not s_dir.is_dir():
                        continue
                    s_file = s_dir / "slot"
                    if s_file.exists():
                        try:
                            if int(s_file.read_text().strip()) == target_slot_num:
                                target_slot_dir = s_dir
                                break
                        except Exception:
                            pass

        if not target_slot_dir and device_name:
            sys_dev = Path(f"/sys/block/{device_name}/device")
            enc_root = Path("/sys/class/enclosure")
            if sys_dev.exists() and enc_root.exists():
                real_sys_dev = sys_dev.resolve()
                for e_dir in enc_root.iterdir():
                    if not e_dir.is_dir():
                        continue
                    for s_dir in e_dir.iterdir():
                        dev_sym = s_dir / "device"
                        if dev_sym.exists():
                            try:
                                if dev_sym.resolve() == real_sys_dev:
                                    target_slot_dir = s_dir
                                    target_enc_id = e_dir.name
                                    s_file = s_dir / "slot"
                                    if s_file.exists():
                                        target_slot_num = int(s_file.read_text().strip())
                                    break
                            except Exception:
                                pass
                    if target_slot_dir:
                        break

        if not target_slot_dir and target_slot_num >= 0:
            enc_root = Path("/sys/class/enclosure")
            if enc_root.exists():
                for e_dir in enc_root.iterdir():
                    if not e_dir.is_dir():
                        continue
                    for s_dir in e_dir.iterdir():
                        s_file = s_dir / "slot"
                        if s_file.exists():
                            try:
                                if int(s_file.read_text().strip()) == target_slot_num:
                                    target_slot_dir = s_dir
                                    target_enc_id = e_dir.name
                                    break
                            except Exception:
                                pass
                    if target_slot_dir:
                        break

        if not target_slot_dir and not target_enc_id:
            return False, f"No physical enclosure hardware found managing drive /dev/{device_name or 'unknown'}."

        # Execute Kernel Sysfs Locate
        if target_slot_dir:
            locate_file = target_slot_dir / "locate"
            if locate_file.exists():
                try:
                    locate_file.write_text(val_str)
                    logger.info(f"Set sysfs locate LED {action_name} for {target_enc_id} slot {target_slot_num}")
                    return True, f"Caddy LED turned {action_name} for Slot {target_slot_num:02d} (sysfs)"
                except (PermissionError, OSError) as e:
                    if shutil.which("sudo"):
                        proc = subprocess.run(
                            ["sudo", "-n", "tee", str(locate_file)],
                            input=f"{val_str}\n",
                            text=True,
                            capture_output=True
                        )
                        if proc.returncode == 0:
                            return True, f"Caddy LED turned {action_name} for Slot {target_slot_num:02d} (sudo sysfs)"
                    logger.debug(f"Sysfs locate write to {locate_file} failed ({e}), attempting sg_ses fallback")

        # Execute Container-Native sg_ses Fallback
        sg_bin = cls.find_tool("sg_ses")
        if not sg_bin:
            return False, "sg_ses tool not installed in container. Rebuild container with sg3-utils to enable LED control."

        sg_node = ""
        if target_slot_dir:
            sg_link = target_slot_dir.parent / "device" / "scsi_generic"
            if sg_link.exists():
                for f in sg_link.iterdir():
                    if f.name.startswith("sg"):
                        sg_node = f"/dev/{f.name}"
                        break

        if not sg_node and target_enc_id and shutil.which("lsscsi"):
            rc, out = subprocess.getstatusoutput("lsscsi -g")
            if rc == 0:
                for line in out.splitlines():
                    if f"[{target_enc_id}]" in line or (target_enc_id in line and "enclosu" in line):
                        m = re.search(r'(/dev/sg[0-9]+)', line)
                        if m:
                            sg_node = m.group(1)
                            break

        if sg_node:
            set_flag = "--set=ident" if state else "--clear=ident"
            cmd = [sg_bin, f"--dev-slot-num={target_slot_num}", set_flag, sg_node]
            if os.geteuid() != 0 and shutil.which("sudo"):
                cmd = ["sudo", "-n"] + cmd
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                if proc.returncode == 0:
                    logger.info(f"Set sg_ses LED {action_name} for {sg_node} slot {target_slot_num}")
                    return True, f"Caddy LED turned {action_name} for Slot {target_slot_num:02d} (sg_ses on {sg_node})"
                else:
                    err = proc.stderr.strip() or proc.stdout.strip()
                    return False, f"sg_ses error on {sg_node}: {err}"
            except Exception as e:
                return False, f"sg_ses execution failed: {e}"

        return False, f"Enclosure {target_enc_id or 'unknown'} has no accessible sysfs locate file or SCSI generic node."

    @classmethod
    def scan_sysfs_ses_enclosures(cls) -> Tuple[List[DiscoveredHardwareSlot], Set[str]]:
        """
        Authoritative backplane scanner reading /sys/class/enclosure/.
        Classifies slots into 4-tier illumination models:
        SES_LOCATE, ACTIVITY_STROBE, BLIND_INTERNAL, and TOP_LOAD_DRAWER.
        """
        discovered: List[DiscoveredHardwareSlot] = []
        seen_serials: Set[str] = set()
        enc_root = Path("/sys/class/enclosure")
        if not enc_root.exists():
            return discovered, seen_serials

        block_dir = Path("/sys/block")
        dev_hbtl_map: Dict[str, str] = {}
        if block_dir.exists():
            for b_entry in block_dir.iterdir():
                dev_name = b_entry.name
                if not (dev_name.startswith("sd") or dev_name.startswith("nvme")):
                    continue
                if re.search(r'(p\d+$|\d+$)', dev_name) and dev_name.startswith("sd"):
                    continue
                sys_dev = b_entry / "device"
                if sys_dev.exists():
                    try:
                        resolved = str(sys_dev.resolve())
                        m = re.search(r'/([0-9]+):([0-9]+):([0-9]+):([0-9]+)', resolved)
                        if m:
                            dev_hbtl_map[f"{m.group(1)}:{m.group(3)}"] = dev_name
                    except Exception:
                        pass

        for enc_dir in sorted(enc_root.iterdir()):
            if not enc_dir.is_dir():
                continue

            enc_id = enc_dir.name
            m_h = re.match(r'^([0-9]+):', enc_id)
            host_num = int(m_h.group(1)) if m_h else -1

            dev_sysfs = enc_dir / "device"
            vendor = (dev_sysfs / "vendor").read_text().strip() if (dev_sysfs / "vendor").exists() else ""
            model = (dev_sysfs / "model").read_text().strip() if (dev_sysfs / "model").exists() else ""

            is_supermicro = "BPN-" in model.upper() or "SUPERMICRO" in vendor.upper() or "SAS" in model.upper()
            is_ahci_sgpio = "AHCI SGPIO" in model or "AHCI SGPIO" in vendor

            components_cnt = int((enc_dir / "components").read_text().strip()) if (enc_dir / "components").exists() else 0
            illum_mode = IlluminationMode.SES_LOCATE

            if components_cnt >= 24:
                c_id, c_name = "front", "Front Hot-Swap (24 Bays)"
                rows, cols = 6, 4
            elif components_cnt == 12 and ("30" in enc_id or "expander" in enc_id or host_num == 8):
                c_id, c_name = "rear", "Rear Hot-Swap (12 Bays)"
                rows, cols = 3, 4
            elif components_cnt == 12:
                c_id, c_name = "front", "Front Hot-Swap (12 Bays)"
                rows, cols = 3, 4
            elif is_ahci_sgpio and components_cnt <= 6:
                c_id, c_name = "rear", "Rear Boot Sleds (Motherboard SATA)"
                rows, cols = 1, 2
                illum_mode = IlluminationMode.ACTIVITY_STROBE
            else:
                c_id, c_name = f"enc_{enc_id}", f"Enclosure {model or enc_id}"
                rows, cols = 1, max(1, components_cnt)

            for slot_dir in sorted(enc_dir.iterdir()):
                if not slot_dir.is_dir():
                    continue

                slot_file = slot_dir / "slot"
                if not (slot_file.exists() and slot_file.read_text().strip().isdigit()):
                    continue
                hw_slot = int(slot_file.read_text().strip())

                attached_dev = ""
                dev_sym = slot_dir / "device"
                if dev_sym.exists():
                    try:
                        res = dev_sym.resolve()
                        b_m = re.search(r'/block/([a-z0-9]+)$', str(res))
                        if b_m:
                            attached_dev = b_m.group(1)
                    except Exception:
                        pass

                if not attached_dev and is_ahci_sgpio and host_num >= 0:
                    key = f"{host_num}:{hw_slot}"
                    if key in dev_hbtl_map:
                        attached_dev = dev_hbtl_map[key]

                has_locate = (slot_dir / "locate").exists() or illum_mode == IlluminationMode.ACTIVITY_STROBE

                if attached_dev:
                    sn = normalize_serial(_read_scsi_vpd_page80(attached_dev) or "")
                    if sn:
                        seen_serials.add(sn)

                    col_num = (hw_slot // rows) + 1 if is_supermicro else (hw_slot % cols) + 1
                    row_num = (hw_slot % rows) + 1 if is_supermicro else (hw_slot // cols) + 1

                    discovered.append(
                        DiscoveredHardwareSlot(
                            serial=sn,
                            model=model,
                            controller_index=host_num,
                            controller_tool="ses",
                            enclosure_id=enc_id,
                            slot_raw=hw_slot,
                            slot_normalized=hw_slot,
                            bay_label=f"Slot {hw_slot:02d}",
                            compartment_id=c_id,
                            compartment_name=c_name,
                            col=col_num,
                            row=row_num,
                            device_name=attached_dev,
                            has_led=has_locate,
                            illumination_mode=illum_mode,
                        )
                    )

        # Direct-attached internal LSI sleds (Neo 4 inside sleds on targets 0..3)
        # Supermicro CSE829 features physical optical light pipes routed to top lid indicators!
        lsi_expander_hosts = {s.controller_index for s in discovered if s.controller_tool == "ses" and ("SAS" in s.model or "front" in s.compartment_id)}
        for key, dev_name in dev_hbtl_map.items():
            h_str, t_str = key.split(":")
            h_num = int(h_str)
            t_num = int(t_str)
            if h_num in lsi_expander_hosts and 0 <= t_num <= 3:
                if not any(d.device_name == dev_name for d in discovered):
                    sn = normalize_serial(_read_scsi_vpd_page80(dev_name) or "")
                    if sn:
                        seen_serials.add(sn)
                    discovered.append(
                        DiscoveredHardwareSlot(
                            serial=sn,
                            model="Internal Sled",
                            controller_index=h_num,
                            controller_tool="lsi_direct",
                            enclosure_id="internal",
                            slot_raw=t_num,
                            slot_normalized=t_num,
                            bay_label=f"Inside {t_num:02d}",
                            compartment_id="top",
                            compartment_name="Inside Top Sleds (4 Bays)",
                            is_internal=True,
                            slot_type=SlotType.INTERNAL_SLED,
                            col=t_num + 1,
                            row=1,
                            device_name=dev_name,
                            has_led=True,  # Physical indicators on top lid!
                            illumination_mode=IlluminationMode.SES_LOCATE,
                            location_guide=f"Chassis Zone: Mid-Chassis Internal Tray (Top-Lid Indicator Bezel) | Sled {t_num:02d} (Bracket {t_num+1} from Left/Power Supply)",
                        )
                    )

        return discovered, seen_serials

    @classmethod
    def scan_lsi_controllers(cls) -> Tuple[List[DiscoveredHardwareSlot], Set[str], List[DiscoveredController]]:
        discovered: List[DiscoveredHardwareSlot] = []
        hba_serials: Set[str] = set()
        controllers: List[DiscoveredController] = []

        tools_to_check = []
        for t in ("sas2ircu", "sas3ircu", "storcli"):
            path = cls.find_tool(t)
            if path:
                tools_to_check.append(path)

        if not tools_to_check:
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
                            serial = normalize_serial(serial_m.group(1).strip())

                            if cls.is_expander_device(model) or not serial or serial == "N/A":
                                continue

                            unique_key = f"{ctrl_idx}_{enc}_{raw_slot}_{serial}"
                            if unique_key in seen_keys:
                                continue
                            seen_keys.add(unique_key)

                            hba_serials.add(serial)
                            ctrl_obj.drive_count += 1
                            ctrl_obj.enclosures.add(enc)

                            if enc == "2":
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
                                    has_led=True,
                                    illumination_mode=IlluminationMode.SES_LOCATE,
                                )

                            elif enc == "1":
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
                                    has_led=True,
                                    illumination_mode=IlluminationMode.SES_LOCATE,
                                    location_guide=f"Chassis Zone: Mid-Chassis Internal Tray (Top-Lid Indicator Bezel) | Sled {internal_idx:02d}",
                                )

                            elif enc == "3":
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
                                    has_led=True,
                                    illumination_mode=IlluminationMode.SES_LOCATE,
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
                                    has_led=False,
                                    illumination_mode=IlluminationMode.BLIND_INTERNAL,
                                )

                            discovered.append(slot_obj)

                    controllers.append(ctrl_obj)

                except Exception as e:
                    logger.error(f"Error inspecting {tool_name} controller index {ctrl_idx}: {e}")

        return discovered, hba_serials, controllers

    @classmethod
    def scan_motherboard_direct_drives(cls, hba_serials: Set[str]) -> List[DiscoveredHardwareSlot]:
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

            if sys_dev.exists():
                serial = normalize_serial(_read_scsi_vpd_page80(dev_name) or "")
                if not serial:
                    for s_file in (sys_dev / "serial", sys_dev / "device" / "serial"):
                        if s_file.exists():
                            try:
                                val = s_file.read_text(encoding="utf-8", errors="replace").strip()
                                if val:
                                    serial = normalize_serial(val)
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
                                serial = normalize_serial(line.split(":", 1)[1].strip())
                except Exception:
                    pass

            if not serial or any(serials_match(h_s, serial) for h_s in hba_serials):
                continue

            if "nvme" in dev_name:
                s_type = SlotType.M2_NVME
                label = f"M.2 Slot {m2_idx}"
                c_id = "boot"
                c_name = "Motherboard Boot (M.2 NVMe)"
                is_int = True
                m2_idx += 1
                i_mode = IlluminationMode.BLIND_INTERNAL
                guide = f"Motherboard M.2 PCIe Slot {m2_idx-1} (Direct header)"
            elif "DOM" in model.upper() or "SATADOM" in model.upper():
                s_type = SlotType.SATADOM
                label = f"SATADOM {satadom_idx}"
                c_id = "boot"
                c_name = "Motherboard Boot (SATADOM)"
                is_int = True
                satadom_idx += 1
                i_mode = IlluminationMode.BLIND_INTERNAL
                guide = f"Motherboard SATA DOM Header {satadom_idx-1}"
            else:
                s_type = SlotType.HOTSWAP_BAY
                label = f"Rear Boot-{rear_boot_idx} (SATA)"
                c_id = "rear"
                c_name = "Rear Boot Sleds (Motherboard SATA)"
                is_int = False
                rear_boot_idx += 1
                i_mode = IlluminationMode.ACTIVITY_STROBE
                guide = f"Rear Boot Sled Bracket (Caddy {rear_boot_idx-1}) - Activity Strobe Enabled"

            discovered.append(
                DiscoveredHardwareSlot(
                    serial=serial,
                    model=model,
                    controller_index=99,
                    controller_tool="onboard",
                    enclosure_id="onboard_direct",
                    slot_raw=len(discovered),
                    slot_normalized=len(discovered),
                    bay_label=label,
                    compartment_id=c_id,
                    compartment_name=c_name,
                    is_internal=is_int,
                    slot_type=s_type,
                    source="onboard_direct",
                    device_name=dev_name,
                    has_led=(i_mode != IlluminationMode.BLIND_INTERNAL),
                    illumination_mode=i_mode,
                    location_guide=guide,
                )
            )

        return discovered

    @classmethod
    def auto_detect_chassis(
        cls,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry]
    ) -> Tuple[Optional[ChassisConfig], str]:
        from src.core.chassis.catalog import ChassisCatalog

        ses_slots, ses_serials = cls.scan_sysfs_ses_enclosures()
        lsi_slots, hba_serials, controllers = cls.scan_lsi_controllers()

        all_serials = ses_serials | hba_serials
        onboard_slots = cls.scan_motherboard_direct_drives(all_serials)

        active_slots = ses_slots if ses_slots else lsi_slots

        if not active_slots and not onboard_slots:
            return None, "No hardware storage controllers or drives detected."

        dmi_vendor = ""
        dmi_product = ""
        for v_path in (Path("/sys/class/dmi/id/sys_vendor"), Path("/sys/devices/virtual/dmi/id/sys_vendor")):
            if v_path.exists():
                try:
                    dmi_vendor = v_path.read_text(encoding="utf-8", errors="replace").strip().lower()
                    break
                except Exception:
                    pass

        for p_path in (Path("/sys/class/dmi/id/product_name"), Path("/sys/devices/virtual/dmi/id/product_name")):
            if p_path.exists():
                try:
                    dmi_product = p_path.read_text(encoding="utf-8", errors="replace").strip().lower()
                    break
                except Exception:
                    pass

        front_count = sum(1 for s in active_slots if s.compartment_id == "front")
        rear_count = sum(1 for s in active_slots if s.compartment_id == "rear")
        top_count = sum(1 for s in active_slots if s.compartment_id == "top")
        nvme_count = sum(1 for s in onboard_slots if s.slot_type == SlotType.M2_NVME)

        if (front_count > 12 and rear_count > 0) or any(s.enclosure_id == "3" for s in active_slots):
            cfg = ChassisCatalog.get_preset_by_id("supermicro_sc847_36bay")
            if cfg:
                cls.populate_chassis_with_hardware(cfg, active_slots, onboard_slots, disks)
                return cfg, "Detected Supermicro 36-Bay 4U Chassis (SC847: 24 Front + 12 Rear)."

        elif top_count > 0 or (front_count <= 12 and len(onboard_slots) >= 2):
            cfg = ChassisCatalog.get_preset_by_id("supermicro_cse829_12_4_2")
            if cfg:
                cls.populate_chassis_with_hardware(cfg, active_slots, onboard_slots, disks)
                return cfg, "Detected Supermicro CSE829 2U Chassis (12 Front + 4 Mid Sleds + 2 Rear Boot)."

        if "dell" in dmi_vendor or "r740xd" in dmi_product:
            if nvme_count >= 12:
                cfg = ChassisCatalog.get_preset_by_id("dell_r740xd_24sff_12nvme")
            elif nvme_count >= 8:
                cfg = ChassisCatalog.get_preset_by_id("dell_r740xd_24sff_8nvme")
            elif nvme_count >= 4:
                cfg = ChassisCatalog.get_preset_by_id("dell_r740xd_24sff_4nvme")
            elif front_count > 12:
                cfg = ChassisCatalog.get_preset_by_id("dell_r740xd_24sff")
            else:
                cfg = ChassisCatalog.get_preset_by_id("dell_r740xd_12lff_2rear")

            if cfg:
                cls.populate_chassis_with_hardware(cfg, active_slots, onboard_slots, disks)
                return cfg, f"Detected Dell PowerEdge Server ({cfg.model_name})."

        total_drives = len(active_slots) + len(onboard_slots)
        if total_drives <= 8:
            cfg = ChassisCatalog.get_preset_by_id("generic_8bay_2u")
        elif total_drives <= 16:
            cfg = ChassisCatalog.get_preset_by_id("generic_16bay_3u")
        else:
            cfg = ChassisCatalog.get_preset_by_id("generic_24bay_4u")

        if not cfg:
            cfg = ChassisCatalog.get_preset_by_id("supermicro_cse829_12_4_2")

        cls.populate_chassis_with_hardware(cfg, active_slots, onboard_slots, disks)
        return cfg, f"Matched layout for {total_drives} physical drives ({cfg.model_name})."

    @classmethod
    def populate_chassis_with_hardware(
        cls,
        chassis: ChassisConfig,
        hw_slots: List[DiscoveredHardwareSlot],
        onboard_slots: List[DiscoveredHardwareSlot],
        disks: List[DiskTelemetry]
    ) -> int:
        disk_map: Dict[str, DiskTelemetry] = {}
        for d in disks:
            if d.serial:
                clean = normalize_serial(d.serial)
                if clean:
                    disk_map[clean] = d

        mapped_count = 0

        front_by_slot = {s.slot_normalized: s for s in hw_slots if s.compartment_id == "front" or s.enclosure_id == "2"}
        top_by_slot = {s.slot_normalized: s for s in hw_slots if s.compartment_id == "top" or s.enclosure_id == "1"}
        rear_by_slot = {s.slot_normalized: s for s in hw_slots if s.compartment_id == "rear" or s.enclosure_id == "3"}

        for comp in chassis.compartments:
            all_nums = []
            for s in comp.slots:
                m = re.search(r'\d+', s.slot_id)
                if m:
                    all_nums.append(int(m.group(0)))
            is_zero_indexed = (min(all_nums) == 0) if all_nums else True

            if comp.id == "front":
                for slot_pos, slot in enumerate(comp.slots):
                    m = re.search(r'\d+', slot.slot_id)
                    slot_target_idx = (int(m.group(0)) if is_zero_indexed else int(m.group(0)) - 1) if m else slot_pos
                    target_hw = front_by_slot.get(slot_target_idx)
                    if target_hw:
                        cls._assign_slot(slot, target_hw, disk_map, disks)
                        mapped_count += 1
                    else:
                        cls._clear_slot(slot)

            elif comp.id == "top":
                for slot_pos, slot in enumerate(comp.slots):
                    m = re.search(r'\d+', slot.slot_id)
                    slot_target_idx = (int(m.group(0)) if is_zero_indexed else int(m.group(0)) - 1) if m else slot_pos
                    target_hw = top_by_slot.get(slot_target_idx)
                    if target_hw:
                        cls._assign_slot(slot, target_hw, disk_map, disks)
                        mapped_count += 1
                    else:
                        cls._clear_slot(slot)

            elif comp.id == "rear":
                if rear_by_slot:
                    for slot_pos, slot in enumerate(comp.slots):
                        m = re.search(r'\d+', slot.slot_id)
                        slot_target_idx = (int(m.group(0)) if is_zero_indexed else int(m.group(0)) - 1) if m else slot_pos
                        target_hw = rear_by_slot.get(slot_target_idx)
                        if target_hw:
                            cls._assign_slot(slot, target_hw, disk_map, disks)
                            mapped_count += 1
                        else:
                            cls._clear_slot(slot)
                else:
                    onboard_rear = [ob for ob in onboard_slots if ob.compartment_id == "rear"]
                    for idx, slot in enumerate(comp.slots):
                        if idx < len(onboard_rear):
                            cls._assign_slot(slot, onboard_rear[idx], disk_map, disks)
                            mapped_count += 1
                        else:
                            cls._clear_slot(slot)

            elif comp.id in ("boot", "dom"):
                onboard_boot = [ob for ob in onboard_slots if ob.compartment_id == "boot"]
                for idx, slot in enumerate(comp.slots):
                    if idx < len(onboard_boot):
                        cls._assign_slot(slot, onboard_boot[idx], disk_map, disks)
                        mapped_count += 1
                    else:
                        cls._clear_slot(slot)

        return mapped_count

    @staticmethod
    def _assign_slot(slot: BaySlot, hw: DiscoveredHardwareSlot, disk_map: Dict[str, DiskTelemetry], all_disks: List[DiskTelemetry]):
        clean_sn = normalize_serial(hw.serial)
        slot.serial = clean_sn
        slot.model = hw.model.strip()
        slot.address = f"Enc:{hw.enclosure_id} Slot:{hw.slot_raw}"
        slot.slot_type = hw.slot_type
        slot.has_led = hw.has_led
        slot.illumination_mode = hw.illumination_mode
        slot.location_guide = hw.location_guide

        matched_d = disk_map.get(clean_sn)
        if not matched_d:
            for d in all_disks:
                if serials_match(clean_sn, d.serial):
                    matched_d = d
                    break

        if matched_d:
            slot.device_path = matched_d.device_path
            slot.capacity = matched_d.capacity_human
            slot.pool = matched_d.pool
            slot.temp = matched_d.temperature_c if matched_d.temperature_c > 0 else None
            slot.led_color = "amber" if matched_d.reallocated_sectors > 0 or matched_d.temperature_c >= 45 else "green"
        else:
            slot.device_path = f"/dev/{hw.device_name}" if hw.device_name else ""
            slot.capacity = ""
            slot.pool = ""
            slot.temp = None
            slot.led_color = "grey"

    @staticmethod
    def _clear_slot(slot: BaySlot):
        slot.serial = ""
        slot.model = ""
        slot.device_path = ""
        slot.capacity = ""
        slot.pool = ""
        slot.temp = None
        slot.address = ""
        slot.has_led = False
        slot.illumination_mode = IlluminationMode.BLIND_INTERNAL
        slot.location_guide = ""
        slot.led_color = "grey"
