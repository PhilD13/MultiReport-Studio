import json
import logging
import asyncio
import shutil
import os
from typing import List, Dict, Any, Optional
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry, VdevNode

logger = logging.getLogger("multireport.hal.live")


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
        """
        Discovers which physical disk belongs to which ZFS pool.
        Inspects ZFS partition membership via lsblk and zpool status.
        Returns: { 'sda': 'Pool1', 'sdb': 'Pool1', 'sdn': 'boot-pool', ... }
        """
        mapping: Dict[str, str] = {}
        try:
            # Query all partitions with FSTYPE="zfs_member"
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

        # Fallback: cross-reference with zpool status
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
                            # Strip partition numbers (e.g. sda2 -> sda, nvme0n1p2 -> nvme0n1)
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
                serial = dev.get("serial") or "UNKNOWN_SERIAL"
                model = dev.get("model") or "Generic Device"
                size = int(dev.get("size") or 0)
                is_rotational = dev.get("rota", True)
                transport = dev.get("tran", "")

                drive_type = "NVME" if "nvme" in name or transport == "nvme" else ("HDD" if is_rotational else "SSD")
                assigned_pool = pool_map.get(name, "")

                # Detailed SMART queries
                smart_data = await self.get_raw_smart(path)
                smart_passed = smart_data.get("smart_status", {}).get("passed", True)
                temp = smart_data.get("temperature", {}).get("current", 0)

                reallocated = 0
                pending = 0
                uncorrectable = 0
                udma_crc = 0
                media_err = 0
                poh = 0
                crit_warn = False
                wear_rem = None

                # 1. ATA / SATA Attributes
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

                # 2. NVMe Health Log
                nvme_log = smart_data.get("nvme_smart_health_information_log", {})
                if nvme_log:
                    media_err = nvme_log.get("media_errors", 0)
                    crit_warn = nvme_log.get("critical_warning", 0) > 0
                    poh = nvme_log.get("power_on_hours", 0)
                    used_pct = nvme_log.get("percentage_used", 0)
                    wear_rem = max(0, 100 - used_pct)
                    if not temp:
                        temp = nvme_log.get("temperature", 0)

                # 3. SAS / SCSI Devices
                scsi_defects = smart_data.get("scsi_grown_defect_list")
                if scsi_defects is not None:
                    reallocated = int(scsi_defects)

                disks.append(
                    DiskTelemetry(
                        name=name,
                        device_path=path,
                        serial=serial.strip(),
                        model=model.strip(),
                        drive_type=drive_type,
                        pool=assigned_pool,
                        capacity_bytes=size,
                        capacity_human=f"{round(size / (1024**3), 1)} GB",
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

            for line in stdout.decode("utf-8").strip().split("\n"):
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
        try:
            proc = await asyncio.create_subprocess_exec(
                "smartctl", "-j", "-a", device_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            return json.loads(stdout.decode("utf-8"))
        except Exception:
            return {}
