from enum import Enum
from typing import List, Optional, Dict, Tuple, Any
from pydantic import BaseModel, Field


class SlotType(str, Enum):
    HOTSWAP_BAY = "hotswap"        # Standard front/rear 3.5" or 2.5" caddies
    INTERNAL_SLED = "internal"     # Screwed inside chassis lid or bottom floor
    SATADOM = "satadom"            # Motherboard-mounted SATA DOM flash module
    M2_NVME = "m2_nvme"            # Motherboard M.2 slot or PCIe AIC carrier
    USB_BOOT = "usb"               # Internal USB header / flash module
    PCIE_AIC = "pcie_aic"          # PCIe Add-in card storage (e.g. Optane, Fusion-io)


class BaySlot(BaseModel):
    """Represents an individual physical drive bay, slot, or internal motherboard header."""
    slot_id: str                   # Human label: e.g. "Bay 01", "DOM-1", "M.2-A", "Slot 12"
    slot_type: SlotType = SlotType.HOTSWAP_BAY
    device_path: str = ""          # e.g. "/dev/sda"
    serial: str = ""               # Physical drive serial number
    model: str = ""                # Model string
    capacity: str = ""             # e.g. "8.00TB", "800GB"
    pool: str = ""                 # e.g. "Pool1", "boot-pool"
    temp: Optional[int] = None     # Current temperature in Celsius
    led_color: str = "grey"        # "green", "amber", "red", "grey"
    address: str = ""              # Controller address (e.g. "1:0:4:0" or "PCIe 0000:03:00.0")

    @property
    def is_occupied(self) -> bool:
        """Returns True if a drive is mapped to this slot."""
        return bool(self.serial or self.device_path)
    @property
    def drive_id(self) -> str:
        """Alias returning clean device name (e.g. 'sdi')."""
        return self.device_path.replace("/dev/", "").strip()

    @property
    def drive_temp(self) -> str:
        """Alias returning temperature string."""
        return str(self.temp) if self.temp is not None else ""

class Compartment(BaseModel):
    """
    Represents a physical enclosure, chassis compartment, or drawer.
    Examples:
      - 'Front Hot-Swap Bays' (3 rows x 4 cols = 12 bays)
      - 'Inside Top Sleds' (1 row x 4 cols = 4 bays)
      - 'JBOD 1 - Top Drawer 1' (1 row x 12 cols = 12 bays)
      - 'Motherboard Boot Storage' (2 SATADOM slots)
    """
    id: str                        # Unique ID (e.g. "front", "drawer_1", "satadom")
    name: str                      # Display title
    rack_unit: str = ""            # Optional physical rack height: e.g. "U14-U17"
    is_internal: bool = False      # True = Requires opening lid/chassis, False = External hotswap
    rows: int = 1                  # Grid rows
    cols: int = 4                  # Grid columns
    slots: List[BaySlot] = Field(default_factory=list)

    @property
    def total_slots(self) -> int:
        return len(self.slots)

    @property
    def occupied_count(self) -> int:
        return sum(1 for s in self.slots if s.is_occupied)


class ChassisConfig(BaseModel):
    """
    Root configuration representing an entire storage server or rack system.
    Supports single servers or multi-enclosure systems scaling to 200+ drives.
    """
    name: str = "Main Storage System"
    rack_location: str = ""        # e.g. "Rack 01 - Units 14 to 28"
    description: str = ""
    high_contrast: bool = False
    compartments: List[Compartment] = Field(default_factory=list)

    @property
    def total_drives_capacity(self) -> int:
        return sum(c.total_slots for c in self.compartments)

    @property
    def total_occupied_drives(self) -> int:
        return sum(c.occupied_count for c in self.compartments)

    def find_by_serial(self, serial: str) -> Optional[Tuple[Compartment, BaySlot]]:
        """Finds the compartment and slot housing a specific serial number."""
        clean = serial.strip().upper()
        for comp in self.compartments:
            for slot in comp.slots:
                if slot.serial and slot.serial.strip().upper() == clean:
                    return comp, slot
        return None

    def find_by_device(self, dev_path: str) -> Optional[Tuple[Compartment, BaySlot]]:
        """Finds the compartment and slot housing a specific device node (e.g. /dev/sda)."""
        clean = dev_path.replace("/dev/", "").strip()
        for comp in self.compartments:
            for slot in comp.slots:
                if slot.device_path and slot.device_path.replace("/dev/", "").strip() == clean:
                    return comp, slot
        return None


