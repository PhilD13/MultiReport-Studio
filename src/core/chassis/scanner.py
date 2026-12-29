"""
src/core/chassis/scanner.py
Single-Responsibility Hardware Probe for TrueNAS SCALE and Linux storage servers.
Gathers hardware controllers, SAS expander backplanes, and block devices into an immutable,
strongly typed HardwareTopologySnapshot without touching UI code or modifying layout state.
Supports both synchronous probing and non-blocking execution via asyncio.to_thread().
Dynamically discovers PCIe AHCI controllers and correlates front/rear expander topologies
without hardcoded server-specific host numbers or PCI addresses.
"""

import os
import re
import sys
import json
import shutil
import socket
import asyncio
import subprocess
import logging
from pathlib import Path
from datetime import datetime
from typing import List, Dict, Tuple, Optional, Set, Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from src.core.chassis.models_hardware import (
    HardwareTopologySnapshot,
    ControllerDevice,
    EnclosureDevice,
    DiscoveredDrive,
    normalize_serial,
    normalize_wwn,
)
from src.core.chassis.models import SlotType, IlluminationMode

logger = logging.getLogger("multireport.chassis.scanner")


class HardwareScanner:
    """
    Dedicated hardware scanner that probes kernel sysfs, SCSI generic nodes,
    and HBA CLI tools, returning clean HardwareTopologySnapshot objects.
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
        "/app",
    ]

    EXPANDER_PATTERNS = ["SAS2X", "SAS3X", "EXPANDER", "ENCLOSURE"]

    @classmethod
    def find_tool(cls, tool_name: str) -> Optional[str]:
        """Locates binary in system PATH, host mounts, or application directories."""
        cmd = shutil.which(tool_name)
        if cmd and os.access(cmd, os.X_OK):
            return cmd
        for base in cls.SEARCH_PATHS:
            cand = Path(base) / tool_name
            if cand.exists() and os.access(cand, os.X_OK):
                return str(cand)
        return None

    @staticmethod
    def is_expansion_unit(model: str) -> bool:
        """True for products that only exist as external JBODs, never as a server's head chassis."""
        return "REXP" in model.upper()

    @classmethod
    def map_direct_attached_sas_drives(cls, block_dir: Path) -> Dict[str, Tuple[int, int]]:
        """Maps serial -> (host, phy) for drives cabled straight to a SAS HBA, with no expander between."""
        drives: Dict[str, Tuple[int, int]] = {}
        if not block_dir.exists():
            return drives
        for dev_entry in block_dir.iterdir():
            sys_dev = dev_entry / "device"
            if not dev_entry.name.startswith("sd") or not sys_dev.exists():
                continue
            real_path = str(sys_dev.resolve())
            port_m = re.search(r'^(.*/host(\d+)/port-\d+:\d+)/end_device-', real_path)
            if not port_m:
                continue
            phys = [int(p.name.rsplit(":", 1)[1]) for p in Path(port_m.group(1)).glob("phy-*")]
            serial = normalize_serial(cls.resolve_block_serial(dev_entry.name)) if phys else ""
            if serial:
                drives[serial] = (int(port_m.group(2)), min(phys))
        return drives

    @classmethod
    def is_expander_device(cls, model: str) -> bool:
        """Determines if a discovered device string represents a backplane expander management chip."""
        m_upper = model.upper()
        return any(p in m_upper for p in cls.EXPANDER_PATTERNS)

    @classmethod
    def read_scsi_vpd_page80(cls, dev_name: str) -> Optional[str]:
        """Reads ASCII Unit Serial Number directly from kernel SCSI VPD Page 0x80."""
        for p in (
            Path(f"/sys/block/{dev_name}/device/vpd_pg80"),
            Path(f"/sys/class/block/{dev_name}/device/vpd_pg80"),
        ):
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

    @classmethod
    def resolve_block_serial(cls, dev_name: str) -> str:
        """Resolves authoritative drive serial across VPD Page 0x80, sysfs, and lsblk."""
        vpd_sn = cls.read_scsi_vpd_page80(dev_name)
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

    @classmethod
    def get_controller_indexes(cls, tool_bin: str) -> List[int]:
        """Dynamically extracts numeric controller indexes using '<tool> list'."""
        indexes: List[int] = []
        try:
            proc = subprocess.run([tool_bin, "list"], capture_output=True, text=True, timeout=10)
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
    def build_lsscsi_enclosure_map(cls) -> Dict[int, str]:
        """
        Parses lsscsi -g to map SCSI host numbers directly to their enclosure SCSI generic nodes.
        Example: [14:0:9:0] enclosu QNAP REXP-1220U-RP ... /dev/sg21 -> { 14: "/dev/sg21" }
        """
        enc_map: Dict[int, str] = {}
        if not shutil.which("lsscsi"):
            return enc_map

        rc, out = subprocess.getstatusoutput("lsscsi -g")
        if rc == 0:
            for line in out.splitlines():
                if "enclosu" in line.lower():
                    m_host = re.search(r'\[(\d+):', line)
                    m_sg = re.search(r'(/dev/sg\d+)', line)
                    if m_host and m_sg:
                        enc_map[int(m_host.group(1))] = m_sg.group(1)
        return enc_map

    @classmethod
    def detect_primary_ahci_pci_bdf(cls) -> str:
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

    @classmethod
    def scan_sync(cls) -> HardwareTopologySnapshot:
        """
        Executes synchronous hardware enumeration across all kernel, HBA, and SCSI buses.
        Guarantees that secondary controllers and external expansion shelves are preserved.
        """
        snapshot = HardwareTopologySnapshot(
            hostname=socket.gethostname() or "truenas"
        )

        lsscsi_enc_map = cls.build_lsscsi_enclosure_map()
        enc_root = Path("/sys/class/enclosure")
        block_dir = Path("/sys/block")
        primary_ahci_bdf = cls.detect_primary_ahci_pci_bdf()

        direct_sas_phys = cls.map_direct_attached_sas_drives(block_dir)

        # -------------------------------------------------------------
        # 1. SCAN SYSFS SCSI ENCLOSURES (/sys/class/enclosure/)
        # -------------------------------------------------------------
        enclosure_devices: List[EnclosureDevice] = []
        ses_drives: List[DiscoveredDrive] = []
        seen_serials: Set[str] = set()

        if enc_root.exists():
            # Identify primary host by component capacity; expansion units are never the head chassis.
            host_component_counts: Dict[int, int] = {}
            for enc_dir in enc_root.iterdir():
                if not enc_dir.is_dir():
                    continue
                m_h = re.match(r'^([0-9]+):', enc_dir.name)
                model_file = enc_dir / "device" / "model"
                if m_h and not (model_file.exists() and cls.is_expansion_unit(model_file.read_text())):
                    h_num = int(m_h.group(1))
                    c_cnt = int((enc_dir / "components").read_text().strip()) if (enc_dir / "components").exists() else 0
                    host_component_counts[h_num] = host_component_counts.get(h_num, 0) + c_cnt

            # Equal capacities are decided by breakout-cable drives, which only the head chassis has.
            direct_hosts = {host for host, _ in direct_sas_phys.values()}
            primary_host = max(
                host_component_counts, key=lambda h: (host_component_counts[h], h in direct_hosts)
            ) if host_component_counts else -1

            # Track whether an internal front compartment has already been assigned on the primary host
            has_assigned_front = False

            for enc_dir in sorted(enc_root.iterdir()):
                if not enc_dir.is_dir():
                    continue

                enc_id = enc_dir.name
                m_h = re.match(r'^([0-9]+):', enc_id)
                host_num = int(m_h.group(1)) if m_h else -1

                dev_sysfs = enc_dir / "device"
                vendor = (dev_sysfs / "vendor").read_text().strip() if (dev_sysfs / "vendor").exists() else ""
                model = (dev_sysfs / "model").read_text().strip() if (dev_sysfs / "model").exists() else ""
                is_secondary_host = cls.is_expansion_unit(model) or (primary_host >= 0 and host_num != primary_host)
                components_cnt = int((enc_dir / "components").read_text().strip()) if (enc_dir / "components").exists() else 0

                # Resolve SCSI Generic Node (/dev/sgX)
                sg_node = ""
                sg_link = dev_sysfs / "scsi_generic"
                if sg_link.exists():
                    for f in sg_link.iterdir():
                        if f.name.startswith("sg"):
                            sg_node = f"/dev/{f.name}"
                            break
                if not sg_node and host_num in lsscsi_enc_map:
                    sg_node = lsscsi_enc_map[host_num]

                # Resolve Backplane WWN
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
                if "SGPIO" in full_title and "AHCI" in full_title:
                    continue

                # Check if this enclosure represents a secondary/rear backplane dynamically
                is_rear_expander = (
                    "rear" in model.lower()
                    or "rear" in enc_id.lower()
                    or "back" in model.lower()
                    or (components_cnt == 12 and has_assigned_front and not is_secondary_host)
                )

                # Determine geometry and compartment name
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

                enc_dev_obj = EnclosureDevice(
                    enclosure_id=enc_id,
                    wwn=enc_wwn,
                    host_num=host_num,
                    vendor=vendor,
                    model=model,
                    components_count=capacity or components_cnt,
                    sg_node=sg_node,
                    sysfs_path=str(enc_dir),
                    is_external=is_ext,
                    is_powered_on=True,
                )
                enclosure_devices.append(enc_dev_obj)

                # Iterate slots in this enclosure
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

                    enc_tag = enc_wwn if enc_wwn else f"host{host_num}_{enc_id}"
                    canonical_addr = f"Enc:{enc_tag} Slot:{hw_slot}"

                    if attached_dev:
                        sn = cls.resolve_block_serial(attached_dev)
                        if sn:
                            seen_serials.add(sn.upper())

                        col_num = (hw_slot // rows) + 1 if is_supermicro else (hw_slot % cols) + 1
                        row_num = (hw_slot % rows) + 1 if is_supermicro else (hw_slot // cols) + 1

                        ses_drives.append(
                            DiscoveredDrive(
                                name=attached_dev,
                                device_path=f"/dev/{attached_dev}",
                                serial=sn,
                                model=model,
                                canonical_address=canonical_addr,
                                controller_index=host_num,
                                enclosure_id=enc_id,
                                enclosure_wwn=enc_wwn,
                                sg_node=sg_node,
                                slot_raw=hw_slot,
                                slot_normalized=hw_slot,
                                bay_label=f"Bay {hw_slot:02d}" if is_ext else f"Slot {hw_slot:02d}",
                                compartment_id=c_id,
                                compartment_name=c_name,
                                is_internal=False,
                                is_external=is_ext,
                                slot_type=SlotType.HOTSWAP_BAY,
                                has_led=True,
                                illumination_mode=IlluminationMode.OOB_SES,
                            )
                        )

        # -------------------------------------------------------------
        # 2. SCAN LSI CONTROLLERS (sas2ircu / sas3ircu / storcli)
        # -------------------------------------------------------------
        controller_devices: List[ControllerDevice] = []
        lsi_drives: List[DiscoveredDrive] = []

        tools_to_check = []
        for t in ("sas2ircu", "sas3ircu", "storcli"):
            path = cls.find_tool(t)
            if path:
                tools_to_check.append(path)

        if tools_to_check:
            seen_keys: Set[str] = set()

            # Read saved front compartment serials to accurately score primary controller
            saved_front_serials: Set[str] = set()
            for cfg_path in [
                Path("/config/user/chassis_layout.json"),
                Path("/config/chassis_layout.json"),
                PROJECT_ROOT / "config" / "user" / "chassis_layout.json",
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
                        disp_proc = subprocess.run([tool_bin, str(ctrl_idx), "display"], capture_output=True, text=True, timeout=15)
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

            # Multi-factor scoring to authoritatively identify primary internal controller
            primary_key: Optional[Tuple[str, int]] = None
            max_score = -1
            for k, pdata in ctrl_probe_data.items():
                if not pdata["has_serial"] or pdata["drive_count"] == 0:
                    continue
                ses_models = re.findall(
                    r'Device is a Enclosure services device(?:(?!Device is a).)*?Model Number\s*:\s*([^\n]*)',
                    pdata["stdout"], re.DOTALL,
                )
                if ses_models and all(cls.is_expansion_unit(m) for m in ses_models):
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

                ctrl_obj = ControllerDevice(
                    tool=tool_name,
                    index=ctrl_idx,
                    name=f"Controller {ctrl_idx} ({tool_name.upper()})",
                    is_active=has_serial and pdata["drive_count"] > 0,
                    drive_count=pdata["drive_count"],
                    enclosure_ids=sorted(pdata["enclosures"]),
                )

                bus_m = re.search(r'Bus\s*:\s*(\d+)', stdout_text)
                dev_m = re.search(r'Device\s*:\s*(\d+)', stdout_text)
                fn_m = re.search(r'Function\s*:\s*(\d+)', stdout_text)
                ctrl_bdf = f"ctrl{ctrl_idx}"
                if bus_m and dev_m and fn_m:
                    ctrl_bdf = f"{int(bus_m.group(1)):02x}:{int(dev_m.group(1)):02x}.{int(fn_m.group(1))}"
                ctrl_obj.pci_bdf = ctrl_bdf

                controller_devices.append(ctrl_obj)
                if not has_serial:
                    continue

                raw_slots_found = pdata["raw_slots"]
                blocks = re.split(r'(Device is a Hard disk|Enclosure information)', stdout_text)

                for i in range(1, len(blocks), 2):
                    block_content = blocks[i + 1] if (i + 1) < len(blocks) else ""
                    block_content = block_content.split("Device is a", 1)[0]
                    enc_m = re.search(r'Enclosure\s*#\s*:\s*(\d+)', block_content)
                    slot_m = re.search(r'Slot\s*#\s*:\s*(\d+)', block_content)
                    sas_m = re.search(r'^\s*SAS Address\s*:\s*(\S+)', block_content, re.MULTILINE)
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

                        parsed_capacity = enc_numslots.get(enc, 0)
                        exp_wwn_str = enc_wwns.get(enc, "")
                        exp_model_str = enc_models.get(enc, "")

                        # Prefer expander WWN for permanent canonical address
                        enc_tag = exp_wwn_str if exp_wwn_str else f"ctrl{ctrl_idx}_enc{enc}"
                        canonical_addr = f"Enc:{enc_tag} Slot:{raw_slot}"

                        # Primary Head Chassis - Capacity-Aware Classification
                        if is_primary:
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

                                slot_obj = DiscoveredDrive(
                                    name="",
                                    device_path="",
                                    serial=serial,
                                    model=model,
                                    canonical_address=canonical_addr,
                                    controller_index=ctrl_idx,
                                    enclosure_id=enc,
                                    enclosure_wwn=exp_wwn_str,
                                    slot_raw=raw_slot,
                                    slot_normalized=raw_slot,
                                    bay_label=f"Slot {raw_slot:02d}",
                                    compartment_id="front",
                                    compartment_name="Front Hot-Swap Bays",
                                    is_internal=False,
                                    is_external=False,
                                    has_led=True,
                                    illumination_mode=IlluminationMode.OOB_SES,
                                )

                            elif is_internal_tray:
                                direct = direct_sas_phys.get(serial)
                                if direct:
                                    # sas3ircu slot numbers need not follow cable lanes; the kernel phy does.
                                    internal_idx = direct[1] % 4
                                    sled_address = f"HBA:{ctrl_bdf} PHY:{direct[1]}"
                                else:
                                    internal_idx = (raw_slot - 4) if raw_slot >= 4 else raw_slot
                                    sled_address = f"HBA:{ctrl_bdf} SAS:{sas_m.group(1)}" if sas_m else ""
                                slot_obj = DiscoveredDrive(
                                    name="",
                                    device_path="",
                                    serial=serial,
                                    model=model,
                                    canonical_address=sled_address,
                                    controller_index=ctrl_idx,
                                    enclosure_id="internal",
                                    enclosure_wwn=exp_wwn_str,
                                    slot_raw=raw_slot,
                                    slot_normalized=internal_idx,
                                    bay_label=f"Inside {internal_idx:02d}",
                                    compartment_id="top",
                                    compartment_name="Inside Top Sleds (4 Bays)",
                                    is_internal=True,
                                    is_external=False,
                                    slot_type=SlotType.INTERNAL_SLED,
                                    has_led=True,
                                    illumination_mode=IlluminationMode.INBAND_PIN11,
                                    location_guide=f"Chassis Zone: Mid-Chassis Internal Tray | Sled {internal_idx:02d}",
                                )

                            elif parsed_capacity == 12 or enc == "3":
                                rows = 3
                                col_num = (raw_slot // rows) + 1
                                row_num = (raw_slot % rows) + 1

                                slot_obj = DiscoveredDrive(
                                    name="",
                                    device_path="",
                                    serial=serial,
                                    model=model,
                                    canonical_address=canonical_addr,
                                    controller_index=ctrl_idx,
                                    enclosure_id=enc,
                                    enclosure_wwn=exp_wwn_str,
                                    slot_raw=raw_slot,
                                    slot_normalized=raw_slot,
                                    bay_label=f"Rear {raw_slot:02d}",
                                    compartment_id="rear",
                                    compartment_name="Rear Hot-Swap (12 Bays)",
                                    is_internal=False,
                                    is_external=False,
                                    has_led=True,
                                    illumination_mode=IlluminationMode.OOB_SES,
                                )
                            else:
                                slot_obj = DiscoveredDrive(
                                    name="",
                                    device_path="",
                                    serial=serial,
                                    model=model,
                                    canonical_address=canonical_addr,
                                    controller_index=ctrl_idx,
                                    enclosure_id=enc,
                                    enclosure_wwn=exp_wwn_str,
                                    slot_raw=raw_slot,
                                    slot_normalized=raw_slot,
                                    bay_label=f"Slot {raw_slot:02d}",
                                    compartment_id=f"enc_{enc}",
                                    compartment_name=f"Enclosure {enc}",
                                    is_internal=False,
                                    is_external=True,
                                    has_led=True,
                                    illumination_mode=IlluminationMode.OOB_SES,
                                )

                        # Secondary External Controller (e.g. SC836, QNAP REXP shelves)
                        else:
                            shelf_id = f"shelf_ctrl{ctrl_idx}_enc{enc}"

                            if "REXP" in exp_model_str or "QNAP" in exp_model_str or "REXP" in stdout_text:
                                shelf_name = f"QNAP REXP-1220U-RP (Controller {ctrl_idx})"
                            elif parsed_capacity == 16 or "836" in exp_model_str or "836" in stdout_text:
                                shelf_name = f"Supermicro SC836 16-Bay (Controller {ctrl_idx})"
                            elif parsed_capacity >= 24 or "846" in exp_model_str or "847" in exp_model_str:
                                shelf_name = f"Supermicro SC846 24-Bay (Controller {ctrl_idx})"
                            elif parsed_capacity == 12 or "826" in exp_model_str:
                                shelf_name = f"Supermicro SC826 12-Bay (Controller {ctrl_idx})"
                            else:
                                shelf_name = f"External JBOD (Controller {ctrl_idx})"

                            slot_obj = DiscoveredDrive(
                                name="",
                                device_path="",
                                serial=serial,
                                model=model,
                                canonical_address=canonical_addr,
                                controller_index=ctrl_idx,
                                enclosure_id=enc,
                                enclosure_wwn=exp_wwn_str,
                                slot_raw=raw_slot,
                                slot_normalized=raw_slot,
                                bay_label=f"Bay {raw_slot:02d}",
                                compartment_id=shelf_id,
                                compartment_name=shelf_name,
                                is_internal=False,
                                is_external=True,
                                has_led=True,
                                illumination_mode=IlluminationMode.OOB_SES,
                                location_guide=f"External JBOD Enclosure {enc} on Controller {ctrl_idx}",
                            )

                        slot_obj.sas_address = sas_m.group(1) if sas_m else ""
                        lsi_drives.append(slot_obj)

        # -------------------------------------------------------------
        # 3. SCAN MOTHERBOARD DIRECT DRIVES (AHCI SATA, SATADOM, NVMe)
        # -------------------------------------------------------------
        onboard_drives: List[DiscoveredDrive] = []
        block_names_by_serial: Dict[str, List[str]] = {}
        block_scsi_addresses: Dict[str, str] = {}
        if block_dir.exists():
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

                sys_dev = dev_entry / "device"
                real_path_str = str(sys_dev.resolve()) if sys_dev.exists() else ""
                scsi_m = re.search(r'/(\d+:\d+:\d+:\d+)(?:/|$)', real_path_str)
                if scsi_m:
                    block_scsi_addresses[dev_name] = scsi_m.group(1)
                serial = cls.resolve_block_serial(dev_name)
                clean_serial = normalize_serial(serial)
                if clean_serial:
                    block_names_by_serial.setdefault(clean_serial, []).append(dev_name)

                model = ""
                if sys_dev.exists():
                    for m_file in (sys_dev / "model", sys_dev / "device" / "model"):
                        if m_file.exists():
                            try:
                                model = m_file.read_text(encoding="utf-8", errors="replace").strip()
                                if model:
                                    break
                            except Exception:
                                pass

                if not serial or serial.upper() in seen_serials or any(d.serial == serial for d in lsi_drives):
                    continue

                pci_m = re.search(r'/([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])/', real_path_str)
                pci_bdf = pci_m.group(1) if pci_m else primary_ahci_bdf

                if "nvme" in dev_name:
                    ns_m = re.search(r'nvme\d+n(\d+)', dev_name)
                    ns_id = int(ns_m.group(1)) if ns_m else (m2_idx + 1)
                    canonical_addr = f"NVMe:{pci_bdf} NS:{ns_id}"
                    onboard_drives.append(
                        DiscoveredDrive(
                            name=dev_name,
                            device_path=f"/dev/{dev_name}",
                            serial=serial,
                            model=model,
                            drive_type="NVME",
                            interface_type="NVME",
                            canonical_address=canonical_addr,
                            slot_raw=ns_id,
                            slot_normalized=m2_idx,
                            bay_label=f"M.2 Slot {m2_idx + 1}",
                            compartment_id="boot",
                            compartment_name="Motherboard Boot (M.2 NVMe)",
                            is_internal=True,
                            slot_type=SlotType.M2_NVME,
                            has_led=False,
                            illumination_mode=IlluminationMode.NONE,
                        )
                    )
                    m2_idx += 1

                elif "DOM" in model.upper() or "SATADOM" in model.upper():
                    canonical_addr = f"AHCI:{pci_bdf} DOM:{satadom_idx + 1}"
                    onboard_drives.append(
                        DiscoveredDrive(
                            name=dev_name,
                            device_path=f"/dev/{dev_name}",
                            serial=serial,
                            model=model,
                            canonical_address=canonical_addr,
                            slot_raw=satadom_idx + 1,
                            slot_normalized=satadom_idx,
                            bay_label=f"SATADOM {satadom_idx + 1}",
                            compartment_id="boot",
                            compartment_name="Motherboard Boot (SATADOM)",
                            is_internal=True,
                            slot_type=SlotType.SATADOM,
                            has_led=False,
                            illumination_mode=IlluminationMode.NONE,
                        )
                    )
                    satadom_idx += 1

                else:
                    pci_addresses = re.findall(
                        r'/([0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])(?=/)',
                        real_path_str,
                    )
                    sata_bdf = pci_addresses[-1] if pci_addresses else ""
                    if not sata_bdf or not (Path("/sys/bus/pci/drivers/ahci") / sata_bdf).exists():
                        sata_bdf = ""
                    ata_port_num: Optional[int] = None
                    ata_m = re.search(r'/ata(\d+)/', real_path_str)
                    if ata_m:
                        port_no_file = Path(f"/sys/class/ata_port/ata{ata_m.group(1)}/port_no")
                        if port_no_file.exists():
                            try:
                                parsed_port = int(port_no_file.read_text().strip())
                                if parsed_port >= 0:
                                    ata_port_num = parsed_port
                            except (OSError, ValueError) as e:
                                logger.warning("Cannot read ATA port for %s: %s", dev_name, e)

                    canonical_addr = f"AHCI:{sata_bdf} Port:{ata_port_num}" if sata_bdf and ata_port_num is not None else ""
                    onboard_drives.append(
                        DiscoveredDrive(
                            name=dev_name,
                            device_path=f"/dev/{dev_name}",
                            serial=serial,
                            model=model,
                            canonical_address=canonical_addr,
                            controller_pci_bdf=sata_bdf,
                            slot_raw=ata_port_num if ata_port_num is not None else -1,
                            slot_normalized=rear_boot_idx,
                            bay_label=f"ATA Port {ata_port_num}" if ata_port_num is not None else "SATA port unavailable",
                            compartment_id="sata_unassigned",
                            compartment_name="Direct SATA (physical bay unknown)",
                            is_internal=False,
                            slot_type=SlotType.HOTSWAP_BAY,
                            has_led=True,
                            illumination_mode=IlluminationMode.INBAND_PIN11,
                        )
                    )
                    rear_boot_idx += 1

        # -------------------------------------------------------------
        # 4. MASTER MERGE
        # -------------------------------------------------------------
        master_drives: List[DiscoveredDrive] = list(ses_drives)
        existing_serials = {d.serial.upper() for d in master_drives if d.serial}

        lsi_serial_counts: Dict[str, int] = {}
        for drive in lsi_drives:
            serial = normalize_serial(drive.serial)
            if serial:
                lsi_serial_counts[serial] = lsi_serial_counts.get(serial, 0) + 1

        for d in lsi_drives:
            d_sn = normalize_serial(d.serial)
            if d_sn and d_sn in existing_serials:
                continue

            matching_names = block_names_by_serial.get(d_sn, [])
            if not d.device_path and len(matching_names) == 1 and lsi_serial_counts.get(d_sn) == 1:
                d.name = matching_names[0]
                d.device_path = f"/dev/{d.name}"
                d.scsi_address = block_scsi_addresses.get(d.name, "")
            elif len(matching_names) > 1 or lsi_serial_counts.get(d_sn, 0) > 1:
                logger.warning("Cannot resolve an LSI drive's device path: its serial is ambiguous.")

            master_drives.append(d)
            if d_sn:
                existing_serials.add(d_sn)

        for d in onboard_drives:
            d_sn = d.serial.upper() if d.serial else ""
            if not d_sn or d_sn not in existing_serials:
                master_drives.append(d)
                if d_sn:
                    existing_serials.add(d_sn)

        sata_controller_bdfs = sorted({d.controller_pci_bdf for d in onboard_drives if d.controller_pci_bdf})
        for bdf in sata_controller_bdfs:
            if any(c.tool == "ahci" and c.pci_bdf == bdf for c in controller_devices):
                continue
            onboard_sata_cnt = sum(1 for d in onboard_drives if d.controller_pci_bdf == bdf)
            controller_devices.append(
                ControllerDevice(
                    tool="ahci",
                    pci_bdf=bdf,
                    name="SATA Controller [AHCI]",
                    is_active=True,
                    drive_count=onboard_sata_cnt,
                )
            )

        snapshot.controllers = controller_devices
        snapshot.enclosures = enclosure_devices
        snapshot.drives = master_drives

        # Detect unmapped expansion shelves
        for enc in enclosure_devices:
            if enc.is_external:
                snapshot.unmapped_shelves.append(enc)

        return snapshot

    @classmethod
    async def scan(cls) -> HardwareTopologySnapshot:
        """
        Asynchronous non-blocking entry point.
        Executes scan_sync() inside a background worker thread via asyncio.to_thread(),
        ensuring the web server and UI animations/spinners never stutter or freeze.
        """
        return await asyncio.to_thread(cls.scan_sync)
