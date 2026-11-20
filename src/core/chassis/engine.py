"""
src/core/chassis/engine.py
Manages chassis layout persistence, telemetry enrichment, caddy LED control,
direct I/O activity strobing, and geometric grid transforms.
Updated to support Supermicro CSE829 top-lid indicators and device-isolated locate execution.
"""

import os
import sys
import json
import shutil
import re
import asyncio
import logging
from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple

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
            shutil.move(str(legacy_file), str(user_chassis_file))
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
            return "Standard 16-Bay 3U"
        elif disk_count <= 24:
            return "Standard 24-Bay 4U (Front Only)"
        elif disk_count <= 36:
            return "Supermicro 36-Bay 4U (24 Front + 12 Rear)"
        elif disk_count <= 45:
            return "45Drives Storinator S45 (45 Bays)"
        return "204-Bay High-Density Cluster"

    def load_config(self) -> ChassisConfig:
        if self.config_path.exists():
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    return ChassisConfig.model_validate(json.load(f))
            except Exception as e:
                logger.error(f"Failed to load {self.config_path}: {e}")

        return ChassisConfig(name="Storage Server", rack_location="", compartments=[])

    def save_config(self, cfg: Optional[ChassisConfig] = None):
        to_save = cfg or self.config
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.config_path.with_suffix(".tmp")
            with open(temp_path, "w", encoding="utf-8") as f:
                f.write(to_save.model_dump_json(indent=2))
            temp_path.replace(self.config_path)
            self.config = to_save
            self.is_customized = True
            logger.info(f"Saved chassis configuration to {self.config_path}")
        except Exception as e:
            logger.error(f"Error saving chassis config: {e}")

    # -------------------------------------------------------------
    # PHYSICAL LED CONTROL (SES LOCATE VS. ACTIVITY STROBE)
    # -------------------------------------------------------------
    def blink_slot(self, slot: BaySlot, state: bool) -> Tuple[bool, str]:
        """Controls physical drive caddy identify/locate LED or initiates activity strobe."""
        mode = getattr(slot, "illumination_mode", IlluminationMode.SES_LOCATE)

        if mode == IlluminationMode.BLIND_INTERNAL:
            guide = slot.location_guide or "Under chassis lid on non-hot-swap mounting bracket."
            return False, f"Internal drive has no physical LED. {guide}"

        clean_dev = slot.device_path.replace("/dev/", "").strip() if slot.device_path else ""

        # Activity Strobe Mode (For passive caddies with light pipes like Neo rear boot)
        if mode == IlluminationMode.ACTIVITY_STROBE:
            if not clean_dev:
                return False, "Cannot strobe activity on an empty bay."
            return self.trigger_activity_strobe(clean_dev, state)

        # Standard In-Band SES Locate Mode or Mid-Sled Top-Lid Locate
        enc_id = ""
        slot_raw = 0

        if slot.address and "Enc:" in slot.address and "Slot:" in slot.address:
            m_enc = re.search(r'Enc:([^\s]+)', slot.address)
            m_slot = re.search(r'Slot:(\d+)', slot.address)
            if m_enc:
                enc_id = m_enc.group(1)
            if m_slot:
                slot_raw = int(m_slot.group(1))

        if not enc_id:
            m_num = re.search(r'\d+', slot.slot_id)
            if m_num:
                slot_raw = int(m_num.group(0))

        # Direct Mid-Sled handling on Supermicro chassis:
        # Prevent any internal sled from routing to front expander
        if slot.slot_type == SlotType.INTERNAL_SLED or "inside" in slot.slot_id.lower() or enc_id == "internal":
            enc_id = "internal"

        return ChassisLocator.set_slot_led(enc_id, slot_raw, state, clean_dev)

    def trigger_activity_strobe(self, dev_name: str, state: bool, duration: int = 30) -> Tuple[bool, str]:
        """Spawns non-destructive direct I/O read pulses to flash physical activity LEDs."""
        dev_path = f"/dev/{dev_name}"

        # If turning off, cancel background strobe task
        if not state:
            if dev_name in self._active_strobe_tasks:
                task = self._active_strobe_tasks.pop(dev_name)
                task.cancel()
            return True, f"Stopped activity strobe on {dev_path}"

        if dev_name in self._active_strobe_tasks:
            self._active_strobe_tasks.pop(dev_name).cancel()

        async def _strobe_worker():
            t_end = asyncio.get_event_loop().time() + duration
            try:
                while asyncio.get_event_loop().time() < t_end:
                    proc = await asyncio.create_subprocess_exec(
                        "dd", f"if={dev_path}", "of=/dev/null", "bs=1M", "count=32", "iflag=direct", "status=none",
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
                    )
                    await proc.wait()
                    await asyncio.sleep(0.3)
            except asyncio.CancelledError:
                pass
            finally:
                self._active_strobe_tasks.pop(dev_name, None)

        task = asyncio.create_task(_strobe_worker())
        self._active_strobe_tasks[dev_name] = task
        logger.info(f"Started activity LED read strobe on {dev_path} ({duration}s)")
        return True, f"Flashing activity LED on {dev_path} ({duration}s strobe)"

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

        matrix = [[None for _ in range(c)] for _ in range(r)]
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
        matrix = [[None for _ in range(c)] for _ in range(r)]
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
        matrix = [[None for _ in range(c)] for _ in range(r)]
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
        disk_by_serial: Dict[str, DiskTelemetry] = {}
        for d in disks:
            if d.serial:
                clean = normalize_serial(d.serial)
                if clean:
                    disk_by_serial[clean] = d

        disk_by_dev = {d.name.strip(): d for d in disks if d.name}

        for comp in self.config.compartments:
            if comp.is_external and not comp.is_powered_on:
                for slot in comp.slots:
                    slot.led_color = "grey"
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

                elif slot.device_path:
                    dev_clean = slot.device_path.replace("/dev/", "").strip()
                    if dev_clean in disk_by_dev:
                        matched = disk_by_dev[dev_clean]

                if matched:
                    slot.device_path = matched.device_path
                    slot.model = matched.model
                    slot.capacity = matched.capacity_human
                    slot.temp = matched.temperature_c if matched.temperature_c > 0 else None
                    slot.has_led = matched.has_led or (slot.slot_type == SlotType.INTERNAL_SLED)
                    if matched.pool:
                        slot.pool = matched.pool

                    offset = 0
                    if custom_drives and matched.serial in custom_drives:
                        override_obj = custom_drives[matched.serial]
                        offset = getattr(override_obj, "reallocated_sectors_offset", 0)

                    net_realloc = max(0, matched.reallocated_sectors - offset)
                    is_ack_realloc = (matched.reallocated_sectors > 0 and net_realloc == 0)

                    if (
                        net_realloc > 0
                        or matched.current_pending_sectors > 0
                        or matched.offline_uncorrectable > 0
                        or (matched.media_errors or 0) > 0
                    ):
                        slot.led_color = "red"
                    elif is_ack_realloc or matched.udma_crc_errors > 0 or (matched.temperature_c >= 45):
                        slot.led_color = "amber"
                    else:
                        slot.led_color = "green"
                else:
                    if not slot.serial and not slot.device_path:
                        slot.led_color = "grey"
