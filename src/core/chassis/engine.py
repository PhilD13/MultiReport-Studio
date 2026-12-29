"""
src/core/chassis/engine.py
Manages chassis layout persistence, telemetry enrichment, caddy LED control,
distinctive in-band Pin 11 activity strobing, and geometric grid transforms.
Includes multi-path layout loading, transparent legacy migration, atomic file saves,
real-time hardware WWN power-state auditing for external expansion shelves,
and support for acknowledged baselines across reallocated, pending, uncorrectable, and UDMA CRC defects.
Tracks partition mountpoints and filesystem mount states per bay.
"""

import os
import sys
import json
import shutil
import re
import asyncio
import logging
from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple, Set

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from src.core.chassis.models import (
    ChassisConfig,
    Compartment,
    BaySlot,
    SlotType,
    IlluminationMode,
)
from src.core.chassis.locator import ChassisLocator, normalize_serial, serials_match
from src.core.chassis.models_hardware import normalize_wwn
from src.hal.base import DiskTelemetry, PoolTelemetry

logger = logging.getLogger("multireport.chassis.engine")


def _resolve_chassis_path() -> Path:
    if Path("/config").exists() and os.access("/config", os.W_OK):
        cfg_root = Path("/config")
    else:
        cfg_root = PROJECT_ROOT / "config"

    user_chassis_file = cfg_root / "user" / "chassis_layout.json"
    legacy_file = cfg_root / "chassis_layout.json"
    if not user_chassis_file.exists() and legacy_file.exists():
        user_chassis_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy(str(legacy_file), str(user_chassis_file))
        except Exception:
            pass

    return user_chassis_file


CHASSIS_CONFIG_FILE = _resolve_chassis_path()


