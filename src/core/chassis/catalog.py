"""
src/core/chassis/catalog.py
Loads, categorizes, saves, and deletes data-driven chassis presets from JSON templates.
Supports Dell PowerEdge (R740xd series), Supermicro (SC847, SC836, CSE829, SC846, SC826),
QNAP (REXP-1220U, TVS-1271U, TS-879U), 45Drives, generic rack-mount servers, and custom user presets.
Protects built-in system presets from deletion while allowing full user preset lifecycle management.
"""

import os
import json
import logging
from pathlib import Path
from typing import List, Dict, Optional, Tuple, Any

from src.core.chassis.models import (
    ChassisConfig,
    Compartment,
    BaySlot,
    SlotType,
    IlluminationMode,
)

logger = logging.getLogger("multireport.chassis.catalog")

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _resolve_catalog_dirs() -> Tuple[Path, Path]:
    system_dir = Path(__file__).resolve().parent / "presets"
    system_dir.mkdir(parents=True, exist_ok=True)

    if Path("/config").exists() and os.access("/config", os.W_OK):
        user_dir = Path("/config/user/presets")
    else:
        user_dir = PROJECT_ROOT / "config" / "user" / "presets"

    user_dir.mkdir(parents=True, exist_ok=True)
    return system_dir, user_dir


SYSTEM_PRESETS_DIR, USER_PRESETS_DIR = _resolve_catalog_dirs()


