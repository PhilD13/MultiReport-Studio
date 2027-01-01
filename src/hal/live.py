"""
src/hal/live.py
Hardware Abstraction Layer implementation querying live Linux block devices,
smartctl (SATA, SAS/SCSI, NVMe), and OpenZFS pool status.
Uses SmartJsonDecoder to decode S.M.A.R.T. telemetry with vendor quirk normalization,
provides on-demand raw SMART JSON/Text exports without requiring SSH access,
evaluates partition structures to target primary data partitions (ignoring EFI/MSR/Recovery),
reads host mount tables directly via /proc/1/mounts across Docker namespaces,
and handles RAM disks (zram) and hypervisor virtual disks (KVM/QEMU, VMware, VirtualBox, Hyper-V).
"""

import json
import logging
import asyncio
import shutil
import os
import re
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry, VdevNode
from src.hal.smart_decoder import SmartJsonDecoder, normalize_serial
from src.hal.array_layout import parse_mdstat, parse_zpool_layout

logger = logging.getLogger("multireport.hal.live")

def _parse_zpool_scan_status(output: str) -> Dict[str, Dict[str, Any]]:
    states: Dict[str, Dict[str, Any]] = {}
    current_pool = ""
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("pool:"):
            current_pool = stripped.split(":", 1)[1].strip()
            states[current_pool] = {"is_scan_active": False, "scan_type": "NONE"}
        elif current_pool and stripped.startswith("scan:"):
            lowered = stripped.lower()
            # A paused scrub will resume, so it still counts as active.
            if "in progress" in lowered or "paused since" in lowered:
                states[current_pool]["scan_paused"] = "paused since" in lowered
                states[current_pool]["is_scan_active"] = True
                states[current_pool]["scan_type"] = (
                    "RESILVER" if "resilver" in lowered else "SCRUB"
                )
            elif "scrub repaired" in lowered:
                duration_match = re.search(
                    r"\bin\s+(.+?)\s+with\s+\d+\s+errors?\b",
                    stripped,
                    re.IGNORECASE,
                )
                if duration_match:
                    states[current_pool]["last_scrub_duration"] = duration_match.group(1).strip()
                date_match = re.search(r"\bon\s+(.+)$", stripped)
                if date_match:
                    try:
                        completed = datetime.strptime(
                            date_match.group(1).strip(),
                            "%a %b %d %H:%M:%S %Y",
                        )
                        states[current_pool]["last_scrub_timestamp"] = completed.timestamp()
                    except ValueError:
                        logger.debug("Could not parse last scrub date for pool %s", current_pool)
    return states


def _read_scsi_vpd_page80(dev_name: str) -> Optional[str]:
    """Reads ASCII Unit Serial Number directly from kernel SCSI VPD Page 0x80, filtering non-printable bytes."""
    candidates = [
        Path(f"/sys/block/{dev_name}/device/vpd_pg80"),
        Path(f"/sys/class/block/{dev_name}/device/vpd_pg80"),
    ]
    for p in candidates:
        if p.exists():
            try:
                raw = p.read_bytes()
                if len(raw) >= 4 and raw[1] == 0x80:
                    length = int.from_bytes(raw[2:4], "big")
                    ascii_bytes = bytes([b for b in raw[4:4 + length] if 32 <= b <= 126])
                    sn = ascii_bytes.decode("ascii", errors="ignore").strip()
                    if sn:
                        return normalize_serial(sn)
            except Exception:
                pass
    return None


def _is_virtual_disk(model: str, vendor: str, name: str) -> Tuple[bool, str]:
    """Detects hypervisor-created virtual disks and determines virtual transport."""
    text = f"{model} {vendor} {name}".upper()

    if "VBOX" in text:
        return True, "VBOX"
    if "VMWARE" in text or "VMW" in text:
        return True, "PVSCSI"
    if "QEMU" in text or "VIRTIO" in text or name.startswith("vd"):
        return True, "VIRTIO"
    if "MSFT" in text or "MICROSOFT" in text or "VIRTUAL DISK" in text:
        return True, "HYPER-V"
    if "PARALLELS" in text:
        return True, "PARALLELS"

    # Check DMI system vendor for VM signatures
    for dmi_path in (Path("/sys/class/dmi/id/sys_vendor"), Path("/sys/class/dmi/id/product_name")):
        if dmi_path.exists():
            try:
                val = dmi_path.read_text(encoding="utf-8", errors="replace").upper()
                if any(k in val for k in ("QEMU", "KVM", "VMWARE", "VIRTUALBOX", "MICROSOFT CORPORATION")):
                    if any(k in text for k in ("HARDDISK", "DISK", "DRIVE", "VIRT")):
                        return True, "VIRTUAL"
            except Exception:
                pass

    return False, ""


