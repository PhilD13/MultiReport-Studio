"""
src/process/test_runner.py
Hardware diagnostics command builders, multi-tier safety checks,
strict failing LBA cluster range extraction across SMART and kernel dmesg logs,
4K-aligned targeted zero-write sector remapping with cluster boundary clamps,
32-bit counter overflow protection for 16TB+ drives,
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
from typing import List, Dict, Any, Tuple, Optional, Set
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
            h_dir = sys_block / "holders"
            if h_dir.exists():
                holders.extend([h.name for h in h_dir.iterdir()])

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
    def extract_failing_lba_range(device_path: str) -> Tuple[Optional[int], int, List[int]]:
        """
        Scans kernel dmesg and SMART logs for authentic failing sectors.
        Isolates tight defect clusters and clamps maximum span to prevent multi-gigabyte overruns.
        Returns: (start_lba, count, all_failing_lbas)
        """
        dev_clean = device_path.replace("/dev/", "").strip()
        all_lbas: Set[int] = set()

        # 1. Check kernel dmesg ring buffer for live SCSI medium read errors
        try:
            proc_dmesg = subprocess.run(["dmesg", "-T"], capture_output=True, text=True, timeout=5)
            if proc_dmesg.returncode == 0 and proc_dmesg.stdout:
                matches_dmesg = re.findall(
                    rf'(?:medium error|I/O error|Sense Key).*dev\s+{dev_clean},\s+sector\s+(\d+)',
                    proc_dmesg.stdout,
                    re.IGNORECASE
                )
                for s_str in matches_dmesg:
                    v = int(s_str)
                    if v > 0:
                        all_lbas.add(v)

                matches_dmesg2 = re.findall(
                    rf'\[{dev_clean}\].*sector\s+(\d+)',
                    proc_dmesg.stdout,
                    re.IGNORECASE
                )
                for s_str in matches_dmesg2:
                    v = int(s_str)
                    if v > 0:
                        all_lbas.add(v)
        except Exception as e:
            logger.debug(f"Error checking dmesg for {dev_clean}: {e}")

        # 2. Check smartctl self-test log (strict column matching: LBA is the final token)
        try:
            proc_self = subprocess.run(["smartctl", "-l", "selftest", device_path], capture_output=True, text=True, timeout=6)
            if proc_self.returncode == 0 and proc_self.stdout:
                for line in proc_self.stdout.splitlines():
                    l_lower = line.lower()
                    if "failure" in l_lower or "failed" in l_lower:
                        tokens = line.strip().split()
                        if tokens and tokens[-1].isdigit():
                            v = int(tokens[-1])
                            if v > 0:
                                all_lbas.add(v)
        except Exception as e:
            logger.debug(f"Error checking smartctl selftest on {device_path}: {e}")

        # 3. Check smartctl error and extended error logs (explicit LBA key-value lines only)
        for cmd_args in [["smartctl", "-l", "xerror", device_path], ["smartctl", "-l", "error", device_path]]:
            try:
                proc = subprocess.run(cmd_args, capture_output=True, text=True, timeout=6)
                out = proc.stdout or ""
                matches_smart = re.findall(
                    r'(?:LBA of first error|at LBA)\s*[:=]\s*(?:0x[0-9a-fA-F]+\s*=\s*)?(\d+)',
                    out,
                    re.IGNORECASE
                )
                for val_str in matches_smart:
                    v = int(val_str)
                    if v > 0:
                        all_lbas.add(v)
            except Exception as e:
                logger.debug(f"Error checking {' '.join(cmd_args)} on {device_path}: {e}")

        if not all_lbas:
            return None, 64, []

        sorted_lbas = sorted(all_lbas)
        min_lba = sorted_lbas[0]
        max_lba = sorted_lbas[-1]
        span = max_lba - min_lba

        MAX_SAFE_CLUSTER_SPAN = 150000  # ~76 MB safety clamp

        if span <= MAX_SAFE_CLUSTER_SPAN:
            start_lba = max(0, min_lba - 128)
            count = (max_lba - start_lba) + 256
            cluster_lbas = sorted_lbas
        else:
            target_lba = sorted_lbas[-1]
            cluster_lbas = [l for l in sorted_lbas if abs(l - target_lba) <= 65536]
            c_min = min(cluster_lbas)
            c_max = max(cluster_lbas)
            start_lba = max(0, c_min - 128)
            count = (c_max - start_lba) + 256

        logger.info(f"Targeting {len(cluster_lbas)} failing sector(s) for {dev_clean}: bounds {start_lba}..{start_lba + count} ({count} blocks)")
        return start_lba, count, cluster_lbas

    @staticmethod
    def extract_failing_lba(device_path: str) -> Optional[int]:
        """Backward-compatible helper returning the primary failing sector."""
        start_lba, _, all_lbas = CommandBuilder.extract_failing_lba_range(device_path)
        return all_lbas[-1] if all_lbas else start_lba

    @staticmethod
    def build_lba_slam_cmd(device_path: str, start_lba: int, count: int = 64, loops: int = 10) -> List[str]:
        """Builds a script to repeatedly slam suspect LBAs using direct unbuffered read I/O."""
        mb_size = round(count * 512 / (1024 * 1024), 2)
        bash_script = f"""
        echo "[*] Initiating Focused LBA Read Slamming on {device_path}"
        echo "[*] Target Range: LBA {start_lba} to {start_lba + count} ({count} blocks • {mb_size} MB) | Iterations: {loops}"
        echo "============================================================"
        for i in $(seq 1 {loops}); do
            echo -n "[Pass $i/{loops}] Direct read at LBA {start_lba} (count {count})... "
            dd if={device_path} of=/dev/null bs=512 skip={start_lba} count={count} iflag=direct status=none
            if [ $? -eq 0 ]; then
                echo "SUCCESS (Read OK)"
            else
                echo "UNCORRECTABLE ECC ERROR (Firmware prompted for remap)"
            fi
        done
        echo "============================================================"
        echo "[*] Read slam complete. Querying S.M.A.R.T. pending/reallocated counters..."
        smartctl -A {device_path} | grep -E "Current_Pending_Sector|Reallocated_Sector_Ct" || true
        """
        return ["bash", "-c", bash_script]

    @staticmethod
    def build_lba_repair_cmd(device_path: str, start_lba: int, count: int = 128) -> List[str]:
        """
        Builds a 4K-aligned direct unbuffered zero-write command to force hard drive microcode
        to reallocate failing weak sectors to spare reserve tracks without Read-Modify-Write read stalls.
        """
        # Calculate 4K (4096-byte) physical sector boundaries
        start_4k = (start_lba // 8) * 8
        seek_4k = start_4k // 8
        end_lba = start_lba + count
        end_4k = ((end_lba + 7) // 8) * 8
        count_4k = max(1, (end_4k - start_4k) // 8)
        total_sectors = count_4k * 8
        mb_size = round(count_4k * 4096 / (1024 * 1024), 2)

        bash_script = f"""
        echo "[*] Initiating 4K-Aligned Targeted LBA Sector Repair on {device_path}"
        echo "[*] Requested LBA Range: {start_lba} to {end_lba} ({count} sectors)"
        echo "[*] 4K Physical Alignment: seek={seek_4k} (LBA {start_4k}) | count={count_4k} blocks (4096B) • {mb_size} MB ({total_sectors} sectors)"
        echo "[*] Action: Writing direct unbuffered 4K zeroes to bypass Read-Modify-Write stalls..."
        echo "============================================================"
        dd if=/dev/zero of={device_path} bs=4096 seek={seek_4k} count={count_4k} oflag=direct status=progress
        if [ $? -eq 0 ]; then
            echo ""
            echo "[✓] 4K zero-write completed successfully. Firmware has tested and remapped the physical sectors."
        else
            echo ""
            echo "[!] Zero-write failed. Sectors may be permanently unwriteable or controller timed out."
        fi
        echo "============================================================"
        echo "[*] Verifying reallocated and pending sector counts via S.M.A.R.T..."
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
