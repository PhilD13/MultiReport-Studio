"""
src/core/chassis/models.py
Pydantic data models for physical chassis layout, compartments, slots, illumination tiers, and presets.
"""

from enum import Enum
from typing import List, Optional, Tuple, Any
from pydantic import BaseModel, Field


class SlotType(str, Enum):
    HOTSWAP_BAY = "hotswap"        # Standard front/rear 3.5" or 2.5" caddies
    INTERNAL_SLED = "internal"     # Screwed inside chassis lid or bottom floor
    SATADOM = "satadom"            # Motherboard-mounted SATA DOM flash module
    M2_NVME = "m2_nvme"            # Motherboard M.2 slot or PCIe NVMe carrier
    USB_BOOT = "usb"               # Internal USB header / flash module
    PCIE_AIC = "pcie_aic"          # PCIe Add-in card storage


class IlluminationMode(str, Enum):
    SES_LOCATE = "ses_locate"            # Physical blue/amber locate LED via in-band SES
    ACTIVITY_STROBE = "activity_strobe"  # Physical green activity strobe via unbuffered direct I/O read pulses
    BLIND_INTERNAL = "blind_internal"    # No physical LEDs exist (bare bracket under lid / SATADOM)
    TOP_LOAD_DRAWER = "top_load_drawer"  # Slide-out drawer or silk-screened top-loading tray


class BaySlot(BaseModel):
    """Represents an individual physical drive bay, slot, or internal header."""
    slot_id: str
    slot_type: SlotType = SlotType.HOTSWAP_BAY
    device_path: str = ""
    serial: str = ""
    model: str = ""
    capacity: str = ""
    pool: str = ""
    temp: Optional[int] = None
    led_color: str = "grey"
    address: str = ""
    has_led: bool = True
    illumination_mode: IlluminationMode = IlluminationMode.SES_LOCATE
    location_guide: str = ""             # Human-readable physical navigation instructions

    @property
    def is_occupied(self) -> bool:
        return bool(self.serial or self.device_path)

    @property
    def drive_id(self) -> str:
        return self.device_path.replace("/dev/", "").strip()

    @property
    def drive_temp(self) -> str:
        return str(self.temp) if self.temp is not None else ""


class Compartment(BaseModel):
    """Represents a physical enclosure, compartment, drawer, or external JBOD shelf."""
    id: str
    name: str
    rack_unit: str = ""
    is_internal: bool = False
    is_external: bool = False            # True if external JBOD expansion chassis
    is_powered_on: bool = True           # False if external JBOD is turned off
    enclosure_wwn: str = ""              # Bound physical backplane WWN
    illumination_mode: IlluminationMode = IlluminationMode.SES_LOCATE
    rows: int = 1
    cols: int = 4
    slots: List[BaySlot] = Field(default_factory=list)

    @property
    def total_slots(self) -> int:
        return len(self.slots)

    @property
    def occupied_count(self) -> int:
        return sum(1 for s in self.slots if s.is_occupied)


class ChassisConfig(BaseModel):
    """Root configuration representing an entire storage server chassis and attached shelves."""
    id: str = "default_chassis"
    name: str = "Main Storage System"
    vendor: str = "Generic"
    model_name: str = ""
    form_factor: str = "2U"
    rack_location: str = ""
    description: str = ""
    high_contrast: bool = False
    is_custom: bool = False
    compartments: List[Compartment] = Field(default_factory=list)

    @property
    def total_drives_capacity(self) -> int:
        return sum(c.total_slots for c in self.compartments if c.is_powered_on)

    @property
    def total_occupied_drives(self) -> int:
        return sum(c.occupied_count for c in self.compartments if c.is_powered_on)

    def find_by_serial(self, serial: str) -> Optional[Tuple[Compartment, BaySlot]]:
        clean = serial.strip().upper()
        for comp in self.compartments:
            for slot in comp.slots:
                if slot.serial and slot.serial.strip().upper() == clean:
                    return comp, slot
        return None

    def find_by_device(self, dev_path: str) -> Optional[Tuple[Compartment, BaySlot]]:
        clean = dev_path.replace("/dev/", "").strip()
        for comp in self.compartments:
            for slot in comp.slots:
                if slot.device_path and slot.device_path.replace("/dev/", "").strip() == clean:
                    return comp, slot
        return None


class ChassisPresets:
    """Backward-compatibility facade redirecting legacy preset calls to ChassisCatalog."""

    @staticmethod
    def supermicro_36bay_4u():
        from src.core.chassis.catalog import ChassisCatalog
        return ChassisCatalog.get_preset_by_id("supermicro_sc847_36bay")

    @staticmethod
    def supermicro_12_4_2():
        from src.core.chassis.catalog import ChassisCatalog
        return ChassisCatalog.get_preset_by_id("supermicro_cse829_12_4_2")

    @staticmethod
    def standard_24bay_4u():
        from src.core.chassis.catalog import ChassisCatalog
        return ChassisCatalog.get_preset_by_id("generic_24bay_4u")

    @staticmethod
    def standard_16bay_3u():
        from src.core.chassis.catalog import ChassisCatalog
        return ChassisCatalog.get_preset_by_id("generic_16bay_3u")

    @staticmethod
    def standard_8bay_2u():
        from src.core.chassis.catalog import ChassisCatalog
        return ChassisCatalog.get_preset_by_id("generic_8bay_2u")

    @staticmethod
    def storinator_s45():
        from src.core.chassis.catalog import ChassisCatalog
        return ChassisCatalog.get_preset_by_id("45drives_storinator_s45")
