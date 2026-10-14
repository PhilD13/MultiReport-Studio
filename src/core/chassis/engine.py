"""
src/core/chassis/engine.py
Manages chassis layout persistence, telemetry enrichment, and rendering to HTML.
"""

import os
import sys
import json
import shutil
import logging
from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple

# Ensure project root is in sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.core.chassis.models import (
    ChassisConfig,
    ChassisPresets,
    Compartment,
    BaySlot,
    SlotType,
)
from src.core.chassis.renderer import ChassisRenderer
from src.core.chassis.locator import normalize_serial, serials_match
from src.hal.base import DiskTelemetry, PoolTelemetry

logger = logging.getLogger("multireport.chassis.engine")

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _resolve_chassis_paths() -> Tuple[Path, Path, Path]:
    if Path("/config").exists() and os.access("/config", os.W_OK):
        cfg_root = Path("/config")
        app_root = Path("/app")
    else:
        cfg_root = PROJECT_ROOT / "config"
        app_root = PROJECT_ROOT

    user_chassis_file = cfg_root / "user" / "chassis_layout.json"
    legacy_file = cfg_root / "chassis_layout.json"
    if not user_chassis_file.exists() and legacy_file.exists():
        user_chassis_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(legacy_file), str(user_chassis_file))
        except Exception:
            pass

    disk_layout_html = app_root / "legacy" / "Disk_layout.html"
    snippet_html = app_root / "legacy" / "case_email_snippet.html"
    return user_chassis_file, disk_layout_html, snippet_html


CHASSIS_CONFIG_FILE, DISK_LAYOUT_HTML_OUT, SNIPPET_HTML_OUT = _resolve_chassis_paths()


class ChassisEngine:
    """Manages chassis configurations, drive count recommendations, and report output."""

    def __init__(self, config_path: Path = CHASSIS_CONFIG_FILE):
        self.config_path = config_path
        self.is_customized: bool = self.config_path.exists()
        self.config: ChassisConfig = self.load_config()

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
            self.sync_email_html(to_save)
            logger.info(f"Saved chassis configuration to {self.config_path}")
        except Exception as e:
            logger.error(f"Error saving chassis config: {e}")

    def sync_email_html(self, cfg: Optional[ChassisConfig] = None):
        active_cfg = cfg or self.config
        if not active_cfg.compartments:
            return
        try:
            html = ChassisRenderer.render_email_table(active_cfg)
            for out_file in (DISK_LAYOUT_HTML_OUT, SNIPPET_HTML_OUT):
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(html, encoding="utf-8")
        except Exception as e:
            logger.error(f"Failed to write Disk_layout.html: {e}")

    def enrich_with_telemetry(
        self,
        disks: List[DiskTelemetry],
        pools: List[PoolTelemetry],
        custom_drives: Optional[Dict[str, Any]] = None,
    ):
        disk_by_serial: Dict[str, DiskTelemetry] = {}
        for d in disks:
            if d.serial:
                disk_by_serial[d.serial.strip().upper()] = d
                norm = normalize_serial(d.serial)
                if norm:
                    disk_by_serial[norm] = d

        disk_by_dev = {d.name.strip(): d for d in disks if d.name}

        for comp in self.config.compartments:
            for slot in comp.slots:
                matched: Optional[DiskTelemetry] = None
                slot_sn = slot.serial.strip().upper() if slot.serial else ""
                norm_sn = normalize_serial(slot.serial) if slot.serial else ""

                if slot_sn:
                    matched = disk_by_serial.get(slot_sn) or disk_by_serial.get(norm_sn)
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