def _read_host_mount_table() -> Dict[str, Tuple[str, str]]:
    """
    Reads the host mount table directly from /proc/1/mounts (enabled by pid: host in Docker).
    Falls back to /proc/mounts if /proc/1/mounts is inaccessible.
    Returns mapping: { device_kname_or_path: (mountpoint, fstype) }
    e.g. { "nvme1n1p3": ("/mnt/windows", "ntfs3"), "/dev/nvme1n1p3": ("/mnt/windows", "ntfs3") }
    """
    mounts: Dict[str, Tuple[str, str]] = {}
    for proc_path in (Path("/proc/1/mounts"), Path("/proc/mounts")):
        if proc_path.exists():
            try:
                content = proc_path.read_text(encoding="utf-8", errors="replace")
                for line in content.splitlines():
                    parts = line.split()
                    if len(parts) >= 3:
                        dev_spec, mnt_point, fs_type = parts[0], parts[1], parts[2]
                        # Decode octal escapes in mountpoint (e.g. \040 for spaces)
                        try:
                            clean_mnt = re.sub(
                                r'\\([0-7]{3})',
                                lambda m: chr(int(m.group(1), 8)),
                                mnt_point
                            )
                        except Exception:
                            clean_mnt = mnt_point

                        dev_kname = dev_spec.replace("/dev/", "").strip()
                        mounts[dev_spec] = (clean_mnt, fs_type)
                        mounts[dev_kname] = (clean_mnt, fs_type)
                if mounts:
                    break
            except Exception as e:
                logger.debug(f"Could not read {proc_path}: {e}")
    return mounts