class ChassisCatalog:
    """Manages system and user chassis layout preset templates."""

    @classmethod
    def list_presets(cls) -> List[ChassisConfig]:
        """Loads all chassis presets from both system and user directories."""
        presets: List[ChassisConfig] = []
        seen_ids = set()

        for d in (USER_PRESETS_DIR, SYSTEM_PRESETS_DIR):
            if not d.exists():
                continue
            for f in sorted(d.glob("*.json")):
                try:
                    with open(f, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                    cfg = ChassisConfig.model_validate(data)
                    cfg.is_custom = (d == USER_PRESETS_DIR)
                    if cfg.id not in seen_ids:
                        seen_ids.add(cfg.id)
                        presets.append(cfg)
                except Exception as e:
                    logger.warning(f"Could not load chassis preset {f.name}: {e}")

        if not presets:
            presets = cls._generate_builtin_fallbacks()

        return presets

    @classmethod
    def get_vendors(cls) -> List[str]:
        """Returns unique list of chassis vendors."""
        presets = cls.list_presets()
        vendors = set()
        for p in presets:
            if p.is_custom:
                vendors.add("Custom User Presets")
            elif p.vendor:
                vendors.add(p.vendor)
            else:
                vendors.add("Generic")
        return sorted(vendors)

    @classmethod
    def get_presets_by_vendor(cls, vendor_filter: str) -> List[ChassisConfig]:
        """Filters chassis presets by selected vendor."""
        presets = cls.list_presets()
        if not vendor_filter or vendor_filter == "All Vendors":
            return presets
        if vendor_filter == "Custom User Presets":
            return [p for p in presets if p.is_custom]
        return [p for p in presets if p.vendor == vendor_filter]

    @classmethod
    def get_preset_by_id(cls, preset_id: str) -> Optional[ChassisConfig]:
        """Retrieves a specific preset by ID."""
        for p in cls.list_presets():
            if p.id == preset_id:
                return p.model_copy(deep=True)
        return None

    @classmethod
    def save_user_preset(
        cls,
        config: ChassisConfig,
        preset_id: str,
        vendor: str,
        model_name: str,
        form_factor: str = "2U",
        description: str = "",
    ) -> Tuple[bool, str]:
        """Saves a customized chassis layout to /config/user/presets/{id}.json."""
        try:
            clean_id = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in preset_id).lower()
            if not clean_id:
                clean_id = "custom_preset"

            to_save = config.model_copy(deep=True)
            to_save.id = clean_id
            to_save.vendor = vendor.strip() or "Custom User Presets"
            to_save.model_name = model_name.strip() or "Custom Layout"
            to_save.name = to_save.model_name
            to_save.form_factor = form_factor
            to_save.description = description
            to_save.is_custom = True

            target_path = USER_PRESETS_DIR / f"{clean_id}.json"
            temp_path = target_path.with_suffix(".tmp")

            with open(temp_path, "w", encoding="utf-8") as f:
                f.write(to_save.model_dump_json(indent=2))
            temp_path.replace(target_path)

            logger.info(f"Saved custom chassis preset to {target_path}")
            return True, f"Saved preset '{to_save.model_name}' successfully."

        except Exception as e:
            logger.error(f"Failed to save user preset: {e}")
            return False, f"Save failed: {e}"

    @classmethod
    def delete_user_preset(cls, preset_id: str) -> Tuple[bool, str]:
        """
        Permanently deletes a custom user preset from /config/user/presets/{id}.json.
        Built-in system presets in SYSTEM_PRESETS_DIR are strictly protected from deletion.
        """
        try:
            clean_id = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in preset_id).lower()
            target_path = USER_PRESETS_DIR / f"{clean_id}.json"

            # Search by ID inside files if exact filename does not match
            if not target_path.exists():
                for f in USER_PRESETS_DIR.glob("*.json"):
                    try:
                        with open(f, "r", encoding="utf-8") as fh:
                            d = json.load(fh)
                        if d.get("id") == preset_id or f.stem == preset_id:
                            target_path = f
                            break
                    except Exception:
                        pass

            if not target_path.exists():
                return False, f"Custom preset '{preset_id}' not found in user presets directory."

            # Hard security boundary: ensure target is strictly inside USER_PRESETS_DIR
            if target_path.resolve().parent != USER_PRESETS_DIR.resolve():
                return False, "Security error: target preset path is outside user directory."

            target_path.unlink()
            logger.info(f"Deleted custom user preset {target_path.name}")
            return True, f"Custom preset '{preset_id}' deleted successfully."

        except Exception as e:
            logger.error(f"Failed to delete custom preset {preset_id}: {e}")
            return False, f"Delete failed: {e}"

    @classmethod
    def _generate_builtin_fallbacks(cls) -> List[ChassisConfig]:
        """Generates and writes standard vendor preset files on first boot."""
        generated: List[ChassisConfig] = []

        # =========================================================
        # 1. SUPERMICRO PRESETS (Column-Major, Bottom-Left Origin)
        # =========================================================

        # Supermicro SC847 36-Bay 4U
        front_36 = [
            BaySlot(
                slot_id=f"Slot {(c * 6) + r:02d}",
                slot_type=SlotType.HOTSWAP_BAY,
                has_led=True,
                illumination_mode=IlluminationMode.OOB_SES,
            )
            for r in reversed(range(6))
            for c in range(4)
        ]
        rear_36 = [
            BaySlot(
                slot_id=f"Rear {(c * 3) + r:02d}",
                slot_type=SlotType.HOTSWAP_BAY,
                has_led=True,
                illumination_mode=IlluminationMode.OOB_SES,
            )
            for r in reversed(range(3))
            for c in range(4)
        ]
        sc847 = ChassisConfig(
            id="supermicro_sc847_36bay",
            vendor="Supermicro",
            model_name="SC847 36-Bay (24 Front + 12 Rear)",
            name="Supermicro SC847 36-Bay 4U",
            form_factor="4U",
            description="Supermicro SC847 4U: 24 Front (6x4) + 12 Rear (3x4), Column-Major numbering with in-band SES locate.",
            compartments=[
                Compartment(id="front", name="Front Hot-Swap (24 Bays)", rows=6, cols=4, slots=front_36, illumination_mode=IlluminationMode.OOB_SES),
                Compartment(id="rear", name="Rear Hot-Swap (12 Bays)", rows=3, cols=4, slots=rear_36, illumination_mode=IlluminationMode.OOB_SES),
                Compartment(
                    id="boot",
                    name="Internal Boot Storage",
                    is_internal=True,
                    rows=1,
                    cols=2,
                    slots=[
                        BaySlot(slot_id="OS Boot-L", slot_type=SlotType.SATADOM, has_led=False, illumination_mode=IlluminationMode.NONE, location_guide="Motherboard SATADOM Header 1"),
                        BaySlot(slot_id="OS Boot-R", slot_type=SlotType.SATADOM, has_led=False, illumination_mode=IlluminationMode.NONE, location_guide="Motherboard SATADOM Header 2"),
                    ],
                ),
            ],
        )
        generated.append(sc847)

        # Supermicro SC836 16-Bay 3U (4x4 Column-Major)
        front_16 = [
            BaySlot(
                slot_id=f"Slot {(c * 4) + r:02d}",
                slot_type=SlotType.HOTSWAP_BAY,
                has_led=True,
                illumination_mode=IlluminationMode.OOB_SES,
            )
            for r in reversed(range(4))
            for c in range(4)
        ]
        sc836 = ChassisConfig(
            id="supermicro_sc836_16bay",
            vendor="Supermicro",
            model_name="SC836 16-Bay 3U",
            name="Supermicro SC836 16-Bay 3U",
            form_factor="3U",
            description="Supermicro SC836 3U: 16 Front 3.5\" bays (4x4), Column-Major starting bottom-left at Slot 00 with SES locate.",
            compartments=[
                Compartment(id="front", name="Front Hot-Swap (16 Bays)", rows=4, cols=4, slots=front_16, illumination_mode=IlluminationMode.OOB_SES),
            ],
        )
        generated.append(sc836)

        # Supermicro CSE829 12+4+2 2U
        front_12 = [
            BaySlot(
                slot_id=f"Slot {(c * 3) + r:02d}",
                slot_type=SlotType.HOTSWAP_BAY,
                has_led=True,
                illumination_mode=IlluminationMode.OOB_SES,
            )
            for r in reversed(range(3))
            for c in range(4)
        ]
        top_4 = [
            BaySlot(
                slot_id=f"Inside {i:02d}",
                slot_type=SlotType.INTERNAL_SLED,
                has_led=True,
                illumination_mode=IlluminationMode.INBAND_PIN11,
                location_guide=f"Chassis Zone: Mid-Chassis Internal Tray (Top-Lid Indicator Bezel) | Sled {i:02d} (Bracket {i+1} from Left)",
            )
            for i in range(4)
        ]
        rear_2 = [
            BaySlot(
                slot_id="Rear Boot-L (SATA)",
                slot_type=SlotType.HOTSWAP_BAY,
                has_led=True,
                illumination_mode=IlluminationMode.INBAND_PIN11,
                location_guide="Rear Boot Sled Bracket (Left Caddy) - Activity Strobe Enabled",
            ),
            BaySlot(
                slot_id="Rear Boot-R (SATA)",
                slot_type=SlotType.HOTSWAP_BAY,
                has_led=True,
                illumination_mode=IlluminationMode.INBAND_PIN11,
                location_guide="Rear Boot Sled Bracket (Right Caddy) - Activity Strobe Enabled",
            ),
        ]
        cse829 = ChassisConfig(
            id="supermicro_cse829_12_4_2",
            vendor="Supermicro",
            model_name="CSE829 12+4+2 (12 Front + 4 Mid + 2 Rear)",
            name="Supermicro CSE829 2U",
            form_factor="2U",
            description="Supermicro CSE829 2U: 12 Front (3x4) + 4 Mid-Chassis Internal Sleds (Top-Lid Indicators) + 2 Rear Boot Sleds.",
            compartments=[
                Compartment(id="front", name="Front Hot-Swap (12 Bays)", rows=3, cols=4, slots=front_12, illumination_mode=IlluminationMode.OOB_SES),
                Compartment(id="top", name="Inside Top Sleds (4 Bays)", is_internal=True, rows=1, cols=4, slots=top_4, illumination_mode=IlluminationMode.INBAND_PIN11),
                Compartment(id="rear", name="Rear Boot Sleds (Motherboard SATA)", rows=1, cols=2, slots=rear_2, illumination_mode=IlluminationMode.INBAND_PIN11),
            ],
        )
        generated.append(cse829)

        # =========================================================
        # 2. QNAP PRESETS (Row-Major, Bottom-Left Origin, 1-Indexed)
        # =========================================================

        # QNAP 12-Bay 2U (REXP-1220U-RP / TVS-1271U-RP Series)
        qnap_12 = [
            BaySlot(
                slot_id=f"Bay {(r * 4) + c + 1:02d}",
                slot_type=SlotType.HOTSWAP_BAY,
                has_led=True,
                illumination_mode=IlluminationMode.OOB_SES,
            )
            for r in reversed(range(3))
            for c in range(4)
        ]
        qnap_12bay = ChassisConfig(
            id="qnap_12bay_2u",
            vendor="QNAP",
            model_name="QNAP 12-Bay 2U (REXP-1220U / TVS-1271U Series)",
            name="QNAP 12-Bay 2U Rackmount",
            form_factor="2U",
            description="QNAP 2U 12-Bay: 12 Front 3.5\" bays (3x4), Row-Major starting bottom-left at Bay 01 (Top: 09..12, Mid: 05..08, Bottom: 01..04).",
            compartments=[
                Compartment(id="front", name="QNAP Front Hot-Swap (12 Bays)", rows=3, cols=4, slots=qnap_12, illumination_mode=IlluminationMode.OOB_SES)
            ],
        )
        generated.append(qnap_12bay)

        # QNAP 8-Bay 2U (TS-879U-RP Series)
        qnap_8 = [
            BaySlot(
                slot_id=f"Bay {(r * 4) + c + 1:02d}",
                slot_type=SlotType.HOTSWAP_BAY,
                has_led=True,
                illumination_mode=IlluminationMode.OOB_SES,
            )
            for r in reversed(range(2))
            for c in range(4)
        ]
        qnap_8bay = ChassisConfig(
            id="qnap_8bay_2u",
            vendor="QNAP",
            model_name="QNAP 8-Bay 2U (TS-879U Series)",
            name="QNAP 8-Bay 2U Rackmount",
            form_factor="2U",
            description="QNAP 2U 8-Bay: 8 Front 3.5\" bays (2x4), Row-Major starting bottom-left at Bay 01 (Top: 05..08, Bottom: 01..04).",
            compartments=[
                Compartment(id="front", name="QNAP Front Hot-Swap (8 Bays)", rows=2, cols=4, slots=qnap_8, illumination_mode=IlluminationMode.OOB_SES)
            ],
        )
        generated.append(qnap_8bay)

        # =========================================================
        # 3. DELL POWEREDGE R740XD PRESETS (Row-Major, Top-Left Origin)
        # =========================================================
        def build_dell_24sff(p_id: str, title: str, nvme_count: int) -> ChassisConfig:
            slots = []
            nvme_start = 24 - nvme_count
            for i in range(24):
                is_nvme = (i >= nvme_start)
                s_id = f"Bay {i:02d} [NVMe]" if is_nvme else f"Bay {i:02d}"
                s_type = SlotType.M2_NVME if is_nvme else SlotType.HOTSWAP_BAY
                slots.append(BaySlot(slot_id=s_id, slot_type=s_type, has_led=True, illumination_mode=IlluminationMode.OOB_SES))

            return ChassisConfig(
                id=p_id,
                vendor="Dell PowerEdge",
                model_name=title,
                name=f"Dell PowerEdge {title}",
                form_factor="2U",
                description=f"Dell PowerEdge R740xd 2U: 24 x 2.5\" Front bays ({24 - nvme_count} SAS/SATA + {nvme_count} NVMe).",
                compartments=[
                    Compartment(id="front", name="Front Hot-Swap Bays (24 SFF)", rows=2, cols=12, slots=slots, illumination_mode=IlluminationMode.OOB_SES)
                ],
            )

        generated.append(build_dell_24sff("dell_r740xd_24sff", "R740xd 24SFF (All SAS/SATA/SSD)", 0))
        generated.append(build_dell_24sff("dell_r740xd_24sff_4nvme", "R740xd 24SFF (20 SAS/SATA + 4 NVMe)", 4))
        generated.append(build_dell_24sff("dell_r740xd_24sff_8nvme", "R740xd 24SFF (16 SAS/SATA + 8 NVMe)", 8))
        generated.append(build_dell_24sff("dell_r740xd_24sff_12nvme", "R740xd 24SFF (12 SAS/SATA + 12 NVMe)", 12))

        # Dell R740xd 12LFF (Front Only)
        lff_12 = [BaySlot(slot_id=f"Bay {i:02d}", has_led=True, illumination_mode=IlluminationMode.OOB_SES) for i in range(12)]
        generated.append(
            ChassisConfig(
                id="dell_r740xd_12lff",
                vendor="Dell PowerEdge",
                model_name="R740xd 12LFF (Front Only)",
                name="Dell PowerEdge R740xd 12LFF",
                form_factor="2U",
                description="Dell PowerEdge R740xd 2U: 12 x 3.5\" Front Bays (3 rows x 4 columns).",
                compartments=[
                    Compartment(id="front", name="Front Hot-Swap Bays (12 LFF)", rows=3, cols=4, slots=lff_12, illumination_mode=IlluminationMode.OOB_SES)
                ],
            )
        )

        # Dell R740xd 12LFF Front + 2LFF Rear FlexBay
        r740xd_rear = [
            BaySlot(slot_id="Rear Bay 12", has_led=True, illumination_mode=IlluminationMode.OOB_SES),
            BaySlot(slot_id="Rear Bay 13", has_led=True, illumination_mode=IlluminationMode.OOB_SES)
        ]
        generated.append(
            ChassisConfig(
                id="dell_r740xd_12lff_2rear",
                vendor="Dell PowerEdge",
                model_name="R740xd 12LFF Front + 2LFF Rear FlexBay",
                name="Dell PowerEdge R740xd 14LFF",
                form_factor="2U",
                description="Dell PowerEdge R740xd 2U: 12 Front 3.5\" + 2 Rear FlexBay 3.5\".",
                compartments=[
                    Compartment(id="front", name="Front Hot-Swap (12 LFF)", rows=3, cols=4, slots=lff_12, illumination_mode=IlluminationMode.OOB_SES),
                    Compartment(id="rear", name="Rear FlexBay (2 LFF)", rows=1, cols=2, slots=r740xd_rear, illumination_mode=IlluminationMode.OOB_SES),
                ],
            )
        )

        # =========================================================
        # 4. 45DRIVES & GENERIC PRESETS
        # =========================================================
        s45_bays = [BaySlot(slot_id=f"Slot {i:02d}", has_led=False, illumination_mode=IlluminationMode.NONE, location_guide=f"Row {(i-1)//15 + 1}, Col {(i-1)%15 + 1}") for i in range(1, 46)]
        s45_boot = [
            BaySlot(slot_id="OS Boot 1", slot_type=SlotType.M2_NVME, has_led=False, illumination_mode=IlluminationMode.NONE, location_guide="Motherboard M.2 Slot 1"),
            BaySlot(slot_id="OS Boot 2", slot_type=SlotType.M2_NVME, has_led=False, illumination_mode=IlluminationMode.NONE, location_guide="Motherboard M.2 Slot 2"),
        ]
        generated.append(
            ChassisConfig(
                id="45drives_storinator_s45",
                vendor="45Drives",
                model_name="Storinator S45 (45 Bays)",
                name="45Drives Storinator S45",
                form_factor="4U Top-Loader",
                description="45Drives Storinator S45: 45 Top-Loading 3.5\" bays (3 rows x 15 columns).",
                compartments=[
                    Compartment(id="top_bays", name="Top-Loading Hot-Swap (45 Bays)", rows=3, cols=15, slots=s45_bays, illumination_mode=IlluminationMode.NONE),
                    Compartment(id="boot", name="Internal Boot Storage", is_internal=True, rows=1, cols=2, slots=s45_boot, illumination_mode=IlluminationMode.NONE),
                ],
            )
        )

        # Generic 24-Bay 4U
        gen_24 = [BaySlot(slot_id=f"Slot {i:02d}", has_led=True, illumination_mode=IlluminationMode.OOB_SES) for i in range(24)]
        generated.append(
            ChassisConfig(
                id="generic_24bay_4u",
                vendor="Generic",
                model_name="Standard 24-Bay 4U (Front Only)",
                name="Standard 24-Bay 4U",
                form_factor="4U",
                description="Generic 24-Bay 4U: 24 Front 3.5\" hot-swap bays (6 rows x 4 columns).",
                compartments=[
                    Compartment(id="front", name="Front Hot-Swap (24 Bays)", rows=6, cols=4, slots=gen_24, illumination_mode=IlluminationMode.OOB_SES)
                ],
            )
        )

        # Generic 16-Bay 3U
        gen_16 = [BaySlot(slot_id=f"Slot {i:02d}", has_led=True, illumination_mode=IlluminationMode.OOB_SES) for i in range(16)]
        generated.append(
            ChassisConfig(
                id="generic_16bay_3u",
                vendor="Generic",
                model_name="Standard 16-Bay 3U",
                name="Standard 16-Bay 3U",
                form_factor="3U",
                description="Generic 16-Bay 3U: 16 Front 3.5\" hot-swap bays (4 rows x 4 columns).",
                compartments=[
                    Compartment(id="front", name="Front Hot-Swap (16 Bays)", rows=4, cols=4, slots=gen_16, illumination_mode=IlluminationMode.OOB_SES)
                ],
            )
        )

        # Generic 8-Bay 2U
        gen_8 = [BaySlot(slot_id=f"Slot {i:02d}", has_led=True, illumination_mode=IlluminationMode.OOB_SES) for i in range(8)]
        generated.append(
            ChassisConfig(
                id="generic_8bay_2u",
                vendor="Generic",
                model_name="Standard 8-Bay 2U",
                name="Standard 8-Bay 2U",
                form_factor="2U",
                description="Generic 8-Bay 2U: 8 Front 3.5\" hot-swap bays (2 rows x 4 columns).",
                compartments=[
                    Compartment(id="front", name="Front Hot-Swap (8 Bays)", rows=2, cols=4, slots=gen_8, illumination_mode=IlluminationMode.OOB_SES)
                ],
            )
        )

        for cfg in generated:
            try:
                dest = SYSTEM_PRESETS_DIR / f"{cfg.id}.json"
                if not dest.exists():
                    with open(dest, "w", encoding="utf-8") as f:
                        f.write(cfg.model_dump_json(indent=2))
            except Exception:
                pass

        return generated
