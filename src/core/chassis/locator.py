"""
src/core/chassis/locator.py
Enterprise Hardware & Backplane Scanner matching map_disks.py logic.
Scans SCSI Enclosure Services (SES), cascaded SAS2/SAS3 expanders,
internal sleds, direct motherboard storage, and manages physical bay LED blinking.
Prioritizes direct SCSI SEND DIAGNOSTIC (sg_ses) execution on /dev/sgX
over inert sysfs writes (fixing QNAP REXP-1220U-RP and expander caddy locate LEDs).
Dynamically discovers PCIe AHCI controllers and correlates front/rear expander topologies
without hardcoded server-specific host numbers or PCI addresses.
"""

import os
import re
import sys
import json
import shutil
import subprocess
import logging
from pathlib import Path
from typing import List, Dict, Tuple, Optional, Set, Any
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

_ACTIVE_STROBE_PROCS: Dict[str, subprocess.Popen] = {}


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


def normalize_wwn(wwn: str) -> str:
    """Normalizes WWN strings by stripping 0x prefixes, colons, hyphens, and whitespace."""
    if not wwn:
        return ""
    clean = re.sub(r'^(0x|0X)', '', str(wwn).strip())
    clean = re.sub(r'[^0-9a-fA-F]', '', clean).upper()
    return clean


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


def resolve_block_serial(dev_name: str) -> str:
    """Robust multi-tier serial resolution across SAS (VPD 0x80), AHCI SATA (sysfs), and lsblk."""
    vpd_sn = _read_scsi_vpd_page80(dev_name)
    if vpd_sn:
        return vpd_sn

    sys_dev = Path(f"/sys/block/{dev_name}/device")
    if sys_dev.exists():
        for sf in (sys_dev / "serial", sys_dev / "device" / "serial"):
            if sf.exists():
                try:
                    val = sf.read_text(encoding="utf-8", errors="replace").strip()
                    clean = normalize_serial(val)
                    if clean:
                        return clean
                except Exception:
                    pass

    rc, out = subprocess.getstatusoutput(f"lsblk -d -n -o SERIAL /dev/{dev_name}")
    if rc == 0 and out.strip() and out.strip().upper() != "UNKNOWN_SERIAL":
        return normalize_serial(out.strip().splitlines()[0])

    return ""


def detect_primary_ahci_pci_bdf() -> str:
    """
    Dynamically identifies the primary motherboard AHCI SATA controller PCI address
    by scanning sysfs PCI drivers. Replaces hardcoded motherboard PCI addresses.
    """
    ahci_driver_dir = Path("/sys/bus/pci/drivers/ahci")
    if ahci_driver_dir.exists():
        for entry in sorted(ahci_driver_dir.iterdir()):
            if re.match(r'^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]$', entry.name):
                return entry.name

    return "onboard"


