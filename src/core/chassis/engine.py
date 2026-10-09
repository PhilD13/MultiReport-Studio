import os
import sys
import json
import logging
from pathlib import Path
from typing import List, Optional, Dict, Any

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.core.chassis.models import (
    ChassisConfig,
    ChassisPresets,
    Compartment,
    BaySlot,
    SlotType,
)
from src.core.chassis.renderer import ChassisRenderer
from src.hal.base import DiskTelemetry, PoolTelemetry

logger = logging.getLogger("multireport.chassis.engine")

PROJECT_ROOT = Path(__file__).resolve().parents[3]

if Path("/config").exists() and os.access("/config", os.W_OK):
    CHASSIS_CONFIG_FILE = Path("/config/chassis_layout.json")
else:
    CHASSIS_CONFIG_FILE = PROJECT_ROOT / "config" / "chassis_layout.json"

if Path("/app").exists() and os.access("/app", os.W_OK):
    LEGACY_LAYOUT_FILE = Path("/app/legacy/disklayout_config.json")
    DISK_LAYOUT_HTML_OUT = Path("/app/legacy/Disk_layout.html")
    SNIPPET_HTML_OUT = Path("/app/legacy/case_email_snippet.html")
else:
    LEGACY_LAYOUT_FILE = PROJECT_ROOT / "legacy" / "disklayout_config.json"
    DISK_LAYOUT_HTML_OUT = PROJECT_ROOT / "legacy" / "Disk_layout.html"
    SNIPPET_HTML_OUT = PROJECT_ROOT / "legacy" / "case_email_snippet.html"


class ChassisEngine:
    """Manages chassis configurations, drive count recommendations, and report output."""

    def __init__(self, config_path: Path = CHASSIS_CONFIG_FILE):
        self.config_path = config_path
        self.is_customized: bool = self.config_path.exists()
        self.config: ChassisConfig = self.load_config()

    @staticmethod
    def recommend_preset(disk_count: int) -> str:
        """Suggests the best-matching chassis preset based on physical drive counts."""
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

        migrated = self._migrate_from_legacy()
        if migrated:
            self.save_config(migrated)
            return migrated

        # Return empty chassis on fresh system until user confirms layout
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
        custom_drives: Optional[Dict[str, Any]] = None
    ):
        disk_by_serial = {d.serial.strip().upper(): d for d in disks if d.serial}
        disk_by_dev = {d.name.strip(): d for d in disks if d.name}

        for comp in self.config.compartments:
            for slot in comp.slots:
                matched: Optional[DiskTelemetry] = None
                if slot.serial and slot.serial.strip().upper() in disk_by_serial:
                    matched = disk_by_serial[slot.serial.strip().upper()]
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

                    # Check custom offset for reallocated sectors
                    offset = 0
                    if custom_drives and matched.serial in custom_drives:
                        override_obj = custom_drives[matched.serial]
                        offset = getattr(override_obj, "reallocated_sectors_offset", 0)

                    net_realloc = max(0, matched.reallocated_sectors - offset)
                    is_ack_realloc = (matched.reallocated_sectors > 0 and net_realloc == 0)

                    # LED Status Logic:
                    # Red: Unacknowledged bad sectors, pending, uncorrectable, or media errors
                    # Amber: Acknowledged baseline defects, high temp (>=45°C), or UDMA cable errors
                    # Green: Zero defects
                    if (net_realloc > 0 or
                        matched.current_pending_sectors > 0 or
                        matched.offline_uncorrectable > 0 or
                        (matched.media_errors or 0) > 0):
                        slot.led_color = "red"
                    elif is_ack_realloc or matched.udma_crc_errors > 0 or (matched.temperature_c >= 45):
                        slot.led_color = "amber"
                    else:
                        slot.led_color = "green"
                else:
                    if not slot.serial and not slot.device_path:
                        slot.led_color = "grey"

    def _migrate_from_legacy(self) -> Optional[ChassisConfig]:
        if not LEGACY_LAYOUT_FILE.exists():
            return None
        try:
            with open(LEGACY_LAYOUT_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)

            bays_list = data.get("bays", [])
            occupied_bays = [b for b in bays_list if b.get("serial") or b.get("drive_id")]
            if not occupied_bays:
                return None

            chassis = ChassisPresets.supermicro_12_4_2(
                name=data.get("case", {}).get("name", "Supermicro Case"),
                rack="Rack 01"
            )

            slot_mapping = {}
            for i in range(1, 13):
                slot_mapping[str(i + 4)] = ("front", i - 1)
            for i in range(1, 5):
                slot_mapping[str(i + 20)] = ("top", i - 1)
            slot_mapping["29"] = ("rear", 0)
            slot_mapping["30"] = ("rear", 1)

            for b in occupied_bays:
                old_slot = str(b.get("slot"))
                if old_slot in slot_mapping:
                    comp_id, slot_idx = slot_mapping[old_slot]
                    comp = next((c for c in chassis.compartments if c.id == comp_id), None)
                    if comp and slot_idx < len(comp.slots):
                        target_slot = comp.slots[slot_idx]
                        target_slot.device_path = f"/dev/{b.get('drive_id')}" if b.get('drive_id') else ""
                        target_slot.serial = b.get("serial", "")
                        target_slot.model = b.get("model", "")
                        target_slot.capacity = b.get("capacity", "")
                        target_slot.pool = b.get("pool", "")
                        target_slot.address = b.get("address", "")
                        if b.get("drive_temp"):
                            try:
                                target_slot.temp = int(b.get("drive_temp"))
                            except ValueError:
                                pass
                        target_slot.led_color = b.get("drive_color", "green")

            return chassis
        except Exception:
            return None
