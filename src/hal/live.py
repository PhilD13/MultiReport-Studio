"""
src/hal/live.py
Hardware Abstraction Layer implementation querying live Linux block devices,
smartctl (SATA, SAS/SCSI, NVMe), and OpenZFS pool status.
Uses SmartJsonDecoder to decode S.M.A.R.T. telemetry with vendor quirk normalization,
provides on-demand raw SMART JSON/Text exports without requiring SSH access,
recursively tracks partition mountpoints and filesystem mount states via lsblk,
and handles RAM disks (zram) and hypervisor virtual disks (KVM/QEMU, VMware, VirtualBox, Hyper-V).
"""

import json
import logging
import asyncio
import shutil
import os
import re
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple

from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry, VdevNode
from src.hal.smart_decoder import SmartJsonDecoder, normalize_serial

logger = logging.getLogger("multireport.hal.live")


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

    async def _get_disk_mount_map(self) -> Dict[str, Tuple[List[str], List[str]]]:
        """
        Maps top-level block devices (e.g. sda, nvme0n1) to their active partition mountpoints
        and filesystem types by recursively inspecting lsblk JSON.
        """
        mount_map: Dict[str, Tuple[List[str], List[str]]] = {}
        try:
            proc = await asyncio.create_subprocess_exec(
                "lsblk", "-J", "-o", "NAME,KNAME,MOUNTPOINT,FSTYPE",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            if proc.returncode == 0:
                data = json.loads(stdout.decode("utf-8"))
                for dev in data.get("blockdevices", []):
                    d_name = dev.get("name", "")
                    mounts = []
                    fstypes = []

                    def collect_mounts(node):
                        mp = node.get("mountpoint")
                        if mp and mp != "null" and mp not in mounts:
                            mounts.append(mp)
                        fs = node.get("fstype")
                        if fs and fs != "null" and fs not in fstypes:
                            fstypes.append(fs)
                        for child in node.get("children", []):
                            collect_mounts(child)

                    collect_mounts(dev)
                    if d_name:
                        mount_map[d_name] = (mounts, fstypes)
        except Exception as e:
            logger.debug(f"Error querying disk mountpoints: {e}")

        return mount_map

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
        mount_map = await self._get_disk_mount_map()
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

                # Filter out pure loop and optical media, but allow zram, ram, sd, nvme, and vd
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

                # Resolve partition mountpoints and filesystem state
                mounts, fstypes = mount_map.get(name, ([], []))
                has_zpool = bool(assigned_pool)
                is_swap = "[SWAP]" in mounts or "swap" in fstypes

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
                            mount_point="[SWAP]" if is_swap else "RAM Disk",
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
                    is_mounted = bool(has_zpool or mounts or is_swap)
                    mount_str = ", ".join(mounts) if mounts else (f"ZFS: {assigned_pool}" if has_zpool else ("" if not is_mounted else "Mounted"))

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
                is_mounted = bool(has_zpool or mounts or is_swap)
                mount_str = ", ".join(mounts) if mounts else (f"ZFS: {assigned_pool}" if has_zpool else "")

                # Spindown check
                is_standby = False
                try:
                    chk_proc = await asyncio.create_subprocess_exec(
                        "smartctl", "-n", "standby,q", "-i", path,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE
                    )
                    await chk_proc.wait()
                    is_standby = bool(chk_proc.returncode & 2)
                except Exception:
                    pass

                # Fetch and decode raw SMART data via decoupled SmartJsonDecoder
                smart_data = await self.get_raw_smart(path) if not is_standby else {}
                decoded = SmartJsonDecoder.decode(smart_data, dev_name=name, is_rotational=is_rotational)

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

                # TLER Probing (Evaluating protocol/interface safely)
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
                        power_on_hours=decoded.power_on_hours,
                        wear_level_remaining=decoded.wear_level_remaining,
                        last_test_age_days=0,
                        is_mounted=is_mounted,
                        mount_point=mount_str,
                        is_standby=is_standby,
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
        except Exception as e:
            logger.error(f"Error scraping zpools: {e}")

        return pools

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
