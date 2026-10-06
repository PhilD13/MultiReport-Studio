from typing import List, Optional
from dataclasses import dataclass, field


@dataclass
class SMRRule:
    code: str                     # e.g., "WD02", "ST01"
    vendor: str                   # e.g., "Western Digital", "Seagate"
    prefix: str                   # Prefix matched against start of model name
    capacities: List[str]         # Capacity identifiers matched in model substring
    suffix: str                   # Suffix matched at end of model substring (or "" to ignore)
    family: str                   # Human-readable family name (e.g. "WD Red (3.5)")
    description: str              # Description of models/capacities
    reference: str = ""           # Reference citation


@dataclass
class SMRDetectionResult:
    device: str
    model: str
    serial: str
    is_smr: bool
    technology: str = "CMR"       # "CMR" or "SMR"
    matched_rule: Optional[str] = None
    family: Optional[str] = None
    description: Optional[str] = None
    risk_level: str = "NONE"      # "NONE" or "CRITICAL"


@dataclass
class SMRSummary:
    total_scanned: int = 0
    smr_count: int = 0
    cmr_count: int = 0
    smr_drives: List[SMRDetectionResult] = field(default_factory=list)
    is_pool_at_risk: bool = False
