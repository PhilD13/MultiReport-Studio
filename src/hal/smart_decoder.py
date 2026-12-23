"""
src/hal/smart_decoder.py
Pure-Python, stateless SMART JSON decoder.
Decodes raw output from smartctl -x --json / smartctl -j -a into normalized metrics.
Handles ATA SATA registers (with Seagate 48-bit timeout and runtime quirks),
SCSI SAS Error Counter Logs & Grown Defect Lists, and NVMe Health Information Logs.
Zero dependencies on Linux sysfs or block device nodes.
"""

import re
import logging
from typing import Dict, Any, Optional
from dataclasses import dataclass, field

logger = logging.getLogger("multireport.hal.decoder")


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


@dataclass
class DecodedSmartTelemetry:
    """Normalized metrics extracted from raw smartctl JSON."""
    serial: str = ""
    model: str = ""
    protocol: str = "SATA"          # SATA, SAS, NVME, USB
    interface_type: str = "SATA"    # Synchronized alias for protocol
    drive_type: str = "HDD"         # HDD, SSD, NVME
    smart_status: str = "UNKNOWN"   # PASSED, FAILED
    temperature_c: int = 0
    power_on_hours: int = 0
    reallocated_sectors: int = 0
    current_pending_sectors: int = 0
    offline_uncorrectable: int = 0
    udma_crc_errors: int = 0
    command_timeouts: int = 0
    wear_level_remaining: Optional[int] = None
    media_errors: Optional[int] = None
    helium_level: Optional[int] = None
    critical_warning: bool = False
    scsi_grown_defects: int = 0
    scsi_phy_errors: int = 0
    raw_json: Optional[Dict[str, Any]] = None
    available_smart_metrics: set[str] = field(default_factory=set)