# =====================================================================
# BUILT-IN ENTERPRISE CHASSIS PRESETS
# =====================================================================
class ChassisPresets:
    """Factory creating pre-configured layouts for common enterprise & custom cases."""

    @staticmethod
    def supermicro_12_4_2(name="Supermicro 12x4x2", rack="Rack 01 (4U)") -> "ChassisConfig":
        """
        Supermicro 12 Front (3x4) + 4 Inside Top Sleds (1x4) + 2 Rear Boot Sleds (Motherboard SATA).
        Front follows Supermicro Column-Major ordering (Slot 00 at bottom-left):
          Row 3 (Top):    Slot 02, Slot 05, Slot 08, Slot 11
          Row 2 (Middle): Slot 01, Slot 04, Slot 07, Slot 10
          Row 1 (Bottom): Slot 00, Slot 03, Slot 06, Slot 09
        """
        # Formatted in visual display order (Row 3, then Row 2, then Row 1)
        front_slots = [
            # Top visual row
            BaySlot(slot_id="Slot 02"), BaySlot(slot_id="Slot 05"), BaySlot(slot_id="Slot 08"), BaySlot(slot_id="Slot 11"),
            # Middle visual row
            BaySlot(slot_id="Slot 01"), BaySlot(slot_id="Slot 04"), BaySlot(slot_id="Slot 07"), BaySlot(slot_id="Slot 10"),
            # Bottom visual row
            BaySlot(slot_id="Slot 00"), BaySlot(slot_id="Slot 03"), BaySlot(slot_id="Slot 06"), BaySlot(slot_id="Slot 09"),
        ]

        top_slots = [
            BaySlot(slot_id="Inside 00", slot_type=SlotType.INTERNAL_SLED),
            BaySlot(slot_id="Inside 01", slot_type=SlotType.INTERNAL_SLED),
            BaySlot(slot_id="Inside 02", slot_type=SlotType.INTERNAL_SLED),
            BaySlot(slot_id="Inside 03", slot_type=SlotType.INTERNAL_SLED),
        ]

        rear_slots = [
            BaySlot(slot_id="Rear Boot-L (SATA)", slot_type=SlotType.HOTSWAP_BAY),
            BaySlot(slot_id="Rear Boot-R (SATA)", slot_type=SlotType.HOTSWAP_BAY),
        ]

        return ChassisConfig(
            name=name,
            rack_location=rack,
            compartments=[
                Compartment(id="front", name="Front Hot-Swap (12 Bays)", rows=3, cols=4, slots=front_slots),
                Compartment(id="top", name="Inside Top Sleds (4 Bays)", is_internal=True, rows=1, cols=4, slots=top_slots),
                Compartment(id="rear", name="Rear Boot Sleds (Motherboard SATA)", rows=1, cols=2, slots=rear_slots),
            ]
        )

    @staticmethod
    def supermicro_36bay_4u(name="Supermicro 36-Bay 4U", rack="Rack 01 (4U)") -> "ChassisConfig":
        """
        Supermicro SC847 4U: 24 Front (6x4) + 12 Rear (3x4) + 2 Internal Boot.
        Follows Supermicro Column-Major ordering (Slot 00 at bottom-left).
        """
        front_slots = []
        # 6 rows x 4 cols: generate from top row (Row 5) down to bottom row (Row 0)
        for r in reversed(range(6)):
            for c in range(4):
                slot_num = (c * 6) + r
                front_slots.append(BaySlot(slot_id=f"Slot {slot_num:02d}"))

        rear_slots = []
        # Rear 3 rows x 4 cols: Slots 24 to 35
        for r in reversed(range(3)):
            for c in range(4):
                slot_num = 24 + (c * 3) + r
                rear_slots.append(BaySlot(slot_id=f"Rear {slot_num:02d}"))

        boot_slots = [
            BaySlot(slot_id="OS Boot-L", slot_type=SlotType.SATADOM),
            BaySlot(slot_id="OS Boot-R", slot_type=SlotType.SATADOM),
        ]

        return ChassisConfig(
            name=name,
            rack_location=rack,
            compartments=[
                Compartment(id="front", name="Front Hot-Swap (24 Bays)", rows=6, cols=4, slots=front_slots),
                Compartment(id="rear", name="Rear Hot-Swap (12 Bays)", rows=3, cols=4, slots=rear_slots),
                Compartment(id="boot", name="Internal Boot Storage", is_internal=True, rows=1, cols=2, slots=boot_slots),
            ]
        )


    @staticmethod
    def standard_8bay_2u(name="Standard 2U 8-Bay", rack="2U") -> ChassisConfig:
        """Standard 2U 8-Bay (2 rows x 4 cols) + 2 internal SATADOM boot headers."""
        front_slots = [BaySlot(slot_id=f"Bay {i}") for i in range(1, 9)]
        dom_slots = [
            BaySlot(slot_id="SATADOM 1", slot_type=SlotType.SATADOM),
            BaySlot(slot_id="SATADOM 2", slot_type=SlotType.SATADOM),
        ]
        return ChassisConfig(
            name=name,
            rack_location=rack,
            compartments=[
                Compartment(id="front", name="Front Hot-Swap Bays", rows=2, cols=4, slots=front_slots),
                Compartment(id="dom", name="Motherboard Boot (SATADOM)", is_internal=True, rows=1, cols=2, slots=dom_slots),
            ]
        )

    @staticmethod
    def standard_16bay_3u(name="Standard 3U 16-Bay", rack="3U") -> ChassisConfig:
        """Standard 3U 16-Bay (4 rows x 4 cols) + 2 M.2 NVMe boot slots."""
        front_slots = [BaySlot(slot_id=f"Bay {i:02d}") for i in range(1, 17)]
        m2_slots = [
            BaySlot(slot_id="M.2 Slot 1", slot_type=SlotType.M2_NVME),
            BaySlot(slot_id="M.2 Slot 2", slot_type=SlotType.M2_NVME),
        ]
        return ChassisConfig(
            name=name,
            rack_location=rack,
            compartments=[
                Compartment(id="front", name="Front Hot-Swap (16 Bays)", rows=4, cols=4, slots=front_slots),
                Compartment(id="boot", name="Internal M.2 NVMe Boot", is_internal=True, rows=1, cols=2, slots=m2_slots),
            ]
        )
    @staticmethod
    def standard_24bay_4u(name="Standard 4U 24-Bay", rack="4U") -> "ChassisConfig":
        """Standard 4U 24-Bay (6 rows x 4 cols) + 2 Internal M.2."""
        front_slots = [BaySlot(slot_id=f"Bay {i:02d}") for i in range(1, 25)]
        boot_slots = [
            BaySlot(slot_id="M.2 Slot 1", slot_type=SlotType.M2_NVME),
            BaySlot(slot_id="M.2 Slot 2", slot_type=SlotType.M2_NVME),
        ]
        return ChassisConfig(
            name=name,
            rack_location=rack,
            compartments=[
                Compartment(id="front", name="Front Hot-Swap (24 Bays)", rows=6, cols=4, slots=front_slots),
                Compartment(id="boot", name="Internal M.2 NVMe Boot", is_internal=True, rows=1, cols=2, slots=boot_slots),
            ]
        )

    @staticmethod
    def storinator_s45(name="45Drives Storinator S45", rack="4U Top-Loader") -> ChassisConfig:
        """45Drives Storinator S45: 45 Top-Loading 3.5\" bays (3 rows x 15 columns) + M.2 Boot."""
        bays = [BaySlot(slot_id=f"Slot {i:02d}") for i in range(1, 46)]
        boot = [
            BaySlot(slot_id="OS Boot 1", slot_type=SlotType.M2_NVME),
            BaySlot(slot_id="OS Boot 2", slot_type=SlotType.M2_NVME),
        ]
        return ChassisConfig(
            name=name,
            rack_location=rack,
            compartments=[
                Compartment(id="top_bays", name="Top-Loading Hot-Swap (45 Bays)", rows=3, cols=15, slots=bays),
                Compartment(id="boot", name="Internal Boot Storage", is_internal=True, rows=1, cols=2, slots=boot),
            ]
        )

    @staticmethod
    def multi_enclosure_204bay(name="Enterprise High-Density Cluster", rack="Rack 01 (U08 - U28)") -> ChassisConfig:
        """Scales to massive 200+ drive configurations: 1 Head Node (24 bays) + 3x 60-Bay Top-Loading JBODs."""
        head_slots = [BaySlot(slot_id=f"Head-{i:02d}") for i in range(1, 25)]
        jbod1_slots = [BaySlot(slot_id=f"J1-{i:02d}") for i in range(1, 61)]
        jbod2_slots = [BaySlot(slot_id=f"J2-{i:02d}") for i in range(1, 61)]
        jbod3_slots = [BaySlot(slot_id=f"J3-{i:02d}") for i in range(1, 61)]

        return ChassisConfig(
            name=name,
            rack_location=rack,
            compartments=[
                Compartment(id="head", name="Head Node (24 Bays)", rack_unit="U08-U11", rows=6, cols=4, slots=head_slots),
                Compartment(id="jbod1", name="SAS JBOD 1 (60 Bays)", rack_unit="U12-U15", rows=5, cols=12, slots=jbod1_slots),
                Compartment(id="jbod2", name="SAS JBOD 2 (60 Bays)", rack_unit="U16-U19", rows=5, cols=12, slots=jbod2_slots),
                Compartment(id="jbod3", name="SAS JBOD 3 (60 Bays)", rack_unit="U20-U23", rows=5, cols=12, slots=jbod3_slots),
            ]
        )