class HostSystemBackend(StorageHardwareBackend):
    def __init__(self):
        self._zpool_bin = self._find_binary("zpool")

    def _find_binary(self, name: str) -> Optional[str]:
        path = shutil.which(name)
        if path:
            return path
        for candidate in [f"/usr/sbin/{name}", f"/sbin/{name}", f"/usr/local/sbin/{name}"]:
            if os.path.exists(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return None

    @staticmethod
    def _is_truenas_host() -> bool:
        # SCALE's /etc/version is often just a number, so look for the middleware too.
        if Path("/var/run/middleware/middlewared.sock").is_socket() or Path("/host/bin/midclt").is_file():
            return True

        version_file = Path("/etc/version")
        if version_file.is_file():
            try:
                if version_file.read_text(encoding="utf-8", errors="replace").strip().lower().startswith("truenas"):
                    return True
            except OSError:
                pass

        for release_file in (Path("/etc/host-os-release"), Path("/etc/os-release")):
            if not release_file.is_file():
                continue
            try:
                if "truenas" in release_file.read_text(
                    encoding="utf-8",
                    errors="replace",
                ).lower():
                    return True
            except OSError:
                continue
        return False

    async def _get_disk_pool_map(self) -> Dict[str, str]:
        """Maps physical disk names to ZFS pool names via lsblk and zpool status."""
        mapping: Dict[str, str] = {}
        try:
            proc = await asyncio.create_subprocess_exec(
                "lsblk", "-b", "-n", "-o", "PKNAME,KNAME,LABEL,FSTYPE",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            for line in stdout.decode("utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[-1] == "zfs_member":
                    parent_disk = parts[0]
                    pool_label = parts[2] if len(parts) >= 4 else parts[1]
                    if parent_disk and pool_label:
                        mapping[parent_disk] = pool_label
        except Exception as e:
            logger.error(f"Error querying disk pool mapping via lsblk: {e}")

        zpool_bin = self._zpool_bin or self._find_binary("zpool")
        if zpool_bin:
            try:
                proc = await asyncio.create_subprocess_exec(
                    zpool_bin, "status", "-v",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, _ = await proc.communicate()
                current_pool = ""
                for line in stdout.decode("utf-8").splitlines():
                    stripped = line.strip()
                    if stripped.startswith("pool:"):
                        current_pool = stripped.split(":", 1)[1].strip()
                    elif current_pool and stripped:
                        tokens = stripped.split()
                        if tokens:
                            dev_name = tokens[0].replace("/dev/", "")
                            disk_base = dev_name.rstrip("0123456789").rstrip("p")
                            if disk_base and disk_base not in mapping:
                                mapping[disk_base] = current_pool
            except Exception as e:
                logger.error(f"Error querying zpool status: {e}")

        return mapping

    async def _analyze_disk_partitions(self) -> Dict[str, Dict[str, Any]]:
        """
        Queries lsblk partition trees and correlates them with the host mount table (/proc/1/mounts).
        Targets the primary data partition (ignoring EFI, MSR, and Recovery slices).
        Returns: { disk_name: { "is_mounted": bool, "mount_point": str, "fstype": str, "part_kname": str } }
        """
        results: Dict[str, Dict[str, Any]] = {}
        host_mounts = _read_host_mount_table()

        try:
            proc = await asyncio.create_subprocess_exec(
                "lsblk", "-J", "-b", "-o", "NAME,KNAME,SIZE,TYPE,FSTYPE,PARTTYPENAME,MOUNTPOINT,PARTLABEL",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            if proc.returncode == 0:
                data = json.loads(stdout.decode("utf-8"))
                for dev in data.get("blockdevices", []):
                    d_name = dev.get("name", "")
                    if not d_name:
                        continue

                    children = dev.get("children", [])

                    # 1. Whole-disk filesystem (no partition table)
                    if not children:
                        fs = dev.get("fstype") or ""
                        kname = dev.get("kname", d_name)
                        mp = dev.get("mountpoint") or ""

                        # Check host mount table
                        if not mp and kname in host_mounts:
                            mp, fs_host = host_mounts[kname]
                            fs = fs or fs_host

                        is_mnt = bool(mp and mp != "null")
                        mnt_str = f"{mp} ({fs.upper()})" if is_mnt and fs else (mp if is_mnt else ("Unmounted" + (f" ({fs.upper()})" if fs else "")))

                        results[d_name] = {
                            "is_mounted": is_mnt,
                            "mount_point": mnt_str,
                            "fstype": fs,
                            "part_kname": kname,
                        }
                        continue

                    # 2. Partitioned disk: Filter out auxiliary non-data slices
                    candidate_data_parts = []
                    for part in children:
                        p_size = int(part.get("size") or 0)
                        p_fs = (part.get("fstype") or "").lower()
                        p_ptype = (part.get("parttypename") or "").lower()
                        p_plabel = (part.get("partlabel") or "").lower()
                        combined_meta = f"{p_ptype} {p_plabel} {p_fs}"

                        # Skip EFI System Bootloaders (< 1 GiB vfat)
                        if p_size <= 1024 * 1024 * 1024 and ("efi" in combined_meta or "boot" in combined_meta):
                            continue
                        # Skip Microsoft Reserved (MSR) partitions (<= 128 MB raw)
                        if p_size <= 128 * 1024 * 1024 and ("reserved" in combined_meta or "msr" in combined_meta or not p_fs):
                            continue
                        # Skip Recovery Partitions (<= 2 GiB WinRE)
                        if p_size <= 2 * 1024 * 1024 * 1024 and "recovery" in combined_meta:
                            continue
                        # Skip Linux swap partitions
                        if p_fs in ("swap", "[swap]"):
                            continue

                        candidate_data_parts.append(part)

                    # Select the primary data partition: largest size amongst candidates
                    target_part = None
                    if candidate_data_parts:
                        target_part = max(candidate_data_parts, key=lambda p: int(p.get("size") or 0))
                    elif children:
                        target_part = max(children, key=lambda p: int(p.get("size") or 0))

                    if target_part:
                        p_kname = target_part.get("kname", "")
                        p_fs = target_part.get("fstype") or ""
                        p_mp = target_part.get("mountpoint") or ""

                        # Correlate with host mount table (/proc/1/mounts)
                        if (not p_mp or p_mp == "null") and p_kname in host_mounts:
                            p_mp, fs_host = host_mounts[p_kname]
                            p_fs = p_fs or fs_host

                        is_mnt = bool(p_mp and p_mp != "null")
                        if is_mnt:
                            fs_tag = f" ({p_fs.upper()})" if p_fs else ""
                            mnt_display = f"{p_mp}{fs_tag}"
                        else:
                            mnt_display = f"Unmounted ({p_fs.upper()})" if p_fs else "Unmounted"

                        results[d_name] = {
                            "is_mounted": is_mnt,
                            "mount_point": mnt_display,
                            "fstype": p_fs,
                            "part_kname": p_kname,
                        }

        except Exception as e:
            logger.debug(f"Error analyzing disk partition mounts: {e}")

        return results

    @staticmethod
    def _resolve_serial(dev_name: str, smart_serial: str, raw_lsblk: str) -> str:
        """Multi-tier authoritative serial resolution."""
        if smart_serial:
            clean = normalize_serial(smart_serial)
            if clean:
                return clean

        vpd_sn = _read_scsi_vpd_page80(dev_name)
        if vpd_sn:
            return vpd_sn

        for sf in (
            Path(f"/sys/block/{dev_name}/device/serial"),
            Path(f"/sys/block/{dev_name}/device/device/serial"),
        ):
            if sf.exists():
                try:
                    val = sf.read_text(encoding="utf-8", errors="replace").strip()
                    clean = normalize_serial(val)
                    if clean:
                        return clean
                except Exception:
                    pass

        if raw_lsblk and raw_lsblk.upper() != "UNKNOWN_SERIAL":
            clean = normalize_serial(raw_lsblk)
            if clean:
                return clean

        return "UNKNOWN_SERIAL"

    async def get_disks(self) -> List[DiskTelemetry]:
        disks: List[DiskTelemetry] = []
        pool_map = await self._get_disk_pool_map()
        part_analysis = await self._analyze_disk_partitions()
        enc_root = Path("/sys/class/enclosure")

        try:
            proc = await asyncio.create_subprocess_exec(
                "lsblk", "-J", "-b", "-d", "-o", "NAME,PATH,TYPE,SIZE,MODEL,VENDOR,SERIAL,ROTA,TRAN",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            if proc.returncode != 0:
                logger.error("Failed to execute lsblk")
                return disks

            data = json.loads(stdout.decode("utf-8"))
            blockdevices = data.get("blockdevices", [])

            for dev in blockdevices:
                name = dev.get("name", "")

                # Filter out loop and optical media
                if name.startswith(("loop", "sr")):
                    continue

                is_ram_disk = name.startswith(("zram", "ram"))
                path = dev.get("path", f"/dev/{name}")
                raw_lsblk_serial = (dev.get("serial") or "").strip()
                lsblk_model = (dev.get("model") or "").strip()
                lsblk_vendor = (dev.get("vendor") or "").strip()
                size = int(dev.get("size") or 0)
                is_rotational = dev.get("rota", True)
                assigned_pool = pool_map.get(name, "")

                # Resolve partition mountpoint and filesystem state
                part_info = part_analysis.get(name, {})
                has_zpool = bool(assigned_pool)
                is_part_mounted = part_info.get("is_mounted", False)
                part_mount_str = part_info.get("mount_point", "")

                # ---------------------------------------------------------
                # 1. KERNEL RAM DISKS (zram swap or ramdisk)
                # ---------------------------------------------------------
                if is_ram_disk:
                    disks.append(
                        DiskTelemetry(
                            name=name,
                            device_path=path,
                            serial=f"ZRAM_{name.upper()}",
                            model="Kernel Compressed RAM Swap (zram)" if "zram" in name else "RAM Disk",
                            drive_type="RAM",
                            interface_type="VIRTUAL",
                            pool=assigned_pool,
                            capacity_bytes=size,
                            capacity_human=f"{round(size / (1024**3), 1)} GB" if size < (1024**4) else f"{round(size / (1024**4), 2)} TB",
                            temperature_c=0,
                            smart_status="VALID",
                            reallocated_sectors=0,
                            current_pending_sectors=0,
                            offline_uncorrectable=0,
                            udma_crc_errors=0,
                            power_on_hours=0,
                            last_test_age_days=0,
                            is_mounted=True,
                            mount_point="[SWAP]" if "zram" in name else "RAM Disk",
                            is_standby=False,
                            tler_status="N/A (RAM Disk)",
                            logical_sector_size=4096,
                            physical_sector_size=4096,
                            has_led=False,
                            illumination_mode="none",
                        )
                    )
                    continue

                # ---------------------------------------------------------
                # 2. HYPERVISOR VIRTUAL DISKS (KVM/QEMU, VMware, VBOX, Hyper-V)
                # ---------------------------------------------------------
                is_virt, virt_transport = _is_virtual_disk(lsblk_model, lsblk_vendor, name)

                if is_virt:
                    resolved_sn = raw_lsblk_serial if raw_lsblk_serial and raw_lsblk_serial.upper() != "UNKNOWN_SERIAL" else f"VIRT_{name.upper()}"
                    clean_model = lsblk_model or f"Hypervisor Virtual Disk ({virt_transport})"
                    is_mounted = bool(has_zpool or is_part_mounted)
                    mount_str = f"ZFS: {assigned_pool}" if has_zpool else (part_mount_str if is_part_mounted else "Unmounted")

                    disks.append(
                        DiskTelemetry(
                            name=name,
                            device_path=path,
                            serial=resolved_sn,
                            model=clean_model,
                            drive_type="VIRTUAL",
                            interface_type=virt_transport,
                            pool=assigned_pool,
                            capacity_bytes=size,
                            capacity_human=f"{round(size / (1024**3), 1)} GB" if size < (1024**4) else f"{round(size / (1024**4), 2)} TB",
                            temperature_c=0,
                            smart_status="VALID (VIRTUAL)",
                            reallocated_sectors=0,
                            current_pending_sectors=0,
                            offline_uncorrectable=0,
                            udma_crc_errors=0,
                            power_on_hours=0,
                            last_test_age_days=0,
                            is_mounted=is_mounted,
                            mount_point=mount_str,
                            is_standby=False,
                            tler_status="N/A (Virtual Storage)",
                            logical_sector_size=512,
                            physical_sector_size=512,
                            has_led=False,
                            illumination_mode="none",
                        )
                    )
                    continue

                # ---------------------------------------------------------
                # 3. PHYSICAL HARDWARE STORAGE DISKS (SATA, SAS, NVMe)
                # ---------------------------------------------------------
                is_mounted = bool(has_zpool or is_part_mounted)
                mount_str = f"ZFS: {assigned_pool}" if has_zpool else (part_mount_str if part_mount_str else "Unmounted")

                # Spindown check
                is_standby = False
                try:
                    chk_proc = await asyncio.create_subprocess_exec(
                        "smartctl", "-n", "standby,q", "-i", path,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE
                    )
                    await chk_proc.wait()
                    returncode = chk_proc.returncode
                    is_standby = returncode is not None and bool(returncode & 2)
                except Exception:
                    pass

                # Fetch and decode raw SMART data via decoupled SmartJsonDecoder
                smart_data = await self.get_raw_smart(path) if not is_standby else {}
                decoded = SmartJsonDecoder.decode(smart_data, dev_name=name, is_rotational=is_rotational)
                smart_device = smart_data.get("device")
                smart_type = smart_device.get("type") if isinstance(smart_device, dict) else None

                serial = self._resolve_serial(name, decoded.serial, raw_lsblk_serial)
                model = decoded.model or lsblk_model or "Generic Device"

                # Check if hardware locate LED exists in SES enclosure
                has_led = False
                illum_mode = "none"

                sys_dev = Path(f"/sys/block/{name}/device")
                if sys_dev.exists():
                    for p in sys_dev.glob("enclosure_device:*"):
                        if (p / "locate").exists():
                            has_led = True
                            illum_mode = "oob_ses"
                            break

                if not has_led and enc_root.exists():
                    for enc_dir in enc_root.iterdir():
                        if not enc_dir.is_dir():
                            continue
                        for slot_dir in enc_dir.iterdir():
                            dev_sym = slot_dir / "device"
                            if dev_sym.exists():
                                try:
                                    if name in str(dev_sym.resolve()):
                                        if (slot_dir / "locate").exists() or "SAS" in enc_dir.name:
                                            has_led = True
                                            illum_mode = "oob_ses"
                                            break
                                except Exception:
                                    pass
                        if has_led:
                            break

                # For direct SATA/SAS drives without SES locate, use Pin 11 activity strobe
                if not has_led:
                    if decoded.drive_type != "NVME" and "DOM" not in model.upper() and "SATADOM" not in model.upper():
                        has_led = True
                        illum_mode = "inband_pin11"
                    else:
                        has_led = False
                        illum_mode = "none"

                # TLER Probing
                tler_disp = "N/A"
                tler_r, tler_w = None, None
                drive_proto = getattr(decoded, "protocol", "SATA")

                if drive_proto == "SATA" and not is_standby:
                    for p_args in (["-d", "sat", "-l", "scterc"], ["-d", "sat,12", "-l", "scterc"], ["-l", "scterc"]):
                        try:
                            p_proc = await asyncio.create_subprocess_exec(
                                "smartctl", *p_args, path,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE
                            )
                            p_out, _ = await p_proc.communicate()
                            out_s = p_out.decode("utf-8", errors="replace")
                            if "Read:" in out_s:
                                m_r = re.search(r'Read:\s*(\d+)', out_s)
                                m_w = re.search(r'Write:\s*(\d+)', out_s)
                                if m_r and m_w:
                                    tler_r = float(m_r.group(1)) / 10.0
                                    tler_w = float(m_w.group(1)) / 10.0
                                    if tler_r > 0 or tler_w > 0:
                                        tler_disp = f"ACTIVE ({tler_r}s R / {tler_w}s W)"
                                    else:
                                        tler_disp = "DISABLED"
                                    break
                        except Exception:
                            pass
                    if tler_disp == "N/A":
                        tler_disp = "UNSUPPORTED"
                elif drive_proto == "SAS":
                    tler_disp = "SAS (Default FW Recovery)"

                log_bs = 512
                phys_bs = 512
                try:
                    q_p = Path(f"/sys/block/{name}/queue")
                    if (q_p / "logical_block_size").exists():
                        log_bs = int((q_p / "logical_block_size").read_text().strip())
                    if (q_p / "physical_block_size").exists():
                        phys_bs = int((q_p / "physical_block_size").read_text().strip())
                except Exception:
                    pass

                disks.append(
                    DiskTelemetry(
                        name=name,
                        device_path=path,
                        serial=serial.strip(),
                        model=model.strip(),
                        drive_type=decoded.drive_type,
                        interface_type=drive_proto,
                        pool=assigned_pool,
                        capacity_bytes=size,
                        capacity_human=f"{round(size / (1024**3), 1)} GB" if size < (1024**4) else f"{round(size / (1024**4), 2)} TB",
                        temperature_c=decoded.temperature_c,
                        smart_status=decoded.smart_status,
                        reallocated_sectors=decoded.reallocated_sectors,
                        current_pending_sectors=decoded.current_pending_sectors,
                        offline_uncorrectable=decoded.offline_uncorrectable,
                        udma_crc_errors=decoded.udma_crc_errors,
                        media_errors=decoded.media_errors,
                        critical_warning=decoded.critical_warning,
                        available_smart_metrics=sorted(decoded.available_smart_metrics),
                        power_on_hours=decoded.power_on_hours,
                        wear_level_remaining=decoded.wear_level_remaining,
                        last_test_age_days=0,
                        is_mounted=is_mounted,
                        mount_point=mount_str,
                        is_standby=is_standby,
                        smartctl_device_type=smart_type if isinstance(smart_type, str) else None,
                        tler_status=tler_disp,
                        tler_read_seconds=tler_r,
                        tler_write_seconds=tler_w,
                        logical_sector_size=log_bs,
                        physical_sector_size=phys_bs,
                        scsi_grown_defects=decoded.scsi_grown_defects,
                        scsi_phy_errors=decoded.scsi_phy_errors,
                        helium_level=decoded.helium_level,
                        command_timeouts=decoded.command_timeouts,
                        has_led=has_led,
                        illumination_mode=illum_mode,
                    )
                )
        except Exception as e:
            logger.error(f"Error executing live hardware query: {e}")

        return disks

    async def get_zpools(self) -> List[PoolTelemetry]:
        pools: List[PoolTelemetry] = []
        zpool_bin = self._zpool_bin or self._find_binary("zpool")
        if not zpool_bin:
            return pools

        try:
            proc = await asyncio.create_subprocess_exec(
                zpool_bin, "list", "-Hp", "-o", "name,health,size,free,alloc,cap,frag",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            if proc.returncode != 0:
                return pools

            for line in stdout.decode("utf-8").strip().splitlines():
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) >= 7:
                    name, health, size, free, alloc, cap, frag = parts[:7]
                    used_pct = float(cap.replace("%", "")) if cap != "-" else 0.0
                    frag_pct = float(frag.replace("%", "")) if frag != "-" else 0.0

                    def to_tb(val: str) -> str:
                        return f"{round(int(val) / (1024**4), 2)} TB" if val.isdigit() else val

                    pools.append(
                        PoolTelemetry(
                            name=name,
                            health=health,
                            size_human=to_tb(size),
                            free_human=to_tb(free),
                            used_human=to_tb(alloc),
                            used_percent=used_pct,
                            frag_percent=frag_pct,
                            vdevs=[]
                        )
                    )

            status_proc = await asyncio.create_subprocess_exec(
                zpool_bin,
                "status",
                "-p",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            status_stdout, _ = await status_proc.communicate()
            if status_proc.returncode == 0:
                scan_states = _parse_zpool_scan_status(
                    status_stdout.decode("utf-8", errors="replace")
                )
                for pool in pools:
                    state = scan_states.get(pool.name)
                    if state is None:
                        continue
                    pool.is_scan_active = bool(state["is_scan_active"])
                    pool.scan_type = str(state["scan_type"])
                    pool.scan_status_known = True
                    pool.scan_paused = bool(state.get("scan_paused", False))
                    scrub_timestamp = state.get("last_scrub_timestamp")
                    if scrub_timestamp is not None:
                        pool.last_scrub_timestamp = float(scrub_timestamp)
                        pool.last_scrub_age_days = max(
                            0,
                            (datetime.now() - datetime.fromtimestamp(scrub_timestamp)).days,
                        )
                    scrub_duration = state.get("last_scrub_duration")
                    if scrub_duration:
                        pool.last_scrub_duration = str(scrub_duration)
            else:
                logger.warning(
                    "Could not read active ZFS scan state (zpool status exit %s).",
                    status_proc.returncode,
                )
        except Exception as e:
            logger.error(f"Error scraping zpools: {e}")

        return pools

    async def get_array_layout(self) -> Tuple[Dict[str, Tuple[str, str]], Dict[str, str]]:
        layout: Dict[str, Tuple[str, str]] = {}
        activity: Dict[str, str] = {}
        try:
            layout, activity = parse_mdstat(Path("/proc/mdstat").read_text(encoding="utf-8"))
        except OSError:
            pass
        zpool_bin = self._zpool_bin or self._find_binary("zpool")
        if zpool_bin:
            proc = await asyncio.create_subprocess_exec(
                zpool_bin, "status", "-LP",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            if proc.returncode == 0:
                # ZFS wins over mdadm: TrueNAS can put swap mirrors on pool disks.
                layout.update(parse_zpool_layout(stdout.decode("utf-8", errors="replace")))
        return layout, activity

    async def get_controller_id(self, disk_name: str) -> str:
        path = str(Path(f"/sys/block/{disk_name}/device").resolve())
        addresses = re.findall(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9a-fA-F]", path)
        return f"pci:{addresses[-1]}" if addresses else disk_name

    async def get_scrub_schedules(
        self,
        pools: Optional[List[PoolTelemetry]] = None,
    ) -> Tuple[Dict[str, Dict[str, Any]], str]:
        if not self._is_truenas_host():
            return {}, "not_applicable"
        if pools is None:
            pools = await self.get_zpools()
        if not pools:
            return {}, "not_applicable"

        nsenter_bin = shutil.which("nsenter")
        if not nsenter_bin:
            logger.warning("Cannot query TrueNAS scrub schedules: nsenter is unavailable.")
            return {}, "unavailable"

        async def host_midclt(method: str) -> Any:
            proc = await asyncio.create_subprocess_exec(
                nsenter_bin,
                "-t",
                "1",
                "-m",
                "/usr/bin/midclt",
                "call",
                method,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=8)
            except asyncio.TimeoutError as exc:
                proc.kill()
                await proc.wait()
                raise RuntimeError(f"midclt {method} timed out") from exc
            if proc.returncode != 0:
                raise RuntimeError(
                    stderr.decode("utf-8", errors="replace").strip()
                    or f"midclt {method} exited with {proc.returncode}"
                )
            try:
                return json.loads(stdout.decode("utf-8", errors="replace"))
            except ValueError as exc:
                raise RuntimeError(f"midclt {method} returned invalid JSON") from exc

        try:
            raw_schedules = await host_midclt("pool.scrub.query")
            if not isinstance(raw_schedules, list):
                raise RuntimeError("pool.scrub.query did not return a list")
            raw_pools = await host_midclt("pool.query")
            pool_names = {
                row.get("id"): row.get("name")
                for row in raw_pools
                if isinstance(row, dict) and row.get("id") is not None and row.get("name")
            } if isinstance(raw_pools, list) else {}

            schedules: Dict[str, Dict[str, Any]] = {}
            query_complete = True
            for entry in raw_schedules:
                if not isinstance(entry, dict):
                    query_complete = False
                    continue
                pool_ref = entry.get("pool_name") or entry.get("name") or entry.get("pool")
                if isinstance(pool_ref, dict):
                    pool_name = pool_ref.get("name") or pool_names.get(pool_ref.get("id"))
                elif isinstance(pool_ref, int) or (
                    isinstance(pool_ref, str) and pool_ref.isdigit()
                ):
                    pool_name = pool_names.get(int(pool_ref))
                else:
                    pool_name = str(pool_ref) if pool_ref else None
                if not pool_name:
                    logger.warning("Skipping TrueNAS scrub schedule without a resolvable pool name.")
                    query_complete = False
                    continue

                raw_schedule = entry.get("schedule", {})
                if not isinstance(raw_schedule, dict):
                    raw_schedule = {}
                day = (
                    raw_schedule.get("day_of_week")
                    or raw_schedule.get("dow")
                    or entry.get("day_of_week")
                )
                hour = raw_schedule.get("hour", entry.get("hour"))
                minute = raw_schedule.get("minute", entry.get("minute"))
                enabled_value = entry.get("enabled", True)
                enabled = (
                    enabled_value.strip().lower() not in ("false", "0", "no", "off")
                    if isinstance(enabled_value, str)
                    else bool(enabled_value)
                )
                if enabled and (
                    day is None
                    or hour is None
                    or minute is None
                    or self._parse_scrub_weekday(day) is None
                ):
                    logger.warning(
                        "Could not normalize the schedule window for pool %s.",
                        pool_name,
                    )
                    query_complete = False
                schedules[str(pool_name)] = {
                    "enabled": enabled,
                    "day_of_week": str(day) if day is not None else None,
                    "hour": hour,
                    "minute": minute,
                    "threshold_days": entry.get("threshold_days", entry.get("threshold")),
                    "source": "midclt",
                    "raw_schedule": raw_schedule,
                }
            if any(pool.name == "boot-pool" for pool in pools):
                boot_schedule = await self._get_boot_scrub_schedule(nsenter_bin)
                if boot_schedule:
                    schedules["boot-pool"] = boot_schedule
            return schedules, "available" if query_complete else "unavailable"
        except Exception as exc:
            logger.warning("Could not query TrueNAS scrub schedules: %s", exc)
            return {}, "unavailable"

    async def _get_boot_scrub_schedule(self, nsenter_bin: str) -> Optional[Dict[str, Any]]:
        """boot-pool is not a midclt scrub task; TrueNAS checks it from a daily cron line."""
        try:
            proc = await asyncio.create_subprocess_exec(
                nsenter_bin, "-t", "1", "-m", "cat", "/etc/cron.d/middlewared",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
        except Exception as exc:
            logger.warning("Could not read the boot-pool scrub schedule: %s", exc)
            return None

        match = re.search(
            r"^(\d+)\s+(\d+)\s+\*\s+\*\s+\*\s+.*\bpool\.scrub\.run\s+boot-pool\s+(\d+)",
            stdout.decode("utf-8", errors="replace"),
            re.MULTILINE,
        )
        if not match:
            logger.warning("No boot-pool scrub line found in the TrueNAS cron file.")
            return None
        minute, hour, threshold = match.groups()
        return {
            "enabled": True,
            "day_of_week": "*",
            "hour": hour,
            "minute": minute,
            "threshold_days": int(threshold),
            "source": "cron",
        }

    @staticmethod
    def _parse_scrub_weekday(value: Any) -> Optional[int]:
        if isinstance(value, int):
            return 7 if value == 0 else value if 1 <= value <= 7 else None
        if isinstance(value, str):
            lowered = value.strip().lower()
            names = {
                "monday": 1, "mon": 1,
                "tuesday": 2, "tue": 2,
                "wednesday": 3, "wed": 3,
                "thursday": 4, "thu": 4,
                "friday": 5, "fri": 5,
                "saturday": 6, "sat": 6,
                "sunday": 7, "sun": 7,
            }
            if lowered in names:
                return names[lowered]
            if lowered.isdigit():
                return HostSystemBackend._parse_scrub_weekday(int(lowered))
        return None

    async def get_raw_smart(self, device_path: str) -> Dict[str, Any]:
        """Queries smartctl JSON representation with automatic SAT/SCSI fallback."""
        for sat_args in ([], ["-d", "sat"], ["-d", "scsi"]):
            try:
                cmd = ["smartctl", "-j", "-a"] + sat_args + [device_path]
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, _ = await proc.communicate()
                data = json.loads(stdout.decode("utf-8", errors="replace"))
                if data and (data.get("serial_number") or data.get("device", {}).get("serial_number")):
                    return data
            except Exception:
                pass
        return {}

    async def get_selftest_smart(self, disk: DiskTelemetry) -> Dict[str, Any]:
        """Read an ATA execution status with explicit power and device-type checks."""
        device_type = (disk.smartctl_device_type or "").lower()
        if disk.is_standby:
            raise RuntimeError("The drive is in standby and was not queried.")
        if (disk.drive_type.upper() in ("RAM", "VIRTUAL")
                or disk.interface_type.upper() not in ("ATA", "SATA")
                or device_type not in ("ata", "sat", "sat,12", "sat,16")):
            raise RuntimeError("A standby-safe SMART query is unavailable for this device type.")
        expected = normalize_serial(disk.serial)
        if not expected or disk.serial.strip().upper() in ("UNKNOWN", "UNKNOWN_SERIAL", "NONE", "N/A"):
            raise RuntimeError("Drive identity is unavailable.")
        if not disk.device_path.strip():
            raise RuntimeError("Drive path is unavailable.")
        command = [
            "smartctl", "-j", "-n", "standby,3,5", "-d", device_type,
            "-i", "-c", disk.device_path,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
        except OSError as exc:
            raise RuntimeError(f"Could not run the standby-safe SMART query: {exc}") from exc
        if proc.returncode is None or proc.returncode & 7:
            reason = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(reason or "The drive is in standby, its power state is unknown, or the query failed.")
        try:
            data = json.loads(stdout.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise RuntimeError("The SMART response is not valid JSON.") from exc
        if not isinstance(data, dict):
            raise RuntimeError("The SMART response is not a JSON object.")
        device = data.get("device")
        smartctl = data.get("smartctl")
        if not isinstance(device, dict) or not isinstance(smartctl, dict):
            raise RuntimeError("The SMART response lacks device or command information.")
        actual = data.get("serial_number") or device.get("serial_number")
        if not isinstance(actual, str) or normalize_serial(actual) != expected:
            raise RuntimeError("Drive identity changed or could not be verified.")
        reported_status = smartctl.get("exit_status")
        if (str(device.get("protocol", "")).upper() != "ATA"
                or type(reported_status) is not int or reported_status != proc.returncode):
            raise RuntimeError("The SMART response has an unexpected protocol or exit status.")
        return data

    async def get_extended_selftest_log(
        self, device_path: str, device_type: str, serial: str,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Read the ATA extended log without intentionally waking a standby drive."""
        if not normalize_serial(serial):
            return None, "Drive identity is unavailable."
        if not device_type or device_type.lower() == "auto":
            return None, "Device type is unavailable; skipped to avoid waking the drive."
        cmd = ["smartctl", "-j", "-n", "standby", "-i", "-l", "xselftest"]
        cmd.extend(["-d", device_type])
        cmd.append(device_path)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode is None or proc.returncode & 7:
                reason = stderr.decode("utf-8", errors="replace").strip()
                return None, reason or "The drive could not be read or is in standby."
            data = json.loads(stdout.decode("utf-8", errors="replace"))
        except (OSError, ValueError) as exc:
            logger.warning("Cannot read extended self-test log for %s: %s", device_path, exc)
            return None, f"Could not read the extended self-test log: {exc}"
        if not isinstance(data, dict):
            return None, "The extended self-test response is not a JSON object."
        actual_serial = data.get("serial_number") or (data.get("device") or {}).get("serial_number")
        if not actual_serial or normalize_serial(actual_serial) != normalize_serial(serial):
            return None, "Drive identity changed or could not be verified."
        log = (data.get("ata_smart_self_test_log") or {}).get("extended")
        if not isinstance(log, dict):
            return None, "The drive did not provide an extended self-test log."
        return log, None

    async def export_raw_smart(self, device_path: str, format_type: str = "json") -> Tuple[bool, str, bytes]:
        """
        Executes smartctl -x to export either raw JSON or human-readable text.
        Returns: (success: bool, status_message: str, payload_bytes: bytes)
        """
        clean_dev = device_path.replace("/dev/", "").strip()
        target_path = f"/dev/{clean_dev}"

        cmd = ["smartctl", "-x"]
        if format_type.lower() == "json":
            cmd.append("--json")
        cmd.append(target_path)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0 and not stdout:
                err_msg = stderr.decode("utf-8", errors="replace").strip()
                return False, f"smartctl error: {err_msg}", b""

            return True, f"Exported {format_type.upper()} for {target_path}", stdout
        except Exception as e:
            return False, f"Failed executing smartctl: {e}", b""
