"""
src/core/reporting/evaluator.py
Evaluates raw hardware metrics against MasterConfig thresholds,
supports per-drive offsets for reallocated sectors, command timeouts,
pending sectors, offline uncorrectables, and UDMA CRC error counts,
and generates exception micro-badges.
"""

import logging
from typing import Optional, List, Dict, Any

from src.core.reporting.models import AlertLevel, MetricValue, MicroBadge
from src.config.models import MasterConfig
from src.hal.base import DiskTelemetry

logger = logging.getLogger("multireport.reporting.evaluator")


class ThresholdEvaluator:
    """Evaluates raw metrics against MasterConfig setpoints to assign alert levels and micro-badges."""

    def __init__(self, config: MasterConfig):
        self.config = config

    @staticmethod
    def eval_threshold(
        val: Optional[float],
        warn: Optional[float],
        crit: Optional[float],
        lower_is_worse: bool = False
    ) -> AlertLevel:
        if val is None:
            return AlertLevel.OK

        if lower_is_worse:
            if crit is not None and val <= crit:
                return AlertLevel.CRIT
            if warn is not None and val <= warn:
                return AlertLevel.WARN
            return AlertLevel.OK
        else:
            if crit is not None and val >= crit:
                return AlertLevel.CRIT
            if warn is not None and val >= warn:
                return AlertLevel.WARN
            return AlertLevel.OK

    def evaluate_pool_used(self, used_pct: float) -> MetricValue:
        warn = self.config.zpool_settings.used_warn_percent
        crit = 90.0
        status = self.eval_threshold(used_pct, warn, crit)
        return MetricValue.create(val=used_pct, display=f"{used_pct:.1f}%", status=status)

    def evaluate_pool_frag(self, frag_pct: float) -> MetricValue:
        warn = self.config.zpool_settings.frag_warn_percent
        crit = 90.0
        status = self.eval_threshold(frag_pct, warn, crit)
        return MetricValue.create(val=frag_pct, display=f"{frag_pct:.0f}%", status=status)

    def evaluate_pool_errors(self, err_count: int) -> MetricValue:
        status = AlertLevel.CRIT if err_count >= 10 else (AlertLevel.WARN if err_count > 0 else AlertLevel.OK)
        return MetricValue.create(val=err_count, display=str(err_count), status=status)

    def evaluate_scrub_age(self, age_days: int) -> MetricValue:
        warn = self.config.zpool_settings.scrub_age_warn_days
        crit = warn + 7
        status = self.eval_threshold(age_days, warn, crit)
        return MetricValue.create(val=age_days, display=f"{age_days}d", status=status)

    def evaluate_hdd_temp(self, temp_c: int) -> MetricValue:
        g = self.config.global_drive_settings.hdd
        status = self.eval_threshold(temp_c, g.temp_warn, g.temp_crit)
        return MetricValue.create(val=temp_c, display=f"{temp_c}°C" if temp_c > 0 else "—", status=status)

    def evaluate_ssd_temp(self, temp_c: int) -> MetricValue:
        g = self.config.global_drive_settings.ssd
        status = self.eval_threshold(temp_c, g.temp_warn, g.temp_crit)
        return MetricValue.create(val=temp_c, display=f"{temp_c}°C" if temp_c > 0 else "—", status=status)

    def evaluate_nvme_temp(self, temp_c: int) -> MetricValue:
        g = self.config.global_drive_settings.nvme
        status = self.eval_threshold(temp_c, g.temp_warn, g.temp_crit)
        return MetricValue.create(val=temp_c, display=f"{temp_c}°C" if temp_c > 0 else "—", status=status)

    def evaluate_reallocated_sectors(self, val: int, offset: int = 0) -> MetricValue:
        g = self.config.global_drive_settings.hdd
        net_increase = max(0, val - offset)

        if val == 0:
            return MetricValue.create(val=0, display="0", status=AlertLevel.OK)

        if offset >= val:
            display = f"{val} [Ack]"
            return MetricValue.create(val=0, display=display, status=AlertLevel.OVERRIDE)

        if net_increase > (g.sectors_warn or 0):
            display = f"{val} (+{net_increase})" if offset > 0 else str(val)
            return MetricValue.create(val=net_increase, display=display, status=AlertLevel.CRIT)

        status = self.eval_threshold(net_increase, g.sectors_warn or 1, g.sectors_crit or 10)
        return MetricValue.create(val=net_increase, display=f"{val} (+{net_increase})" if offset > 0 else str(val), status=status)

    def evaluate_command_timeouts(self, val: int, offset: int = 0) -> MetricValue:
        """Evaluates Command Timeout (188) against global setpoints and per-drive offset."""
        g = self.config.global_drive_settings.hdd
        net_increase = max(0, val - offset)

        if val == 0:
            return MetricValue.create(val=0, display="0", status=AlertLevel.OK)

        if offset >= val:
            display = f"{val} [Ack]"
            return MetricValue.create(val=0, display=display, status=AlertLevel.OVERRIDE)

        status = self.eval_threshold(net_increase, g.cmd_timeout_warn, g.cmd_timeout_crit)
        display = f"{val} (+{net_increase})" if offset > 0 else str(val)
        return MetricValue.create(val=net_increase, display=display, status=status)

    def evaluate_pending_sectors(self, val: int, offset: int = 0) -> MetricValue:
        """Evaluates Current Pending Sectors (197) against setpoints and per-drive baseline offset."""
        g = self.config.global_drive_settings.hdd
        net_increase = max(0, val - offset)

        if val == 0:
            return MetricValue.create(val=0, display="0", status=AlertLevel.OK)

        if offset >= val:
            display = f"{val} [Ack]"
            return MetricValue.create(val=0, display=display, status=AlertLevel.OVERRIDE)

        status = self.eval_threshold(net_increase, g.pending_sect_warn or 1, g.pending_sect_crit or 10)
        display = f"{val} (+{net_increase})" if offset > 0 else str(val)
        return MetricValue.create(val=net_increase, display=display, status=status)

    def evaluate_uncorrectable(self, val: int, offset: int = 0) -> MetricValue:
        """Evaluates Offline Uncorrectable Sectors (198) against setpoints and per-drive offset."""
        g = self.config.global_drive_settings.hdd
        net_increase = max(0, val - offset)

        if val == 0:
            return MetricValue.create(val=0, display="0", status=AlertLevel.OK)

        if offset >= val:
            display = f"{val} [Ack]"
            return MetricValue.create(val=0, display=display, status=AlertLevel.OVERRIDE)

        status = self.eval_threshold(net_increase, g.offline_unc_warn or 1, g.offline_unc_crit or 10)
        display = f"{val} (+{net_increase})" if offset > 0 else str(val)
        return MetricValue.create(val=net_increase, display=display, status=status)

    def evaluate_udma_crc(self, val: int, offset: int = 0) -> MetricValue:
        """Evaluates UltraDMA CRC Errors (199) against setpoints and historical cable offset."""
        g = self.config.global_drive_settings.hdd
        net_increase = max(0, val - offset)

        if val == 0:
            return MetricValue.create(val=0, display="0", status=AlertLevel.OK)

        if offset >= val:
            display = f"{val} [Ack]"
            return MetricValue.create(val=0, display=display, status=AlertLevel.OVERRIDE)

        status = self.eval_threshold(net_increase, g.udma_crc_warn or 1, g.udma_crc_crit or 10)
        display = f"{val} (+{net_increase})" if offset > 0 else str(val)
        return MetricValue.create(val=net_increase, display=display, status=status)

    def evaluate_wear_level(self, remaining_pct: Optional[int]) -> MetricValue:
        if remaining_pct is None:
            return MetricValue.create(val=None, display="—", status=AlertLevel.OK)
        g = self.config.global_drive_settings.ssd
        status = self.eval_threshold(remaining_pct, g.wear_level_warn or 30, g.wear_level_crit or 5, lower_is_worse=True)
        return MetricValue.create(val=remaining_pct, display=f"{remaining_pct}%", status=status)

    def evaluate_tler(self, tler_status: str, is_standby: bool) -> MetricValue:
        if is_standby:
            return MetricValue.create(val=0, display="STANDBY", status=AlertLevel.OK)

        tler_upper = tler_status.upper()
        if "ACTIVE" in tler_upper or "SAS" in tler_upper:
            return MetricValue.create(val=7.0, display=tler_status, status=AlertLevel.OK)
        elif "DISABLED" in tler_upper:
            stat = AlertLevel.WARN if getattr(self.config.tler, "alert_on_disabled", True) else AlertLevel.OK
            return MetricValue.create(val=0.0, display="DISABLED", status=stat)
        elif "UNSUPPORTED" in tler_upper:
            return MetricValue.create(val=-1.0, display=tler_status, status=AlertLevel.OK)

        return MetricValue.create(val=-1.0, display=tler_status, status=AlertLevel.OK)

    def build_micro_badges(
        self,
        disk: DiskTelemetry,
        is_smr: bool,
        pool_ashift_mismatch: bool,
        custom_drives: Optional[Dict[str, Any]] = None,
    ) -> List[MicroBadge]:
        """Constructs exception-driven micro-badges for dynamic inline pill rendering."""
        badges: List[MicroBadge] = []

        override_obj = custom_drives.get(disk.serial) if custom_drives else None

        # 1. SMR Hazard Warning
        if is_smr:
            badges.append(MicroBadge(text="SMR RISK", severity="crit", tooltip="Shingled Magnetic Recording drive in ZFS pool (Resilver hazard)"))

        # 2. Spindown Standby Flag
        if getattr(disk, "is_standby", False):
            badges.append(MicroBadge(text="STANDBY", severity="info", tooltip="Drive is in low-power idle standby"))

        # 3. TLER Disabled Alert
        tler_str = getattr(disk, "tler_status", "")
        if "DISABLED" in tler_str.upper() and getattr(self.config.tler, "alert_on_disabled", True):
            badges.append(MicroBadge(text="TLER: OFF", severity="warn", tooltip="Error Recovery Control is disabled (infinite retry loop hazard)"))

        # 4. Helium Level Alert (Attributes 16/22)
        he_lvl = getattr(disk, "helium_level", None)
        if he_lvl is not None and he_lvl < 90:
            sev = "crit" if he_lvl < 80 else "warn"
            badges.append(MicroBadge(text=f"Helium: {he_lvl}%", severity=sev, tooltip="Hermetic seal integrity is dropping"))

        # 5. Command Timeout Alert (Attribute 188) with Threshold & Offset Evaluation
        cmd_timeouts = getattr(disk, "command_timeouts", 0)
        to_offset = getattr(override_obj, "command_timeouts_offset", 0) if override_obj else 0
        net_timeouts = max(0, cmd_timeouts - to_offset)
        warn_to = getattr(self.config.global_drive_settings.hdd, "cmd_timeout_warn", 5) or 1
        crit_to = getattr(self.config.global_drive_settings.hdd, "cmd_timeout_crit", 10) or 5

        if cmd_timeouts > 0 and to_offset >= cmd_timeouts:
            pass
        elif net_timeouts >= warn_to:
            sev = "crit" if net_timeouts >= crit_to else "warn"
            txt = f"Timeouts: {cmd_timeouts} (+{net_timeouts})" if to_offset > 0 else f"Timeouts: {cmd_timeouts}"
            badges.append(MicroBadge(text=txt, severity=sev, tooltip=f"Command timeout events ({net_timeouts} net) exceed warning setpoint ({warn_to})"))

        # 6. Current Pending Sector Alert (Attribute 197)
        pending_cnt = getattr(disk, "current_pending_sectors", 0)
        pending_offset = getattr(override_obj, "pending_sectors_offset", 0) if override_obj else 0
        net_pending = max(0, pending_cnt - pending_offset)
        warn_pend = getattr(self.config.global_drive_settings.hdd, "pending_sect_warn", 1) or 1
        crit_pend = getattr(self.config.global_drive_settings.hdd, "pending_sect_crit", 10) or 10

        if pending_cnt > 0 and pending_offset >= pending_cnt:
            pass
        elif net_pending >= warn_pend:
            sev = "crit" if net_pending >= crit_pend else "warn"
            txt = f"Pending: {pending_cnt} (+{net_pending})" if pending_offset > 0 else f"Pending: {pending_cnt}"
            badges.append(MicroBadge(text=txt, severity=sev, tooltip=f"Current pending sectors ({net_pending} net) exceed warning threshold ({warn_pend})"))

        # 7. UDMA CRC Errors (Attribute 199)
        udma_cnt = getattr(disk, "udma_crc_errors", 0)
        udma_offset = getattr(override_obj, "udma_crc_offset", 0) if override_obj else 0
        net_udma = max(0, udma_cnt - udma_offset)
        warn_udma = getattr(self.config.global_drive_settings.hdd, "udma_crc_warn", 1) or 1
        crit_udma = getattr(self.config.global_drive_settings.hdd, "udma_crc_crit", 10) or 10

        if udma_cnt > 0 and udma_offset >= udma_cnt:
            pass
        elif net_udma >= warn_udma:
            sev = "crit" if net_udma >= crit_udma else "warn"
            txt = f"UDMA CRC: {udma_cnt} (+{net_udma})" if udma_offset > 0 else f"UDMA CRC: {udma_cnt}"
            badges.append(MicroBadge(text=txt, severity=sev, tooltip=f"UltraDMA CRC errors ({net_udma} net) exceed warning threshold ({warn_udma})"))

        # 8. SAS PHY Errors (Log Page 0x18)
        phy_errs = getattr(disk, "scsi_phy_errors", 0)
        if phy_errs > 0:
            badges.append(MicroBadge(text=f"PHY Errors: {phy_errs}", severity="warn", tooltip="SAS physical link synchronization or disparity errors"))

        # 9. Degraded Link Speed
        if getattr(disk, "is_link_degraded", False) and getattr(disk, "link_speed_current", None):
            badges.append(MicroBadge(text=f"Link: {disk.link_speed_current}", severity="warn", tooltip=f"Link speed degraded below maximum capable ({disk.link_speed_max})"))

        # 10. ashift Mismatch Warning
        if pool_ashift_mismatch:
            badges.append(MicroBadge(text="ashift=9 Mismatch", severity="warn", tooltip="Drive has 4Kn physical sectors but pool is using ashift=9 (Write amplification)"))

        return badges

    def generate_subject_line(self, highest_alert: AlertLevel, hostname: str) -> str:
        notif = self.config.notifications
        if highest_alert == AlertLevel.CRIT:
            raw = notif.subject_critical or "*CRITICAL ERROR* SMART Testing Results for {hostname} *CRITICAL ERROR*"
        elif highest_alert == AlertLevel.WARN:
            raw = notif.subject_warning or "*WARNING* SMART Testing Results for {hostname} *WARNING*"
        else:
            raw = notif.subject_normal or "SMART Testing Results for {hostname} - All is Good"

        subject = raw.replace("{hostname}", hostname)
        if hostname.lower() != "neo":
            subject = subject.replace("for neo", f"for {hostname}").replace("neo —", f"{hostname} —")
        return subject
