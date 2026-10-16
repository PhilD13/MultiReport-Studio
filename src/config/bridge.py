"""
src/config/bridge.py
Serializes the typed MasterConfig Pydantic model into the exact
multi_report_config.txt Bash format expected by legacy multi_report.sh
and drive_selftest.sh scripts.
"""

import os
import re
import json
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any

from src.config.models import MasterConfig

logger = logging.getLogger("multireport.config.bridge")

PROJECT_ROOT = Path(__file__).resolve().parents[2]

SCRIPT_PATH = (
    Path("/app/legacy/multi_report.sh")
    if Path("/app/legacy/multi_report.sh").exists()
    else PROJECT_ROOT / "legacy" / "multi_report.sh"
)
VERSION_FILE = Path("/etc/version")


def _resolve_mail_config_file() -> Optional[Path]:
    """Finds existing mail configuration file across container and local paths."""
    candidates = (
        Path("/config/user/mail_config.json"),
        Path("/config/mail_config.json"),
        PROJECT_ROOT / "config" / "user" / "mail_config.json",
        PROJECT_ROOT / "config" / "mail_config.json",
    )
    for p in candidates:
        if p.exists():
            return p
    return None


def get_dynamic_script_header() -> str:
    """Dynamically parses multi_report.sh and /etc/version to generate a matching header."""
    version = "3.29"
    dtd_date = "2026-03-23"
    os_info = "TrueNAS SCALE"

    if SCRIPT_PATH.exists():
        try:
            content = SCRIPT_PATH.read_text(encoding="utf-8", errors="replace")
            v_match = re.search(r'script_version="?([0-9\.]+)"?', content)
            if v_match:
                version = v_match.group(1)

            d_match = re.search(
                r'valid_config_version_date="?([0-9]{4}-[0-9]{2}-[0-9]{2})"?',
                content,
            )
            if not d_match:
                d_match = re.search(r'dtd:([0-9]{4}-[0-9]{2}-[0-9]{2})', content)
            if d_match:
                dtd_date = d_match.group(1)
        except Exception as e:
            logger.warning(f"Could not dynamically inspect multi_report.sh: {e}")

    if VERSION_FILE.exists():
        try:
            raw_ver = VERSION_FILE.read_text(encoding="utf-8", errors="replace").strip()
            if raw_ver:
                os_info = f"TrueNAS SCALE - {raw_ver}"
        except Exception:
            pass

    return f"# Multi-Report v{version} dtd:{dtd_date} ({os_info})"


