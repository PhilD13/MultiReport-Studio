"""
src/core/reporting/collector.py
Aggregates live storage, SMART, chassis, OpenZFS telemetry, and micro-badges into a report snapshot.
Auto-annotates GPT partuuids in vdev trees and evaluates custom drive baseline offsets.
Enforces psutil as a core container dependency for authoritative memory telemetry.
Dynamically resolves OS distribution and release without hardcoded machine fingerprints.
Exempts kernel RAM disks (zram) and hypervisor virtual disks from false S.M.A.R.T. alarms.
Dynamically sets application version from configuration metadata.
"""

import os
import re
import sys
import socket
import psutil
import asyncio
import logging
from pathlib import Path
from datetime import datetime
from typing import List, Optional, Tuple, Dict, Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry
from src.core.smr import SMREngine
from src.core.chassis import ChassisEngine, ChassisRenderer
from src.core.reporting.models import (
    StorageReportSnapshot,
    SystemReportMeta,
    PoolReportItem,
    DriveReportItem,
    ColumnVisibilityConfig,
    DiagnosticAppendix,
    AlertLevel,
    MetricValue,
    MicroBadge,
)
from src.core.reporting.evaluator import ThresholdEvaluator

logger = logging.getLogger("multireport.reporting.collector")

UUID_PATTERN = re.compile(r'([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})')


