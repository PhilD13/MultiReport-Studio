"""
src/core/chassis/actuator.py
Decoupled Hardware Actuator for physical drive caddy identify/locate LEDs and activity strobes.
Bypasses kernel sysfs writes that QNAP and PMC-Sierra expanders ignore by sending direct
authoritative SCSI SEND DIAGNOSTIC (sg_ses) ioctls to /dev/sgX.
"""

import os
import shutil
import asyncio
import subprocess
import logging
from pathlib import Path
from typing import Tuple, Dict, Optional

logger = logging.getLogger("multireport.chassis.actuator")


class HardwareActuator:
    """Manages physical drive caddy identify/locate LED beacons and Pin 11 activity strobing."""

    _ACTIVE_STROBES: Dict[str, asyncio.Task] = {}

    @classmethod
    def blink_ses_slot(cls, sg_node: str, slot_num: int, state: bool) -> Tuple[bool, str]:
        """
        Executes an authoritative SCSI SEND DIAGNOSTIC command via sg_ses directly on /dev/sgX.
        Works across QNAP REXP-1220U-RP, Supermicro, Dell, and generic SAS expanders.
        """
        sg_bin = shutil.which("sg_ses")
        if not sg_bin:
            for cand in ["/usr/bin/sg_ses", "/usr/sbin/sg_ses", "/bin/sg_ses", "/sbin/sg_ses"]:
                if os.path.exists(cand) and os.access(cand, os.X_OK):
                    sg_bin = cand
                    break

        if not sg_bin:
            return False, "sg_ses tool not found in container (sg3-utils required)."

        if not sg_node or not os.path.exists(sg_node):
            return False, f"SCSI generic device '{sg_node}' not found on host."

        action_name = "ON" if state else "OFF"
        flag = "--set=ident" if state else "--clear=ident"
        cmd = [sg_bin, f"--dev-slot-num={slot_num}", flag, sg_node]

        if os.geteuid() != 0 and shutil.which("sudo"):
            cmd = ["sudo", "-n"] + cmd

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=6)
            if proc.returncode == 0:
                logger.info(f"Set sg_ses LED {action_name} for {sg_node} slot {slot_num}")
                return True, f"Caddy locate LED turned {action_name} for Slot {slot_num:02d} ({sg_node})"
            else:
                err_msg = proc.stderr.strip() or proc.stdout.strip()
                logger.warning(f"sg_ses command failed on {sg_node} slot {slot_num}: {err_msg}")
                return False, f"sg_ses error on {sg_node}: {err_msg}"
        except Exception as e:
            logger.error(f"Error executing sg_ses on {sg_node}: {e}")
            return False, f"Execution failed on {sg_node}: {e}"

    @classmethod
    def blink_sysfs_slot(cls, sysfs_locate_path: Path, state: bool) -> Tuple[bool, str]:
        """Controls identify LED via kernel sysfs locate attribute (for Dell PowerEdge or AHCI SGPIO)."""
        val_str = "1" if state else "0"
        action_name = "ON" if state else "OFF"

        if not sysfs_locate_path.exists():
            return False, f"Sysfs locate path does not exist: {sysfs_locate_path}"

        try:
            sysfs_locate_path.write_text(val_str)
            return True, f"Caddy LED turned {action_name} via sysfs"
        except (PermissionError, OSError) as e:
            if shutil.which("sudo"):
                proc = subprocess.run(
                    ["sudo", "-n", "tee", str(sysfs_locate_path)],
                    input=f"{val_str}\n",
                    text=True,
                    capture_output=True
                )
                if proc.returncode == 0:
                    return True, f"Caddy LED turned {action_name} via sudo sysfs"
            return False, f"Permission denied writing to {sysfs_locate_path}: {e}"

    @classmethod
    def pulse_pin11_heartbeat(cls, dev_name: str, state: bool, duration: int = 30) -> Tuple[bool, str]:
        """
        Executes a distinctive 'heartbeat' triple-pulse direct I/O read cadence across SATA Pin 11:
        3 rapid 120ms read bursts separated by 80ms pauses, followed by a 700ms dark pause.
        Unmistakable to human eyes compared to random background ZFS traffic.
        """
        dev_clean = dev_name.replace("/dev/", "").strip()
        dev_path = f"/dev/{dev_clean}"

        if not state:
            if dev_clean in cls._ACTIVE_STROBES:
                task = cls._ACTIVE_STROBES.pop(dev_clean)
                task.cancel()
            return True, f"Stopped activity pulse on {dev_path}"

        if dev_clean in cls._ACTIVE_STROBES:
            cls._ACTIVE_STROBES.pop(dev_clean).cancel()

        async def _heartbeat_worker():
            t_end = asyncio.get_event_loop().time() + duration
            try:
                while asyncio.get_event_loop().time() < t_end:
                    for _ in range(3):
                        proc = await asyncio.create_subprocess_exec(
                            "dd", f"if={dev_path}", "of=/dev/null", "bs=64k", "count=8", "iflag=direct", "status=none",
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
                        )
                        await proc.wait()
                        await asyncio.sleep(0.08)
                    await asyncio.sleep(0.7)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"Error during Pin 11 pulse on {dev_path}: {e}")
            finally:
                cls._ACTIVE_STROBES.pop(dev_clean, None)

        task = asyncio.create_task(_heartbeat_worker())
        cls._ACTIVE_STROBES[dev_clean] = task
        logger.info(f"Started Pin 11 heartbeat pulse on {dev_path} ({duration}s)")
        return True, f"Pulsing Pin 11 heartbeat on {dev_path} ({duration}s)"
