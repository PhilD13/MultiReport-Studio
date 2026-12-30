"""
src/core/chassis/models_hardware.py
Pydantic v2 data models for raw hardware topology ingestion.
Provides custom pre-validators to normalize messy CLI outputs (smartctl, lsscsi, sas2ircu),
clean Seagate multi-word quirks, and compute canonical physical addresses.
"""

import re
from datetime import datetime
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field, field_validator, ConfigDict

from src.core.chassis.models import SlotType, IlluminationMode


def normalize_serial(serial: Any) -> str:
    """Normalizes drive serials, stripping non-printable characters and Seagate 20-byte SAS VPD padding."""
    if not serial:
        return ""
    clean = re.sub(r'^[^\w]+', '', str(serial).strip())
    clean = re.sub(r'[^\w\-]', '', clean).upper()
    if len(clean) == 20:
        if clean[8:12] == "0000" or clean[8:13] == "00000":
            return clean[:8]
    return clean


def normalize_wwn(wwn: Any) -> str:
    """Normalizes WWN strings by stripping 0x prefixes, colons, hyphens, and whitespace."""
    if not wwn:
        return ""
    clean = re.sub(r'^(0x|0X)', '', str(wwn).strip())
    clean = re.sub(r'[^0-9a-fA-F]', '', clean).upper()
    return clean


def shelf_label(base_name: str, wwn: Any) -> str:
    """Names a shelf by its enclosure WWN; Linux host and controller numbers can change."""
    tail = normalize_wwn(wwn)[-4:]
    return f"{base_name} (ID {tail})" if tail.strip("0") else base_name


class EnclosureDevice(BaseModel):
    """Represents a physical SAS expander backplane, JBOD shelf, or SGPIO endpoint."""
    model_config = ConfigDict(protected_namespaces=())

    enclosure_id: str                          # e.g. "14:0:9:0" or "enc_2"
    wwn: str = ""                              # e.g. "0x5003048001dc1a3f"
    host_num: int = -1                         # Linux SCSI host index (e.g. 14)
    vendor: str = ""                           # e.g. "QNAP" or "Supermicro"
    model: str = ""                            # e.g. "REXP-1220U-RP" or "BPN-SAS2-836EL1"
    components_count: int = 0                  # Physical slot capacity (e.g. 12, 16, 24)
    sg_node: str = ""                          # Authoritative SCSI generic device: "/dev/sg21"
    sysfs_path: str = ""                       # e.g. "/sys/class/enclosure/14:0:9:0"
    is_external: bool = False                  # True if secondary expansion shelf
    is_powered_on: bool = True                 # Determined by active bus presence

    @field_validator("wwn", mode="before")
    @classmethod
    def _validate_wwn(cls, v: Any) -> str:
        if not v:
            return ""
        norm = normalize_wwn(v)
        return f"0x{norm.lower()}" if norm else ""


class ControllerDevice(BaseModel):
    """Represents a physical storage controller / HBA on the PCIe bus."""
    tool: str = "ses"                          # "sas2ircu", "sas3ircu", "ahci", "kernel_pci"
    index: int = 0                             # Controller index (0, 1, 2)
    name: str = ""                             # e.g. "Controller 0 (SAS2IRCU)"
    pci_bdf: str = ""                          # e.g. "0000:02:00.0"
    is_active: bool = False
    drive_count: int = 0
    enclosure_ids: List[str] = Field(default_factory=list)
    enclosures: List[EnclosureDevice] = Field(default_factory=list)


class DiscoveredDrive(BaseModel):
    """Represents an individual physical disk with normalized S.M.A.R.T. and physical address telemetry."""
    model_config = ConfigDict(protected_namespaces=())

    name: str = ""                             # e.g. "sdt"
    device_path: str = ""                      # e.g. "/dev/sdt"
    serial: str = ""                           # Normalized e.g. "ZAD7KRH0"
    model: str = ""                            # e.g. "ST6000NM0115"
    drive_type: str = "HDD"                    # "HDD", "SSD", "NVME"
    interface_type: str = "SATA"               # "SATA", "SAS", "NVME"
    capacity_bytes: int = 0
    capacity_human: str = ""
    temperature_c: Optional[int] = None
    smart_status: str = "PASSED"
    power_on_hours: int = 0
    reallocated_sectors: int = 0
    current_pending_sectors: int = 0
    offline_uncorrectable: int = 0
    udma_crc_errors: int = 0
    command_timeouts: int = 0
    canonical_address: str = ""                # e.g. "Enc:0x5003048001dc1a3f Slot:0"
    controller_index: int = 0
    controller_pci_bdf: str = ""               # Current observed PCI address, not a persistent identity
    scsi_address: str = ""                     # Current Linux host:channel:target:lun
    sas_address: str = ""                      # Current address reported by the controller
    enclosure_id: str = ""
    enclosure_wwn: str = ""
    sg_node: str = ""                          # Carried directly for 0-latency blinking!
    slot_raw: int = 0
    slot_normalized: int = 0
    bay_label: str = ""
    compartment_id: str = "front"
    compartment_name: str = "Front Hot-Swap Bays"
    is_internal: bool = False
    is_external: bool = False
    slot_type: SlotType = SlotType.HOTSWAP_BAY
    has_led: bool = True
    illumination_mode: IlluminationMode = IlluminationMode.OOB_SES
    location_guide: str = ""

    @field_validator("serial", mode="before")
    @classmethod
    def _validate_serial(cls, v: Any) -> str:
        return normalize_serial(v)

    @field_validator("enclosure_wwn", mode="before")
    @classmethod
    def _validate_wwn(cls, v: Any) -> str:
        if not v:
            return ""
        norm = normalize_wwn(v)
        return f"0x{norm.lower()}" if norm else ""

    @field_validator("command_timeouts", mode="before")
    @classmethod
    def _validate_timeouts(cls, v: Any) -> int:
        """Normalizes Seagate Attribute 188 48-bit multi-word packing to extract lower 16-bit total count."""
        try:
            val = int(v or 0)
        except (ValueError, TypeError):
            return 0
        if val > 0xFFFF:
            return val & 0xFFFF
        return val

    @field_validator("power_on_hours", mode="before")
    @classmethod
    def _validate_poh(cls, v: Any) -> int:
        """Discards packed high-order millisecond/timestamp words from Attribute 9 (>1 million hours)."""
        try:
            val = int(v or 0)
        except (ValueError, TypeError):
            return 0
        if val > 1_000_000:
            clean = val & 0xFFFFFFFF
            return (clean & 0xFFFF) if clean > 1_000_000 else clean
        return val


class HardwareTopologySnapshot(BaseModel):
    """Immutable, point-in-time hardware snapshot across all controllers, enclosures, and disks."""
    timestamp: str = Field(default_factory=lambda: datetime.now().isoformat())
    hostname: str = ""
    controllers: List[ControllerDevice] = Field(default_factory=list)
    enclosures: List[EnclosureDevice] = Field(default_factory=list)
    drives: List[DiscoveredDrive] = Field(default_factory=list)
    unmapped_shelves: List[EnclosureDevice] = Field(default_factory=list)
