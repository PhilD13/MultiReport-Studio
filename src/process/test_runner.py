"""
src/process/test_runner.py
Hardware diagnostics command builders, multi-tier safety checks,
automated non-zero failing LBA extraction, 32-bit counter overflow protection for 16TB+ drives,
and stdbuf line-buffering for real-time badblocks progress streaming.
Locks RAM disks and hypervisor virtual disks from destructive or non-applicable S.M.A.R.T. tests.
"""

import os
import re
import shutil
import asyncio
import subprocess
import logging
from pathlib import Path
from typing import List, Dict, Any, Tuple, Optional

from src.hal.base import DiskTelemetry

logger = logging.getLogger("multireport.test_runner")


class DeviceSafetyChecker:
    """Multi-tier hardware safety auditor preventing destructive operations on active data."""

    @classmethod
    async def analyze_device(cls, disk: DiskTelemetry) -> Tuple[bool, str, str]:
        """
        Audits a block device to determine whether it is safe for testing.
        Returns: (is_safe_for_destructive: bool, status_badge: str, status_color: str)
        """
        dev_name = disk.name.replace("/dev/", "").strip()
        dev_path = f"/dev/{dev_name}"

        # 1. RAM Disk Guard: Kernel memory/swap must never run surface or SMART tests
        if disk.drive_type == "RAM":
            return False, "RAM DISK: KERNEL VIRTUAL MEMORY (LOCKED)", "warning"

        # 2. Hypervisor Virtual Disk Guard: Virtual disks (.qcow2, .vmdk) have no physical SMART
        if disk.drive_type == "VIRTUAL":
            return False, "VIRTUAL DISK: HYPERVISOR STORAGE (SMART LOCKED)", "warning"

        # 3. Flash Media Guard: SSDs and NVMe should never run destructive badblocks
        if disk.drive_type in ("SSD", "NVME") or "DOM" in disk.model.upper():
            return False, "FLASH STORAGE: BADBLOCKS LOCKED (USE NVME/SMART TEST)", "warning"

        # 4. Check active OS mountpoints
        try:
            proc = await asyncio.create_subprocess_exec(
                "lsblk", "-b", "-n", "-o", "MOUNTPOINT", dev_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            mounts = stdout.decode("utf-8", errors="replace").split()
            if any(m in ("/", "/boot", "/boot/efi") or "boot-pool" in m for m in mounts):
                return False, "LOCKED: OS / BOOT STORAGE", "negative"
            if any(m and m != "-" for m in mounts):
                return False, "LOCKED: ACTIVE FILESYSTEM MOUNTED", "negative"
        except Exception as e:
            logger.warning(f"Error checking mountpoints for {dev_name}: {e}")

        # 5. Check for active ZFS membership via lsblk FSTYPE
        try:
            proc = await asyncio.create_subprocess_exec(
                "lsblk", "-b", "-n", "-o", "FSTYPE", dev_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            fstypes = stdout.decode("utf-8", errors="replace").split()
            if any("zfs" in f.lower() for f in fstypes):
                pool_name = disk.pool or "ACTIVE POOL"
                return False, f"PROTECTED: ZFS POOL MEMBER ({pool_name})", "negative"
        except Exception as e:
            logger.warning(f"Error checking FSTYPE for {dev_name}: {e}")

        # 6. Authoritative TrueNAS SCALE ZFS Partition UUID resolution (/dev/disk/by-partuuid/)
        by_partuuid = Path("/dev/disk/by-partuuid")
        if by_partuuid.exists():
            disk_partuuids = set()
            for link in by_partuuid.iterdir():
                try:
                    target_name = link.resolve().name
                    base_dev = re.sub(r'p?\d+$', '', target_name)
                    if base_dev == dev_name:
                        disk_partuuids.add(link.name.lower())
                except Exception:
                    pass

            if disk_partuuids:
                zpool_bin = shutil.which("zpool")
                if zpool_bin:
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            zpool_bin, "status", "-p",
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE
                        )
                        stdout, _ = await proc.communicate()
                        status_text = stdout.decode("utf-8", errors="replace").lower()

                        for uuid_str in disk_partuuids:
                            if uuid_str in status_text:
                                pool_name = disk.pool or "ACTIVE POOL"
                                return False, f"PROTECTED: ACTIVE VDEV ({pool_name})", "negative"
                    except Exception as e:
                        logger.warning(f"Error querying zpool status for UUID matching: {e}")

        # 7. Check if assigned to an active pool via disk telemetry
        if disk.pool and disk.pool.lower() not in ("no pool", "unassigned", ""):
            return False, f"PROTECTED: ASSIGNED TO POOL ({disk.pool})", "negative"

        return True, "UNASSIGNED: AVAILABLE FOR BURN-IN", "positive"


class CommandBuilder:
    """Constructs optimized, capacity-aware diagnostic commands with counter-overflow protections."""

    @staticmethod
    def extract_failing_lba(device_path: str) -> Optional[int]:
        """
        Parses smartctl -l selftest, -l xerror, and -l error to extract the exact
        failing Logical Block Address (LBA) associated with pending sectors.
        Strictly ignores LBA 0 (which is an ATA register initialization/IDNF artifact).
        """
        for cmd_args in [
            ["smartctl", "-l", "selftest", device_path],
            ["smartctl", "-l", "xerror", device_path],
            ["smartctl", "-l", "error", device_path],
        ]:
            try:
                proc = subprocess.run(cmd_args, capture_output=True, text=True, timeout=6)
                out = proc.stdout or ""

                # 1. First check selftest log table for failure LBA (e.g. read failure ... 842918400)
                for line in out.splitlines():
                    if "failure" in line.lower() or "failed" in line.lower():
                        m_self = re.search(r'(\d{6,15})', line)
                        if m_self and int(m_self.group(1)) > 0:
                            return int(m_self.group(1))

                # 2. Search for non-zero LBA in error logs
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
        destructive: bool,
        passes: int = 1
    ) -> List[str]:
        """
        Constructs capacity-aware badblocks commands.
        Forces line-buffering with stdbuf so carriage-return (\r) progress updates stream immediately.
        Uses -b 8192 for drives >= 16TB to prevent 32-bit integer block counter overflow,
        and -b 4096 for drives > 2TB.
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

        cmd.extend(["-sv", "-b", block_size, "-c", cache_blocks])
        if destructive:
            cmd.extend(["-w", "-p", str(passes)])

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
