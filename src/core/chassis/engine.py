import os
import sys
import json
import logging
from pathlib import Path
from typing import List, Optional, Dict, Any

# Ensure project root is on sys.path for direct CLI testing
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

# Detect container vs local development environment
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
    """Manages chassis configurations, live hardware telemetry enrichment, and report output."""

    def __init__(self, config_path: Path = CHASSIS_CONFIG_FILE):
        self.config_path = config_path
        self.config: ChassisConfig = self.load_config()

    def load_config(self) -> ChassisConfig:
        """Loads chassis layout from /config, migrates from legacy JSON, or loads default preset."""
        # 1. Load active config if it exists
        if self.config_path.exists():
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    return ChassisConfig.model_validate(json.load(f))
            except Exception as e:
                logger.error(f"Failed to load {self.config_path}: {e}")

        # 2. Try migrating from existing legacy/disklayout_config.json
        migrated = self._migrate_from_legacy()
        if migrated:
            self.save_config(migrated)
            return migrated

        # 3. Default to Supermicro 12+4+2 Preset
        default_cfg = ChassisPresets.supermicro_12_4_2()
        self.save_config(default_cfg)
        return default_cfg

    def save_config(self, cfg: Optional[ChassisConfig] = None):
        """Atomically saves chassis layout and writes Disk_layout.html for emails."""
        to_save = cfg or self.config
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.config_path.with_suffix(".tmp")
            with open(temp_path, "w", encoding="utf-8") as f:
                f.write(to_save.model_dump_json(indent=2))
            temp_path.replace(self.config_path)
            self.config = to_save

            # Automatically sync Disk_layout.html for multi_report.sh
            self.sync_email_html(to_save)
            logger.info(f"Saved chassis configuration to {self.config_path}")
        except Exception as e:
            logger.error(f"Error saving chassis config: {e}")

    def sync_email_html(self, cfg: Optional[ChassisConfig] = None):
        """Writes clean Disk_layout.html for multi_report.sh email embedding."""
        active_cfg = cfg or self.config
        try:
            html = ChassisRenderer.render_email_table(active_cfg)
            for out_file in (DISK_LAYOUT_HTML_OUT, SNIPPET_HTML_OUT):
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(html, encoding="utf-8")
        except Exception as e:
            logger.error(f"Failed to write Disk_layout.html: {e}")

    def enrich_with_telemetry(self, disks: List[DiskTelemetry], pools: List[PoolTelemetry]):
        """
        Enriches chassis slots with real-time temperatures, pools, and SMART health LEDs.
        """
        disk_by_serial: Dict[str, DiskTelemetry] = {d.serial.strip().upper(): d for d in disks if d.serial}
        disk_by_dev: Dict[str, DiskTelemetry] = {d.name.strip(): d for d in disks if d.name}

        for comp in self.config.compartments:
            for slot in comp.slots:
                matched_disk: Optional[DiskTelemetry] = None

                # Match by serial first, then by device name
                if slot.serial and slot.serial.strip().upper() in disk_by_serial:
                    matched_disk = disk_by_serial[slot.serial.strip().upper()]
                elif slot.device_path:
                    dev_clean = slot.device_path.replace("/dev/", "").strip()
                    if dev_clean in disk_by_dev:
                        matched_disk = disk_by_dev[dev_clean]

                if matched_disk:
                    slot.device_path = matched_disk.device_path
                    slot.model = matched_disk.model
                    slot.capacity = matched_disk.capacity_human
                    slot.temp = matched_disk.temperature_c if matched_disk.temperature_c > 0 else None

                    # LED Color Logic:
                    # Red = Critical sector failures
                    # Amber = Cable errors (UDMA) or High temperature (> 45°C)
                    # Green = Healthy
                    if (matched_disk.reallocated_sectors > 0 or
                        matched_disk.current_pending_sectors > 0 or
                        matched_disk.offline_uncorrectable > 0 or
                        (matched_disk.media_errors or 0) > 0):
                        slot.led_color = "red"
                    elif matched_disk.udma_crc_errors > 0 or (matched_disk.temperature_c >= 45):
                        slot.led_color = "amber"
                    else:
                        slot.led_color = "green"

                    # Set pool directly from discovered disk telemetry
                    if matched_disk.pool:
                        slot.pool = matched_disk.pool
                else:
                    if not slot.serial and not slot.device_path:
                        slot.led_color = "grey"

    def _migrate_from_legacy(self) -> Optional[ChassisConfig]:
        """Automatically parses legacy disklayout_config.json into the multi-compartment schema."""
        if not LEGACY_LAYOUT_FILE.exists():
            return None

        try:
            with open(LEGACY_LAYOUT_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)

            bays_list = data.get("bays", [])
            occupied_bays = [b for b in bays_list if b.get("serial") or b.get("drive_id")]

            # Create Supermicro 12+4+2 configuration
            chassis = ChassisPresets.supermicro_12_4_2(
                name=data.get("case", {}).get("name", "Supermicro Case"),
                rack="Rack 01"
            )

            # Map legacy slots (5..16 -> Front 1..12, 21..24 -> Top 13..16, 29..30 -> Rear 17..18)
            slot_mapping = {}
            for i in range(1, 13):
                slot_mapping[str(i + 4)] = ("front", i - 1)      # Legacy 5..16 -> Front Bay 1..12
            for i in range(1, 5):
                slot_mapping[str(i + 20)] = ("top", i - 1)       # Legacy 21..24 -> Top Bay 13..16
            slot_mapping["29"] = ("rear", 0)                    # Legacy 29 -> Rear Boot-L
            slot_mapping["30"] = ("rear", 1)                    # Legacy 30 -> Rear Boot-R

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

            logger.info("Migrated legacy disklayout_config.json into modern ChassisConfig.")
            return chassis

        except Exception as e:
            logger.error(f"Error migrating legacy disklayout: {e}")
            return None


# Standalone verification test
if __name__ == "__main__":
    from src.hal.simulator import SimulatorBackend

    print("Testing ChassisEngine Controller & Migration...")

    test_config_path = Path("test_chassis_layout.json")
    engine = ChassisEngine(config_path=test_config_path)

    print(f"  [✓] Loaded Chassis: '{engine.config.name}' (Rack: {engine.config.rack_location})")
    print(f"  [✓] Compartments: {[c.name for c in engine.config.compartments]}")
    print(f"  [✓] Occupied Bays: {engine.config.total_occupied_drives} / {engine.config.total_drives_capacity}")

    # Test Live Telemetry Enrichment using SimulatorBackend
    import asyncio
    async def test_enrich():
        hal = SimulatorBackend()
        disks = await hal.get_disks()
        pools = await hal.get_zpools()
        engine.enrich_with_telemetry(disks, pools)

        # Inspect Bay 1
        b1 = engine.config.compartments[0].slots[0]
        print(f"  [✓] Live Enriched Bay 1: {b1.slot_id} | Dev: {b1.device_path} | Temp: {b1.temp}°C | LED: {b1.led_color}")

    asyncio.run(test_enrich())
    print("\nChassisEngine validation complete!")