@dataclass
class DiscoveredHardwareSlot:
    """Represents a physical drive bay discovered via controller telemetry."""
    serial: str
    model: str
    controller_index: int = 0
    controller_tool: str = "ses"
    enclosure_id: str = ""
    enclosure_wwn: str = ""
    enclosure_capacity: int = 0
    enclosure_model: str = ""
    slot_raw: int = 0
    slot_normalized: int = 0
    bay_label: str = ""
    compartment_id: str = "front"
    compartment_name: str = "Front Hot-Swap Bays"
    is_internal: bool = False
    is_external: bool = False
    slot_type: SlotType = SlotType.HOTSWAP_BAY
    source: str = "lsi"
    col: int = 0
    row: int = 0
    device_name: str = ""
    device_path: str = ""
    capacity: str = ""
    pool: str = ""
    has_led: bool = True
    illumination_mode: IlluminationMode = IlluminationMode.OOB_SES
    topology_group_id: str = ""
    location_guide: str = ""
    address: str = ""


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
    def execute_activity_strobe(cls, dev_name: str, state: bool, duration: int = 30) -> Tuple[bool, str]:
        """Spawns or cancels unbuffered direct I/O read pulses to flash physical Pin 11 activity LEDs."""
        dev_path = f"/dev/{dev_name}"

        if not state:
            if dev_name in _ACTIVE_STROBE_PROCS:
                proc = _ACTIVE_STROBE_PROCS.pop(dev_name)
                try:
                    proc.terminate()
                    proc.wait(timeout=1)
                except Exception:
                    pass
            return True, f"Stopped activity pulse on {dev_path}"

        if dev_name in _ACTIVE_STROBE_PROCS:
            try:
                _ACTIVE_STROBE_PROCS.pop(dev_name).terminate()
            except Exception:
                pass

        bash_cmd = f"end=$((SECONDS+{duration})); while [ $SECONDS -lt $end ]; do dd if={dev_path} of=/dev/null bs=1M count=32 iflag=direct status=none; sleep 0.2; done"
        cmd = ["bash", "-c", bash_cmd]
        if os.geteuid() != 0 and shutil.which("sudo"):
            cmd = ["sudo", "-n"] + cmd

        try:
            p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            _ACTIVE_STROBE_PROCS[dev_name] = p
            logger.info(f"Spawned activity LED read strobe for {dev_path} ({duration}s)")
            return True, f"Flashing activity LED on {dev_path} ({duration}s strobe)"
        except Exception as e:
            return False, f"Failed starting activity strobe on {dev_path}: {e}"

    @classmethod
    def set_slot_led(cls, enclosure_id: str, slot_num: int, state: bool, device_name: str = "") -> Tuple[bool, str]:
        """
        Controls physical drive caddy identify/locate LED.
        Prioritizes direct SCSI SEND DIAGNOSTIC (sg_ses) on /dev/sgX,
        ensuring QNAP REXP-1220U-RP and SAS expanders actuate reliably rather
        than getting trapped by inert sysfs writes.
        """
        val_str = "1" if state else "0"
        action_name = "ON" if state else "OFF"

        if enclosure_id in ("internal", "onboard_direct") or enclosure_id.startswith("AHCI:") or enclosure_id.startswith("HBA:"):
            if not device_name:
                return False, f"Slot {slot_num} has no attached drive to strobe."
            return cls.execute_activity_strobe(device_name, state)

        clean_enc = enclosure_id
        if clean_enc.startswith("Enc:"):
            clean_enc = clean_enc.replace("Enc:", "").strip()

        target_enc_id = clean_enc
        target_slot_dir: Optional[Path] = None
        target_slot_num = slot_num
        dev_host_num = -1

        # 1. Determine SCSI host number and direct enclosure symlink from device block node
        if device_name:
            sys_dev = Path(f"/sys/block/{device_name}/device")
            if sys_dev.exists():
                try:
                    resolved_path = str(sys_dev.resolve())
                    h_m = re.search(r'/([0-9]+):[0-9]+:[0-9]+:[0-9]+', resolved_path)
                    if h_m:
                        dev_host_num = int(h_m.group(1))
                except Exception:
                    pass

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

        # 2. Match by Enclosure WWN or sysfs enclosure directory name
        if not target_slot_dir and target_enc_id and target_enc_id not in ("internal", "onboard_direct"):
            enc_root = Path("/sys/class/enclosure")
            if enc_root.exists():
                for enc_dir in enc_root.iterdir():
                    if not enc_dir.is_dir():
                        continue
                    wwn_file = enc_dir / "id"
                    dir_wwn = wwn_file.read_text().strip() if wwn_file.exists() else ""
                    norm_dir_wwn = normalize_wwn(dir_wwn)
                    norm_target = normalize_wwn(target_enc_id)

                    if enc_dir.name == target_enc_id or (norm_dir_wwn and norm_dir_wwn == norm_target):
                        for s_dir in enc_dir.iterdir():
                            if not s_dir.is_dir():
                                continue
                            s_file = s_dir / "slot"
                            if s_file.exists():
                                try:
                                    if int(s_file.read_text().strip()) == target_slot_num:
                                        target_slot_dir = s_dir
                                        target_enc_id = enc_dir.name
                                        break
                                except Exception:
                                    pass
                    if target_slot_dir:
                        break

        # 3. Match by block device back-reference in enclosure slots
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

        # 4. Resolve SCSI Generic Node (/dev/sgX) for sg_ses (Priority 1)
        sg_bin = cls.find_tool("sg_ses")
        sg_node = ""

        # A. Resolve via parent enclosure sysfs device
        if target_slot_dir:
            sg_link = target_slot_dir.parent / "device" / "scsi_generic"
            if sg_link.exists():
                for f in sg_link.iterdir():
                    if f.name.startswith("sg"):
                        sg_node = f"/dev/{f.name}"
                        break

        # B. Resolve via SCSI host correlation in lsscsi -g
        if not sg_node and (dev_host_num >= 0 or target_enc_id) and shutil.which("lsscsi"):
            rc, out = subprocess.getstatusoutput("lsscsi -g")
            if rc == 0:
                host_str = f"[{dev_host_num}:" if dev_host_num >= 0 else ""
                for line in out.splitlines():
                    if "enclosu" in line.lower() or "enclosure" in line.lower():
                        if host_str and host_str in line:
                            m = re.search(r'(/dev/sg[0-9]+)', line)
                            if m:
                                sg_node = m.group(1)
                                break
                        elif target_enc_id and f"[{target_enc_id}]" in line:
                            m = re.search(r'(/dev/sg[0-9]+)', line)
                            if m:
                                sg_node = m.group(1)
                                break

        # C. Resolve via vendor expander model search in lsscsi -g
        if not sg_node and shutil.which("lsscsi"):
            rc, out = subprocess.getstatusoutput("lsscsi -g")
            if rc == 0:
                for line in out.splitlines():
                    if "enclosu" in line.lower():
                        if any(k in line.upper() for k in ("QNAP", "REXP", "BPN-", "SAS3X", "SAS2X")):
                            m = re.search(r'(/dev/sg[0-9]+)', line)
                            if m:
                                sg_node = m.group(1)
                                break

        # Execute sg_ses directly if SCSI generic node is found
        if sg_node and sg_bin:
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
                    logger.warning(f"sg_ses command failed on {sg_node}: {err}")
            except Exception as e:
                logger.error(f"sg_ses execution failed on {sg_node}: {e}")

        # 5. Fallback to sysfs locate write if sg_ses was unavailable or failed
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
                    logger.debug(f"Sysfs locate write to {locate_file} failed ({e})")

        return False, f"No accessible SCSI generic node or sysfs locate file found for enclosure {target_enc_id or 'unknown'}."

    @classmethod
    def scan_sysfs_ses_enclosures(cls) -> Tuple[List[DiscoveredHardwareSlot], Set[str]]:
        """
        Authoritative backplane scanner reading /sys/class/enclosure/.
        Processes physical SAS expanders and direct sleds dynamically without hardcoded host IDs.
        """
        discovered: List[DiscoveredHardwareSlot] = []
        seen_serials: Set[str] = set()
        enc_root = Path("/sys/class/enclosure")
        if not enc_root.exists():
            return discovered, seen_serials

        block_dir = Path("/sys/block")
        dev_hbtl_map: Dict[str, Tuple[str, str]] = {}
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
                        pci_m = re.search(r'/([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])/', resolved)
                        pci_bdf = pci_m.group(1) if pci_m else ""
                        if m:
                            dev_hbtl_map[f"{m.group(1)}:{m.group(3)}"] = (dev_name, pci_bdf)
                    except Exception:
                        pass

        saved_front_serials: Set[str] = set()
        for cfg_path in [
            Path("/config/user/chassis_layout.json"),
            Path("/config/chassis_layout.json"),
            PROJECT_ROOT / "config" / "user" / "chassis_layout.json"
        ]:
            if cfg_path.exists():
                try:
                    with open(cfg_path, "r", encoding="utf-8") as f:
                        cfg_data = json.load(f)
                    for c in cfg_data.get("compartments", []):
                        if c.get("id") == "front":
                            for s in c.get("slots", []):
                                if s.get("serial"):
                                    saved_front_serials.add(normalize_serial(s["serial"]))
                    if saved_front_serials:
                        break
                except Exception:
                    pass

        host_scores: Dict[int, int] = {}
        for enc_dir in enc_root.iterdir():
            if not enc_dir.is_dir():
                continue
            m_h = re.match(r'^([0-9]+):', enc_dir.name)
            if m_h:
                h_num = int(m_h.group(1))
                c_cnt = int((enc_dir / "components").read_text().strip()) if (enc_dir / "components").exists() else 0
                host_scores[h_num] = host_scores.get(h_num, 0) + c_cnt

                if saved_front_serials:
                    for s_dir in enc_dir.iterdir():
                        d_sym = s_dir / "device"
                        if d_sym.exists():
                            try:
                                for b in d_sym.resolve().glob("block/*"):
                                    sn = resolve_block_serial(b.name)
                                    if sn and sn.upper() in saved_front_serials:
                                        host_scores[h_num] += 1000
                            except Exception:
                                pass

        primary_host = max(host_scores.keys(), key=lambda h: host_scores[h]) if host_scores else -1

        # Track whether an internal front compartment has already been assigned on the primary host
        has_assigned_front = False

        for enc_dir in sorted(enc_root.iterdir()):
            if not enc_dir.is_dir():
                continue

            enc_id = enc_dir.name
            m_h = re.match(r'^([0-9]+):', enc_id)
            host_num = int(m_h.group(1)) if m_h else -1
            is_secondary_host = (primary_host >= 0 and host_num != primary_host)

            dev_sysfs = enc_dir / "device"
            vendor = (dev_sysfs / "vendor").read_text().strip() if (dev_sysfs / "vendor").exists() else ""
            model = (dev_sysfs / "model").read_text().strip() if (dev_sysfs / "model").exists() else ""

            enc_wwn = ""
            for wwn_cand in [enc_dir / "id", dev_sysfs / "sas_address"]:
                if wwn_cand.exists():
                    try:
                        w_val = wwn_cand.read_text().strip()
                        if w_val and w_val != "0x0000000000000000":
                            enc_wwn = w_val
                            break
                    except Exception:
                        pass

            full_title = f"{vendor} {model}".upper()
            is_supermicro = "BPN-" in model.upper() or "SUPERMICRO" in vendor.upper() or "SAS" in model.upper()
            is_ahci_sgpio = "SGPIO" in full_title and "AHCI" in full_title
            is_expander = "SAS2" in model.upper() or "SAS3" in model.upper() or "SAS" in model.upper()

            if is_ahci_sgpio:
                continue

            components_cnt = int((enc_dir / "components").read_text().strip()) if (enc_dir / "components").exists() else 0
            illum_mode = IlluminationMode.OOB_SES

            # Check if this enclosure represents a secondary/rear backplane dynamically
            is_rear_expander = (
                "rear" in model.lower()
                or "rear" in enc_id.lower()
                or "back" in model.lower()
                or (components_cnt == 12 and has_assigned_front and not is_secondary_host)
            )

            if is_secondary_host:
                c_id = f"shelf_host{host_num}_{enc_id}"
                is_ext = True
                if "REXP" in model or "QNAP" in model:
                    c_name = f"QNAP REXP-1220U-RP (Host {host_num})"
                    rows, cols = 3, 4
                    capacity = 12
                elif components_cnt == 16 or "836" in model:
                    c_name = f"Supermicro SC836 16-Bay (Host {host_num})"
                    rows, cols = 4, 4
                    capacity = 16
                elif components_cnt >= 24 or "846" in model or "847" in model:
                    c_name = f"Supermicro SC846 24-Bay (Host {host_num})"
                    rows, cols = 6, 4
                    capacity = 24
                elif components_cnt == 12 or "826" in model:
                    c_name = f"Supermicro SC826 12-Bay (Host {host_num})"
                    rows, cols = 3, 4
                    capacity = 12
                else:
                    c_name = f"External JBOD (Host {host_num} • {model or 'Expander'})"
                    rows = 4 if components_cnt >= 24 else (3 if components_cnt >= 12 else 1)
                    cols = (components_cnt // rows) if rows > 1 else max(1, components_cnt)
                    capacity = components_cnt
            elif components_cnt >= 24:
                c_id, c_name = "front", "Front Hot-Swap (24 Bays)"
                is_ext = False
                rows, cols = 6, 4
                capacity = 24
                has_assigned_front = True
            elif components_cnt == 12 and is_rear_expander:
                c_id, c_name = "rear", "Rear Hot-Swap (12 Bays)"
                is_ext = False
                rows, cols = 3, 4
                capacity = 12
            elif components_cnt == 12:
                c_id, c_name = "front", "Front Hot-Swap (12 Bays)"
                is_ext = False
                rows, cols = 3, 4
                capacity = 12
                has_assigned_front = True
            else:
                c_id, c_name = f"enc_{enc_id}", f"Enclosure {model or enc_id}"
                is_ext = False
                rows, cols = 1, max(1, components_cnt)
                capacity = components_cnt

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
                        blk_dir = res / "block"
                        if blk_dir.exists():
                            for b in blk_dir.iterdir():
                                attached_dev = b.name
                                break
                        if not attached_dev:
                            b_m = re.search(r'/block/([a-z0-9]+)$', str(res))
                            if b_m:
                                attached_dev = b_m.group(1)
                        if not attached_dev:
                            for b in res.glob("block/*"):
                                attached_dev = b.name
                                break
                    except Exception:
                        pass

                has_locate = (slot_dir / "locate").exists() or is_expander

                enc_tag = enc_wwn if enc_wwn else f"host{host_num}_{enc_id}"
                canonical_addr = f"Enc:{enc_tag} Slot:{hw_slot}"

                if attached_dev:
                    sn = resolve_block_serial(attached_dev)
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
                            enclosure_wwn=enc_wwn,
                            enclosure_capacity=capacity,
                            enclosure_model=model,
                            slot_raw=hw_slot,
                            slot_normalized=hw_slot,
                            bay_label=f"Slot {hw_slot:02d}",
                            compartment_id=c_id,
                            compartment_name=c_name,
                            is_internal=False,
                            is_external=is_ext,
                            slot_type=SlotType.HOTSWAP_BAY,
                            col=col_num,
                            row=row_num,
                            device_name=attached_dev,
                            device_path=f"/dev/{attached_dev}",
                            has_led=has_locate,
                            illumination_mode=illum_mode,
                            address=canonical_addr,
                        )
                    )

        # Direct-attached internal LSI sleds (e.g. Mid-chassis sleds on targets 0..3)
        lsi_expander_hosts = {
            s.controller_index for s in discovered
            if s.controller_tool == "ses" and ("SAS" in s.model or "front" in s.compartment_id)
        }
        for key, (dev_name, pci_bdf) in dev_hbtl_map.items():
            h_str, t_str = key.split(":")
            h_num = int(h_str)
            t_num = int(t_str)
            if h_num in lsi_expander_hosts and 0 <= t_num <= 3:
                if not any(d.device_name == dev_name for d in discovered):
                    sn = resolve_block_serial(dev_name)
                    if sn:
                        seen_serials.add(sn)
                    hba_tag = pci_bdf if pci_bdf else f"host{h_num}"
                    canonical_addr = f"HBA:{hba_tag} Target:{t_num}"
                    discovered.append(
                        DiscoveredHardwareSlot(
                            serial=sn,
                            model="Internal Sled",
                            controller_index=h_num,
                            controller_tool="lsi_direct",
                            enclosure_id="internal",
                            enclosure_capacity=4,
                            enclosure_model="Internal Sleds",
                            slot_raw=t_num,
                            slot_normalized=t_num,
                            bay_label=f"Inside {t_num:02d}",
                            compartment_id="top",
                            compartment_name="Inside Top Sleds (4 Bays)",
                            is_internal=True,
                            is_external=False,
                            slot_type=SlotType.INTERNAL_SLED,
                            col=t_num + 1,
                            row=1,
                            device_name=dev_name,
                            device_path=f"/dev/{dev_name}",
                            has_led=True,
                            illumination_mode=IlluminationMode.INBAND_PIN11,
                            location_guide=f"Chassis Zone: Mid-Chassis Internal Tray (Top-Lid Blue Activity Bezel) | Sled {t_num:02d}",
                            address=canonical_addr,
                        )
                    )

        return discovered, seen_serials

    @classmethod
    def scan_lsi_controllers(cls) -> Tuple[List[DiscoveredHardwareSlot], Set[str], List[DiscoveredController]]:
        """
        Scans LSI/Broadcom controllers using sas2ircu/sas3ircu/storcli.
        Parses Logical ID (WWN) and Numslots directly from enclosure blocks,
        using capacity-aware multi-factor scoring to prevent controller inversion.
        """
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

        saved_front_serials: Set[str] = set()
        for cfg_path in [
            Path("/config/user/chassis_layout.json"),
            Path("/config/chassis_layout.json"),
            PROJECT_ROOT / "config" / "user" / "chassis_layout.json"
        ]:
            if cfg_path.exists():
                try:
                    with open(cfg_path, "r", encoding="utf-8") as f:
                        cfg_data = json.load(f)
                    for c in cfg_data.get("compartments", []):
                        if c.get("id") == "front":
                            for s in c.get("slots", []):
                                if s.get("serial"):
                                    saved_front_serials.add(normalize_serial(s["serial"]))
                    if saved_front_serials:
                        break
                except Exception:
                    pass

        ctrl_probe_data: Dict[Tuple[str, int], Dict[str, Any]] = {}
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

                    drive_count = 0
                    enclosures = set()
                    raw_slots_found = []
                    enc_numslots_map: Dict[str, int] = {}
                    enc_wwn_map: Dict[str, str] = {}
                    enc_model_map: Dict[str, str] = {}
                    serials_on_this_ctrl: Set[str] = set()

                    if has_serial:
                        for match in re.finditer(r'Slot\s*#\s*:\s*(\d+)', stdout_text):
                            raw_slots_found.append(int(match.group(1)))
                        for match in re.finditer(r'Enclosure\s*#\s*:\s*(\d+)', stdout_text):
                            enclosures.add(match.group(1).strip())

                        enc_info_blocks = re.split(r'Enclosure information', stdout_text)
                        for e_blk in enc_info_blocks[1:]:
                            e_num_m = re.search(r'Enclosure\s*#\s*:\s*(\d+)', e_blk)
                            n_slots_m = re.search(r'Numslots\s*:\s*(\d+)', e_blk)
                            log_id_m = re.search(r'Logical ID\s*:\s*([0-9a-fA-F:]+)', e_blk)

                            if e_num_m:
                                e_id = e_num_m.group(1).strip()
                                if n_slots_m:
                                    enc_numslots_map[e_id] = int(n_slots_m.group(1).strip())
                                if log_id_m:
                                    clean_wwn = log_id_m.group(1).replace(":", "").strip()
                                    enc_wwn_map[e_id] = f"0x{clean_wwn.lower()}"

                        blocks = re.split(r'(Device is a Hard disk|Enclosure information)', stdout_text)
                        for i in range(1, len(blocks), 2):
                            blk = blocks[i + 1] if (i + 1) < len(blocks) else ""
                            if "Model Number" in blk and "Serial" in blk:
                                drive_count += 1
                                enc_m = re.search(r'Enclosure\s*#\s*:\s*(\d+)', blk)
                                mod_m = re.search(r'Model Number\s*:\s*(.*)', blk)
                                ser_m = re.search(r'Serial (?:No|Number)\s*:\s*(.*)', blk)
                                if ser_m:
                                    s_clean = normalize_serial(ser_m.group(1).strip())
                                    if s_clean and s_clean != "N/A":
                                        serials_on_this_ctrl.add(s_clean)
                                if enc_m and mod_m:
                                    e_id = enc_m.group(1).strip()
                                    m_val = mod_m.group(1).strip()
                                    if cls.is_expander_device(m_val):
                                        enc_model_map[e_id] = m_val

                    ctrl_probe_data[(tool_name, ctrl_idx)] = {
                        "tool_bin": tool_bin,
                        "stdout": stdout_text,
                        "has_serial": has_serial,
                        "drive_count": drive_count,
                        "enclosures": enclosures,
                        "raw_slots": raw_slots_found,
                        "enc_numslots": enc_numslots_map,
                        "enc_wwns": enc_wwn_map,
                        "enc_models": enc_model_map,
                        "serials": serials_on_this_ctrl,
                    }
                except Exception as e:
                    logger.warning(f"Error probing controller {tool_name} index {ctrl_idx}: {e}")

        primary_key: Optional[Tuple[str, int]] = None
        max_score = -1

        for k, pdata in ctrl_probe_data.items():
            if not pdata["has_serial"] or pdata["drive_count"] == 0:
                continue

            score = pdata["drive_count"]

            if saved_front_serials and any(s in saved_front_serials for s in pdata["serials"]):
                score += 1000

            if "1" in pdata["enclosures"]:
                score += 500

            if len(pdata["enclosures"]) > 1:
                score += 200 * len(pdata["enclosures"])

            if score > max_score:
                max_score = score
                primary_key = k

        for (tool_name, ctrl_idx), pdata in ctrl_probe_data.items():
            stdout_text = pdata["stdout"]
            has_serial = pdata["has_serial"]
            is_primary = (tool_name, ctrl_idx) == primary_key
            enc_numslots = pdata.get("enc_numslots", {})
            enc_wwns = pdata.get("enc_wwns", {})
            enc_models = pdata.get("enc_models", {})

            ctrl_obj = DiscoveredController(
                tool=tool_name,
                index=ctrl_idx,
                name=f"Controller {ctrl_idx} ({tool_name.upper()})",
                is_active=has_serial and pdata["drive_count"] > 0,
            )

            if not has_serial:
                controllers.append(ctrl_obj)
                continue

            bus_m = re.search(r'Bus\s*:\s*(\d+)', stdout_text)
            dev_m = re.search(r'Device\s*:\s*(\d+)', stdout_text)
            fn_m = re.search(r'Function\s*:\s*(\d+)', stdout_text)
            ctrl_bdf = f"ctrl{ctrl_idx}"
            if bus_m and dev_m and fn_m:
                ctrl_bdf = f"{int(bus_m.group(1)):02x}:{int(dev_m.group(1)):02x}.{int(fn_m.group(1))}"

            raw_slots_found = pdata["raw_slots"]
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

                    parsed_capacity = enc_numslots.get(enc, 0)
                    exp_wwn_str = enc_wwns.get(enc, "")
                    exp_model_str = enc_models.get(enc, "")

                    enc_tag = exp_wwn_str if exp_wwn_str else f"ctrl{ctrl_idx}_enc{enc}"
                    canonical_addr = f"Enc:{enc_tag} Slot:{raw_slot}"

                    # Primary Head Chassis - Capacity-Aware Classification
                    if is_primary:
                        # 1. Check if enclosure represents internal mid-chassis sleds
                        is_internal_tray = (
                            parsed_capacity == 4
                            or enc == "1"
                            or (raw_slot <= 3 and any("inside" in c.lower() for c in pdata.get("enclosures", set())))
                        )

                        if parsed_capacity >= 24 or (enc == "2" and not is_internal_tray):
                            is_24bay = any(s > 11 for s in raw_slots_found if s != 24) or parsed_capacity >= 24
                            rows = 6 if is_24bay else 3
                            col_num = (raw_slot // rows) + 1
                            row_num = (raw_slot % rows) + 1

                            slot_obj = DiscoveredHardwareSlot(
                                serial=serial,
                                model=model,
                                controller_index=ctrl_idx,
                                controller_tool=tool_name,
                                enclosure_id=enc,
                                enclosure_wwn=exp_wwn_str,
                                enclosure_capacity=24 if is_24bay else 12,
                                enclosure_model=exp_model_str,
                                slot_raw=raw_slot,
                                slot_normalized=raw_slot,
                                bay_label=f"Slot {raw_slot:02d}",
                                compartment_id="front",
                                compartment_name="Front Hot-Swap Bays",
                                is_internal=False,
                                is_external=False,
                                slot_type=SlotType.HOTSWAP_BAY,
                                source=tool_name,
                                col=col_num,
                                row=row_num,
                                has_led=True,
                                illumination_mode=IlluminationMode.OOB_SES,
                                address=canonical_addr,
                            )

                        elif is_internal_tray:
                            internal_idx = (raw_slot - 4) if raw_slot >= 4 else raw_slot
                            slot_obj = DiscoveredHardwareSlot(
                                serial=serial,
                                model=model,
                                controller_index=ctrl_idx,
                                controller_tool=tool_name,
                                enclosure_id="internal",
                                enclosure_wwn=exp_wwn_str,
                                enclosure_capacity=4,
                                enclosure_model="Internal Sleds",
                                slot_raw=raw_slot,
                                slot_normalized=internal_idx,
                                bay_label=f"Inside {internal_idx:02d}",
                                compartment_id="top",
                                compartment_name="Inside Top Sleds (4 Bays)",
                                is_internal=True,
                                is_external=False,
                                slot_type=SlotType.INTERNAL_SLED,
                                source=tool_name,
                                col=internal_idx + 1,
                                row=1,
                                has_led=True,
                                illumination_mode=IlluminationMode.INBAND_PIN11,
                                location_guide=f"Chassis Zone: Mid-Chassis Internal Tray (Top-Lid Blue Activity Bezel) | Sled {internal_idx:02d}",
                                address=f"HBA:{ctrl_bdf} Target:{internal_idx}",
                            )

                        elif parsed_capacity == 12 or enc == "3":
                            rows = 3
                            col_num = (raw_slot // rows) + 1
                            row_num = (raw_slot % rows) + 1

                            slot_obj = DiscoveredHardwareSlot(
                                serial=serial,
                                model=model,
                                controller_index=ctrl_idx,
                                controller_tool=tool_name,
                                enclosure_id=enc,
                                enclosure_wwn=exp_wwn_str,
                                enclosure_capacity=12,
                                enclosure_model=exp_model_str,
                                slot_raw=raw_slot,
                                slot_normalized=raw_slot,
                                bay_label=f"Rear {raw_slot:02d}",
                                compartment_id="rear",
                                compartment_name="Rear Hot-Swap (12 Bays)",
                                is_internal=False,
                                is_external=False,
                                slot_type=SlotType.HOTSWAP_BAY,
                                source=tool_name,
                                col=col_num,
                                row=row_num,
                                has_led=True,
                                illumination_mode=IlluminationMode.OOB_SES,
                                address=canonical_addr,
                            )
                        else:
                            slot_obj = DiscoveredHardwareSlot(
                                serial=serial,
                                model=model,
                                controller_index=ctrl_idx,
                                controller_tool=tool_name,
                                enclosure_id=enc,
                                enclosure_wwn=exp_wwn_str,
                                enclosure_capacity=parsed_capacity or 24,
                                enclosure_model=exp_model_str,
                                slot_raw=raw_slot,
                                slot_normalized=raw_slot,
                                bay_label=f"Slot {raw_slot:02d}",
                                compartment_id=f"enc_{enc}",
                                compartment_name=f"Enclosure {enc}",
                                is_internal=False,
                                is_external=True,
                                slot_type=SlotType.HOTSWAP_BAY,
                                source=tool_name,
                                col=raw_slot + 1,
                                row=1,
                                has_led=True,
                                illumination_mode=IlluminationMode.OOB_SES,
                                address=canonical_addr,
                            )

                    # Secondary External Controller (e.g. SC836, QNAP REXP shelves)
                    else:
                        shelf_id = f"shelf_ctrl{ctrl_idx}_enc{enc}"

                        if "REXP" in exp_model_str or "QNAP" in exp_model_str or "REXP" in stdout_text:
                            shelf_name = f"QNAP REXP-1220U-RP (Controller {ctrl_idx})"
                            capacity = 12
                            rows, cols = 3, 4
                        elif parsed_capacity == 16 or "836" in exp_model_str or "836" in stdout_text:
                            shelf_name = f"Supermicro SC836 16-Bay (Controller {ctrl_idx})"
                            capacity = 16
                            rows, cols = 4, 4
                        elif parsed_capacity >= 24 or "846" in exp_model_str or "847" in exp_model_str:
                            shelf_name = f"Supermicro SC846 24-Bay (Controller {ctrl_idx})"
                            capacity = 24
                            rows, cols = 6, 4
                        elif parsed_capacity == 12 or "826" in exp_model_str:
                            shelf_name = f"Supermicro SC826 12-Bay (Controller {ctrl_idx})"
                            capacity = 12
                            rows, cols = 3, 4
                        else:
                            shelf_name = f"External JBOD (Controller {ctrl_idx})"
                            capacity = parsed_capacity if parsed_capacity > 0 else 12
                            rows = 4 if capacity == 16 else (6 if capacity >= 24 else 3)
                            cols = 4 if capacity in (12, 16, 24) else (capacity // rows)

                        col_num = (raw_slot // rows) + 1
                        row_num = (raw_slot % rows) + 1

                        slot_obj = DiscoveredHardwareSlot(
                            serial=serial,
                            model=model,
                            controller_index=ctrl_idx,
                            controller_tool=tool_name,
                            enclosure_id=enc,
                            enclosure_wwn=exp_wwn_str,
                            enclosure_capacity=capacity,
                            enclosure_model=exp_model_str or model,
                            slot_raw=raw_slot,
                            slot_normalized=raw_slot,
                            bay_label=f"Bay {raw_slot:02d}",
                            compartment_id=shelf_id,
                            compartment_name=shelf_name,
                            is_internal=False,
                            is_external=True,
                            slot_type=SlotType.HOTSWAP_BAY,
                            source=tool_name,
                            col=col_num,
                            row=row_num,
                            has_led=True,
                            illumination_mode=IlluminationMode.OOB_SES,
                            location_guide=f"External JBOD Enclosure {enc} on Controller {ctrl_idx} (Slot {raw_slot:02d})",
                            address=canonical_addr,
                        )

                    discovered.append(slot_obj)

            controllers.append(ctrl_obj)

        return discovered, hba_serials, controllers

    @classmethod
    def scan_motherboard_direct_drives(cls, hba_serials: Set[str]) -> List[DiscoveredHardwareSlot]:
        """
        Discovers motherboard-attached SATA drives, SATADOMs, and PCIe NVMe devices.
        Maps slot_raw to physical SATA port numbers while normalizing slot_normalized
        to 0-indexed compartment positions. Uses dynamic AHCI PCI BDF discovery.
        """
        discovered: List[DiscoveredHardwareSlot] = []
        block_dir = Path("/sys/block")
        if not block_dir.exists():
            return discovered

        primary_ahci_bdf = detect_primary_ahci_pci_bdf()

        satadom_idx = 0
        m2_idx = 0
        rear_boot_idx = 0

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
            real_path_str = ""

            if sys_dev.exists():
                try:
                    real_path_str = str(sys_dev.resolve())
                except Exception:
                    pass

                serial = resolve_block_serial(dev_name)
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

            pci_m = re.search(r'/([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])/', real_path_str)
            pci_bdf = pci_m.group(1) if pci_m else primary_ahci_bdf

            if "nvme" in dev_name:
                ns_m = re.search(r'nvme\d+n(\d+)', dev_name)
                ns_id = int(ns_m.group(1)) if ns_m else (m2_idx + 1)
                canonical_addr = f"NVMe:{pci_bdf} NS:{ns_id}"
                s_type = SlotType.M2_NVME
                label = f"M.2 Slot {m2_idx + 1}"
                c_id = "boot"
                c_name = "Motherboard Boot (M.2 NVMe)"
                is_int = True
                i_mode = IlluminationMode.NONE
                guide = f"Motherboard M.2 PCIe Slot {m2_idx + 1} (Direct header: {canonical_addr})"
                hw_port = ns_id
                norm_idx = m2_idx
                m2_idx += 1

            elif "DOM" in model.upper() or "SATADOM" in model.upper():
                canonical_addr = f"AHCI:{pci_bdf} DOM:{satadom_idx + 1}"
                s_type = SlotType.SATADOM
                label = f"SATADOM {satadom_idx + 1}"
                c_id = "boot"
                c_name = "Motherboard Boot (SATADOM)"
                is_int = True
                i_mode = IlluminationMode.NONE
                guide = f"Motherboard SATA DOM Header {satadom_idx + 1} ({canonical_addr})"
                hw_port = satadom_idx + 1
                norm_idx = satadom_idx
                satadom_idx += 1

            else:
                ata_port_num = -1
                ata_m = re.search(r'/ata(\d+)/', real_path_str)
                if ata_m:
                    ata_idx = ata_m.group(1)
                    port_no_file = Path(f"/sys/class/ata_port/ata{ata_idx}/port_no")
                    if port_no_file.exists():
                        try:
                            ata_port_num = int(port_no_file.read_text().strip())
                        except Exception:
                            pass

                if ata_port_num < 0:
                    tgt_m = re.search(r'target(\d+):', real_path_str)
                    ata_port_num = int(tgt_m.group(1)) if tgt_m else rear_boot_idx

                canonical_addr = f"AHCI:{pci_bdf} Port:{ata_port_num}"
                s_type = SlotType.HOTSWAP_BAY
                label = f"Rear Boot-{rear_boot_idx} (SATA)"
                c_id = "rear"
                c_name = "Rear Boot Sleds (Motherboard SATA)"
                is_int = False
                i_mode = IlluminationMode.INBAND_PIN11
                guide = f"Rear Boot Sled Bracket (Caddy {rear_boot_idx} • {canonical_addr}) - Activity Strobe Enabled"
                hw_port = ata_port_num
                norm_idx = rear_boot_idx
                rear_boot_idx += 1

            discovered.append(
                DiscoveredHardwareSlot(
                    serial=serial,
                    model=model,
                    controller_index=99,
                    controller_tool="onboard",
                    enclosure_id="onboard_direct",
                    slot_raw=hw_port,
                    slot_normalized=norm_idx,
                    bay_label=label,
                    compartment_id=c_id,
                    compartment_name=c_name,
                    is_internal=is_int,
                    is_external=False,
                    slot_type=s_type,
                    source="onboard_direct",
                    device_name=dev_name,
                    device_path=f"/dev/{dev_name}",
                    has_led=(i_mode != IlluminationMode.NONE),
                    illumination_mode=i_mode,
                    location_guide=guide,
                    address=canonical_addr,
                )
            )

        return discovered

    @classmethod
    def scan_all_hardware(cls) -> Tuple[List[DiscoveredHardwareSlot], List[DiscoveredController]]:
        """
        Master authoritative multi-controller hardware scanner.
        Intelligently merges SES backplane slots and LSI controller slots, guaranteeing that
        secondary controllers and external expansion shelves are preserved.
        """
        ses_slots, ses_serials = cls.scan_sysfs_ses_enclosures()
        lsi_slots, hba_serials, controllers = cls.scan_lsi_controllers()

        all_live: List[DiscoveredHardwareSlot] = []
        seen_serials: Set[str] = set()

        for s in ses_slots:
            all_live.append(s)
            if s.serial:
                seen_serials.add(s.serial.upper())

        for s in lsi_slots:
            s_sn = s.serial.upper() if s.serial else ""
            if s_sn and any(serials_match(s_sn, seen) for seen in seen_serials):
                continue
            all_live.append(s)
            if s_sn:
                seen_serials.add(s_sn)

        onboard_slots = cls.scan_motherboard_direct_drives(seen_serials)
        for s in onboard_slots:
            all_live.append(s)
            if s.serial:
                seen_serials.add(s.serial.upper())

        onboard_sata_cnt = sum(1 for s in onboard_slots if s.compartment_id == "rear")
        if onboard_sata_cnt > 0 and not any(c.tool == "ahci" for c in controllers):
            controllers.append(
                DiscoveredController(
                    tool="ahci",
                    index=0,
                    name="Intel/AMD SATA Controller [AHCI]",
                    is_active=True,
                    drive_count=onboard_sata_cnt,
                    enclosures={"Motherboard SATA (Rear Boot)"}
                )
            )

        return all_live, controllers

    @classmethod
    def auto_detect_chassis(
        cls,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry]
    ) -> Tuple[Optional[ChassisConfig], str]:
        from src.core.chassis.catalog import ChassisCatalog

        all_live, controllers = cls.scan_all_hardware()
        if not all_live:
            return None, "No hardware storage controllers or drives detected."

        active_slots = [s for s in all_live if s.source != "onboard_direct"]
        onboard_slots = [s for s in all_live if s.source == "onboard_direct"]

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

        front_count = sum(1 for s in active_slots if s.compartment_id == "front" and not s.is_external)
        rear_count = sum(1 for s in active_slots if s.compartment_id == "rear" and not s.is_external) + sum(1 for s in onboard_slots if s.compartment_id == "rear")
        top_count = sum(1 for s in active_slots if s.compartment_id == "top" and not s.is_external)
        nvme_count = sum(1 for s in onboard_slots if s.slot_type == SlotType.M2_NVME)

        rec_msg = ""
        if (front_count > 12 and rear_count > 0) or any(s.enclosure_id == "3" or "30" in s.enclosure_id for s in active_slots if not s.is_external):
            cfg = ChassisCatalog.get_preset_by_id("supermicro_sc847_36bay")
            rec_msg = "Detected Supermicro 36-Bay 4U Chassis (SC847: 24 Front + 12 Rear)."

        elif top_count > 0 or (front_count <= 12 and rear_count >= 2):
            cfg = ChassisCatalog.get_preset_by_id("supermicro_cse829_12_4_2")
            rec_msg = "Detected Supermicro CSE829 2U Chassis (12 Front + 4 Mid Sleds + 2 Rear Boot)."

        elif "dell" in dmi_vendor or "r740xd" in dmi_product:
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
            rec_msg = f"Detected Dell PowerEdge Server ({cfg.model_name if cfg else 'R740xd'})."
        else:
            total_drives = len(active_slots) + len(onboard_slots)
            if total_drives <= 8:
                cfg = ChassisCatalog.get_preset_by_id("generic_8bay_2u")
            elif total_drives <= 16:
                cfg = ChassisCatalog.get_preset_by_id("generic_16bay_3u")
            else:
                cfg = ChassisCatalog.get_preset_by_id("generic_24bay_4u")
            rec_msg = f"Matched layout for {total_drives} physical drives ({cfg.model_name if cfg else 'Generic'})."

        if not cfg:
            cfg = ChassisCatalog.get_preset_by_id("supermicro_cse829_12_4_2")

        if cfg is None:
            return None, "No chassis preset is available for the detected hardware."

        cls.populate_chassis_with_hardware(cfg, active_slots, onboard_slots, disks)
        cfg.compartments = [c for c in cfg.compartments if not (c.is_internal and c.occupied_count == 0)]

        # Dynamically append any detected external expansion shelves
        external_slots = [s for s in active_slots if s.is_external or s.compartment_id.startswith("shelf_")]
        external_comp_ids = {s.compartment_id for s in external_slots}

        if external_comp_ids:
            ext_names = []
            for ext_id in sorted(external_comp_ids):
                if any(c.id == ext_id for c in cfg.compartments):
                    continue

                shelf_slots = [s for s in external_slots if s.compartment_id == ext_id]
                shelf_slots.sort(key=lambda x: x.slot_raw)
                shelf_name = shelf_slots[0].compartment_name if shelf_slots else "External JBOD Shelf"
                capacity = shelf_slots[0].enclosure_capacity if (shelf_slots and shelf_slots[0].enclosure_capacity > 0) else 12

                # QNAP 12-Bay 2U (3x4 Bottom-Left Row-Major)
                if "QNAP" in shelf_name or "REXP" in shelf_name:
                    s_rows, s_cols = 3, 4
                    shelf_bay_slots = [
                        BaySlot(
                            slot_id=f"Bay {(row_idx * 4) + col_idx + 1:02d}",
                            slot_type=SlotType.HOTSWAP_BAY,
                            has_led=True,
                            illumination_mode=IlluminationMode.OOB_SES,
                            location_guide=f"{shelf_name} Bay {(row_idx * 4) + col_idx + 1:02d}",
                        )
                        for row_idx in reversed(range(3))
                        for col_idx in range(4)
                    ]
                # Supermicro SC836 16-Bay (4x4 Column-Major)
                elif capacity == 16 or "836" in shelf_name:
                    s_rows, s_cols = 4, 4
                    shelf_bay_slots = [
                        BaySlot(
                            slot_id=f"Slot {(c * 4) + r:02d}",
                            slot_type=SlotType.HOTSWAP_BAY,
                            has_led=True,
                            illumination_mode=IlluminationMode.OOB_SES,
                            location_guide=f"Supermicro SC836 Slot {(c * 4) + r:02d}",
                        )
                        for r in reversed(range(4))
                        for c in range(4)
                    ]
                elif capacity == 24 or "846" in shelf_name:
                    s_rows, s_cols = 6, 4
                    shelf_bay_slots = [
                        BaySlot(
                            slot_id=f"Slot {(c * 6) + r:02d}",
                            slot_type=SlotType.HOTSWAP_BAY,
                            has_led=True,
                            illumination_mode=IlluminationMode.OOB_SES,
                            location_guide=f"Supermicro SC846 Slot {(c * 6) + r:02d}",
                        )
                        for r in reversed(range(6))
                        for c in range(4)
                    ]
                elif capacity == 12 or "826" in shelf_name:
                    s_rows, s_cols = 3, 4
                    shelf_bay_slots = [
                        BaySlot(
                            slot_id=f"Slot {(c * 3) + r:02d}",
                            slot_type=SlotType.HOTSWAP_BAY,
                            has_led=True,
                            illumination_mode=IlluminationMode.OOB_SES,
                            location_guide=f"Supermicro SC826 Slot {(c * 3) + r:02d}",
                        )
                        for r in reversed(range(3))
                        for c in range(4)
                    ]
                else:
                    s_rows = 4 if capacity >= 24 else (3 if capacity >= 12 else 1)
                    s_cols = (capacity // s_rows) if s_rows > 1 else max(1, capacity)
                    shelf_bay_slots = [
                        BaySlot(
                            slot_id=f"Slot {idx:02d}",
                            slot_type=SlotType.HOTSWAP_BAY,
                            has_led=True,
                            illumination_mode=IlluminationMode.OOB_SES,
                        )
                        for idx in range(capacity)
                    ]

                for b_slot in shelf_bay_slots:
                    m = re.search(r'\d+', b_slot.slot_id)
                    s_num = int(m.group(0)) if m else -1
                    hw_target = (s_num - 1) if ("QNAP" in shelf_name or "REXP" in shelf_name) else s_num
                    s_match = next((s for s in shelf_slots if s.slot_raw == hw_target), None)
                    if s_match:
                        cls._assign_slot(b_slot, s_match, {}, disks)

                ext_comp = Compartment(
                    id=ext_id,
                    name=shelf_name,
                    is_external=True,
                    is_powered_on=True,
                    enclosure_wwn=shelf_slots[0].enclosure_wwn if shelf_slots else "",
                    rows=s_rows,
                    cols=s_cols,
                    slots=shelf_bay_slots,
                    illumination_mode=IlluminationMode.OOB_SES,
                )
                cfg.compartments.append(ext_comp)
                ext_names.append(shelf_name)

            if ext_names:
                rec_msg += f" + Detected {len(ext_names)} Expansion Shelf ({', '.join(ext_names)} with {len(external_slots)} active drives)."

        return cfg, rec_msg

    @classmethod
    def populate_chassis_with_hardware(
        cls,
        chassis: ChassisConfig,
        hw_slots: List[DiscoveredHardwareSlot],
        onboard_slots: List[DiscoveredHardwareSlot],
        disks: List[DiskTelemetry]
    ) -> int:
        """
        Binds physical drives to layout bays using immutable hardware addresses and hardware slot indices,
        completely decoupled from cosmetic slot_id labels.
        """
        disk_map: Dict[str, DiskTelemetry] = {}
        for d in disks:
            if d.serial:
                clean = normalize_serial(d.serial)
                if clean:
                    disk_map[clean] = d

        mapped_count = 0

        front_by_slot = {s.slot_normalized: s for s in hw_slots if s.compartment_id == "front" and not s.is_external}
        rear_by_slot = {s.slot_normalized: s for s in hw_slots if s.compartment_id == "rear" and not s.is_external}

        top_candidates = [s for s in hw_slots if s.compartment_id == "top" and not s.is_external]
        top_candidates.sort(key=lambda x: x.slot_raw)

        rear_candidates = [s for s in hw_slots if s.compartment_id == "rear" and not s.is_external]
        if not rear_candidates:
            rear_candidates = [s for s in onboard_slots if s.compartment_id == "rear"]
        rear_candidates.sort(key=lambda x: x.slot_normalized)

        boot_candidates = [ob for ob in onboard_slots if ob.compartment_id == "boot"]
        boot_candidates.sort(key=lambda x: x.slot_normalized)

        ext_by_comp_and_slot: Dict[Tuple[str, int], DiscoveredHardwareSlot] = {
            (s.compartment_id, s.slot_raw): s for s in hw_slots if s.is_external or s.compartment_id.startswith("shelf_")
        }

        for comp in chassis.compartments:
            for s in hw_slots:
                if s.compartment_id == comp.id and s.enclosure_wwn:
                    comp.enclosure_wwn = s.enclosure_wwn
                    break

            all_nums = [int(m.group(0)) for s in comp.slots if (m := re.search(r'\d+', s.slot_id))]
            is_zero_indexed = (min(all_nums) == 0) if all_nums else True

            # 1. Front Compartment (1:1 Hardware slot index binding)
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

            # 2. Mid-Chassis Internal Compartment (Sequential physical port mapping)
            elif comp.id == "top":
                for idx, slot in enumerate(comp.slots):
                    if idx < len(top_candidates):
                        cls._assign_slot(slot, top_candidates[idx], disk_map, disks)
                        mapped_count += 1
                    else:
                        cls._clear_slot(slot)

            # 3. Rear Compartment (Sequential or slot index mapping)
            elif comp.id == "rear":
                if len(comp.slots) > 4 and all_nums:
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
                    for idx, slot in enumerate(comp.slots):
                        if idx < len(rear_candidates):
                            cls._assign_slot(slot, rear_candidates[idx], disk_map, disks)
                            mapped_count += 1
                        else:
                            cls._clear_slot(slot)

            # 4. Internal Boot Compartment (M.2 NVMe / SATADOM)
            elif comp.id in ("boot", "dom"):
                for idx, slot in enumerate(comp.slots):
                    if idx < len(boot_candidates):
                        cls._assign_slot(slot, boot_candidates[idx], disk_map, disks)
                        mapped_count += 1
                    else:
                        cls._clear_slot(slot)

            # 5. External Expansion Shelves (QNAP / SC836 / JBODs)
            elif comp.is_external or comp.id.startswith("shelf_"):
                for slot_pos, slot in enumerate(comp.slots):
                    m = re.search(r'\d+', slot.slot_id)
                    s_val = int(m.group(0)) if m else slot_pos
                    slot_target_idx = (s_val - 1) if ("QNAP" in comp.name or "REXP" in comp.name) else (s_val if is_zero_indexed else s_val - 1)

                    target_hw = ext_by_comp_and_slot.get((comp.id, slot_target_idx))
                    if not target_hw:
                        target_hw = next((s for s in hw_slots if s.address and s.address == slot.address), None)

                    if target_hw:
                        cls._assign_slot(slot, target_hw, disk_map, disks)
                        mapped_count += 1
                    else:
                        cls._clear_slot(slot)

        return mapped_count

    @staticmethod
    def _assign_slot(slot: BaySlot, hw: DiscoveredHardwareSlot, disk_map: Dict[str, DiskTelemetry], all_disks: List[DiskTelemetry]):
        clean_sn = normalize_serial(hw.serial)
        slot.serial = clean_sn
        slot.model = hw.model.strip()
        slot.address = hw.address or f"Enc:{hw.enclosure_id} Slot:{hw.slot_raw}"
        slot.slot_type = hw.slot_type
        slot.has_led = hw.has_led
        slot.illumination_mode = hw.illumination_mode
        slot.location_guide = hw.location_guide

        matched_d = disk_map.get(clean_sn)
        if not matched_d and clean_sn:
            for d in all_disks:
                if serials_match(clean_sn, d.serial):
                    matched_d = d
                    break

        if not matched_d and hw.device_name:
            for d in all_disks:
                if d.name == hw.device_name:
                    matched_d = d
                    break

        if matched_d:
            slot.device_path = matched_d.device_path
            slot.model = matched_d.model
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
        slot.illumination_mode = IlluminationMode.NONE
        slot.location_guide = ""
        slot.led_color = "grey"