class ConfigBridge:
    @staticmethod
    def generate_bash_config(config: MasterConfig) -> str:
        """Serializes MasterConfig to the exact multi_report_config.txt Bash format."""
        header_line = get_dynamic_script_header()
        c = config
        notif = c.notifications

        # -------------------------------------------------------------
        # 1. Resolve Emails with Fallback to mail_config.json
        # -------------------------------------------------------------
        mail_file = _resolve_mail_config_file()
        fallback_email = "email@example.com"

        if mail_file and mail_file.exists():
            try:
                with open(mail_file, "r", encoding="utf-8") as f:
                    m_data = json.load(f)
                    candidate = (
                        m_data.get("fromemail")
                        or m_data.get("user")
                        or m_data.get("from_addr")
                    )
                    if candidate and candidate.strip():
                        fallback_email = candidate.strip()
            except Exception as e:
                logger.debug(f"Could not read mail fallback from {mail_file}: {e}")

        # Check for unconfigured placeholder recipient
        valid_to = [
            addr.strip()
            for addr in notif.to_addresses
            if addr.strip() and addr.strip() != "email@example.com"
        ]
        to_email = ",".join(valid_to) if valid_to else fallback_email

        # Sender and Alert addresses
        from_email = (
            notif.from_address
            if notif.from_address and notif.from_address != "email@example.com"
            else fallback_email
        )
        alert_email = (
            notif.alert_email
            if notif.alert_email and notif.alert_email != "email@example.com"
            else to_email
        )

        # -------------------------------------------------------------
        # 2. Reallocated Sector Overrides & Baselines
        # -------------------------------------------------------------
        realloc_entries = [
            f"{sn}:{data.reallocated_sectors_offset}"
            for sn, data in c.custom_drives.items()
            if data.reallocated_sectors_offset > 0
        ]
        realloc_str = ",".join(realloc_entries)

        # -------------------------------------------------------------
        # 3. Dynamic Hostname Template Resolution for Subject Lines
        # -------------------------------------------------------------
        hostname = c.system.host_display_name or "TrueNAS"
        subj_crit = notif.subject_critical.replace("{hostname}", hostname)
        subj_warn = notif.subject_warning.replace("{hostname}", hostname)
        subj_norm = notif.subject_normal.replace("{hostname}", hostname)

        g_hdd = c.global_drive_settings.hdd
        g_ssd = c.global_drive_settings.ssd
        g_nvm = c.global_drive_settings.nvme
        st = c.smart_selftest
        ad = c.addons

        # Defensive threshold attribute resolution with safe defaults
        sectors_warn = getattr(g_hdd, "sectors_warn", getattr(g_hdd, "realloc_sect_warn", 1))
        sectors_crit = getattr(g_hdd, "sectors_crit", getattr(g_hdd, "realloc_sect_crit", 10))
        realloc_warn = getattr(g_hdd, "realloc_warn", getattr(g_hdd, "realloc_evnt_warn", 0))

        lines = [
            header_line,
            'font="courier new"',
            "font_size='16'",
            'chartfont="times new roman"',
            "chart_font_size='15'",
            "",
            "###### Email Address(s) ######",
            f'Email="{to_email}"',
            f'From="{from_email}"',
            f'AlertEmail="{alert_email}"',
            f'AlertOnWarningTemp="{"enable" if notif.alert_on_warning_temp else "disable"}"',
            f'AlertOnWarningError="{"enable" if notif.alert_on_warning_error else "disable"}"',
            f'AlertOnCriticalError="{"enable" if notif.alert_on_critical_error else "disable"}"',
            f'Email_On_Alarm_Only="{"enable" if notif.email_on_alarm_only else "disable"}"',
            'Email_On_Alarm_Only_And_Attachments="enable"',
            "",
            "###### HDD/SSD/NVMe SMART Testing ######",
            'External_SMART_Testing="enable"',
            'External_Script_Name="/app/legacy/drive_selftest.sh"',
            'Override_SMART_Disabled="enable"',
            "",
            "###### SCRIPT UPDATE ######",
            'Check_For_Updates_Day_of_Week="All"',
            'Check_For_Updates="disable"',
            'Automatic_MR_Update="disable"',
            'Automatic_Sendemail_Update="disable"',
            'Automatic_Selftest_Update="disable"',
            "",
            "###### Script Add-Ons ######",
            f'SMR_Enable="{"enable" if ad.smr_enable else "disable"}"',
            f'SMR_Update="{"enable" if ad.smr_update else "disable"}"',
            f'SMR_Ignore_Alarm="{"enable" if ad.smr_ignore_alarm else "disable"}"',
            'SMR_New_Drive_Det_Count=14',
            'Disklayout="enable"',
            f'High_Contrast="{"true" if ad.high_contrast else "false"}"',
            'attach_file_name=""',
            f'Partition_Check="{"enable" if ad.partition_check else "disable"}"',
            f'Partition_Backup="{"enable" if ad.partition_backup else "disable"}"',
            f'spencer_enable="{"enable" if ad.spencer_enable else "disable"}"',
            "Multipath='off'",
            "",
            "###### GENERAL THRESHOLDS ######",
            f"PoolUsedWarn={c.zpool_settings.used_warn_percent}",
            f"ScrubAgeWarn={c.zpool_settings.scrub_age_warn_days}",
            f"ZpoolFragWarn={c.zpool_settings.frag_warn_percent}",
            "",
            "### Temperature Settings",
            f"HDDtempWarn={g_hdd.temp_warn}",
            f"HDDtempCrit={g_hdd.temp_crit}",
            f"SSDtempWarn={g_ssd.temp_warn}",
            f"SSDtempCrit={g_ssd.temp_crit}",
            f"NVMtempWarn={g_nvm.temp_warn}",
            f"NVMtempCrit={g_nvm.temp_crit}",
            'HDD_Cur_Pwr_Max_Temp_Ovrd="enable"',
            'SSD_Cur_Pwr_Max_Temp_Ovrd="enable"',
            'NVM_Cur_Pwr_Max_Temp_Ovrd="enable"',
            "",
            "### Media Alarms",
            f"SectorsWarn={sectors_warn}",
            f"SectorsCrit={sectors_crit}",
            f"ReAllocWarn={realloc_warn}",
            f"MultiZoneWarn={g_hdd.multizone_warn}",
            f"MultiZoneCrit={g_hdd.multizone_crit}",
            'DeviceRedFlag="enable"',
            'HeliumAlarm="enable"',
            f"HeliumMin={g_hdd.helium_min}",
            f"RawReadWarn={g_hdd.raw_read_warn}",
            f"RawReadCrit={g_hdd.raw_read_crit}",
            f"SeekErrorsWarn={g_hdd.seek_errors_warn}",
            f"SeekErrorsCrit={g_hdd.seek_errors_crit}",
            f"NVM_Media_Errors={g_nvm.media_errors_crit}",
            f"WearLevelCrit={g_ssd.wear_level_crit}",
            f"TestWarnAge={g_hdd.test_age_warn_days}",
            'NVM_Low_Power="enable"',
            'NVMe_Ignore_Invalid_Errors="disable"',
            'SCT_Enable="enable"',
            'SCT_Warning_Level="TLER_No_Msg"',
            'SCT_Read_Timeout=70',
            'SCT_Write_Timeout=70',
            'Run_SMART_No_power_on_time="no"',
            "",
            "### Report Formats & Subject Lines",
            'PowerTimeFormat="h"',
            'TempDisplay="*C"',
            'Non_Exist_Value="---"',
            'Pool_Capacity_Type="zfs"',
            'Last_Test_Type_poh="enable"',
            'lastTestTypeHoursIdent="hrs"',
            'IgnoreUDMA="disable"',
            'IgnoreSeekError="enable"',
            'IgnoreReadError="enable"',
            'IgnoreMultiZone="disable"',
            'DisableWarranty="enable"',
            'Enable_Text_Section="enable"',
            'ReportNonSMART="enable"',
            'DisableRAWdata="disable"',
            'ATA_Auto_Enable="enable"',
            'Enable_Messages="enable"',
            'Enable_Zpool_Messages="enable"',
            'Enable_SMART_Messages="enable"',
            'Total_Data_Written_Month="30Days"',
            'statistical_data_file="/app/legacy/statisticalsmartdata.csv"',
            'SDF_DataRecordEnable="enable"',
            'SDF_DataPurgeDays=730',
            'SDF_DataEmail="enable"',
            'SDF_DataEmailDay="Mon"',
            "",
            f'Subject_Line_Critical="{subj_crit}"',
            f'Subject_Line_Warning="{subj_warn}"',
            f'Subject_Line_Normal="{subj_norm}"',
            f'HDDreportTitle="{g_hdd.report_title}"',
            f'SSDreportTitle="{g_ssd.report_title}"',
            f'NVMreportTitle="{g_nvm.report_title}"',
            "",
            "### Sector Exceptions & Custom Drives List",
            f'ReAllocated_Sector_List="{realloc_str}"',
            f'Custom_Drives_List="{c.raw_custom_drives_list}"',
            "",
            "### Colors",
            'okColor="#b5fcb9"',
            'warnColor="#f38b16"',
            'critColor="#f44336"',
            'altColor="#f4f4f4"',
            'whtColor="#ffffff"',
            'ovrdColor="#ffffe4"',
            'blueColor="#87ceeb"',
            "",
            "### DRIVE_SELFTEST SCRIPT SECTION ###",
            'Use_multi_report_config_values="enable"',
            'SMARTCTL_Interface_Options="auto,sat,atacam,scsi,nvme"',
            'Test_ONLY_NVMe_Drives="disable"',
            'Track_Drive_Testing_Dates="enable"',
            'SCRUB_Minutes_Remaining=0',
            'SCRUB_RESILVER_OVERRIDE="disable"',
            'Maximum_Catchup_Drive_Count=2',
            f"Short_Test_Mode={st.short_test_mode}",
            f"Short_Time_Delay_Between_Drives={st.short_delay_between_drives}",
            f"Short_Drives_Test_Delay={st.short_test_delay_seconds}",
            f"Long_Test_Mode={st.long_test_mode}",
            f"Long_Time_Delay_Between_Drives={st.long_delay_between_drives}",
            f'Long_SMART_Testing_Order="{st.long_testing_order}"',
            f"Long_Drives_to_Test_Per_Day={st.long_drives_per_day}",
            f'Long_Drives_Test_Period="{st.long_test_period}"',
            f'Long_Drives_Tested_Days_of_the_Week="{st.long_days_of_week}"',
            'Drive_List_Length=10',
            'Enable_Logging="enable"',
            'LOG_DIR="/app/DS_Logs"',
            'Silent="disable"',
            'selftest_data_file="/app/legacy/drive_selftest_tracking.csv"',
            'truenas_sendmail_support="No"',
        ]
        return "\n".join(lines) + "\n"

    @classmethod
    def sync_to_file(
        cls,
        config: MasterConfig,
        target_path: str = "/app/legacy/multi_report_config.txt",
    ) -> bool:
        """Atomically synchronizes the MasterConfig state into multi_report_config.txt."""
        try:
            dest = Path(target_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            content = cls.generate_bash_config(config)
            temp = dest.with_suffix(".tmp")
            with open(temp, "w", encoding="utf-8") as f:
                f.write(content)
            temp.replace(dest)
            logger.info(f"Synchronized Bash configuration to {target_path}")
            return True
        except Exception as e:
            logger.error(f"Failed to sync Bash config to {target_path}: {e}")
            return False