# =====================================================================
# STANDALONE VERIFICATION TEST
# =====================================================================
if __name__ == "__main__":
    print("Testing Enterprise Multi-Chassis & Compartment Models...")

    # 1. Test Supermicro 12+4+2 Preset
    sm = ChassisPresets.supermicro_12_4_2()
    print(f"\n[Preset 1: {sm.name}] (Rack: {sm.rack_location})")
    print(f"  Total Drive Capacity: {sm.total_drives_capacity} slots")
    for c in sm.compartments:
        internal_tag = "[INTERNAL LID]" if c.is_internal else "[HOT-SWAP]"
        print(f"  • {c.name:<32} {internal_tag:<15} ({c.rows}x{c.cols} = {c.total_slots} slots)")

    # 2. Test Storinator S45 Preset
    s45 = ChassisPresets.storinator_s45()
    print(f"\n[Preset 2: {s45.name}] (Rack: {s45.rack_location})")
    print(f"  Total Drive Capacity: {s45.total_drives_capacity} slots")
    for c in s45.compartments:
        print(f"  • {c.name:<32} ({c.rows}x{c.cols} = {c.total_slots} slots)")

    # 3. Test 204-Drive High-Density Multi-Enclosure Scale Test
    mega = ChassisPresets.multi_enclosure_204bay()
    print(f"\n[Preset 3: {mega.name}] (Rack: {mega.rack_location})")
    print(f"  Total Scaled Capacity: {mega.total_drives_capacity} drives across {len(mega.compartments)} enclosures")
    for c in mega.compartments:
        print(f"  • {c.name:<25} Rack: {c.rack_unit:<10} ({c.rows}x{c.cols} = {c.total_slots} slots)")

    # 4. Test SATADOM Mapping
    s45.compartments[1].slots[0].device_path = "/dev/sda"
    s45.compartments[1].slots[0].serial = "SATADOM-BOOT-9821"
    s45.compartments[1].slots[0].pool = "boot-pool"

    match = s45.find_by_serial("SATADOM-BOOT-9821")
    assert match is not None
    comp, slot = match
    print(f"\n[✓] SATADOM Hardware Location Lookup:")
    print(f"    Serial: {slot.serial} -> Located in: {comp.name} -> Label: '{slot.slot_id}' (Pool: {slot.pool})")

    print("\nAll enterprise chassis models validated successfully!")