class ChassisEngine:
    """Manages chassis configurations, physical LED control, and geometric grid transforms."""

    def __init__(self, config_path: Path = CHASSIS_CONFIG_FILE):
        self.config_path = config_path
        self.is_customized: bool = self.config_path.exists()
        self.config: ChassisConfig = self.load_config()
        self._active_strobe_tasks: Dict[str, asyncio.Task] = {}

    @staticmethod
    def recommend_preset(disk_count: int) -> str:
        if disk_count <= 8:
            return "Standard 8-Bay 2U"
        elif disk_count <= 16:
            return "Supermicro SC836 16-Bay 3U"
        elif disk_count <= 24:
            return "Standard 24-Bay 4U (Front Only)"
        elif disk_count <= 36:
            return "Supermicro 36-Bay 4U (24 Front + 12 Rear)"
        elif disk_count <= 45:
            return "45Drives Storinator S45 (45 Bays)"
        return "204-Bay High-Density Cluster"

    def load_config(self) -> ChassisConfig:
        candidate_paths = [
            self.config_path,
            Path("/config/user/chassis_layout.json"),
            Path("/config/chassis_layout.json"),
            PROJECT_ROOT / "config" / "user" / "chassis_layout.json",
            PROJECT_ROOT / "config" / "chassis_layout.json",
        ]

        for p in candidate_paths:
            if p.exists() and p.is_file():
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        cfg = ChassisConfig.model_validate(json.load(f))
                        if cfg.compartments:
                            self.config_path = p
                            self.is_customized = True
                            self.config = cfg
                            return cfg
                except Exception as e:
                    logger.debug(f"Could not load chassis layout from {p}: {e}")

        default_cfg = ChassisConfig(name="Storage Server", rack_location="", compartments=[])
        self.config = default_cfg
        return default_cfg

    def reload_config(self) -> ChassisConfig:
        """Forces a clean reload of chassis configuration from persistent disk."""
        self.config = self.load_config()
        return self.config

    def save_config(self, cfg: Optional[ChassisConfig] = None) -> bool:
        to_save = cfg or self.config
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.config_path.with_suffix(".tmp")
            with open(temp_path, "w", encoding="utf-8") as f:
                f.write(to_save.model_dump_json(indent=2))
            try:
                temp_path.replace(self.config_path)
            except OSError:
                shutil.move(str(temp_path), str(self.config_path))

            self.config = to_save
            self.is_customized = True
            logger.info(f"Saved chassis configuration to {self.config_path}")
            return True
        except Exception as e:
            logger.error(f"Error saving chassis config: {e}")
            return False

    # -------------------------------------------------------------
    # PHYSICAL LED CONTROL (OOB SES VS. INBAND PIN 11 VS. NONE)
    # -------------------------------------------------------------
    def blink_slot(self, slot: BaySlot, state: bool) -> Tuple[bool, str]:
        """Controls physical drive caddy identify/locate LED or initiates activity pulse."""
        clean_dev = slot.device_path.replace("/dev/", "").strip() if slot.device_path else ""
        mode = getattr(slot, "illumination_mode", IlluminationMode.OOB_SES)

        # Mode: NONE (Blind internal slot / no LEDs)
        if mode in (IlluminationMode.NONE, IlluminationMode.BLIND_INTERNAL):
            guide = slot.location_guide or "Internal mounting bracket without physical LED."
            return False, f"Internal slot has no physical LED. {guide}"

        # Mode: INBAND_PIN11 (Distinctive Pin 11 read pulse)
        if mode in (IlluminationMode.INBAND_PIN11, IlluminationMode.ACTIVITY_STROBE):
            if not clean_dev:
                return False, f"Cannot strobe activity on {slot.slot_id}: bay is unpopulated."
            return self.trigger_activity_strobe(clean_dev, state)

        # Mode: OOB_SES (In-band SES expander beacon)
        enc_id = ""
        slot_raw = 0

        # Parse canonical address: Enc:<WWN_or_ID> Slot:<NUM>
        if slot.address and "Enc:" in slot.address:
            m_enc = re.search(r'Enc:([^\s]+)', slot.address)
            m_slot = re.search(r'Slot:(\d+)', slot.address)
            if m_enc:
                enc_id = m_enc.group(1)
            if m_slot:
                slot_raw = int(m_slot.group(1))

        # Direct SATA or HBA address: route to Pin 11 strobe automatically
        if slot.address and ("AHCI:" in slot.address or "HBA:" in slot.address):
            if clean_dev:
                return self.trigger_activity_strobe(clean_dev, state)
            return False, f"Slot {slot.slot_id} ({slot.address}) has no drive attached to strobe."

        if not enc_id:
            m_num = re.search(r'\d+', slot.slot_id)
            if m_num:
                slot_raw = int(m_num.group(0))

        return ChassisLocator.set_slot_led(enc_id, slot_raw, state, clean_dev)

    def trigger_activity_strobe(self, dev_name: str, state: bool, duration: int = 30) -> Tuple[bool, str]:
        """
        Executes a distinctive 'heartbeat' triple-pulse direct I/O read cadence:
        3 rapid 120ms read bursts separated by 80ms pauses, followed by a 700ms dark pause.
        """
        dev_path = f"/dev/{dev_name}"

        if not state:
            if dev_name in self._active_strobe_tasks:
                task = self._active_strobe_tasks.pop(dev_name)
                task.cancel()
            return True, f"Stopped activity pulse on {dev_path}"

        if dev_name in self._active_strobe_tasks:
            self._active_strobe_tasks.pop(dev_name).cancel()

        async def _heartbeat_worker():
            t_end = asyncio.get_event_loop().time() + duration
            try:
                while asyncio.get_event_loop().time() < t_end:
                    for _ in range(3):
                        proc = await asyncio.create_subprocess_exec(
                            "dd", f"if={dev_path}", "of=/dev/null", "bs=64k", "count=8", "iflag=direct", "status=none",
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
                        )
                        await proc.wait()
                        await asyncio.sleep(0.08)
                    await asyncio.sleep(0.7)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"Error during Pin 11 pulse on {dev_path}: {e}")
            finally:
                self._active_strobe_tasks.pop(dev_name, None)

        task = asyncio.create_task(_heartbeat_worker())
        self._active_strobe_tasks[dev_name] = task
        logger.info(f"Started Pin 11 heartbeat pulse on {dev_path} ({duration}s)")
        return True, f"Pulsing Pin 11 heartbeat on {dev_path} ({duration}s)"

    # -------------------------------------------------------------
    # GEOMETRIC GRID TRANSFORMS (Row/Col Major & Inversions)
    # -------------------------------------------------------------
    def flip_progression(self, comp_id: str) -> bool:
        """Toggles between Row-Major and Column-Major ordering for a compartment."""
        comp = next((c for c in self.config.compartments if c.id == comp_id), None)
        if not comp or len(comp.slots) <= 1:
            return False

        r, c = comp.rows, comp.cols
        if r * c != len(comp.slots):
            return False

        matrix: list[list[BaySlot | None]] = [[None for _ in range(c)] for _ in range(r)]
        idx = 0
        for row in range(r):
            for col in range(c):
                if idx < len(comp.slots):
                    matrix[row][col] = comp.slots[idx]
                    idx += 1

        reordered = []
        for col in range(c):
            for row in range(r):
                if matrix[row][col]:
                    reordered.append(matrix[row][col])

        comp.slots = reordered
        self.save_config()
        return True

    def invert_vertical(self, comp_id: str) -> bool:
        """Inverts row order (Top-to-Bottom <-> Bottom-to-Top)."""
        comp = next((c for c in self.config.compartments if c.id == comp_id), None)
        if not comp:
            return False

        r, c = comp.rows, comp.cols
        matrix: list[list[BaySlot | None]] = [[None for _ in range(c)] for _ in range(r)]
        idx = 0
        for row in range(r):
            for col in range(c):
                if idx < len(comp.slots):
                    matrix[row][col] = comp.slots[idx]
                    idx += 1

        reordered = []
        for row in reversed(range(r)):
            for col in range(c):
                if matrix[row][col]:
                    reordered.append(matrix[row][col])

        comp.slots = reordered
        self.save_config()
        return True

    def invert_horizontal(self, comp_id: str) -> bool:
        """Inverts column order (Left-to-Right <-> Right-to-Left)."""
        comp = next((c for c in self.config.compartments if c.id == comp_id), None)
        if not comp:
            return False

        r, c = comp.rows, comp.cols
        matrix: list[list[BaySlot | None]] = [[None for _ in range(c)] for _ in range(r)]
        idx = 0
        for row in range(r):
            for col in range(c):
                if idx < len(comp.slots):
                    matrix[row][col] = comp.slots[idx]
                    idx += 1

        reordered = []
        for row in range(r):
            for col in reversed(range(c)):
                if matrix[row][col]:
                    reordered.append(matrix[row][col])

        comp.slots = reordered
        self.save_config()
        return True

    def enrich_with_telemetry(
        self,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry],
        custom_drives: Optional[Dict[str, Any]] = None,
    ):
        """
        Enriches chassis slots with live disk health, temperature, pool, and mountpoint data.
        Performs continuous real-time hardware auditing of external expansion shelf power states,
        tracks filesystem mount status, and computes net defect counts against acknowledged per-drive baseline offsets.
        """
        disk_by_serial: Dict[str, DiskTelemetry] = {}
        for d in disks:
            if d.serial:
                clean = normalize_serial(d.serial)
                if clean:
                    disk_by_serial[clean] = d

        disk_by_dev = {d.name.strip(): d for d in disks if d.name}

        # Query live sysfs enclosure WWNs and IDs (<0.5ms)
        active_enclosure_wwns: Set[str] = set()
        enc_root = Path("/sys/class/enclosure")
        if enc_root.exists():
            for enc_dir in enc_root.iterdir():
                if enc_dir.is_dir():
                    for wwn_file in (enc_dir / "id", enc_dir / "device" / "sas_address"):
                        if not wwn_file.exists():
                            continue
                        try:
                            wwn = normalize_wwn(wwn_file.read_text())
                        except OSError as e:
                            logger.warning("Cannot read enclosure identifier %s: %s", wwn_file, e)
                            continue
                        if len(wwn) >= 12 and any(ch != "0" for ch in wwn):
                            active_enclosure_wwns.add(wwn)

        for comp in self.config.compartments:
            grp_key = comp.topology_group_id or comp.id
            if grp_key in self.config.topology_groups:
                comp.illumination_mode = IlluminationMode(self.config.topology_groups[grp_key])

            # Audit external expansion shelf power state in real time
            if comp.is_external:
                comp_wwn = normalize_wwn(comp.enclosure_wwn)
                is_online = False

                if len(comp_wwn) >= 12 and any(ch != "0" for ch in comp_wwn):
                    is_online = comp_wwn in active_enclosure_wwns
                else:
                    other_serials = {
                        normalize_serial(slot.serial)
                        for other in self.config.compartments if other is not comp
                        for slot in other.slots if slot.serial
                    }
                    is_online = any(
                        s.serial and normalize_serial(s.serial) in disk_by_serial
                        and normalize_serial(s.serial) not in other_serials
                        for s in comp.slots
                    )

                comp.is_powered_on = is_online

                # If external shelf is in standby: clear ghost device paths and set idle LEDs
                if not is_online:
                    for slot in comp.slots:
                        slot.device_path = ""
                        slot.temp = None
                        slot.led_color = "grey"
                        slot.is_mounted = False
                        slot.mount_point = ""
                    continue

            for slot in comp.slots:
                matched: Optional[DiskTelemetry] = None
                slot_sn = normalize_serial(slot.serial)

                if slot_sn:
                    matched = disk_by_serial.get(slot_sn)
                    if not matched:
                        for k, v in disk_by_serial.items():
                            if serials_match(slot_sn, k):
                                matched = v
                                break

                # Secondary match by device path only if serial is empty
                if not matched and not slot.serial and slot.device_path:
                    dev_clean = slot.device_path.replace("/dev/", "").strip()
                    if dev_clean in disk_by_dev:
                        matched = disk_by_dev[dev_clean]

                if matched:
                    slot.device_path = matched.device_path
                    slot.model = matched.model
                    slot.capacity = matched.capacity_human
                    slot.temp = matched.temperature_c if matched.temperature_c > 0 else None
                    if matched.pool:
                        slot.pool = matched.pool

                    # Populate partition mountpoint and filesystem mount state
                    slot.is_mounted = getattr(matched, "is_mounted", True)
                    slot.mount_point = getattr(matched, "mount_point", "")

                    slot_grp = slot.topology_group_id or grp_key
                    if slot_grp in self.config.topology_groups:
                        slot.illumination_mode = IlluminationMode(self.config.topology_groups[slot_grp])
                    else:
                        slot.illumination_mode = getattr(slot, "illumination_mode", comp.illumination_mode)

                    slot.has_led = (slot.illumination_mode != IlluminationMode.NONE)

                    # Extract comprehensive defect baseline offsets
                    offset_realloc = 0
                    offset_pending = 0
                    offset_unc = 0
                    offset_udma = 0
                    offset_to = 0
                    if custom_drives and matched.serial in custom_drives:
                        override_obj = custom_drives[matched.serial]
                        offset_realloc = getattr(override_obj, "reallocated_sectors_offset", 0)
                        offset_pending = getattr(override_obj, "pending_sectors_offset", 0)
                        offset_unc = getattr(override_obj, "offline_unc_offset", 0)
                        offset_udma = getattr(override_obj, "udma_crc_offset", 0)
                        offset_to = getattr(override_obj, "command_timeouts_offset", 0)

                    net_realloc = max(0, matched.reallocated_sectors - offset_realloc)
                    is_ack_realloc = (matched.reallocated_sectors > 0 and net_realloc == 0)

                    net_pending = max(0, matched.current_pending_sectors - offset_pending)
                    is_ack_pending = (matched.current_pending_sectors > 0 and net_pending == 0)

                    net_unc = max(0, matched.offline_uncorrectable - offset_unc)
                    is_ack_unc = (matched.offline_uncorrectable > 0 and net_unc == 0)

                    net_udma = max(0, matched.udma_crc_errors - offset_udma)
                    is_ack_udma = (matched.udma_crc_errors > 0 and net_udma == 0)

                    net_to = max(0, getattr(matched, "command_timeouts", 0) - offset_to)
                    is_ack_to = (getattr(matched, "command_timeouts", 0) > 0 and net_to == 0)

                    is_ack_any = is_ack_realloc or is_ack_pending or is_ack_unc or is_ack_udma or is_ack_to

                    crit_udma = 10
                    crit_to = 10

                    if (
                        net_realloc > 0
                        or net_pending > 0
                        or net_unc > 0
                        or net_udma >= crit_udma
                        or net_to >= crit_to
                        or (matched.media_errors or 0) > 0
                    ):
                        slot.led_color = "red"
                    elif is_ack_any or net_udma > 0 or net_to > 0 or (matched.temperature_c >= 45):
                        slot.led_color = "amber"
                    else:
                        slot.led_color = "green"
                else:
                    # Drive is unpopulated or missing: purge ghost device path
                    if not slot.serial:
                        slot.device_path = ""
                        slot.temp = None
                        slot.capacity = ""
                        slot.pool = ""
                        slot.is_mounted = False
                        slot.mount_point = ""
                    slot.led_color = "grey"
