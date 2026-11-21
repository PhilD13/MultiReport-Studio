"""
src/core/chassis/__init__.py
Chassis layout models, catalog engine, locator, drift auditing, and renderer.
"""

from src.core.chassis.models import (
    ChassisConfig,
    Compartment,
    BaySlot,
    SlotType,
    IlluminationMode,
)
from src.core.chassis.renderer import ChassisRenderer
from src.core.chassis.engine import ChassisEngine
from src.core.chassis.locator import (
    ChassisLocator,
    DiscoveredHardwareSlot,
    DiscoveredController,
    normalize_serial,
    serials_match,
)
from src.core.chassis.drift import (
    ChassisDriftAuditor,
    ChassisDriftSummary,
    SlotDriftReport,
    DriftType,
)
from src.core.chassis.catalog import ChassisCatalog

__all__ = [
    "ChassisConfig",
    "Compartment",
    "BaySlot",
    "SlotType",
    "IlluminationMode",
    "ChassisRenderer",
    "ChassisEngine",
    "ChassisLocator",
    "DiscoveredHardwareSlot",
    "DiscoveredController",
    "normalize_serial",
    "serials_match",
    "ChassisDriftAuditor",
    "ChassisDriftSummary",
    "SlotDriftReport",
    "DriftType",
    "ChassisCatalog",
]
