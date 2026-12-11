"""
src/process/test_runner.py
Hardware diagnostics command builders, multi-tier safety checks,
automated non-zero failing LBA extraction, 32-bit counter overflow protection for 16TB+ drives,
and stdbuf line-buffering for real-time badblocks progress streaming.
Locks active ONLINE ZFS pool members while safely permitting in-chassis triage for OFFLINE members.
Audits partition-level mounts, LVM/LUKS/RAID holders, and swap across generic Linux systems.
Applies -f flag for repurposed disks and validates 5-character serial number suffixes.
"""

import os
import re
import shutil
import asyncio
import subprocess
import logging
from pathlib import Path
from typing import List, Dict, Any, Tuple, Optional
from dataclasses import dataclass

from src.hal.base import DiskTelemetry

logger = logging.getLogger("multireport.test_runner")


@dataclass
class DeviceSafetyAssessment:
    """Detailed capability assessment for diagnostic operations on a block device."""
    is_safe_read_only: bool = True
    is_safe_non_destructive_rw: bool = False
    is_safe_destructive: bool = False
    is_zfs_online: bool = False
    is_zfs_offline: bool = False
    is_mounted: bool = False
    is_swap: bool = False
    is_flash: bool = False
    status_badge: str = ""
    status_color: str = "slate"
    pool_name: str = ""


