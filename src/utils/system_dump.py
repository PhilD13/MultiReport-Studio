import os
import re
import tarfile
import asyncio
import logging
from pathlib import Path
from datetime import datetime
from typing import Dict, Any

from src.config.manager import ConfigManager
from src.hal.base import StorageHardwareBackend
from src.utils.report_files import open_report_binary

logger = logging.getLogger("multireport.system_dump")


class SystemDumpGenerator:
    """Aggregates and sanitizes complete system storage diagnostics into a support bundle."""

    @staticmethod
    def _sanitize(text: str) -> str:
        """Scrubs passwords, API keys, and private credentials from text."""
        # Scrub passwords in JSON or shell configs
        text = re.sub(r'("pass(word)?":\s*")[^"]+(")', r'\1[REDACTED]\3', text, flags=re.IGNORECASE)
        text = re.sub(r'(smtp_password["\']?\s*[:=]\s*["\'])[^"\']+(["\'])', r'\1[REDACTED]\2', text, flags=re.IGNORECASE)
        text = re.sub(r'(client_secret["\']?\s*[:=]\s*["\'])[^"\']+(["\'])', r'\1[REDACTED]\2', text, flags=re.IGNORECASE)
        text = re.sub(r'(refresh_token["\']?\s*[:=]\s*["\'])[^"\']+(["\'])', r'\1[REDACTED]\2', text, flags=re.IGNORECASE)
        return text

    @classmethod
    async def create_dump(cls, config_mgr: ConfigManager, hal: StorageHardwareBackend) -> Path:
        """Executes diagnostic queries and compresses them into a tar.gz bundle."""
        timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        staging_dir = Path(f"/tmp/diag_dump_{timestamp}")
        staging_dir.mkdir(parents=True, exist_ok=True)

        async def run_and_save(cmd: list[str], filename: str):
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT
                )
                stdout, _ = await proc.communicate()
                content = cls._sanitize(stdout.decode("utf-8", errors="replace"))
                with open(staging_dir / filename, "w", encoding="utf-8") as f:
                    f.write(content)
            except Exception as e:
                with open(staging_dir / filename, "w", encoding="utf-8") as f:
                    f.write(f"Error gathering {filename}: {e}\n")

        # 1. ZFS Pool Details
        await run_and_save(["zpool", "status", "-v"], "zpool_status_v.txt")
        await run_and_save(["zpool", "list", "-v"], "zpool_list_v.txt")

        # 2. Block Device Topologies
        await run_and_save(["lsblk", "-J", "-O"], "lsblk_topology.json")
        await run_and_save(["lsscsi", "-s"], "lsscsi_mapping.txt")

        # 3. Kernel Storage Controller Ring Buffer (dmesg)
        await run_and_save(["bash", "-c", 'dmesg -T | grep -E "sd|ata|nvme|zfs|scsi" | tail -n 500'], "kernel_storage_dmesg.txt")

        # 4. Detailed SMART Data for all attached drives
        disks = await hal.get_disks()
        smart_output = []
        for d in disks:
            smart_output.append(f"\n============================================================")
            smart_output.append(f"SMART Health Summary: {d.device_path} ({d.model} - {d.serial})")
            smart_output.append(f"============================================================")
            try:
                proc = await asyncio.create_subprocess_exec(
                    "smartctl", "-x", d.device_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT
                )
                stdout, _ = await proc.communicate()
                smart_output.append(stdout.decode("utf-8", errors="replace"))
            except Exception as e:
                smart_output.append(f"Failed to query {d.device_path}: {e}")

        with open(staging_dir / "all_drives_smartctl.txt", "w", encoding="utf-8") as f:
            f.write("\n".join(smart_output))

        # 5. Sanitized Configuration
        sanitized_cfg = cls._sanitize(config_mgr.config.model_dump_json(indent=2))
        with open(staging_dir / "master_config_sanitized.json", "w", encoding="utf-8") as f:
            f.write(sanitized_cfg)

        # 6. Package into tar.gz
        reports_dir = Path(config_mgr.config.system.report_output_directory)
        reports_dir.mkdir(parents=True, exist_ok=True)
        archive_path = reports_dir / f"diagnostic_support_dump_{timestamp}.tar.gz"

        with open_report_binary(archive_path, reports_dir) as output:
            with tarfile.open(fileobj=output, mode="w:gz") as tar:
                tar.add(staging_dir, arcname=f"storage_dump_{timestamp}")

        # Cleanup staging directory
        for p in staging_dir.glob("*"):
            p.unlink(missing_ok=True)
        staging_dir.rmdir()

        logger.info(f"Support bundle created at {archive_path}")
        return archive_path
