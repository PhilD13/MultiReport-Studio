import logging
from typing import List, Optional

from src.core.smr.models import SMRRule, SMRDetectionResult, SMRSummary
from src.core.smr.database import SMR_DATABASE
from src.hal.base import DiskTelemetry

logger = logging.getLogger("multireport.smr")


class SMREngine:
    """Pure-Python evaluation engine identifying SMR drives in storage arrays."""

    @staticmethod
    def _trim_model(model: str) -> str:
        """
        Replicates Bash string manipulation from smr-check.sh:
        1. Strips manufacturer prefix up to first space: ${Model#*" "}
        2. Strips firmware/submodel suffix after first hyphen: ${TMP%%-*}
        """
        clean = model.strip().strip("\"'")
        if " " in clean:
            clean = clean.split(" ", 1)[1]
        if "-" in clean:
            clean = clean.split("-", 1)[0]
        return clean.strip()

    @classmethod
    def check_model(cls, model_str: str, dev_name: str = "", serial_str: str = "") -> SMRDetectionResult:
        """Evaluates a drive model string against all 82 vendor rules."""
        trimmed = cls._trim_model(model_str)
        model_upper = model_str.upper()

        for rule in SMR_DATABASE:
            # 1. Prefix Match (first 6-8 chars of model)
            if rule.prefix.upper() not in model_upper[:8]:
                continue

            # 2. Suffix Match (checks trimmed model end, unless suffix is empty)
            if rule.suffix and not trimmed.upper().endswith(rule.suffix.upper()):
                continue

            # 3. Capacity Identifier Substring Match
            for cap in rule.capacities:
                if cap.upper() in trimmed.upper():
                    return SMRDetectionResult(
                        device=dev_name,
                        model=model_str,
                        serial=serial_str,
                        is_smr=True,
                        technology="SMR",
                        matched_rule=rule.code,
                        family=rule.family,
                        description=rule.description,
                        risk_level="CRITICAL"
                    )

        return SMRDetectionResult(
            device=dev_name,
            model=model_str,
            serial=serial_str,
            is_smr=False,
            technology="CMR",
            risk_level="NONE"
        )

@classmethod
    def audit_disks(cls, disks: List[DiskTelemetry]) -> SMRSummary:
        """Audits a complete list of disks and computes array risk status."""
        summary = SMRSummary(total_scanned=len(disks))

        for d in disks:
            # SSD and NVMe drives are solid-state flash memory, never SMR
            if d.drive_type in ("SSD", "NVME"):
                summary.cmr_count += 1
                continue

            res = cls.check_model(d.model, dev_name=d.name, serial_str=d.serial)
            if res.is_smr:
                summary.smr_count += 1
                summary.smr_drives.append(res)
            else:
                summary.cmr_count += 1

        summary.is_pool_at_risk = summary.smr_count > 0
        return summary


# CLI verification runner
if __name__ == "__main__":
    print("Testing SMR Detection Engine...")

    test_cases = [
        ("WDC WD40EFAX-68JH4N0", True, "WD Red SMR 4TB"),
        ("WDC WD20EZAZ-00GGJB0", True, "WD Blue SMR 2TB"),
        ("ST8000DM004-2CX188", True, "Seagate Barracuda SMR 8TB"),
        ("ST8000NM0045-1RL", False, "Seagate Enterprise SAS 8TB (CMR)"),
        ("SSDSC2BB800G7R", False, "Intel Enterprise SSD (CMR)"),
    ]

    for model, expected_smr, label in test_cases:
        res = SMREngine.check_model(model, dev_name="sda")
        assert res.is_smr == expected_smr, f"Failed on {model}"
        status = "SMR [RISK]" if res.is_smr else "CMR [SAFE]"
        print(f"  [✓] {model:<26} -> {status:<10} ({label})")

    print("\nAll unit tests passed successfully!")
