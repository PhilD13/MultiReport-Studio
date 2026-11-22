"""
src/core/chassis/locator.py
Enterprise Hardware & Backplane Scanner matching map_disks.py logic.
Scans SCSI Enclosure Services (SES), cascaded SAS2/SAS3 expanders,
internal sleds, direct motherboard storage, and manages physical bay LED blinking.
Updated to stamp permanent, immutable hardware addresses on all discovered slots.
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


@dataclass
class DiscoveredHardwareSlot:
    """Represents a physical drive bay discovered via controller telemetry."""
    serial: str
    model: str
    controller_index: int = 0
    controller_tool: str = "ses"
    enclosure_id: str = ""
    enclosure_wwn: str = ""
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
    device_path: str = ""
    capacity: str = ""
    pool: str = ""
    has_led: bool = True
    illumination_mode: IlluminationMode = IlluminationMode.OOB_SES
    topology_group_id: str = ""
    location_guide: str = ""
    address: str = ""  # Canonical, immutable hardware address (e.g. Enc:WWN-... Slot:00)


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
        """Controls physical drive caddy identify/locate LED with strict enclosure isolation."""
        val_str = "1" if state else "0"
        action_name = "ON" if state else "OFF"

        if enclosure_id in ("internal", "onboard_direct") or enclosure_id.startswith("AHCI:") or enclosure_id.startswith("HBA:"):
            if not device_name:
                return False, f"Slot {slot_num} has no attached drive to strobe."
            return cls.execute_activity_strobe(device_name, state)

        # Normalize enclosure ID (strip Enc: or WWN prefixes if passed from canonical address)
        clean_enc = enclosure_id
        if clean_enc.startswith("Enc:"):
            clean_enc = clean_enc.replace("Enc:", "").strip()

        target_enc_id = clean_enc
        target_slot_dir: Optional[Path] = None
        target_slot_num = slot_num

        # 1. Match directly from device block link if available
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

        # 2. Match by Enclosure WWN or sysfs enclosure directory name
        if not target_slot_dir and target_enc_id and target_enc_id not in ("internal", "onboard_direct"):
            enc_root = Path("/sys/class/enclosure")
            if enc_root.exists():
                for enc_dir in enc_root.iterdir():
                    if not enc_dir.is_dir():
                        continue
                    # Check WWN match
                    wwn_file = enc_dir / "id"
                    dir_wwn = wwn_file.read_text().strip() if wwn_file.exists() else ""
                    if enc_dir.name == target_enc_id or (dir_wwn and target_enc_id in dir_wwn) or (dir_wwn and dir_wwn in target_enc_id):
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

        if not target_slot_dir and not target_enc_id:
            return False, f"No physical enclosure hardware found managing drive /dev/{device_name or 'unknown'}."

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
        Processes real physical SAS expanders (BPN-, SAS2X, SAS3X) and LSI direct sleds.
        Stamps permanent canonical addresses: Enc:<WWN> Slot:<slot_num>
        """
        discovered: List[DiscoveredHardwareSlot] = []
        seen_serials: Set[str] = set()
        enc_root = Path("/sys/class/enclosure")
        if not enc_root.exists():
            return discovered, seen_serials

        block_dir = Path("/sys/block")
        dev_hbtl_map: Dict[str, Tuple[str, str]] = {}  # { "host:target": (dev_name, pci_bdf) }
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

        for enc_dir in sorted(enc_root.iterdir()):
            if not enc_dir.is_dir():
                continue

            enc_id = enc_dir.name
            m_h = re.match(r'^([0-9]+):', enc_id)
            host_num = int(m_h.group(1)) if m_h else -1

            dev_sysfs = enc_dir / "device"
            vendor = (dev_sysfs / "vendor").read_text().strip() if (dev_sysfs / "vendor").exists() else ""
            model = (dev_sysfs / "model").read_text().strip() if (dev_sysfs / "model").exists() else ""

            # Read permanent backplane WWN if exposed by kernel/expander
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

            # Skip virtual AHCI SGPIO endpoints that have no drives on their SCSI host
            if is_ahci_sgpio:
                continue

            components_cnt = int((enc_dir / "components").read_text().strip()) if (enc_dir / "components").exists() else 0
            illum_mode = IlluminationMode.OOB_SES

            if components_cnt >= 24:
                c_id, c_name = "front", "Front Hot-Swap (24 Bays)"
                rows, cols = 6, 4
            elif components_cnt == 12 and ("30" in enc_id or "expander" in enc_id or host_num == 8):
                c_id, c_name = "rear", "Rear Hot-Swap (12 Bays)"
                rows, cols = 3, 4
            elif components_cnt == 12:
                c_id, c_name = "front", "Front Hot-Swap (12 Bays)"
                rows, cols = 3, 4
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

                # Canonical SES address
                enc_tag = enc_wwn if enc_wwn else enc_id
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
                            slot_raw=hw_slot,
                            slot_normalized=hw_slot,
                            bay_label=f"Slot {hw_slot:02d}",
                            compartment_id=c_id,
                            compartment_name=c_name,
                            col=col_num,
                            row=row_num,
                            device_name=attached_dev,
                            device_path=f"/dev/{attached_dev}",
                            has_led=has_locate,
                            illumination_mode=illum_mode,
                            address=canonical_addr,
                        )
                    )

        # Direct-attached internal LSI sleds (Neo 4 inside sleds on targets 0..3)
        lsi_expander_hosts = {s.controller_index for s in discovered if s.controller_tool == "ses" and ("SAS" in s.model or "front" in s.compartment_id)}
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
                        name=f"Controller {ctrl_idx} ({tool_name.upper()})",
                        is_active=has_serial,
                    )

                    if not has_serial:
                        controllers.append(ctrl_obj)
                        continue

                    # Attempt to extract Bus, Device, Function for BDF address
                    bus_m = re.search(r'Bus\s*:\s*(\d+)', stdout_text)
                    dev_m = re.search(r'Device\s*:\s*(\d+)', stdout_text)
                    fn_m = re.search(r'Function\s*:\s*(\d+)', stdout_text)
                    ctrl_bdf = f"ctrl{ctrl_idx}"
                    if bus_m and dev_m and fn_m:
                        ctrl_bdf = f"{int(bus_m.group(1)):02x}:{int(dev_m.group(1)):02x}.{int(fn_m.group(1))}"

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
                                    illumination_mode=IlluminationMode.OOB_SES,
                                    address=f"Enc:{enc} Slot:{raw_slot}",
                                )

                            elif enc == "1":
                                internal_idx = (raw_slot - 4) if raw_slot >= 4 else raw_slot
                                slot_obj = DiscoveredHardwareSlot(
                                    serial=serial,
                                    model=model,
                                    controller_index=ctrl_idx,
                                    controller_tool=tool_name,
                                    enclosure_id="internal",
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
                                    illumination_mode=IlluminationMode.INBAND_PIN11,
                                    location_guide=f"Chassis Zone: Mid-Chassis Internal Tray (Top-Lid Blue Activity Bezel) | Sled {internal_idx:02d}",
                                    address=f"HBA:{ctrl_bdf} Target:{internal_idx}",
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
                                    illumination_mode=IlluminationMode.OOB_SES,
                                    address=f"Enc:{enc} Slot:{raw_slot}",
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
                                    illumination_mode=IlluminationMode.NONE,
                                    address=f"Enc:{enc} Slot:{raw_slot}",
                                )

                            discovered.append(slot_obj)

                    controllers.append(ctrl_obj)

                except Exception as e:
                    logger.error(f"Error inspecting {tool_name} controller index {ctrl_idx}: {e}")

        return discovered, hba_serials, controllers

    @classmethod
    def scan_motherboard_direct_drives(cls, hba_serials: Set[str]) -> List[DiscoveredHardwareSlot]:
        """
        Discovers motherboard-attached SATA drives, SATADOMs, and PCIe NVMe devices.
        Queries /sys/class/ata_port/ataX/port_no to determine true physical SATA port numbers.
        """
        discovered: List[DiscoveredHardwareSlot] = []
        block_dir = Path("/sys/block")
        if not block_dir.exists():
            return discovered

        satadom_idx = 1
        m2_idx = 1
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

            # Extract PCI BDF from sysfs path
            pci_m = re.search(r'/([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])/', real_path_str)
            pci_bdf = pci_m.group(1) if pci_m else "0000:00:1f.2"

            if "nvme" in dev_name:
                ns_m = re.search(r'nvme\d+n(\d+)', dev_name)
                ns_id = int(ns_m.group(1)) if ns_m else m2_idx
                canonical_addr = f"NVMe:{pci_bdf} NS:{ns_id}"
                s_type = SlotType.M2_NVME
                label = f"M.2 Slot {m2_idx}"
                c_id = "boot"
                c_name = "Motherboard Boot (M.2 NVMe)"
                is_int = True
                i_mode = IlluminationMode.NONE
                guide = f"Motherboard M.2 PCIe Slot {m2_idx} (Direct header: {canonical_addr})"
                m2_idx += 1
                hw_port = ns_id

            elif "DOM" in model.upper() or "SATADOM" in model.upper():
                canonical_addr = f"AHCI:{pci_bdf} DOM:{satadom_idx}"
                s_type = SlotType.SATADOM
                label = f"SATADOM {satadom_idx}"
                c_id = "boot"
                c_name = "Motherboard Boot (SATADOM)"
                is_int = True
                i_mode = IlluminationMode.NONE
                guide = f"Motherboard SATA DOM Header {satadom_idx} ({canonical_addr})"
                satadom_idx += 1
                hw_port = satadom_idx

            else:
                # SATA drive on motherboard AHCI header (e.g. Neo rear boot SSDs)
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

                # If port_no not directly found, derive from target index or fallback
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
                rear_boot_idx += 1

            discovered.append(
                DiscoveredHardwareSlot(
                    serial=serial,
                    model=model,
                    controller_index=99,
                    controller_tool="onboard",
                    enclosure_id="onboard_direct",
                    slot_raw=hw_port,
                    slot_normalized=hw_port,
                    bay_label=label,
                    compartment_id=c_id,
                    compartment_name=c_name,
                    is_internal=is_int,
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
        rear_count = sum(1 for s in active_slots if s.compartment_id == "rear") + sum(1 for s in onboard_slots if s.compartment_id == "rear")
        top_count = sum(1 for s in active_slots if s.compartment_id == "top")
        nvme_count = sum(1 for s in onboard_slots if s.slot_type == SlotType.M2_NVME)

        if (front_count > 12 and rear_count > 0) or any(s.enclosure_id == "3" or "30" in s.enclosure_id for s in active_slots):
            cfg = ChassisCatalog.get_preset_by_id("supermicro_sc847_36bay")
            if cfg:
                cls.populate_chassis_with_hardware(cfg, active_slots, onboard_slots, disks)
                cfg.compartments = [c for c in cfg.compartments if not (c.is_internal and c.occupied_count == 0)]
                return cfg, "Detected Supermicro 36-Bay 4U Chassis (SC847: 24 Front + 12 Rear)."

        elif top_count > 0 or (front_count <= 12 and rear_count >= 2):
            cfg = ChassisCatalog.get_preset_by_id("supermicro_cse829_12_4_2")
            if cfg:
                cls.populate_chassis_with_hardware(cfg, active_slots, onboard_slots, disks)
                cfg.compartments = [c for c in cfg.compartments if not (c.is_internal and c.occupied_count == 0)]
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
                cfg.compartments = [c for c in cfg.compartments if not (c.is_internal and c.occupied_count == 0)]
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
        cfg.compartments = [c for c in cfg.compartments if not (c.is_internal and c.occupied_count == 0)]
        return cfg, f"Matched layout for {total_drives} physical drives ({cfg.model_name})."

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

        front_by_slot = {s.slot_normalized: s for s in hw_slots if s.compartment_id == "front" or s.enclosure_id == "2"}
        rear_by_slot = {s.slot_normalized: s for s in hw_slots if s.compartment_id == "rear" or s.enclosure_id == "3"}

        top_candidates = [s for s in hw_slots if s.compartment_id == "top" or s.enclosure_id == "1"]
        top_candidates.sort(key=lambda x: x.slot_raw)

        rear_candidates = [s for s in hw_slots if s.compartment_id == "rear" or s.enclosure_id == "3"]
        if not rear_candidates:
            rear_candidates = [s for s in onboard_slots if s.compartment_id == "rear"]
        rear_candidates.sort(key=lambda x: x.slot_raw)

        boot_candidates = [ob for ob in onboard_slots if ob.compartment_id == "boot"]
        boot_candidates.sort(key=lambda x: x.slot_raw)

        for comp in chassis.compartments:
            # Bind compartment enclosure WWN if discovered
            for s in hw_slots:
                if s.compartment_id == comp.id and s.enclosure_wwn:
                    comp.enclosure_wwn = s.enclosure_wwn
                    break

            all_nums = [int(m.group(0)) for s in comp.slots if (m := re.search(r'\d+', s.slot_id))]
            is_zero_indexed = (min(all_nums) == 0) if all_nums else True

            # 1. FRONT COMPARTMENT (1:1 Hardware slot index binding)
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

            # 2. MID-CHASSIS INTERNAL COMPARTMENT (Sequential physical port mapping)
            elif comp.id == "top":
                for idx, slot in enumerate(comp.slots):
                    if idx < len(top_candidates):
                        cls._assign_slot(slot, top_candidates[idx], disk_map, disks)
                        mapped_count += 1
                    else:
                        cls._clear_slot(slot)

            # 3. REAR COMPARTMENT (Adaptive mapping)
            elif comp.id == "rear":
                # Multi-bay active rear backplane with numeric slots (SC847)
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
                    # 2-bay rear boot sled (CSE829)
                    for idx, slot in enumerate(comp.slots):
                        if idx < len(rear_candidates):
                            cls._assign_slot(slot, rear_candidates[idx], disk_map, disks)
                            mapped_count += 1
                        else:
                            cls._clear_slot(slot)

            # 4. INTERNAL BOOT COMPARTMENT (M.2 NVMe / SATADOM)
            elif comp.id in ("boot", "dom"):
                for idx, slot in enumerate(comp.slots):
                    if idx < len(boot_candidates):
                        cls._assign_slot(slot, boot_candidates[idx], disk_map, disks)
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

        # Match by clean serial number
        matched_d = disk_map.get(clean_sn)

        # Match by fuzzy serial number
        if not matched_d and clean_sn:
            for d in all_disks:
                if serials_match(clean_sn, d.serial):
                    matched_d = d
                    break

        # Match by device name (/dev/sdq)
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