class DeviceSafetyChecker:
    """Multi-tier hardware safety auditor preventing destructive operations on active data."""

    @classmethod
    async def assess_device(cls, disk: DiskTelemetry) -> DeviceSafetyAssessment:
        """
        Performs comprehensive safety audit checking host mounts, child partition holders,
        swap partitions, and ZFS states across generic Linux and TrueNAS hosts.
        """
        dev_name = disk.name.replace("/dev/", "").strip()
        dev_path = f"/dev/{dev_name}"
        assessment = DeviceSafetyAssessment()

        is_flash = disk.drive_type in ("SSD", "NVME") or "DOM" in disk.model.upper()
        assessment.is_flash = is_flash

        # 1. RAM Disk Guard
        if disk.drive_type == "RAM":
            assessment.is_safe_read_only = False
            assessment.status_badge = "RAM DISK: KERNEL VIRTUAL MEMORY (LOCKED)"
            assessment.status_color = "warning"
            return assessment

        # 2. Hypervisor Virtual Disk Guard
        if disk.drive_type == "VIRTUAL":
            assessment.is_safe_read_only = True
            assessment.status_badge = "VIRTUAL DISK: HYPERVISOR STORAGE (SMART LOCKED)"
            assessment.status_color = "warning"
            return assessment

        # 3. Comprehensive Host & Container Mount Audit (Checking disk and all partitions)
        mounts: List[str] = []
        for proc_path in (Path("/proc/1/mounts"), Path("/proc/mounts")):
            if proc_path.exists():
                try:
                    for line in proc_path.read_text(encoding="utf-8", errors="replace").splitlines():
                        parts = line.split()
                        if len(parts) >= 2:
                            dev_spec, mnt_point = parts[0], parts[1]
                            # Match whole disk (/dev/sdb) or child partitions (/dev/sdb1, /dev/nvme0n1p2)
                            if dev_spec == dev_path or dev_name in dev_spec:
                                mounts.append(mnt_point)
                    if mounts:
                        break
                except Exception:
                    pass

        # Fallback query via lsblk
        if not mounts:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "lsblk", "-b", "-n", "-o", "MOUNTPOINT", dev_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, _ = await proc.communicate()
                mounts = [m for m in stdout.decode("utf-8", errors="replace").split() if m and m != "-"]
            except Exception:
                pass

        if getattr(disk, "is_mounted", False) and getattr(disk, "mount_point", "") and disk.mount_point not in mounts:
            mounts.append(disk.mount_point)

        # Immediate lock if OS root, boot, or EFI is mounted on this drive
        if any(m in ("/", "/boot", "/boot/efi") or "boot-pool" in m for m in mounts):
            assessment.is_safe_read_only = False
            assessment.is_safe_non_destructive_rw = False
            assessment.is_safe_destructive = False
            assessment.is_mounted = True
            assessment.status_badge = "LOCKED: OS / BOOT STORAGE"
            assessment.status_color = "negative"
            return assessment

        if mounts:
            assessment.is_safe_read_only = True
            assessment.is_safe_non_destructive_rw = False
            assessment.is_safe_destructive = False
            assessment.is_mounted = True
            assessment.status_badge = f"LOCKED: ACTIVE FILESYSTEM MOUNTED ({mounts[0]})"
            assessment.status_color = "negative"
            return assessment

        # 4. Check Linux Swap (/proc/swaps)
        swaps_file = Path("/proc/swaps")
        if swaps_file.exists():
            try:
                for line in swaps_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    if dev_name in line:
                        assessment.is_safe_read_only = False
                        assessment.is_safe_non_destructive_rw = False
                        assessment.is_safe_destructive = False
                        assessment.is_swap = True
                        assessment.status_badge = "LOCKED: ACTIVE LINUX SWAP PARTITION"
                        assessment.status_color = "negative"
                        return assessment
            except Exception:
                pass

        # 5. Check Kernel Device Holders across disk AND child partitions (LVM, LUKS, mdadm)
        holders: List[str] = []
        sys_block = Path(f"/sys/block/{dev_name}")
        if sys_block.exists():
            # Check top-level holders
            h_dir = sys_block / "holders"
            if h_dir.exists():
                holders.extend([h.name for h in h_dir.iterdir()])

            # Check all child partition holders (e.g. nvme0n1p3/holders/dm-0)
            for part_dir in sys_block.glob(f"{dev_name}*"):
                if part_dir.is_dir() and (part_dir / "holders").exists():
                    holders.extend([h.name for h in (part_dir / "holders").iterdir()])

        if holders:
            assessment.is_safe_read_only = True
            assessment.is_safe_non_destructive_rw = False
            assessment.is_safe_destructive = False
            assessment.status_badge = f"LOCKED: IN USE BY RAID/LVM/LUKS ({', '.join(set(holders))})"
            assessment.status_color = "negative"
            return assessment

        # 6. Deep OpenZFS Pool State Inspection (ONLINE vs OFFLINE)
        zpool_bin = shutil.which("zpool")
        if zpool_bin:
            try:
                proc = await asyncio.create_subprocess_exec(
                    zpool_bin, "status", "-p",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, _ = await proc.communicate()
                status_text = stdout.decode("utf-8", errors="replace")

                current_pool = ""
                for line in status_text.splitlines():
                    stripped = line.strip()
                    if stripped.startswith("pool:"):
                        current_pool = stripped.split(":", 1)[1].strip()
                    elif current_pool and (dev_name in stripped or (disk.serial and disk.serial in stripped)):
                        assessment.pool_name = current_pool
                        tokens = stripped.split()
                        if len(tokens) >= 2:
                            state_col = tokens[1].upper()
                            if state_col in ("ONLINE", "DEGRADED", "RESILVERING"):
                                assessment.is_zfs_online = True
                                assessment.is_safe_read_only = True
                                assessment.is_safe_non_destructive_rw = False
                                assessment.is_safe_destructive = False
                                assessment.status_badge = f"PROTECTED: ACTIVE POOL ({current_pool}) — RUN SCRUB INSTEAD"
                                assessment.status_color = "negative"
                                return assessment
                            elif state_col == "OFFLINE":
                                assessment.is_zfs_offline = True
                                assessment.is_safe_read_only = True
                                # OFFLINE disks can run triage if not solid-state
                                assessment.is_safe_non_destructive_rw = not is_flash
                                assessment.is_safe_destructive = not is_flash
                                badge_tail = "READY FOR IN-CHASSIS TRIAGE" if not is_flash else "USE NVME/SMART ROUTINES"
                                assessment.status_badge = f"OFFLINE MEMBER ({current_pool}): {badge_tail}"
                                assessment.status_color = "warning"
                                return assessment
            except Exception as e:
                logger.debug(f"Error checking zpool state for {dev_name}: {e}")

        # 7. Flash Media Rule: SSDs and NVMe must not run badblocks
        if is_flash:
            assessment.is_safe_read_only = True
            assessment.is_safe_non_destructive_rw = False
            assessment.is_safe_destructive = False
            assessment.status_badge = "SOLID STATE STORAGE: BADBLOCKS LOCKED (USE NVME/SMART TEST)"
            assessment.status_color = "warning"
            return assessment

        # 8. Unassigned Spinning Disk: Available for Full Testing
        assessment.is_safe_read_only = True
        assessment.is_safe_non_destructive_rw = True
        assessment.is_safe_destructive = True
        assessment.status_badge = "UNASSIGNED: AVAILABLE FOR BURN-IN & TRIAGE"
        assessment.status_color = "positive"
        return assessment

    @classmethod
    async def analyze_device(cls, disk: DiskTelemetry) -> Tuple[bool, str, str]:
        """Backward-compatible helper returning (is_safe_for_destructive, badge, color)."""
        ass = await cls.assess_device(disk)
        return ass.is_safe_destructive, ass.status_badge, ass.status_color


class CommandBuilder:
    """Constructs capacity-aware, tiered diagnostic commands with -f flag and serial verification."""

    @staticmethod
    def verify_serial_suffix(full_serial: str, user_input: str) -> bool:
        """
        Validates that the user's 5-character confirmation code matches
        the ending 5 characters of the drive's serial number.
        Eliminates /dev/sdX enumeration drift hazards.
        """
        clean_sn = re.sub(r'^[^\w]+', '', str(full_serial or "").strip()).upper()
        clean_input = str(user_input or "").strip().upper()
        if len(clean_input) == 5 and clean_sn.endswith(clean_input):
            return True
        return False

    @staticmethod
    def extract_failing_lba(device_path: str) -> Optional[int]:
        """
        Parses smartctl selftest and error logs to extract the exact
        failing Logical Block Address (LBA). Strictly ignores LBA 0.
        """
        for cmd_args in [
            ["smartctl", "-l", "selftest", device_path],
            ["smartctl", "-l", "xerror", device_path],
            ["smartctl", "-l", "error", device_path],
        ]:
            try:
                proc = subprocess.run(cmd_args, capture_output=True, text=True, timeout=6)
                out = proc.stdout or ""

                for line in out.splitlines():
                    if "failure" in line.lower() or "failed" in line.lower():
                        m_self = re.search(r'(\d{6,15})', line)
                        if m_self and int(m_self.group(1)) > 0:
                            return int(m_self.group(1))

                matches = re.findall(
                    r'(?:LBA of first error|at LBA)\s*[:=]\s*(?:0x[0-9a-fA-F]+\s*=\s*)?(\d+)',
                    out,
                    re.IGNORECASE
                )
                for val_str in matches:
                    lba_val = int(val_str)
                    if lba_val > 0:
                        return lba_val
            except Exception as e:
                logger.debug(f"Error running {' '.join(cmd_args)} on {device_path}: {e}")

        return None

    @staticmethod
    def build_lba_slam_cmd(device_path: str, start_lba: int, count: int = 64, loops: int = 10) -> List[str]:
        """Builds a script to repeatedly slam suspect LBAs using direct unbuffered I/O."""
        bash_script = f"""
        echo "[*] Initiating Focused LBA Slamming on {device_path}"
        echo "[*] Target LBA: {start_lba} | Count: {count} blocks (512B) | Iterations: {loops}"
        echo "============================================================"
        for i in $(seq 1 {loops}); do
            echo -n "[Pass $i/{loops}] Direct read at LBA {start_lba}... "
            dd if={device_path} of=/dev/null bs=512 skip={start_lba} count={count} iflag=direct status=none
            if [ $? -eq 0 ]; then
                echo "SUCCESS (Read OK)"
            else
                echo "UNCORRECTABLE ECC ERROR (Firmware prompted for remap)"
            fi
        done
        echo "============================================================"
        echo "[*] Slam complete. Querying updated S.M.A.R.T. pending sector count..."
        smartctl -A {device_path} | grep -E "Current_Pending_Sector|Reallocated_Sector_Ct" || true
        """
        return ["bash", "-c", bash_script]

    @staticmethod
    def build_badblocks_cmd(
        device_path: str,
        size_bytes: int,
        mode: str = "read_only",      # "read_only", "non_destructive", "destructive"
        passes: int = 1,
        force: bool = True
    ) -> List[str]:
        """
        Constructs capacity-aware badblocks commands supporting all three operational tiers.
        Passes -f once safety gates are cleared to bypass legacy partition tables on repurposed disks.
        Uses 8192 byte blocks for drives >= 16TB to protect against 32-bit counter overflow.
        """
        sixteen_tb = 16 * (1024**4)
        two_tb = 2 * (1024**4)

        if size_bytes >= sixteen_tb:
            block_size = "8192"
            cache_blocks = "16384"
        elif size_bytes > two_tb:
            block_size = "4096"
            cache_blocks = "16384"
        else:
            block_size = "4096"
            cache_blocks = "8192"

        stdbuf_bin = shutil.which("stdbuf")
        cmd = [stdbuf_bin, "-oL", "-eL", "badblocks"] if stdbuf_bin else ["badblocks"]

        # Base arguments: show progress, verbose output, capacity-safe block size
        cmd.extend(["-sv", "-b", block_size, "-c", cache_blocks])

        # Operational Tiers
        if mode == "destructive":
            cmd.extend(["-w", "-p", str(passes)])
        elif mode == "non_destructive":
            cmd.extend(["-n"])

        # Force flag to ignore legacy partition tables on verified unmounted/offlined disks
        if force:
            cmd.append("-f")

        cmd.append(device_path)
        return cmd

    @staticmethod
    def build_smartctl_test_cmd(device_path: str, test_type: str) -> List[str]:
        """Builds immediate short, long, or abort SMART test commands."""
        if test_type == "abort":
            return ["smartctl", "-X", device_path]
        return ["smartctl", "-t", test_type, device_path]

    @staticmethod
    def build_nvme_test_cmd(device_path: str, test_type: str) -> List[str]:
        """Builds NVMe Device Self-Test commands via nvme-cli."""
        if test_type == "abort":
            return ["nvme", "device-self-test", device_path, "-s", "0xf"]
        elif test_type == "long":
            return ["nvme", "device-self-test", device_path, "-s", "2"]
        return ["nvme", "device-self-test", device_path, "-s", "1"]