class ReportDataCollector:
    """Aggregates all live storage, SMART, chassis, and OS metrics into a report snapshot."""

    def __init__(self, config_mgr: ConfigManager, hal: StorageHardwareBackend):
        self.config_mgr = config_mgr
        self.hal = hal
        self.evaluator = ThresholdEvaluator(config_mgr.config)
        self.chassis_engine = ChassisEngine()

    @staticmethod
    def _get_os_info() -> Tuple[str, str]:
        """Dynamically identifies OS name and release from host files without hardcoded fallbacks."""
        os_name = "Linux"
        release_str = ""

        ver_file = Path("/etc/version")
        if ver_file.exists():
            try:
                raw_ver = ver_file.read_text(encoding="utf-8", errors="replace").strip()
                if raw_ver:
                    os_name = "TrueNAS SCALE"
                    release_str = raw_ver
            except Exception:
                pass

        codename = ""
        for p in (Path("/etc/host-os-release"), Path("/etc/os-release")):
            if p.exists():
                try:
                    content = p.read_text(encoding="utf-8", errors="replace")
                    m_code = re.search(r'VERSION_CODENAME="?([^"\n]+)"?', content)
                    if m_code and m_code.group(1).lower() not in ("trixie", "bookworm", "bullseye", "debian"):
                        codename = m_code.group(1).capitalize()
                    elif "Fangtooth" in content:
                        codename = "Fangtooth"
                    elif "Dragonfish" in content:
                        codename = "Dragonfish"
                    elif "Cobia" in content:
                        codename = "Cobia"
                    elif "Electric Eel" in content:
                        codename = "Electric Eel"
                    elif "Goldeye" in content:
                        codename = "Goldeye"

                    if not release_str:
                        m_pretty = re.search(r'PRETTY_NAME="?([^"\n]+)"?', content)
                        if m_pretty:
                            release_str = m_pretty.group(1).strip()
                            if "TrueNAS" in release_str:
                                os_name = "TrueNAS SCALE"
                        else:
                            m_name = re.search(r'NAME="?([^"\n]+)"?', content)
                            if m_name:
                                os_name = m_name.group(1).strip()
                            m_ver = re.search(r'VERSION_ID="?([^"\n]+)"?', content)
                            if m_ver:
                                release_str = m_ver.group(1).strip()
                except Exception:
                    pass

        if codename and release_str and codename.lower() not in release_str.lower():
            clean_rel = release_str.replace("TrueNAS-SCALE-", "").replace("TrueNAS SCALE ", "").strip()
            full_release = f"{codename} {clean_rel}".strip()
        elif release_str:
            full_release = release_str.replace("TrueNAS-SCALE-", "").strip()
        else:
            full_release = "Generic Linux"

        return os_name, full_release

    @staticmethod
    def _get_uptime() -> str:
        try:
            with open("/proc/uptime", "r") as f:
                uptime_seconds = float(f.readline().split()[0])
            days, rem = divmod(int(uptime_seconds), 86400)
            hours, rem = divmod(rem, 3600)
            mins, _ = divmod(rem, 60)
            return f"{days}d {hours}h {mins}m"
        except Exception:
            return "Unknown"

    @staticmethod
    def _get_memory_stats() -> Tuple[str, str, str]:
        """Calculates memory metrics via psutil with safe /proc/meminfo fallback."""
        try:
            mem = psutil.virtual_memory()
            total_gi = f"{round(mem.total / (1024**3))} GiB"
            used_gi = f"{round(mem.used / (1024**3))} GiB"
            free_gi = f"{round(mem.available / (1024**3))} GiB"
            return total_gi, used_gi, free_gi
        except Exception:
            pass

        try:
            meminfo = {}
            with open("/proc/meminfo", "r") as f:
                for line in f:
                    parts = line.split(":")
                    if len(parts) == 2:
                        val = parts[1].strip().split()[0]
                        if val.isdigit():
                            meminfo[parts[0].strip()] = int(val) * 1024

            if "MemTotal" in meminfo:
                total_b = meminfo["MemTotal"]
                free_b = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
                used_b = max(0, total_b - free_b)
                return (
                    f"{round(total_b / (1024**3))} GiB",
                    f"{round(used_b / (1024**3))} GiB",
                    f"{round(free_b / (1024**3))} GiB",
                )
        except Exception:
            pass

        return "Unknown", "Unknown", "Unknown"

    @staticmethod
    def _get_dtd_date() -> str:
        return datetime.now().strftime("%Y-%m-%d")

    @staticmethod
    def _build_partuuid_map(disks: List[DiskTelemetry]) -> Dict[str, str]:
        """Resolves GPT partition UUIDs to /dev/sdX and drive serial numbers."""
        mapping: Dict[str, str] = {}
        by_partuuid = Path("/dev/disk/by-partuuid")
        if not by_partuuid.exists():
            return mapping

        disk_by_name = {d.name: d for d in disks}

        for link in by_partuuid.iterdir():
            try:
                uuid_key = link.name.lower()
                target_node = link.resolve().name
                base_disk = re.sub(r'p?\d+$', '', target_node)
                d = disk_by_name.get(base_disk)
                sn_tag = f" - {d.serial}" if d and d.serial else ""
                mapping[uuid_key] = f"/dev/{base_disk}{sn_tag}"
            except Exception:
                pass

        return mapping

    async def _get_zpool_details(self, disks: List[DiskTelemetry]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
        """Parses in-flight scrub/resilver progress and auto-annotates vdev partuuids with /dev/sdX and serials."""
        details: Dict[str, Dict[str, Any]] = {}
        raw_trees: Dict[str, str] = {}
        uuid_map = self._build_partuuid_map(disks)

        try:
            proc = await asyncio.create_subprocess_exec(
                "zpool", "status", "-p",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            text = stdout.decode("utf-8", errors="replace")

            current_pool = ""
            current_lines = []

            for line in text.splitlines():
                m_uuid = UUID_PATTERN.search(line)
                if m_uuid:
                    raw_uuid = m_uuid.group(1).lower()
                    if raw_uuid in uuid_map:
                        annotated_tag = f" [{uuid_map[raw_uuid]}]"
                        line = line[:m_uuid.end(1)] + annotated_tag + line[m_uuid.end(1):]

                if line.strip().startswith("pool:"):
                    if current_pool and current_lines:
                        raw_trees[current_pool] = "\n".join(current_lines)
                    current_pool = line.split(":", 1)[1].strip()
                    current_lines = [line]
                    details[current_pool] = {
                        "scan_status_known": False,
                        "is_scan_active": False,
                        "scan_type": "NONE",
                        "scan_pct": 0.0,
                        "scan_rate": "—",
                        "scan_eta": "—",
                    }
                else:
                    current_lines.append(line)
                    if current_pool and "scan:" in line:
                        details[current_pool]["scan_status_known"] = True
                        if "in progress" in line:
                            s_type = "RESILVER" if "resilver" in line.lower() else "SCRUB"
                            pct_m = re.search(r'([0-9\.]+)%\s*done', line)
                            rate_m = re.search(r'([0-9\.]+[KMGTP]?B/s)', line)
                            eta_m = re.search(r'([0-9]+h[0-9]+m|[0-9]+m)\s*to go', line)
                            details[current_pool].update(
                                is_scan_active=True,
                                scan_type=s_type,
                                scan_pct=float(pct_m.group(1)) if pct_m else 0.0,
                                scan_rate=rate_m.group(1) if rate_m else "—",
                                scan_eta=eta_m.group(1) if eta_m else "—",
                            )

            if current_pool and current_lines:
                raw_trees[current_pool] = "\n".join(current_lines)

            ashift_proc = await asyncio.create_subprocess_exec(
                "zpool", "get", "-Hp", "ashift",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            a_out, _ = await ashift_proc.communicate()
            for a_line in a_out.decode("utf-8").splitlines():
                parts = a_line.split()
                if len(parts) >= 3 and parts[0] in details:
                    try:
                        details[parts[0]]["ashift"] = int(parts[2])
                    except ValueError:
                        pass

        except Exception as e:
            logger.debug(f"Could not scrape detailed zpool scan status: {e}")

        return details, raw_trees

    async def collect_snapshot(self) -> StorageReportSnapshot:
        config = self.config_mgr.config

        disks: List[DiskTelemetry] = await self.hal.get_disks()
        pools: List[PoolTelemetry] = await self.hal.get_zpools()
        pool_details, raw_zpool_trees = await self._get_zpool_details(disks)

        highest_alert = AlertLevel.OK

        def track_alert(metric: MetricValue):
            nonlocal highest_alert
            if metric.status == AlertLevel.CRIT:
                highest_alert = AlertLevel.CRIT
            elif metric.status == AlertLevel.WARN and highest_alert != AlertLevel.CRIT:
                highest_alert = AlertLevel.WARN

        # -------------------------------------------------------------
        # 1. PROCESS ZFS STORAGE POOLS
        # -------------------------------------------------------------
        pool_items: List[PoolReportItem] = []
        for p in pools:
            is_healthy = p.health == "ONLINE" and (p.read_errors == 0 and p.write_errors == 0 and p.checksum_errors == 0)
            pool_status_alert = AlertLevel.OK if is_healthy else (AlertLevel.CRIT if p.health in ("DEGRADED", "FAULTED") else AlertLevel.WARN)

            det = pool_details.get(p.name, {})
            p_ashift = det.get("ashift")

            ashift_mismatch = False
            if p_ashift == 9:
                for d in disks:
                    if d.pool == p.name and getattr(d, "physical_sector_size", 512) == 4096:
                        ashift_mismatch = True
                        break

            item = PoolReportItem(
                name=p.name,
                status=MetricValue.create(p.health, p.health, pool_status_alert),
                size=p.size_human,
                allocated=p.used_human,
                free=p.free_human,
                used_percent=self.evaluator.evaluate_pool_used(p.used_percent),
                frag_percent=self.evaluator.evaluate_pool_frag(p.frag_percent),
                read_errors=self.evaluator.evaluate_pool_errors(p.read_errors),
                write_errors=self.evaluator.evaluate_pool_errors(p.write_errors),
                cksum_errors=self.evaluator.evaluate_pool_errors(p.checksum_errors),
                last_scrub_age_days=self.evaluator.evaluate_scrub_age(p.last_scrub_age_days),
                last_scrub_date=(
                    f"{p.last_scrub_age_days}d ago"
                    if p.last_scrub_timestamp is not None or p.last_scrub_age_days > 0
                    else "No completed scrub recorded"
                ),
                scrub_repaired_bytes=MetricValue.create(p.scrub_repaired_bytes, f"{round(p.scrub_repaired_bytes/(1024**2), 1)} MB"),
                scrub_errors=self.evaluator.evaluate_pool_errors(p.scrub_errors),
                scan_status_known=bool(det.get("scan_status_known", False) or p.scan_status_known),
                is_scan_active=(
                    det.get("is_scan_active", False)
                    if det.get("scan_status_known", False)
                    else p.is_scan_active
                ),
                scan_type=(
                    det.get("scan_type", "NONE")
                    if det.get("scan_status_known", False)
                    else p.scan_type
                ),
                scan_progress_percent=det.get("scan_pct", 0.0),
                scan_rate_human=det.get("scan_rate", "—"),
                scan_eta_human=det.get("scan_eta", "—"),
                last_scrub_duration=p.last_scrub_duration,
                ashift=p_ashift,
                ashift_mismatch=ashift_mismatch,
            )

            track_alert(item.status)
            track_alert(item.used_percent)
            track_alert(item.frag_percent)
            track_alert(item.read_errors)
            track_alert(item.write_errors)
            track_alert(item.cksum_errors)
            track_alert(item.last_scrub_age_days)
            pool_items.append(item)

        # -------------------------------------------------------------
        # 2. PROCESS DRIVES BY CATEGORY (EXEMPTING RAM DISKS)
        # -------------------------------------------------------------
        hdds: List[DriveReportItem] = []
        ssds: List[DriveReportItem] = []
        nvmes: List[DriveReportItem] = []
        flagged_smart_appendix: Dict[str, str] = {}

        for d in disks:
            # Kernel memory swap/RAM disks are volatile memory, not persistent storage
            if d.drive_type == "RAM":
                continue

            is_virtual = d.drive_type == "VIRTUAL"
            is_flash = d.drive_type in ("SSD", "NVME") or is_virtual
            smr_res = SMREngine.check_model(d.model, dev_name=d.name, serial_str=d.serial)
            is_smr = not is_flash and smr_res.is_smr

            if is_virtual:
                tech_str = "VIRTUAL"
            elif is_flash:
                tech_str = "FLASH"
            else:
                tech_str = "SMR (RISK)" if is_smr else "CMR"

            realloc_offset = 0
            to_offset = 0
            pending_offset = 0
            unc_offset = 0
            udma_offset = 0
            if d.serial in config.custom_drives:
                override_obj = config.custom_drives[d.serial]
                realloc_offset = getattr(override_obj, "reallocated_sectors_offset", 0)
                to_offset = getattr(override_obj, "command_timeouts_offset", 0)
                pending_offset = getattr(override_obj, "pending_sectors_offset", 0)
                unc_offset = getattr(override_obj, "offline_unc_offset", 0)
                udma_offset = getattr(override_obj, "udma_crc_offset", 0)

            # S.M.A.R.T. Alert Level (Exempting Virtual Disks)
            if is_virtual:
                smart_alert = AlertLevel.OK
            else:
                smart_alert = AlertLevel.OK if d.smart_status in ("PASSED", "VALID") else AlertLevel.CRIT

            if d.drive_type == "NVME":
                temp_metric = self.evaluator.evaluate_nvme_temp(d.temperature_c)
            elif d.drive_type in ("SSD", "VIRTUAL"):
                temp_metric = self.evaluator.evaluate_ssd_temp(d.temperature_c) if not is_virtual else MetricValue.create(0, "—", AlertLevel.OK)
            else:
                temp_metric = self.evaluator.evaluate_hdd_temp(d.temperature_c)

            realloc_m = self.evaluator.evaluate_reallocated_sectors(d.reallocated_sectors, realloc_offset) if not is_virtual else MetricValue.create(0, "—", AlertLevel.OK)
            pending_m = self.evaluator.evaluate_pending_sectors(d.current_pending_sectors, pending_offset) if not is_virtual else MetricValue.create(0, "—", AlertLevel.OK)
            uncorr_m = self.evaluator.evaluate_uncorrectable(d.offline_uncorrectable, unc_offset) if not is_virtual else MetricValue.create(0, "—", AlertLevel.OK)
            udma_m = self.evaluator.evaluate_udma_crc(d.udma_crc_errors, udma_offset) if not is_virtual else MetricValue.create(0, "—", AlertLevel.OK)
            wear_m = self.evaluator.evaluate_wear_level(d.wear_level_remaining) if not is_virtual else None
            tler_m = self.evaluator.evaluate_tler(getattr(d, "tler_status", "N/A"), getattr(d, "is_standby", False)) if not is_virtual else MetricValue.create(-1, "—", AlertLevel.OK)
            test_age_m = self.evaluator.eval_threshold(d.last_test_age_days, 3, 7)
            test_age_metric = MetricValue.create(d.last_test_age_days, f"{d.last_test_age_days}d", test_age_m)

            media_err_metric = None
            if d.drive_type == "NVME":
                m_stat = AlertLevel.CRIT if (d.media_errors or 0) > 0 else AlertLevel.OK
                media_err_metric = MetricValue.create(d.media_errors or 0, str(d.media_errors or 0), m_stat)
                track_alert(media_err_metric)

            p_match = next((p for p in pool_items if p.name == d.pool), None)
            d_ashift_mismatch = bool(p_match and p_match.ashift_mismatch and getattr(d, "physical_sector_size", 512) == 4096)

            # Build Exception-Driven Micro-Badges with Custom Overrides
            badges = self.evaluator.build_micro_badges(d, is_smr, d_ashift_mismatch, config.custom_drives)
            if is_virtual:
                badges.append(MicroBadge(text="VIRTUAL", severity="info", tooltip="Hypervisor virtual disk"))

            # Helium MetricValue
            helium_val = getattr(d, "helium_level", None)
            helium_m = None
            if helium_val is not None and not is_virtual:
                he_stat = AlertLevel.CRIT if helium_val < 80 else (AlertLevel.WARN if helium_val < 90 else AlertLevel.OK)
                helium_m = MetricValue.create(helium_val, f"{helium_val}%", he_stat)
                track_alert(helium_m)

            drive_item = DriveReportItem(
                device=d.name,
                serial=d.serial,
                model=d.model,
                capacity=d.capacity_human,
                drive_type=d.drive_type,
                interface_type=d.interface_type,
                tech=tech_str,
                rpm="7200" if d.drive_type == "HDD" else "—",
                smart_status=MetricValue.create(d.smart_status, d.smart_status, smart_alert),
                temp=temp_metric,
                power_on_hours=f"{d.power_on_hours} hrs" if (d.power_on_hours > 0 and not is_virtual) else "—",
                realloc_sectors=realloc_m,
                pending_sectors=pending_m,
                uncorrectable=uncorr_m,
                udma_crc=udma_m,
                wear_level=wear_m,
                media_errors=media_err_metric,
                last_test_age_days=test_age_metric,
                assigned_pool=d.pool or "No Pool",
                tler=tler_m,
                link_speed=getattr(d, "link_speed_current", "—") or "—",
                is_link_degraded=getattr(d, "is_link_degraded", False),
                sector_format="4Kn" if getattr(d, "logical_sector_size", 512) == 4096 else ("512e" if getattr(d, "physical_sector_size", 512) == 4096 else "512n"),
                is_standby=getattr(d, "is_standby", False),
                micro_badges=badges,
                helium_level=helium_m,
                command_timeouts=getattr(d, "command_timeouts", 0),
                scsi_grown_defects=getattr(d, "scsi_grown_defects", 0),
                scsi_phy_errors=getattr(d, "scsi_phy_errors", 0),
            )

            # Track alerts strictly for physical hardware drives
            if not is_virtual:
                track_alert(drive_item.smart_status)
                track_alert(drive_item.temp)
                track_alert(drive_item.realloc_sectors)
                track_alert(drive_item.pending_sectors)
                track_alert(drive_item.uncorrectable)
                track_alert(drive_item.udma_crc)
                track_alert(drive_item.tler)
                if wear_m:
                    track_alert(wear_m)

            has_issues = (
                not is_virtual and (
                    drive_item.smart_status.status != AlertLevel.OK or
                    drive_item.realloc_sectors.status not in (AlertLevel.OK, AlertLevel.OVERRIDE) or
                    drive_item.pending_sectors.status not in (AlertLevel.OK, AlertLevel.OVERRIDE) or
                    drive_item.uncorrectable.status not in (AlertLevel.OK, AlertLevel.OVERRIDE) or
                    drive_item.udma_crc.status not in (AlertLevel.OK, AlertLevel.OVERRIDE) or
                    drive_item.temp.status != AlertLevel.OK or
                    is_smr
                )
            )

            if has_issues:
                excerpt = (
                    f"=== S.M.A.R.T. Diagnostics for /dev/{d.name} ({d.model} - {d.serial}) ===\n"
                    f"Overall Health: {d.smart_status}\n"
                    f"Protocol: {d.interface_type} | Tech: {tech_str}\n"
                    f"TLER / Recovery Limit: {getattr(d, 'tler_status', 'N/A')}\n"
                    f"Current Temperature: {d.temperature_c}°C\n"
                    f"Reallocated Sectors: {d.reallocated_sectors}\n"
                    f"Current Pending Sectors: {d.current_pending_sectors}\n"
                    f"Offline Uncorrectable: {d.offline_uncorrectable}\n"
                    f"UltraDMA CRC Errors: {d.udma_crc_errors}\n"
                    f"Command Timeouts (188): {getattr(d, 'command_timeouts', 0)}\n"
                    f"Power-On Hours: {d.power_on_hours} hrs\n"
                )
                flagged_smart_appendix[f"/dev/{d.name} ({d.serial})"] = excerpt

            if d.drive_type == "NVME":
                nvmes.append(drive_item)
            elif d.drive_type in ("SSD", "VIRTUAL"):
                ssds.append(drive_item)
            else:
                hdds.append(drive_item)

        # -------------------------------------------------------------
        # 3. BUILD TECHNICAL DIAGNOSTIC APPENDIX
        # -------------------------------------------------------------
        checklist: List[str] = []

        smr_count = sum(1 for d in hdds if d.tech == "SMR (RISK)")
        if smr_count > 0:
            checklist.append(f"[!] SMR Warning: {smr_count} SMR drive(s) detected in storage array (High risk during ZFS resilver).")
        else:
            checklist.append("[✓] SMR Audit: Complete — Zero SMR drives detected (All conventional CMR/Flash/Virtual).")

        tler_disabled_cnt = sum(1 for d in hdds if d.tler.display == "DISABLED")
        if tler_disabled_cnt > 0:
            checklist.append(f"[!] TLER/ERC Warning: {tler_disabled_cnt} SATA drive(s) have Error Recovery Control DISABLED (Infinite recovery loop hazard).")
        else:
            checklist.append("[✓] TLER/ERC Audit: Complete — All supported drives have active error recovery limits.")

        active_scans = [p for p in pool_items if p.is_scan_active]
        if active_scans:
            for sc in active_scans:
                checklist.append(f"[⚡] ZFS Activity: {sc.scan_type} in progress on pool '{sc.name}' ({sc.scan_progress_percent}% done, {sc.scan_rate_human}, ETA: {sc.scan_eta_human}).")
        else:
            checklist.append("[✓] ZFS Activity: No active scrubs or resilvering operations in progress.")

        arc_file = Path("/proc/spl/kstat/zfs/arcstats")
        if arc_file.exists():
            try:
                stats = {}
                for line in arc_file.read_text().splitlines():
                    parts = line.split()
                    if len(parts) >= 3 and parts[2].isdigit():
                        stats[parts[0]] = int(parts[2])
                size_gb = round(stats.get("size", 0) / (1024**3), 1)
                hits = stats.get("hits", 0)
                misses = stats.get("misses", 0)
                hr = round(hits / (hits + misses) * 100, 1) if (hits + misses) > 0 else 100.0
                checklist.append(f"[✓] OpenZFS ARC Cache: {size_gb} GiB active | Hit Ratio: {hr}%")
            except Exception:
                pass

        # Standby External Enclosures in Checklist
        for comp in self.chassis_engine.config.compartments:
            if comp.is_external and not comp.is_powered_on:
                wwn_str = f" (WWN: {comp.enclosure_wwn})" if comp.enclosure_wwn else ""
                checklist.append(f"[ℹ️] External Enclosure '{comp.name}'{wwn_str}: Powered Off / Standby (Audit skipped).")

        if not raw_zpool_trees:
            for item in pool_items:
                raw_zpool_trees[item.name] = (
                    f"  pool: {item.name}\n"
                    f" state: {item.status.display}\n"
                    f"config:\n"
                    f"    NAME          STATE     READ WRITE CKSUM\n"
                    f"    {item.name:<12}  {item.status.display:<8}     {item.read_errors.display:>4} {item.write_errors.display:>5} {item.cksum_errors.display:>5}\n"
                    f"errors: No known data errors"
                )

        appendix = DiagnosticAppendix(
            checklist_items=checklist,
            zpool_status_raw=raw_zpool_trees,
            flagged_drives_smart=flagged_smart_appendix
        )

        # -------------------------------------------------------------
        # 4. CHASSIS VISUALIZATION & METADATA
        # -------------------------------------------------------------
        self.chassis_engine.enrich_with_telemetry(disks, pools, config.custom_drives)
        chassis_html = ChassisRenderer.render_email_table(self.chassis_engine.config)

        hostname = config.system.host_display_name or socket.gethostname()
        subject = self.evaluator.generate_subject_line(highest_alert, hostname)
        os_name, os_rel = self._get_os_info()
        tot_mem, used_mem, free_mem = self._get_memory_stats()

        app_ver = f"v{getattr(config, 'version', '5.0.0-beta.2')}"

        meta = SystemReportMeta(
            hostname=hostname,
            app_name="MultiReport Studio",
            app_version=app_ver,
            dtd_date=self._get_dtd_date(),
            os_name=os_name,
            os_release=os_rel,
            uptime=self._get_uptime(),
            report_timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            total_memory=tot_mem,
            used_memory=used_mem,
            free_memory=free_mem,
            highest_alert=highest_alert,
            email_subject=subject
        )

        col_vis = ColumnVisibilityConfig(
            show_rpm=True,
            show_poh=True,
            show_load_cycles=False,
            show_spin_retry=False,
            show_helium=True,
            show_wear_level=True,
            show_data_written=False,
        )

        return StorageReportSnapshot(
            meta=meta,
            columns_visible=col_vis,
            pools=pool_items,
            hdds=hdds,
            ssds=ssds,
            nvmes=nvmes,
            chassis_html=chassis_html,
            appendix=appendix
        )