class SmartJsonDecoder:
    """Stateless parser decoding smartctl JSON output across all major drive manufacturers."""

    @classmethod
    def decode(cls, smart_data: Dict[str, Any], dev_name: str = "", is_rotational: bool = True) -> DecodedSmartTelemetry:
        res = DecodedSmartTelemetry(raw_json=smart_data)
        if not smart_data:
            return res

        # 1. Serial Number Extraction & Normalization
        raw_sn = (
            smart_data.get("serial_number")
            or smart_data.get("device", {}).get("serial_number")
            or ""
        )
        res.serial = normalize_serial(raw_sn)

        # 2. Model Extraction
        raw_model = (
            smart_data.get("model_name")
            or smart_data.get("scsi_model_name")
            or smart_data.get("scsi_product")
            or smart_data.get("device", {}).get("product")
            or ""
        )
        res.model = str(raw_model).strip()

        # 3. Overall SMART Status
        smart_status_obj = smart_data.get("smart_status", {})
        if "passed" in smart_status_obj:
            res.smart_status = "PASSED" if smart_status_obj["passed"] else "FAILED"
        else:
            res.smart_status = "PASSED"

        # 4. Temperature
        temp_obj = smart_data.get("temperature", {})
        if "current" in temp_obj:
            res.temperature_c = int(temp_obj["current"])
        elif "scsi_temperature" in smart_data:
            res.temperature_c = int(smart_data.get("scsi_temperature", {}).get("current", 0))

        # 5. Protocol Disambiguation
        has_ata = (
            "ata_smart_attributes" in smart_data
            or "ata_version" in smart_data
            or "sata_version" in smart_data
            or "Device Model:" in str(smart_data)
        )
        has_nvme = "nvme_smart_health_information_log" in smart_data or "nvme" in dev_name.lower()
        has_scsi = "scsi_grown_defect_list" in smart_data or "scsi_error_counter_log" in smart_data

        if has_nvme:
            detected_proto = "NVME"
            res.drive_type = "NVME"
        elif has_scsi and not has_ata:
            detected_proto = "SAS"
            res.drive_type = "HDD" if is_rotational else "SSD"
        else:
            detected_proto = "SATA"
            res.drive_type = "HDD" if is_rotational else "SSD"

        res.protocol = detected_proto
        res.interface_type = detected_proto

        # 6. Extract Normalized Power-On Hours
        poh_hours = smart_data.get("power_on_time", {}).get("hours")
        if poh_hours is not None:
            try:
                res.power_on_hours = int(poh_hours)
            except (ValueError, TypeError):
                res.power_on_hours = 0

        # -------------------------------------------------------------
        # PROTOCOL SPECIFIC ATTRIBUTE DECODING
        # -------------------------------------------------------------
        if res.protocol == "SATA":
            ata_table = smart_data.get("ata_smart_attributes", {}).get("table", [])
            for attr in ata_table:
                attr_id = attr.get("id")
                raw_val = attr.get("raw", {}).get("value", 0)

                if attr_id == 5:
                    res.reallocated_sectors = raw_val
                elif attr_id == 9 and res.power_on_hours == 0:
                    # Strip packed Seagate high-order millisecond words (> 1 million hours)
                    if raw_val > 1_000_000:
                        clean_poh = raw_val & 0xFFFFFFFF
                        res.power_on_hours = (clean_poh & 0xFFFF) if clean_poh > 1_000_000 else clean_poh
                    else:
                        res.power_on_hours = raw_val
                elif attr_id in (16, 22):
                    # Helium level (Attribute 16 or 22)
                    h_val = attr.get("value")
                    res.helium_level = int(h_val) if h_val is not None else (int(raw_val) if raw_val > 0 else None)
                elif attr_id == 188:
                    # Seagate Attribute 188 48-bit multi-word masking (extract lower 16-bit count)
                    res.command_timeouts = (raw_val & 0xFFFF) if raw_val > 0xFFFF else raw_val
                elif attr_id == 197:
                    res.current_pending_sectors = raw_val
                elif attr_id == 198:
                    res.offline_uncorrectable = raw_val
                elif attr_id == 199:
                    res.udma_crc_errors = raw_val
                elif attr_id in (177, 231, 233):
                    res.wear_level_remaining = attr.get("value", 100)

        elif res.protocol == "SAS":
            scsi_defects = smart_data.get("scsi_grown_defect_list")
            if scsi_defects is not None:
                try:
                    res.reallocated_sectors = int(scsi_defects)
                    res.scsi_grown_defects = res.reallocated_sectors
                except (ValueError, TypeError):
                    res.reallocated_sectors = 0

            scsi_errors = smart_data.get("scsi_error_counter_log", {})
            if scsi_errors:
                r_unc = scsi_errors.get("read", {}).get("total_uncorrected_errors", 0)
                w_unc = scsi_errors.get("write", {}).get("total_uncorrected_errors", 0)
                v_unc = scsi_errors.get("verify", {}).get("total_uncorrected_errors", 0)
                res.offline_uncorrectable = r_unc + w_unc + v_unc

        elif res.protocol == "NVME":
            nvme_log = smart_data.get("nvme_smart_health_information_log", {})
            if nvme_log:
                res.media_errors = nvme_log.get("media_errors", 0)
                res.critical_warning = bool(nvme_log.get("critical_warning", 0) > 0)
                res.power_on_hours = nvme_log.get("power_on_hours", 0)
                used_pct = nvme_log.get("percentage_used", 0)
                res.wear_level_remaining = max(0, 100 - used_pct)
                if res.temperature_c == 0:
                    res.temperature_c = int(nvme_log.get("temperature", 0))

        def valid_counter(value: Any) -> bool:
            return isinstance(value, int) and not isinstance(value, bool) and value >= 0

        if isinstance(smart_status_obj.get("passed"), bool):
            res.available_smart_metrics.add("smart_status")
        if valid_counter(poh_hours) and not (
            res.protocol == "NVME" and smart_data.get("nvme_smart_health_information_log")
        ):
            res.available_smart_metrics.add("power_on_hours")

        if res.protocol == "SATA":
            metrics = {
                5: "reallocated_sectors",
                9: "power_on_hours",
                197: "current_pending_sectors",
                198: "offline_uncorrectable",
                199: "udma_crc_errors",
            }
            for attr in smart_data.get("ata_smart_attributes", {}).get("table", []):
                attr_id = attr.get("id")
                if attr_id in metrics and valid_counter(attr.get("raw", {}).get("value")):
                    res.available_smart_metrics.add(metrics[attr_id])
                if attr_id in (177, 231, 233) and valid_counter(attr.get("value")):
                    res.available_smart_metrics.add("wear_level_remaining")
        elif res.protocol == "SAS":
            if valid_counter(smart_data.get("scsi_grown_defect_list")):
                res.available_smart_metrics.add("reallocated_sectors")
            counters = smart_data.get("scsi_error_counter_log", {})
            if all(valid_counter(counters.get(kind, {}).get("total_uncorrected_errors"))
                   for kind in ("read", "write", "verify")):
                res.available_smart_metrics.add("offline_uncorrectable")
        elif res.protocol == "NVME":
            nvme_log = smart_data.get("nvme_smart_health_information_log", {})
            for key, metric in (
                ("power_on_hours", "power_on_hours"),
                ("percentage_used", "wear_level_remaining"),
                ("media_errors", "media_errors"),
            ):
                if valid_counter(nvme_log.get(key)):
                    res.available_smart_metrics.add(metric)

        return res
