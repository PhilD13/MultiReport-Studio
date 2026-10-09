import logging
from typing import Optional

from src.core.reporting.models import AlertLevel, MetricValue
from src.config.models import MasterConfig, ThresholdMetric

logger = logging.getLogger("multireport.reporting.evaluator")


class ThresholdEvaluator:
    """Evaluates raw metrics against MasterConfig setpoints to assign alert levels."""

    def __init__(self, config: MasterConfig):
        self.config = config

    @staticmethod
    def eval_threshold(
        val: Optional[float],
        warn: Optional[float],
        crit: Optional[float],
        lower_is_worse: bool = False
    ) -> AlertLevel:
        """
        Evaluates a numeric value against warning and critical setpoints.
        lower_is_worse=True is used for metrics where lower numbers are dangerous (e.g. Helium level, Wear level).
        """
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
        crit = 90.0  # Default standard critical ceiling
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

        # Case 1: Count has increased beyond the acknowledged baseline (CRITICAL)
        if net_increase > (g.sectors_warn or 0):
            display = f"{val} (+{net_increase})" if offset > 0 else str(val)
            return MetricValue.create(val=net_increase, display=display, status=AlertLevel.CRIT)

        # Case 2: Sectors exist, but are 100% acknowledged by offset (AMBER OVERRIDE)
        if offset >= val:
            display = f"{val} [Ack]"
            return MetricValue.create(val=0, display=display, status=AlertLevel.OVERRIDE)

        # Case 3: Within warning limits
        status = self.eval_threshold(net_increase, g.sectors_warn or 1, g.sectors_crit or 10)
        return MetricValue.create(val=net_increase, display=f"{val} ({net_increase})", status=status)

    def evaluate_pending_sectors(self, val: int) -> MetricValue:
        g = self.config.global_drive_settings.hdd
        status = self.eval_threshold(val, g.pending_sect_warn or 1, g.pending_sect_crit or 10)
        return MetricValue.create(val=val, display=str(val), status=status)

    def evaluate_uncorrectable(self, val: int) -> MetricValue:
        g = self.config.global_drive_settings.hdd
        status = self.eval_threshold(val, g.offline_unc_warn or 1, g.offline_unc_crit or 10)
        return MetricValue.create(val=val, display=str(val), status=status)

    def evaluate_udma_crc(self, val: int) -> MetricValue:
        g = self.config.global_drive_settings.hdd
        status = self.eval_threshold(val, g.udma_crc_warn or 1, g.udma_crc_crit or 10)
        return MetricValue.create(val=val, display=str(val), status=status)

    def evaluate_wear_level(self, remaining_pct: Optional[int]) -> MetricValue:
        if remaining_pct is None:
            return MetricValue.create(val=None, display="—", status=AlertLevel.OK)
        g = self.config.global_drive_settings.ssd
        status = self.eval_threshold(remaining_pct, g.wear_level_warn or 30, g.wear_level_crit or 5, lower_is_worse=True)
        return MetricValue.create(val=remaining_pct, display=f"{remaining_pct}%", status=status)

    def generate_subject_line(self, highest_alert: AlertLevel, hostname: str) -> str:
        notif = self.config.notifications
        if highest_alert == AlertLevel.CRIT:
            raw = notif.subject_critical or "*CRITICAL ERROR* SMART Testing Results for {hostname} *CRITICAL ERROR*"
        elif highest_alert == AlertLevel.WARN:
            raw = notif.subject_warning or "*WARNING* SMART Testing Results for {hostname} *WARNING*"
        else:
            raw = notif.subject_normal or "SMART Testing Results for {hostname} - All is Good"

        # Dynamically inject the active server hostname
        subject = raw.replace("{hostname}", hostname)
        if hostname.lower() != "neo":
            subject = subject.replace("for neo", f"for {hostname}").replace("neo —", f"{hostname} —")
        return subject
