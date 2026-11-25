"""
src/hal/live.py
Hardware Abstraction Layer implementation querying live Linux block devices,
smartctl (SATA, SAS/SCSI, NVMe), and OpenZFS pool status.
Updated with vendor-aware decoding for packed SMART attributes (POH and Command Timeouts)
and automated detection of per-drive illumination modes (SES locate vs. Pin 11 strobe).
"""

import json
import logging
import asyncio
import shutil
import os
import re
from pathlib import Path
from typing import List, Dict, Any, Optional
from src.hal.base import StorageHardwareBackend, DiskTelemetry, PoolTelemetry, VdevNode

logger = logging.getLogger("multireport.hal.live")


def normalize_serial(serial: str) -> str:
    """Normalizes drive serials, stripping non-printable characters and Seagate 20-byte SAS VPD padding."""
    if not serial:
        return ""
    clean = re.sub(r'^[^\w]+', '', str(serial).strip())
    clean = re.sub(r'[^\w\-]', '', clean).upper()
    if len(clean) == 20:
        if clean[8:12] == "0000" or clean[8:13] == "00000":
            return clean[:8]
    return clean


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
        enc_root = Path("/sys/class/enclosure")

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

                assigned_pool = pool_map.get(name, "")

                smart_data = await self.get_raw_smart(path) if not is_standby else {}
                smart_passed = smart_data.get("smart_status", {}).get("passed", True)
                temp = smart_data.get("temperature", {}).get("current", 0)

                smart_serial = (smart_data.get("serial_number") or "").strip()
                serial = self._resolve_serial(name, smart_serial, raw_lsblk_serial)

                smart_model = (
                    smart_data.get("model_name")
                    or smart_data.get("scsi_model_name")
                    or smart_data.get("scsi_product")
                )
                if smart_model:
                    model = smart_model.strip()
                elif not model:
                    model = "Generic Device"

                # Protocol disambiguation
                sys_vendor = ""
                v_file = Path(f"/sys/block/{name}/device/vendor")
                if v_file.exists():
                    try:
                        sys_vendor = v_file.read_text(encoding="utf-8", errors="replace").strip().upper()
                    except Exception:
                        pass

                has_ata_indicators = (
                    sys_vendor == "ATA"
                    or "ata_version" in smart_data
                    or "sata_version" in smart_data
                )
                is_true_sas = (
                    (transport == "sas" or sys_vendor in ("SEAGATE", "HGST", "TOSHIBA", "WDC"))
                    and not has_ata_indicators
                )

                if "nvme" in name or transport == "nvme":
                    drive_type = "NVME"
                    interface_type = "NVME"
                elif is_true_sas:
                    drive_type = "HDD" if is_rotational else "SSD"
                    interface_type = "SAS"
                elif transport == "usb":
                    drive_type = "HDD" if is_rotational else "SSD"
                    interface_type = "USB"
                else:
                    drive_type = "HDD" if is_rotational else "SSD"
                    interface_type = "SATA"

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
                    if drive_type != "NVME" and "DOM" not in model.upper() and "SATADOM" not in model.upper():
                        has_led = True
                        illum_mode = "inband_pin11"
                    else:
                        has_led = False
                        illum_mode = "none"

                # TLER Probing
                tler_disp = "N/A"
                tler_r, tler_w = None, None

                if interface_type == "SATA" and not is_standby:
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
                elif interface_type == "SAS":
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

                reallocated = 0
                pending = 0
                uncorrectable = 0
                udma_crc = 0
                media_err = 0
                poh = 0
                crit_warn = False
                wear_rem = None
                scsi_phy_errors = 0
                helium_lvl: Optional[int] = None
                cmd_timeouts = 0

                # 1. First probe smartctl's vendor-normalized power_on_time hours
                normalized_hours = smart_data.get("power_on_time", {}).get("hours")
                if normalized_hours is not None:
                    try:
                        poh = int(normalized_hours)
                    except (ValueError, TypeError):
                        poh = 0

                if interface_type == "SATA":
                    ata_table = smart_data.get("ata_smart_attributes", {}).get("table", [])
                    for attr in ata_table:
                        attr_id = attr.get("id")
                        raw_val = attr.get("raw", {}).get("value", 0)
                        if attr_id == 5:
                            reallocated = raw_val
                        elif attr_id == 9:
                            if not poh:
                                if raw_val > 1000000:
                                    clean_poh = raw_val & 0xFFFFFFFF
                                    poh = (clean_poh & 0xFFFF) if clean_poh > 1000000 else clean_poh
                                else:
                                    poh = raw_val
                        elif attr_id in (16, 22):
                            h_val = attr.get("value")
                            if h_val is not None:
                                helium_lvl = int(h_val)
                            elif raw_val > 0:
                                helium_lvl = int(raw_val)
                        elif attr_id == 188:
                            if raw_val > 0xFFFF:
                                cmd_timeouts = raw_val & 0xFFFF
                            else:
                                cmd_timeouts = raw_val
                        elif attr_id == 197:
                            pending = raw_val
                        elif attr_id == 198:
                            uncorrectable = raw_val
                        elif attr_id == 199:
                            udma_crc = raw_val
                        elif attr_id in (177, 231, 233):
                            wear_rem = attr.get("value", 100)

                elif interface_type == "SAS":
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

                    if temp == 0:
                        temp = smart_data.get("scsi_temperature", {}).get("current", 0)

                    try:
                        phy_proc = await asyncio.create_subprocess_exec(
                            "smartctl", "-l", "sasphy", path,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE
                        )
                        phy_out, _ = await phy_proc.communicate()
                        phy_txt = phy_out.decode("utf-8", errors="replace")
                        inv_dw = sum(int(x) for x in re.findall(r'Invalid DWORD count:\s*(\d+)', phy_txt))
                        disp = sum(int(x) for x in re.findall(r'Running disparity error count:\s*(\d+)', phy_txt))
                        sync = sum(int(x) for x in re.findall(r'Loss of DWORD synchronization count:\s*(\d+)', phy_txt))
                        scsi_phy_errors = inv_dw + disp + sync
                    except Exception:
                        pass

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
                        is_standby=is_standby,
                        tler_status=tler_disp,
                        tler_read_seconds=tler_r,
                        tler_write_seconds=tler_w,
                        logical_sector_size=log_bs,
                        physical_sector_size=phys_bs,
                        scsi_grown_defects=reallocated if is_true_sas else 0,
                        scsi_phy_errors=scsi_phy_errors,
                        helium_level=helium_lvl,
                        command_timeouts=cmd_timeouts,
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
        """Queries smartctl JSON representation with automatic SCSI/SAT fallback."""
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

        try:
            proc = await asyncio.create_subprocess_exec(
                "smartctl", "-j", "-a", "-d", "sat", device_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, _ = await proc.communicate()
            data = json.loads(stdout.decode("utf-8", errors="replace"))
            if data and data.get("serial_number"):
                return data
        except Exception:
            pass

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
