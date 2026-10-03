import os
import shutil
import asyncio
import logging
from typing import List, Dict, Any, Tuple, Optional
from src.hal.base import DiskTelemetry, PoolTelemetry

logger = logging.getLogger("multireport.test_runner")


class DeviceSafetyChecker:
    @staticmethod
    async def analyze_device(disk: DiskTelemetry) -> Tuple[bool, str, str]:
        """
        Analyzes a disk to determine whether it is safe for testing.
        Returns: (is_safe_for_destructive: bool, status_badge: str, status_color: str)
        """
        dev_name = disk.name  # e.g. sda, nvme0n1

        # 1. Check if device hosts the OS / boot partition
        try:
            proc = await asyncio.create_subprocess_exec(
                "lsblk", "-n", "-o", "MOUNTPOINT", f"/dev/{dev_name}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            mounts = stdout.decode("utf-8").split()
            if any(m in ("/", "/boot", "/boot/efi") or "boot-pool" in m for m in mounts):
                return False, "LOCKED: OS / BOOT DRIVE", "negative"
        except Exception as e:
            logger.error(f"Error checking boot status for {dev_name}: {e}")

        # 2. Check if device is part of an active ZFS pool
        zpool_bin = shutil.which("zpool")
        if zpool_bin:
            try:
                proc = await asyncio.create_subprocess_exec(
                    zpool_bin, "status", "-v",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, _ = await proc.communicate()
                status_text = stdout.decode("utf-8")
                # Look for device name or serial in pool vdev status
                if dev_name in status_text or (disk.serial and disk.serial in status_text):
                    return False, "PROTECTED: ACTIVE ZFS POOL MEMBER", "warning"
            except Exception as e:
                logger.error(f"Error checking zpool status for {dev_name}: {e}")

        return True, "UNASSIGNED: AVAILABLE FOR BURN-IN", "positive"


class CommandBuilder:
    @staticmethod
    def build_lba_slam_cmd(device_path: str, start_lba: int, count: int, loops: int) -> List[str]:
        """Builds a script to slam suspect LBAs repeatedly using direct unbuffered IO."""
        bash_script = f"""
        echo "[*] Initiating Focused LBA Slamming on {device_path}"
        echo "[*] Target LBA: {start_lba} | Count: {count} blocks (512-byte) | Iterations: {loops}"
        echo "============================================================"
        for i in $(seq 1 {loops}); do
            echo -n "[Iteration $i/{loops}] Reading LBA {start_lba}... "
            dd if={device_path} of=/dev/null bs=512 skip={start_lba} count={count} iflag=direct status=none
            if [ $? -eq 0 ]; then
                echo "SUCCESS (Read OK)"
            else
                echo "FAILED / ECC ERROR (Controller flagged sector)"
            fi
        done
        echo "============================================================"
        echo "[✓] LBA Slamming complete. Querying updated pending sector count..."
        smartctl -A {device_path} | grep -E "Current_Pending_Sector|Reallocated_Sector_Ct" || true
        """
        return ["bash", "-c", bash_script]

    @staticmethod
    def build_badblocks_cmd(device_path: str, destructive: bool, passes: int = 1) -> List[str]:
        """Builds non-destructive read/write/verify or destructive multi-pass burn-in commands."""
        if destructive:
            # -w = destructive write sweep, -s = show progress, -v = verbose, -p = number of passes
            return ["badblocks", "-wsv", "-b", "4096", "-c", "8192", "-p", str(passes), device_path]
        # -s = show progress, -v = verbose (read-only surface sweep)
        return ["badblocks", "-sv", "-b", "4096", "-c", "8192", device_path]

    @staticmethod
    def build_smartctl_test_cmd(device_path: str, test_type: str) -> List[str]:
        """Builds immediate short or long SMART tests."""
        if test_type == "abort":
            return ["smartctl", "-X", device_path]
        return ["smartctl", "-t", test_type, device_path]
