"""
src/utils/system_info.py
Gathers host TrueNAS appliance metrics, OpenZFS ABI parity, ARC statistics,
discovers all storage controllers (active/standby HBAs, AHCI, NVMe),
backplane expanders, and creates TrueNAS configuration database backups.
Includes generic host LAN IP, mapped port resolution, and container runtime environment audit.
Pure backend utility with zero UI code.
Standardized for MultiReport Studio.
"""

import os
import re
import sys
import shutil
import socket
import asyncio
import platform
import logging
import subprocess
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Tuple, Optional, List
from dataclasses import dataclass, field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from src.core.chassis.locator import ChassisLocator

logger = logging.getLogger("multireport.system_info")

TRUENAS_CODENAME_MAP = {
    "26.": "Halfmoon",
    "25.10": "Goldeye",
    "25.04": "Fangtooth",
    "25.4": "Fangtooth",
    "24.10": "Electric Eel",
    "24.04": "Dragonfish",
    "24.4": "Dragonfish",
    "23.10": "Cobia",
    "22.12": "Bluefin",
    "22.02": "Angelfish",
}


@dataclass
class StorageControllerInfo:
    name: str
    controller_type: str = ""
    firmware_version: str = ""
    bios_version: str = ""
    pcie_slot: str = ""
    driver_tool: str = ""
    is_active: bool = False
    drive_count: int = 0
    enclosures: List[str] = field(default_factory=list)
    expanders: List[str] = field(default_factory=list)


