"""
src/hal/live.py
Hardware Abstraction Layer implementation querying live Linux block devices,
smartctl (SATA, SAS/SCSI, NVMe), and OpenZFS pool status.
"""

import json
import logging
import asyncio
import shutil
import os
from pathlib import Path
from typing import List, Dict, Any, Optional
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry, VdevNode

logger = logging.getLogger("multireport.hal.live")


def normalize_serial(serial: str) -> str:
    """Normalizes drive serials, stripping Seagate 20-byte SAS VPD padding."""
    s = (serial or "").strip().upper()
    # Seagate SAS drives frequently return 20 chars in SCSI VPD 0x80: e.g. 'ZAD32BW00000C730KZK3'
    # where the first 8 characters ('ZAD32BW0') are the true unit serial number.
    if len(s) == 20 and s[8:13] == "00000":
        return s[:8]
    return s


def _read_scsi_vpd_page80(dev_name: str) -> Optional[str]:
    """Reads ASCII Unit Serial Number directly from kernel SCSI VPD Page 0x80."""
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
                    sn = raw[4:4 + length].decode("ascii", errors="replace").strip()
                    if sn and sn.isprintable():
                        return normalize_serial(sn)
            except Exception:
                pass
    return None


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

    async def get_disks(self) -> List[DiskTelemetry]:
        disks: List[DiskTelemetry] = []
        pool_map = await self._get_disk_pool_map()

        try:
            proc = await asyncio.create_subprocess_exec(
                "lsblk", "-J", "-b", "-d", "-o", "NAME,PATH,TYPE,SIZE,MODEL,SERIAL,ROTA,TRAN",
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
                if name.startswith(("loop", "ram", "sr")):
                    continue

                path = dev.get("path", f"/dev/{name}")
                raw_lsblk_serial = (dev.get("serial") or "").strip()
                model = (dev.get("model") or "").strip()
                size = int(dev.get("size") or 0)
                is_rotational = dev.get("rota", True)
                transport = (dev.get("tran") or "").lower()

                assigned_pool = pool_map.get(name, "")

                # Detailed smartctl JSON query
                smart_data = await self.get_raw_smart(path)
                smart_passed = smart_data.get("smart_status", {}).get("passed", True)
                temp = smart_data.get("temperature", {}).get("current", 0)

                # -------------------------------------------------------------
                # 1. AUTHORITATIVE SERIAL & MODEL RESOLUTION (SAS, SATA, NVMe)
                # -------------------------------------------------------------
                serial = ""
                # Priority 1: smartctl serial_number
                smart_serial = (smart_data.get("serial_number") or "").strip()
                if smart_serial:
                    serial = normalize_serial(smart_serial)

                # Priority 2: Kernel SCSI VPD page 0x80 direct binary read
                if not serial or serial.upper() == "UNKNOWN_SERIAL":
                    vpd_sn = _read_scsi_vpd_page80(name)
                    if vpd_sn:
                        serial = vpd_sn

                # Priority 3: sysfs serial attribute
                if not serial or serial.upper() == "UNKNOWN_SERIAL":
                    for sf in (Path(f"/sys/block/{name}/device/serial"), Path(f"/sys/block/{name}/device/device/serial")):
                        if sf.exists():
                            try:
                                s_val = sf.read_text(encoding="utf-8", errors="replace").strip()
                                if s_val:
                                    serial = normalize_serial(s_val)
                                    break
                            except Exception:
                                pass

                # Priority 4: lsblk serial
                if not serial and raw_lsblk_serial and raw_lsblk_serial.upper() != "UNKNOWN_SERIAL":
                    serial = normalize_serial(raw_lsblk_serial)

                if not serial:
                    serial = "UNKNOWN_SERIAL"

                # Authoritative model resolution
                smart_model = (
                    smart_data.get("model_name")
                    or smart_data.get("scsi_model_name")
                    or smart_data.get("scsi_product")
                )
                if smart_model:
                    model = smart_model.strip()
                elif not model:
                    model = "Generic Device"

                reallocated = 0
                pending = 0
                uncorrectable = 0
                udma_crc = 0
                media_err = 0
                poh = 0
                crit_warn = False
                wear_rem = None

                # Detect SCSI / SAS protocol vs ATA vs NVMe
                protocol = smart_data.get("device", {}).get("protocol", "").upper()
                is_scsi = (protocol == "SCSI" or transport == "sas")

                if "nvme" in name or transport == "nvme":
                    drive_type = "NVME"
                    interface_type = "NVME"
                elif is_scsi:
                    drive_type = "HDD" if is_rotational else "SSD"
                    interface_type = "SAS"
                elif transport == "usb":
                    drive_type = "HDD" if is_rotational else "SSD"
                    interface_type = "USB"
                else:
                    drive_type = "HDD" if is_rotational else "SSD"
                    interface_type = "SATA"

                # ---------------------------------------------------------
                # 2. ATA / SATA Specific Attributes
                # ---------------------------------------------------------
                if not is_scsi and interface_type != "NVME":
                    ata_table = smart_data.get("ata_smart_attributes", {}).get("table", [])
                    for attr in ata_table:
                        attr_id = attr.get("id")
                        raw_val = attr.get("raw", {}).get("value", 0)
                        if attr_id == 5:
                            reallocated = raw_val
                        elif attr_id == 9:
                            poh = raw_val
                        elif attr_id == 197:
                            pending = raw_val
                        elif attr_id == 198:
                            uncorrectable = raw_val
                        elif attr_id == 199:
                            udma_crc = raw_val
                        elif attr_id in (177, 231, 233):
                            wear_rem = attr.get("value", 100)

                # ---------------------------------------------------------
                # 3. SAS / SCSI Log Page Telemetry (Seagate Enterprise SAS)
                # ---------------------------------------------------------
                elif is_scsi:
                    scsi_defects = smart_data.get("scsi_grown_defect_list")
                    if scsi_defects is not None:
                        try:
                            reallocated = int(scsi_defects)
                        except (ValueError, TypeError):
                            reallocated = 0

                    scsi_errors = smart_data.get("scsi_error_counter_log", {})
                    if scsi_errors:
                        read_uncorr = scsi_errors.get("read", {}).get("total_uncorrected_errors", 0)
                        write_uncorr = scsi_errors.get("write", {}).get("total_uncorrected_errors", 0)
                        verify_uncorr = scsi_errors.get("verify", {}).get("total_uncorrected_errors", 0)
                        uncorrectable = read_uncorr + write_uncorr + verify_uncorr

                    # SCSI Temperature Log Page fallback
                    if temp == 0:
                        temp = smart_data.get("scsi_temperature", {}).get("current", 0)

                # ---------------------------------------------------------
                # 4. NVMe Health Log Telemetry
                # ---------------------------------------------------------
                elif interface_type == "NVME":
                    nvme_log = smart_data.get("nvme_smart_health_information_log", {})
                    if nvme_log:
                        media_err = nvme_log.get("media_errors", 0)
                        crit_warn = nvme_log.get("critical_warning", 0) > 0
                        poh = nvme_log.get("power_on_hours", 0)
                        used_pct = nvme_log.get("percentage_used", 0)
                        wear_rem = max(0, 100 - used_pct)
                        if not temp:
                            temp = nvme_log.get("temperature", 0)

                if not poh:
                    poh = smart_data.get("power_on_time", {}).get("hours", 0)

                disks.append(
                    DiskTelemetry(
                        name=name,
                        device_path=path,
                        serial=serial.strip(),
                        model=model.strip(),
                        drive_type=drive_type,
                        interface_type=interface_type,
                        pool=assigned_pool,
                        capacity_bytes=size,
                        capacity_human=f"{round(size / (1024**3), 1)} GB" if size < (1024**4) else f"{round(size / (1024**4), 2)} TB",
                        temperature_c=temp,
                        smart_status="PASSED" if smart_passed else "FAILED",
                        reallocated_sectors=reallocated,
                        current_pending_sectors=pending,
                        offline_uncorrectable=uncorrectable,
                        udma_crc_errors=udma_crc,
                        media_errors=media_err,
                        critical_warning=crit_warn,
                        power_on_hours=poh,
                        wear_level_remaining=wear_rem,
                        last_test_age_days=0,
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
        """Queries smartctl JSON representation with automatic SCSI/SAS fallback."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "smartctl", "-j", "-a", device_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            data = json.loads(stdout.decode("utf-8", errors="replace"))
            if data and data.get("serial_number"):
                return data
        except Exception:
            pass

        # Explicit SCSI/SAS device type query fallback
        try:
            proc = await asyncio.create_subprocess_exec(
                "smartctl", "-j", "-a", "-d", "scsi", device_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            return json.loads(stdout.decode("utf-8", errors="replace"))
        except Exception:
            return {}
