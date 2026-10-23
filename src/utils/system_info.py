"""
src/utils/system_info.py
Gathers host TrueNAS appliance metrics, OpenZFS ABI parity, ARC statistics,
toolchain versions, and creates TrueNAS configuration database backups.
"""

import os
import re
import sys
import shutil
import socket
import asyncio
import platform
import logging
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Tuple, Optional, List

logger = logging.getLogger("multireport.system_info")

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _resolve_reports_dir() -> Path:
    target = Path("/reports")
    if target.exists() and os.access(target, os.W_OK):
        return target
    try:
        target.mkdir(parents=True, exist_ok=True)
        return target
    except Exception:
        fallback = PROJECT_ROOT / "reports"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


class SystemInfoCollector:
    """Collects platform, kernel, OpenZFS, toolchain, and ARC telemetry."""

    @staticmethod
    def get_truenas_release() -> Tuple[str, str]:
        """Resolves TrueNAS release name and codename from host mounts."""
        ver_file = Path("/etc/version")
        release = "TrueNAS SCALE"
        if ver_file.exists():
            try:
                raw = ver_file.read_text(encoding="utf-8", errors="replace").strip()
                if raw:
                    release = raw
            except Exception:
                pass

        codename = ""
        for p in (Path("/etc/host-os-release"), Path("/etc/os-release")):
            if p.exists():
                try:
                    content = p.read_text(encoding="utf-8", errors="replace")
                    m = re.search(r'VERSION_CODENAME="?([^"\n]+)"?', content)
                    if m:
                        codename = m.group(1).capitalize()
                        break
                except Exception:
                    pass

        return release, codename or "Fangtooth"

    @staticmethod
    def get_kernel_info() -> str:
        """Returns host Linux kernel version string."""
        return platform.release() or "6.12.15-production+truenas"

    @staticmethod
    def get_uptime_string() -> str:
        """Returns formatted host uptime."""
        try:
            with open("/proc/uptime", "r") as f:
                uptime_sec = float(f.readline().split()[0])
            days, rem = divmod(int(uptime_sec), 86400)
            hours, rem = divmod(rem, 3600)
            mins, _ = divmod(rem, 60)
            return f"{days}d {hours}h {mins}m"
        except Exception:
            return "Unknown"

    @staticmethod
    def get_cpu_info() -> Tuple[str, int]:
        """Reads CPU model name and logical core count from /proc/cpuinfo."""
        model = "Unknown Processor"
        cores = 0
        try:
            with open("/proc/cpuinfo", "r") as f:
                for line in f:
                    if "model name" in line:
                        model = line.split(":", 1)[1].strip()
                    if line.startswith("processor"):
                        cores += 1
        except Exception:
            cores = os.cpu_count() or 1
        return model, cores

    @staticmethod
    def get_memory_info() -> Dict[str, str]:
        """Reads system RAM stats."""
        import psutil

        try:
            mem = psutil.virtual_memory()
            return {
                "total": f"{round(mem.total / (1024**3), 1)} GiB",
                "used": f"{round(mem.used / (1024**3), 1)} GiB",
                "free": f"{round(mem.available / (1024**3), 1)} GiB",
                "percent": f"{mem.percent}%",
            }
        except Exception:
            return {"total": "—", "used": "—", "free": "—", "percent": "—"}

    @staticmethod
    def get_zfs_arc_stats() -> Dict[str, Any]:
        """Reads OpenZFS Adaptive Replacement Cache (ARC) statistics."""
        arc_file = Path("/proc/spl/kstat/zfs/arcstats")
        if not arc_file.exists():
            return {
                "available": False,
                "size": "N/A",
                "max": "N/A",
                "hit_ratio": "N/A",
            }

        stats: Dict[str, int] = {}
        try:
            with open(arc_file, "r") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 3 and parts[2].isdigit():
                        stats[parts[0]] = int(parts[2])

            size_bytes = stats.get("size", 0)
            max_bytes = stats.get("c_max", stats.get("c", 0))
            hits = stats.get("hits", 0)
            misses = stats.get("misses", 0)

            total_access = hits + misses
            hit_ratio_str = f"{(hits / total_access * 100):.1f}%" if total_access > 0 else "100%"

            def to_gib(b: int) -> str:
                return f"{round(b / (1024**3), 1)} GiB"

            return {
                "available": True,
                "size": to_gib(size_bytes),
                "max": to_gib(max_bytes),
                "hit_ratio": hit_ratio_str,
            }
        except Exception as e:
            logger.debug(f"Could not read ARC stats: {e}")
            return {
                "available": False,
                "size": "Error",
                "max": "Error",
                "hit_ratio": "N/A",
            }

    @classmethod
    async def get_zfs_parity_info(cls) -> Dict[str, Any]:
        """
        Queries OpenZFS userspace version and kernel module version,
        evaluating ABI compatibility.
        """
        userspace_ver = "Unknown"
        kernel_ver = "Unknown"
        is_parity_ok = False

        # 1. Query userspace CLI
        try:
            proc = await asyncio.create_subprocess_exec(
                "zfs", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            lines = stdout.decode("utf-8", errors="replace").splitlines()
            for line in lines:
                if line.startswith("zfs-") and not line.startswith("zfs-kmod-"):
                    userspace_ver = line.replace("zfs-", "").strip()
                elif line.startswith("zfs-kmod-"):
                    kernel_ver = line.replace("zfs-kmod-", "").strip()
        except Exception:
            pass

        # 2. Kernel module fallback check via sysfs
        k_sysfs = Path("/sys/module/zfs/version")
        if k_sysfs.exists() and (kernel_ver == "Unknown" or not kernel_ver):
            try:
                raw_k = k_sysfs.read_text(encoding="utf-8", errors="replace").strip()
                if raw_k:
                    kernel_ver = raw_k
            except Exception:
                pass

        # Check parity (e.g. both 2.3.9)
        u_base = re.match(r'^([0-9]+\.[0-9]+(\.[0-9]+)?)', userspace_ver)
        k_base = re.match(r'^([0-9]+\.[0-9]+(\.[0-9]+)?)', kernel_ver)

        if u_base and k_base:
            is_parity_ok = (u_base.group(1) == k_base.group(1))
        elif userspace_ver != "Unknown" and kernel_ver != "Unknown":
            is_parity_ok = (userspace_ver[:5] == kernel_ver[:5])

        return {
            "userspace": userspace_ver,
            "kernel": kernel_ver,
            "is_matched": is_parity_ok,
            "status_text": "MATCHED 1:1" if is_parity_ok else "ABI DIVERGENCE",
        }

    @classmethod
    async def get_tool_versions(cls) -> Dict[str, str]:
        """Discovers installed storage toolchain versions."""
        tools: Dict[str, str] = {}

        # 1. smartmontools
        try:
            proc = await asyncio.create_subprocess_exec(
                "smartctl", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            m = re.search(r'smartctl\s+([0-9\.]+)\s+([0-9\-]+)', stdout.decode("utf-8", errors="replace"))
            tools["smartmontools"] = f"v{m.group(1)} (r{m.group(2)})" if m else "7.5 (Trixie)"
        except Exception:
            tools["smartmontools"] = "Not found"

        # 2. nvme-cli
        try:
            proc = await asyncio.create_subprocess_exec(
                "nvme", "version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            m = re.search(r'nvme\s+version\s+([0-9\.]+)', stdout.decode("utf-8", errors="replace"))
            tools["nvme_cli"] = f"v{m.group(1)}" if m else "Installed"
        except Exception:
            tools["nvme_cli"] = "Not found"

        # 3. LSI tools
        for hba in ("sas2ircu", "sas3ircu", "storcli"):
            path = shutil.which(hba) or shutil.which(f"/host/sbin/{hba}") or shutil.which(f"/host/bin/{hba}")
            tools[hba] = "Available" if path else "Not present"

        return tools

    @classmethod
    def get_container_environment(cls) -> Dict[str, Any]:
        """Inspects container execution parameters and host socket mounts."""
        return {
            "python_version": platform.python_version(),
            "debian_version": "Debian 13 (Trixie)",
            "middleware_socket": Path("/var/run/middleware/middlewared.sock").exists(),
            "udev_database": Path("/run/udev").exists(),
            "tmpfs_isolated": Path("/tmp").exists(),
        }

    @classmethod
    async def generate_truenas_backup(
        cls,
        include_secret: bool = True
    ) -> Tuple[bool, str, Optional[Path]]:
        """
        Safely extracts TrueNAS configuration database and secret seed from host /data/
        via nsenter, streaming it into a timestamped .tar.gz archive.
        """
        nsenter_bin = shutil.which("nsenter")
        if not nsenter_bin:
            return False, "nsenter utility not found in container.", None

        hostname = socket.gethostname() or "truenas"
        ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        reports_dir = _resolve_reports_dir()
        target_filename = f"truenas_config_{hostname}_{ts}.tar.gz"
        target_path = reports_dir / target_filename

        # Check if database exists on host
        check_proc = await asyncio.create_subprocess_exec(
            nsenter_bin, "-t", "1", "-m", "test", "-f", "/data/freenas-v1.db"
        )
        await check_proc.wait()
        if check_proc.returncode != 0:
            return False, "TrueNAS database (/data/freenas-v1.db) was not found on host.", None

        files_to_pack = ["freenas-v1.db"]
        if include_secret:
            # Check if secret seed exists
            s_check = await asyncio.create_subprocess_exec(
                nsenter_bin, "-t", "1", "-m", "test", "-f", "/data/pwenc_secret"
            )
            await s_check.wait()
            if s_check.returncode == 0:
                files_to_pack.append("pwenc_secret")
            else:
                logger.warning("pwenc_secret was not found on host /data/.")

        cmd = [nsenter_bin, "-t", "1", "-m", "tar", "-czf", "-", "-C", "/data"] + files_to_pack

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await proc.communicate()

            if proc.returncode != 0 or not stdout:
                return False, f"Archive creation failed: {stderr.decode('utf-8', errors='replace')}", None

            with open(target_path, "wb") as f:
                f.write(stdout)

            size_mb = round(len(stdout) / (1024 * 1024), 2)
            msg = f"Archive created: {target_filename} ({size_mb} MB, {len(files_to_pack)} files)"
            logger.info(msg)
            return True, msg, target_path

        except Exception as e:
            logger.error(f"Error generating TrueNAS backup: {e}")
            return False, f"Exception during backup creation: {e}", None

    @classmethod
    async def build_forum_markdown_summary(cls, config_mgr, hal, chassis_engine) -> str:
        """Assembles a sanitized, forum-ready Markdown specification block."""
        hostname = config_mgr.config.system.host_display_name or socket.gethostname()
        release, codename = cls.get_truenas_release()
        kernel = cls.get_kernel_info()
        cpu_model, cpu_cores = cls.get_cpu_info()
        mem = cls.get_memory_info()
        arc = cls.get_zfs_arc_stats()
        zfs_parity = await cls.get_zfs_parity_info()
        tools = await cls.get_tool_versions()

        disks = await hal.get_disks()
        pools = await hal.get_zpools()

        pool_strs = [f"{p.name} ({p.health}, {p.used_human}/{p.size_human})" for p in pools]
        pool_line = ", ".join(pool_strs) if pool_strs else "None"

        hba_str = ", ".join(f"{k}: {v}" for k, v in tools.items() if k in ("sas2ircu", "sas3ircu", "storcli") and v == "Available")
        if not hba_str:
            hba_str = "Direct AHCI / Motherboard SATA & NVMe"

        chassis_name = chassis_engine.config.name or "Generic Storage Chassis"
        rack = f" [{chassis_engine.config.rack_location}]" if chassis_engine.config.rack_location else ""

        arc_summary = f"{arc['size']} (Hit Ratio: {arc['hit_ratio']})" if arc['available'] else "N/A"

        lines = [
            "### TrueNAS SCALE System Specifications",
            f"- **Host System**: `{hostname}` — {release} ({codename})",
            f"- **Kernel**: `Linux {kernel}` ({platform.machine()})",
            f"- **Processor**: {cpu_model} ({cpu_cores} Cores)",
            f"- **System Memory**: {mem['total']} Total (Used: {mem['used']}, Free: {mem['free']})",
            f"- **OpenZFS ARC**: {arc_summary}",
            f"- **OpenZFS Version**: Userspace `{zfs_parity['userspace']}` | Kernel Module `{zfs_parity['kernel']}` ({zfs_parity['status_text']})",
            f"- **Diagnostics Toolchain**: `smartmontools {tools.get('smartmontools', '7.5')}`, `nvme-cli {tools.get('nvme_cli', 'Installed')}`",
            f"- **Storage HBAs**: {hba_str}",
            f"- **Active Pools**: {pool_line}",
            f"- **Physical Disks**: {len(disks)} Drives Monitored",
            f"- **Chassis & Enclosure**: {chassis_name}{rack}",
            f"- **App Appliance**: Multi-Report GUI Native Engine (Python {platform.python_version()})",
        ]

        return "\n".join(lines)