class SystemInfoCollector:
    """Collects platform, kernel, OpenZFS, toolchain, container runtime, and ARC telemetry."""

    @classmethod
    def get_host_lan_ip(cls) -> str:
        """
        Resolves the primary physical LAN IP of the host server in bridge mode.
        Checks: 1) HOST_IP env, 2) host routing table via nsenter, 3) UDP probe.
        """
        env_ip = os.environ.get("HOST_IP")
        if env_ip and env_ip not in ("localhost", "127.0.0.1"):
            return env_ip.strip()

        # Probe host network routing table via nsenter (requires pid: host)
        nsenter_bin = shutil.which("nsenter")
        if nsenter_bin:
            try:
                proc = subprocess.run(
                    [nsenter_bin, "-t", "1", "-n", "ip", "-4", "route", "get", "1.1.1.1"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if proc.returncode == 0:
                    m = re.search(r"src\s+([0-9\.]+)", proc.stdout)
                    if m:
                        return m.group(1).strip()
            except Exception:
                pass

        # Generic UDP socket probe to active internet gateway
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                ip = s.getsockname()[0]
                if ip and not ip.startswith("172.") and not ip.startswith("127."):
                    return ip
        except Exception:
            pass

        return socket.gethostname() or "localhost"

    @classmethod
    def get_host_port(cls) -> int:
        """Returns the public host port mapped to the web interface."""
        for env_k in ("HOST_PORT", "PORT", "WEB_PORT"):
            val = os.environ.get(env_k)
            if val and val.isdigit():
                return int(val)
        return 8085

    @classmethod
    def get_container_environment(cls) -> Dict[str, Any]:
        """Audits the container runtime, bridge port mappings, and host socket mounts."""
        host_ip = cls.get_host_lan_ip()
        host_port = cls.get_host_port()
        is_host_net = os.environ.get("HOST_PORT") is None and Path("/run/udev").exists()

        return {
            "application_name": "MultiReport Studio",
            "service_name": "multireport-studio",
            "python_version": platform.python_version(),
            "debian_version": "Debian 13 (Trixie)",
            "network_mode": "Host Network" if is_host_net else "Bridge (Port Mapped)",
            "host_ip": host_ip,
            "host_port": host_port,
            "web_url": f"http://{host_ip}:{host_port}",
            "middleware_socket": Path("/var/run/middleware/middlewared.sock").exists(),
            "udev_database": Path("/run/udev").exists(),
            "tmpfs_isolated": Path("/tmp").exists(),
        }

    @staticmethod
    def get_truenas_release() -> Tuple[str, str]:
        """Resolves TrueNAS release name and codename dynamically without hardcoded machine fallbacks."""
        ver_file = Path("/etc/version")
        raw_version = ""
        is_truenas = False

        if ver_file.exists():
            try:
                raw = ver_file.read_text(encoding="utf-8", errors="replace").strip()
                if raw:
                    raw_version = raw.replace("TrueNAS-SCALE-", "").strip()
                    is_truenas = True
            except Exception:
                pass

        codename = ""
        host_os_name = ""

        # Probe host OS release files
        for os_file in (Path("/etc/host-os-release"), Path("/etc/os-release")):
            if os_file.exists():
                try:
                    content = os_file.read_text(encoding="utf-8", errors="replace")
                    m_code = re.search(r'VERSION_CODENAME="?([^"\n]+)"?', content)
                    if m_code and m_code.group(1).lower() not in ("trixie", "bookworm", "bullseye", "debian"):
                        codename = m_code.group(1).capitalize()

                    m_pretty = re.search(r'PRETTY_NAME="?([^"\n]+)"?', content)
                    if m_pretty:
                        pretty = m_pretty.group(1).strip()
                        if "TrueNAS" in pretty:
                            is_truenas = True
                        host_os_name = pretty

                    if not raw_version:
                        m_ver = re.search(r'VERSION_ID="?([^"\n]+)"?', content)
                        if m_ver:
                            raw_version = m_ver.group(1).strip()
                except Exception:
                    pass

        if is_truenas:
            if not codename and raw_version:
                for prefix, c_name in TRUENAS_CODENAME_MAP.items():
                    if raw_version.startswith(prefix):
                        codename = c_name
                        break
            final_codename = codename or "SCALE"
            final_release = f"TrueNAS SCALE {raw_version}".strip() if raw_version else "TrueNAS SCALE"
            return final_release, final_codename

        # Generic Linux Server fallback (Fedora, Ubuntu, Debian, Proxmox)
        if host_os_name:
            final_codename = codename or platform.system()
            return host_os_name, final_codename

        return f"Linux {platform.system()}", platform.release()

    @staticmethod
    def get_kernel_info() -> str:
        """Returns running Linux kernel release string without hardcoded host names."""
        return platform.release() or "Unknown Kernel"

    @staticmethod
    def get_uptime_string() -> str:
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
        """Calculates memory metrics via psutil with safe /proc/meminfo fallback."""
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
            pass

        # Fallback parsing /proc/meminfo directly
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
                pct = round((used_b / total_b * 100), 1) if total_b > 0 else 0
                return {
                    "total": f"{round(total_b / (1024**3), 1)} GiB",
                    "used": f"{round(used_b / (1024**3), 1)} GiB",
                    "free": f"{round(free_b / (1024**3), 1)} GiB",
                    "percent": f"{pct}%",
                }
        except Exception:
            pass

        return {"total": "—", "used": "—", "free": "—", "percent": "—"}

    @staticmethod
    def get_zfs_arc_stats() -> Dict[str, Any]:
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
        userspace_ver = "Unknown"
        kernel_ver = "Unknown"
        is_parity_ok = False

        try:
            proc = await asyncio.create_subprocess_exec(
                "zfs", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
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

        k_sysfs = Path("/sys/module/zfs/version")
        if k_sysfs.exists() and (kernel_ver == "Unknown" or not kernel_ver):
            try:
                raw_k = k_sysfs.read_text(encoding="utf-8", errors="replace").strip()
                if raw_k:
                    kernel_ver = raw_k
            except Exception:
                pass

        u_base = re.match(r"^([0-9]+\.[0-9]+(\.[0-9]+)?)", userspace_ver)
        k_base = re.match(r"^([0-9]+\.[0-9]+(\.[0-9]+)?)", kernel_ver)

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
        tools: Dict[str, str] = {}

        try:
            proc = await asyncio.create_subprocess_exec(
                "smartctl", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            m = re.search(r"smartctl\s+([0-9\.]+)\s+([0-9\-]+)", stdout.decode("utf-8", errors="replace"))
            tools["smartmontools"] = f"v{m.group(1)} (r{m.group(2)})" if m else "Installed"
        except Exception:
            tools["smartmontools"] = "Not found"

        try:
            proc = await asyncio.create_subprocess_exec(
                "nvme", "version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            m = re.search(r"nvme\s+version\s+([0-9\.]+)", stdout.decode("utf-8", errors="replace"))
            tools["nvme_cli"] = f"v{m.group(1)}" if m else "Installed"
        except Exception:
            tools["nvme_cli"] = "Not found"

        for hba in ("sas2ircu", "sas3ircu", "storcli"):
            path = ChassisLocator.find_tool(hba)
            tools[hba] = f"Installed ({Path(path).name})" if path else "Not present"

        return tools

    @classmethod
    def _map_drives_to_pcie_slots(cls) -> Dict[str, int]:
        """Maps PCIe slot addresses (e.g. '00:1f.2') to attached block device counts."""
        pcie_drive_counts: Dict[str, int] = {}
        block_dir = Path("/sys/block")
        if not block_dir.exists():
            return pcie_drive_counts

        for dev_entry in block_dir.iterdir():
            dev_name = dev_entry.name
            if not (dev_name.startswith("sd") or dev_name.startswith("nvme")):
                continue
            if re.match(r"^(loop|dm-|md|sr|zram)", dev_name):
                continue

            try:
                real_target = (dev_entry / "device").resolve()
                pci_match = re.search(r"/([0-9a-fA-F]{4}:)?([0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F])/", str(real_target))
                if pci_match:
                    addr = pci_match.group(2).lower()
                    pcie_drive_counts[addr] = pcie_drive_counts.get(addr, 0) + 1
            except Exception:
                pass

        return pcie_drive_counts

    @classmethod
    async def get_all_storage_controllers(cls) -> List[StorageControllerInfo]:
        """
        Discovers all storage controllers on the system:
        - LSI / Broadcom HBAs (active with drives vs. standby expansion cards)
        - Connected SAS expander backplanes (SAS2X36, SAS2X28)
        - Motherboard SATA/AHCI and NVMe controllers via lspci
        """
        controllers: List[StorageControllerInfo] = []
        discovered_pci_slots = set()
        pcie_drive_counts = cls._map_drives_to_pcie_slots()

        # -------------------------------------------------------------
        # 1. LSI Controllers & Backplane Expanders via sas2ircu / sas3ircu
        # -------------------------------------------------------------
        for tool_name in ("sas2ircu", "sas3ircu"):
            tool_path = ChassisLocator.find_tool(tool_name)
            if not tool_path:
                continue

            indexes = []
            try:
                proc = await asyncio.create_subprocess_exec(
                    tool_path, "list",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await proc.communicate()
                out_txt = stdout.decode("utf-8", errors="replace")
                if "no controllers found" not in out_txt.lower():
                    matches = re.findall(r"^\s*(\d+)\s+", out_txt, re.MULTILINE)
                    for m in matches:
                        try:
                            indexes.append(int(m))
                        except ValueError:
                            pass
            except Exception:
                pass

            for idx in indexes:
                try:
                    proc = await asyncio.create_subprocess_exec(
                        tool_path, str(idx), "display",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, _ = await proc.communicate()
                    text = stdout.decode("utf-8", errors="replace")

                    c_type_m = re.search(r"Controller type\s*:\s*(.*)", text)
                    if not c_type_m:
                        continue

                    ctrl_type = c_type_m.group(1).strip()
                    fw_m = re.search(r"Firmware version\s*:\s*(.*)", text)
                    bios_m = re.search(r"BIOS version\s*:\s*(.*)", text)
                    bus_m = re.search(r"Bus\s*:\s*(\d+)", text)
                    dev_m = re.search(r"Device\s*:\s*(\d+)", text)
                    fn_m = re.search(r"Function\s*:\s*(\d+)", text)

                    fw_ver = fw_m.group(1).strip() if fw_m else ""
                    bios_ver = bios_m.group(1).strip() if bios_m else ""

                    pcie_addr = ""
                    if bus_m and dev_m and fn_m:
                        b = int(bus_m.group(1))
                        d = int(dev_m.group(1))
                        f = int(fn_m.group(1))
                        pcie_addr = f"{b:02x}:{d:02x}.{f}".lower()
                        discovered_pci_slots.add(pcie_addr)

                    drive_count = 0
                    enclosures = set()
                    expanders = []

                    blocks = re.split(r"(Device is a [^\n]+|Enclosure information)", text)
                    for i in range(1, len(blocks), 2):
                        blk = blocks[i + 1] if (i + 1) < len(blocks) else ""
                        enc_m = re.search(r"Enclosure\s*#\s*:\s*(\d+)", blk)
                        model_m = re.search(r"Model Number\s*:\s*(.*)", blk)

                        if enc_m:
                            enclosures.add(f"Enc {enc_m.group(1).strip()}")

                        if model_m:
                            m_str = model_m.group(1).strip()
                            if ChassisLocator.is_expander_device(m_str):
                                exp_label = f"Enc {enc_m.group(1) if enc_m else '?'}: {m_str} Expander"
                                if exp_label not in expanders:
                                    expanders.append(exp_label)
                            else:
                                drive_count += 1

                    is_active = (drive_count > 0)
                    hba_name = f"LSI {ctrl_type} [Index {idx}]"

                    controllers.append(
                        StorageControllerInfo(
                            name=hba_name,
                            controller_type="LSI Serial Attached SCSI (SAS)",
                            firmware_version=fw_ver,
                            bios_version=bios_ver,
                            pcie_slot=pcie_addr,
                            driver_tool=tool_name,
                            is_active=is_active,
                            drive_count=drive_count,
                            enclosures=sorted(enclosures),
                            expanders=expanders,
                        )
                    )
                except Exception as e:
                    logger.debug(f"Error querying {tool_name} index {idx}: {e}")

        # -------------------------------------------------------------
        # 2. Motherboard SATA/AHCI & NVMe Controllers via lspci
        # -------------------------------------------------------------
        try:
            proc = await asyncio.create_subprocess_exec(
                "lspci", "-vmm",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            blocks = stdout.decode("utf-8", errors="replace").split("\n\n")

            for blk in blocks:
                lines = blk.strip().splitlines()
                pci_entry: Dict[str, str] = {}
                for l in lines:
                    if ":" in l:
                        k, v = l.split(":", 1)
                        pci_entry[k.strip().lower()] = v.strip()

                cls_str = pci_entry.get("class", "").lower()
                slot = pci_entry.get("slot", "").lower()
                dev_name = pci_entry.get("device", "")
                vendor_name = pci_entry.get("vendor", "")

                is_storage = any(x in cls_str for x in ("sata", "ahci", "non-volatile", "nvme", "storage", "scsi", "raid"))
                if not is_storage:
                    continue

                if any(s in slot for s in discovered_pci_slots):
                    continue

                if "nvme" in cls_str or "non-volatile" in cls_str:
                    c_type = "PCIe NVMe Host Controller"
                elif "sata" in cls_str or "ahci" in cls_str:
                    c_type = "SATA / AHCI Host Controller"
                elif "raid" in cls_str:
                    c_type = "Hardware RAID Controller"
                else:
                    c_type = "Storage Controller"

                d_count = pcie_drive_counts.get(slot, 0)
                is_active = (d_count > 0)

                controllers.append(
                    StorageControllerInfo(
                        name=f"{vendor_name} {dev_name}".strip(),
                        controller_type=c_type,
                        pcie_slot=slot,
                        driver_tool="kernel_pci",
                        is_active=is_active,
                        drive_count=d_count,
                    )
                )

        except Exception as e:
            logger.debug(f"Error parsing lspci for controllers: {e}")

        return controllers

    @classmethod
    async def generate_truenas_backup(
        cls,
        include_secret: bool = True,
    ) -> Tuple[bool, str, Optional[str], Optional[bytes]]:
        nsenter_bin = shutil.which("nsenter")
        if not nsenter_bin:
            return False, "nsenter utility not found in container.", None, None

        try:
            hostname_proc = await asyncio.create_subprocess_exec(
                nsenter_bin, "-t", "1", "-u", "hostname",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            host_stdout, host_stderr = await hostname_proc.communicate()
            if hostname_proc.returncode != 0:
                error = host_stderr.decode("utf-8", errors="replace").strip()
                return False, f"Could not determine TrueNAS host hostname: {error}", None, None

            hostname = re.sub(
                r"[^A-Za-z0-9._-]+", "-", host_stdout.decode("utf-8", errors="replace").strip()
            ).strip("-._")
            if not hostname:
                return False, "Could not determine a usable TrueNAS host hostname.", None, None
            ts = datetime.now().strftime("%Y-%m-%d_%H%M%S")
            target_filename = f"truenas_config_{hostname}_{ts}.tar.gz"

            check_proc = await asyncio.create_subprocess_exec(
                nsenter_bin, "-t", "1", "-m", "test", "-f", "/data/freenas-v1.db"
            )
            await check_proc.wait()
            if check_proc.returncode != 0:
                return False, "TrueNAS database (/data/freenas-v1.db) was not found on host.", None, None

            files_to_pack = ["freenas-v1.db"]
            if include_secret:
                s_check = await asyncio.create_subprocess_exec(
                    nsenter_bin, "-t", "1", "-m", "test", "-f", "/data/pwenc_secret"
                )
                await s_check.wait()
                if s_check.returncode != 0:
                    return False, "Requested encryption seed (/data/pwenc_secret) was not found on host.", None, None
                files_to_pack.append("pwenc_secret")

            cmd = [nsenter_bin, "-t", "1", "-m", "tar", "-czf", "-", "-C", "/data"] + files_to_pack
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()

            if proc.returncode != 0 or not stdout:
                return False, f"Archive creation failed: {stderr.decode('utf-8', errors='replace')}", None, None

            size_mb = round(len(stdout) / (1024 * 1024), 2)
            msg = f"Archive prepared: {target_filename} ({size_mb} MB, {len(files_to_pack)} files)"
            logger.info(msg)
            return True, msg, target_filename, stdout

        except OSError as e:
            logger.error(f"Error generating TrueNAS backup: {e}")
            return False, f"Error during backup creation: {e}", None, None

    @classmethod
    async def build_forum_markdown_summary(cls, config_mgr, hal, chassis_engine) -> str:
        hostname = config_mgr.config.system.host_display_name or socket.gethostname()
        release, codename = cls.get_truenas_release()
        kernel = cls.get_kernel_info()
        cpu_model, cpu_cores = cls.get_cpu_info()
        mem = cls.get_memory_info()
        arc = cls.get_zfs_arc_stats()
        zfs_parity = await cls.get_zfs_parity_info()
        tools = await cls.get_tool_versions()
        ctrls = await cls.get_all_storage_controllers()

        disks = await hal.get_disks()
        pools = await hal.get_zpools()

        pool_strs = [f"{p.name} ({p.health}, {p.used_human}/{p.size_human})" for p in pools]
        pool_line = ", ".join(pool_strs) if pool_strs else "None"

        ctrl_summaries = []
        for c in ctrls:
            stat = f"Active ({c.drive_count} Disks)" if c.is_active else "Standby / Idle"
            ctrl_summaries.append(f"{c.name} [{stat}]")
        ctrl_line = "; ".join(ctrl_summaries) if ctrl_summaries else "AHCI / Onboard SATA"

        exp_list = []
        for c in ctrls:
            exp_list.extend(c.expanders)
        exp_line = ", ".join(exp_list) if exp_list else "Direct Backplane / Caddy Wiring"

        chassis_name = chassis_engine.config.name or "Storage System"
        rack = f" [{chassis_engine.config.rack_location}]" if chassis_engine.config.rack_location else ""
        arc_summary = f"{arc['size']} (Hit Ratio: {arc['hit_ratio']})" if arc["available"] else "N/A"
        web_url = f"http://{cls.get_host_lan_ip()}:{cls.get_host_port()}"

        lines = [
            "### MultiReport Studio — Storage System Specifications",
            f"- **Host System**: `{hostname}` — {release} ({codename})",
            f"- **Web GUI URL**: `{web_url}`",
            f"- **Kernel**: `Linux {kernel}` ({platform.machine()})",
            f"- **Processor**: {cpu_model} ({cpu_cores} Cores)",
            f"- **System Memory**: {mem['total']} (Used: {mem['used']}, Free: {mem['free']})",
            f"- **OpenZFS ARC**: {arc_summary}",
            f"- **OpenZFS Engine**: Userspace `{zfs_parity['userspace']}` | Kernel Module `{zfs_parity['kernel']}` ({zfs_parity['status_text']})",
            f"- **Diagnostics Suite**: `smartmontools {tools.get('smartmontools', '7.5')}`, `nvme-cli {tools.get('nvme_cli', 'Installed')}`",
            f"- **Storage Controllers**: {ctrl_line}",
            f"- **Backplane Expanders**: {exp_line}",
            f"- **Active Pools**: {pool_line}",
            f"- **Physical Disks**: {len(disks)} Drives Monitored",
            f"- **Chassis Layout**: {chassis_name}{rack}",
            f"- **Reporting Engine**: MultiReport Studio Native Engine (Python {platform.python_version()})",
        ]

        return "\n".join(lines)
