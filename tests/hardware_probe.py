#!/usr/bin/env python3
"""
tests/hardware_probe.py
Comprehensive diagnostic probe for TrueNAS SCALE and Linux storage systems.

Layers:
  1. SCSI Enclosure Services (SES) & Sysfs Enclosure Tree (Supermicro BPN- signature)
  2. SAS Expander Hierarchy & Cascading (Chained Front-to-Rear Expanders)
  3. Storage Controllers & Standby Chip Audit (Filters Idle Onboard RAID Chips)
  4. Protocol Disambiguation, SCT ERC / TLER Probing & Drive Health
  5. OpenZFS Scrub/Resilver Progress, ashift Mismatches & ARC Telemetry
"""

import os
import re
import sys
import json
import socket
import shutil
import subprocess
from pathlib import Path
from datetime import datetime
from typing import Dict, List, Any, Optional, Tuple

IS_TTY = sys.stdout.isatty()
C_BLUE = "\033[94m" if IS_TTY else ""
C_CYAN = "\033[96m" if IS_TTY else ""
C_GREEN = "\033[92m" if IS_TTY else ""
C_YELLOW = "\033[93m" if IS_TTY else ""
C_RED = "\033[91m" if IS_TTY else ""
C_BOLD = "\033[1m" if IS_TTY else ""
C_DIM = "\033[2m" if IS_TTY else ""
C_RESET = "\033[0m" if IS_TTY else ""


def log_section(title: str):
    print(f"\n{C_BOLD}{C_BLUE}{'=' * 78}{C_RESET}")
    print(f"{C_BOLD}{C_BLUE}[*] {title}{C_RESET}")
    print(f"{C_BOLD}{C_BLUE}{'=' * 78}{C_RESET}")


def log_item(badge: str, label: str, val: str = "", color: str = C_GREEN):
    val_str = f" {C_BOLD}{val}{C_RESET}" if val else ""
    print(f"  {color}[{badge}]{C_RESET} {label}:{val_str}")

def ensure_root_privileges() -> bool:
    """
    Verifies elevated privileges. If running as a non-root user, checks for
    passwordless sudo or interactively prompts for sudo credentials once via 'sudo -v'.
    """
    if os.geteuid() == 0:
        return True  # Running as root (inside Docker or via sudo)

    if not shutil.which("sudo"):
        print(f"  {C_RED}[!] 'sudo' utility not found and script is not running as root.{C_RESET}")
        return False

    # 1. Check if passwordless sudo or cached credentials are ready
    try:
        check = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=3)
        if check.returncode == 0:
            print(f"  {C_GREEN}[✓] Sudo access is ready (passwordless / active session).{C_RESET}\n")
            return True
    except Exception:
        pass

    # 2. Sudo requires authentication: prompt the user once interactively
    print(f"  {C_YELLOW}[!] Root elevation is required for raw drive inspection (smartctl ioctls).{C_RESET}")
    print(f"  {C_CYAN}[?] Please enter your sudo password below to continue:{C_RESET}")
    try:
        # Connects directly to terminal TTY for password entry
        auth = subprocess.run(["sudo", "-v"])
        if auth.returncode == 0:
            print(f"  {C_GREEN}[✓] Sudo authentication successful.{C_RESET}\n")
            return True
        else:
            print(f"\n  {C_RED}[!] Sudo authentication failed or cancelled.{C_RESET}")
            return False
    except Exception as e:
        print(f"\n  {C_RED}[!] Error invoking sudo: {e}{C_RESET}")
        return False

def run_cmd(cmd: List[str], timeout: int = 6) -> Tuple[int, str]:
    """Runs a command with timeout. Automatically prepends sudo if run as non-root."""
    if os.geteuid() != 0 and shutil.which("sudo"):
        cmd = ["sudo", "-n"] + cmd

    binary = shutil.which(cmd[0])
    if not binary:
        return -127, f"Binary not found: {cmd[0]}"

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        combined = f"{out}\n{err}".strip() if err and out else (out or err)
        return proc.returncode, combined
    except subprocess.TimeoutExpired:
        return -1, f"Timeout after {timeout}s: {' '.join(cmd)}"
    except Exception as e:
        return -2, str(e)


# =====================================================================
# AUTHORITATIVE SERIAL NUMBER RESOLVER
# =====================================================================
def resolve_drive_serial(dev_name: str) -> str:
    """Extracts true drive serial number using sysfs VPD Page 0x80, lsblk, and udev."""
    for p in (
        Path(f"/sys/block/{dev_name}/device/vpd_pg80"),
        Path(f"/sys/class/block/{dev_name}/device/vpd_pg80"),
    ):
        if p.exists():
            try:
                raw = p.read_bytes()
                if len(raw) >= 4 and raw[1] == 0x80:
                    length = int.from_bytes(raw[2:4], "big")
                    sn = raw[4:4 + length].decode("ascii", errors="replace").strip()
                    if sn and sn.isprintable():
                        if len(sn) == 20 and sn[8:13] == "00000":
                            return sn[:8]
                        return sn
            except Exception:
                pass

    for sf in (
        Path(f"/sys/block/{dev_name}/device/serial"),
        Path(f"/sys/block/{dev_name}/device/device/serial"),
    ):
        if sf.exists():
            try:
                val = sf.read_text().strip()
                if val:
                    return val
            except Exception:
                pass

    rc, out = run_cmd(["lsblk", "-d", "-n", "-o", "SERIAL", f"/dev/{dev_name}"])
    if rc == 0 and out.strip() and out.strip().upper() != "UNKNOWN_SERIAL":
        return out.strip().splitlines()[0]

    return "—"


# =====================================================================
# BLOCK DEVICE & SCSI TOPOLOGY MAPPER
# =====================================================================
def get_block_device_map() -> Dict[str, Dict[str, Any]]:
    dev_map = {}
    block_dir = Path("/sys/block")
    if not block_dir.exists():
        return dev_map

    for entry in sorted(block_dir.iterdir()):
        name = entry.name
        if not (name.startswith("sd") or name.startswith("nvme")):
            continue
        if re.search(r'(p\d+$|\d+$)', name) and name.startswith("sd"):
            continue
        if re.search(r'p\d+$', name) and name.startswith("nvme"):
            continue

        dev_path = f"/dev/{name}"
        sys_dev = entry / "device"
        hbtl = ""
        host_num = -1
        target_num = -1
        vendor = ""
        model = ""

        if sys_dev.exists():
            resolved = str(sys_dev.resolve())
            m = re.search(r'/([0-9]+):([0-9]+):([0-9]+):([0-9]+)', resolved)
            if m:
                hbtl = f"{m.group(1)}:{m.group(2)}:{m.group(3)}:{m.group(4)}"
                host_num = int(m.group(1))
                target_num = int(m.group(3))

            v_file = sys_dev / "vendor"
            if v_file.exists():
                vendor = v_file.read_text().strip()
            m_file = sys_dev / "model"
            if m_file.exists():
                model = m_file.read_text().strip()

        serial = resolve_drive_serial(name)

        dev_map[name] = {
            "dev_path": dev_path,
            "hbtl": hbtl,
            "host": host_num,
            "target": target_num,
            "serial": serial,
            "sysfs_vendor": vendor,
            "sysfs_model": model,
            "sysfs_path": str(entry.resolve()),
        }
    return dev_map


# =====================================================================
# LAYER 1: ENCLOSURE SERVICES & SLED TOPOLOGY CORRELATION
# =====================================================================
def probe_ses_enclosures(dev_map: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    log_section("LAYER 1: SCSI Enclosure Services & Sysfs Enclosure Tree")
    enc_root = Path("/sys/class/enclosure")
    results = {"sysfs_enclosures": [], "slot_assignments": {}}

    if not enc_root.exists():
        log_item("!", "Sysfs Enclosures", "Not present (/sys/class/enclosure)", C_YELLOW)
        return results

    enclosure_dirs = [p for p in enc_root.iterdir() if p.is_dir()]
    if not enclosure_dirs:
        log_item("•", "Enclosure Devices", "No SES enclosures detected in sysfs", C_CYAN)
        return results

    for enc_dir in sorted(enclosure_dirs):
        enc_id = enc_dir.name
        m_host = re.match(r'^([0-9]+):', enc_id)
        enc_host_num = int(m_host.group(1)) if m_host else -1

        wwn = (enc_dir / "id").read_text().strip() if (enc_dir / "id").exists() else "Unknown"
        components = (enc_dir / "components").read_text().strip() if (enc_dir / "components").exists() else "?"

        vendor = ""
        model = ""
        dev_sysfs = enc_dir / "device"
        if (dev_sysfs / "vendor").exists():
            vendor = (dev_sysfs / "vendor").read_text().strip()
        if (dev_sysfs / "model").exists():
            model = (dev_sysfs / "model").read_text().strip()

        is_ahci_sgpio = "AHCI SGPIO" in model or "AHCI SGPIO" in vendor
        is_sas_expander = "SAS3" in model or "SAS2" in model or "LSI" in vendor or "BPN" in model.upper()

        badge_col = C_GREEN if is_sas_expander else (C_CYAN if is_ahci_sgpio else C_BLUE)
        log_item("•", f"Enclosure {enc_id}", f"{vendor} {model} (WWN: {wwn}, Components: {components})", badge_col)

        slots_found = []
        for slot_dir in sorted(enc_dir.iterdir()):
            if not slot_dir.is_dir():
                continue

            slot_file = slot_dir / "slot"
            hw_slot_idx = int(slot_file.read_text().strip()) if slot_file.exists() and slot_file.read_text().strip().isdigit() else -1

            dev_symlink = slot_dir / "device"
            block_dev = ""

            if dev_symlink.exists():
                try:
                    resolved = dev_symlink.resolve()
                    block_match = re.search(r'/block/([a-z0-9]+)$', str(resolved))
                    if block_match:
                        block_dev = f"/dev/{block_match.group(1)}"
                    else:
                        for b in resolved.glob("block/*"):
                            block_dev = f"/dev/{b.name}"
                except Exception:
                    pass

            if hw_slot_idx >= 0 or block_dev:
                slots_found.append({
                    "raw_name": slot_dir.name,
                    "slot_number": hw_slot_idx,
                    "attached_block_device": block_dev,
                })
                if block_dev:
                    results["slot_assignments"][block_dev] = f"{model or vendor} [{enc_id}] - Slot {hw_slot_idx:02d}"

        print(f"      {C_DIM}↳ Discovered {len(slots_found)} physical bay slots:{C_RESET}")
        for s in slots_found:
            dev_str = f"{C_BOLD}{C_GREEN}{s['attached_block_device']}{C_RESET}" if s['attached_block_device'] else f"{C_DIM}Empty{C_RESET}"
            print(f"        • {s['raw_name']:<10} (HW Slot {s['slot_number']:>2}) -> {dev_str}")

        results["sysfs_enclosures"].append({
            "enclosure_id": enc_id,
            "host_num": enc_host_num,
            "vendor": vendor,
            "model": model,
            "slots": slots_found
        })

    # -------------------------------------------------------------
    # RESOLVE LSI DIRECT-ATTACHED TARGETS (NEO 4 INTERNAL MID SLEDS)
    # -------------------------------------------------------------
    lsi_expander_hosts = {e["host_num"] for e in results["sysfs_enclosures"] if "SAS" in e["model"] or "LSI" in e["vendor"]}
    for d_name, d_info in dev_map.items():
        dev_path = d_info["dev_path"]
        if dev_path not in results["slot_assignments"] and d_info["host"] in lsi_expander_hosts:
            if 0 <= d_info["target"] <= 3:
                loc_label = f"Inside Top Sleds (4 Bays) - Sled {d_info['target']:02d} (Direct Cable)"
                results["slot_assignments"][dev_path] = loc_label

    return results


# =====================================================================
# LAYER 2: SAS EXPANDER TOPOLOGY & CASCADING (THE "OWEN" CASE)
# =====================================================================
def probe_sas_expanders() -> Dict[str, Any]:
    log_section("LAYER 2: SAS Expander Hierarchy & Cascading")
    exp_root = Path("/sys/class/sas_expander")
    results = {"expanders": []}

    if not exp_root.exists():
        log_item("•", "SAS Expanders", "None detected (/sys/class/sas_expander)", C_CYAN)
        return results

    expander_dirs = [p for p in exp_root.iterdir() if p.is_dir()]
    if not expander_dirs:
        log_item("•", "SAS Expanders", "No active expander chips (Direct-wired passive backplane or SATA)", C_CYAN)
        return results

    for exp in sorted(expander_dirs):
        prod_id = (exp / "product_id").read_text().strip() if (exp / "product_id").exists() else "Unknown"
        vendor = (exp / "vendor_id").read_text().strip() if (exp / "vendor_id").exists() else "Unknown"
        real_path = str(exp.resolve())
        parents = re.findall(r'(expander-[0-9]+:[0-9]+)', real_path)

        is_cascaded = len(parents) > 1 and parents[-1] == exp.name
        parent_name = parents[-2] if is_cascaded else "Host HBA"
        role = "Secondary / Rear (Cascaded)" if is_cascaded else "Primary / Front (Direct)"

        log_item("✓", f"{exp.name} ({vendor} {prod_id})", f"Role: {role} | Parent: {parent_name}", C_YELLOW if is_cascaded else C_GREEN)
        results["expanders"].append({
            "name": exp.name,
            "vendor": vendor,
            "product_id": prod_id,
            "is_cascaded": is_cascaded,
            "parent": parent_name
        })

    return results


# =====================================================================
# LAYER 3: STORAGE CONTROLLERS & STANDBY AUDIT (THE "NEO" CASE)
# =====================================================================
def probe_storage_controllers(dev_map: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    log_section("LAYER 3: Storage Controllers & Standby Chip Audit")
    results = {"controllers": []}

    rc, lspci_out = run_cmd(["lspci", "-nn", "-D", "-k"])
    if rc == 0:
        for line in lspci_out.splitlines():
            if re.search(r'\[010[4678]\]', line):
                bdf = line.split()[0]
                driver_m = re.search(r'Kernel driver in use:\s*([a-zA-Z0-9_\-]+)', line)
                driver = driver_m.group(1) if driver_m else "None"

                drives_on_card = sum(1 for d in dev_map.values() if bdf in d.get("sysfs_path", ""))
                is_standby = (drives_on_card == 0 and "raid" in line.lower())
                stat_col = C_YELLOW if is_standby else C_GREEN
                stat_str = "Standby/Idle (0 Drives)" if is_standby else f"Active ({drives_on_card} Drives, Driver: {driver})"

                log_item("•", f"PCI {bdf}", f"{line[len(bdf):].split('Kernel')[0].strip()} -> {stat_str}", stat_col)
                results["controllers"].append({
                    "bdf": bdf,
                    "driver": driver,
                    "drives": drives_on_card,
                    "is_standby": is_standby
                })

    return results


# =====================================================================
# LAYER 4: PROTOCOL DISAMBIGUATION & TLER / ERC PROBING
# =====================================================================
def probe_drive_diagnostics(dev_map: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    log_section("LAYER 4: Protocol Disambiguation, SCT ERC / TLER & Health")
    drive_records = []

    for name, d_info in dev_map.items():
        dev_path = d_info["dev_path"]
        serial = d_info["serial"]
        rec: Dict[str, Any] = {"name": name, "device": dev_path, "hbtl": d_info["hbtl"], "serial": serial}

        rc_stdby, _ = run_cmd(["smartctl", "-n", "standby,q", "-i", dev_path], timeout=4)
        is_standby = bool(rc_stdby & 2)
        rec["is_standby"] = is_standby

        if is_standby:
            log_item("💤", f"{dev_path} [STANDBY]", "Low-power idle state preserved", C_YELLOW)
            drive_records.append(rec)
            continue

        rc_info, info_out = run_cmd(["smartctl", "-i", dev_path], timeout=5)

        has_ata = any(x in info_out for x in ("ATA Version is:", "SATA Version is:", "Device Model:", "Vendor:               ATA"))
        sys_vendor = d_info["sysfs_vendor"].upper()
        if "nvme" in name:
            protocol = "NVME"
        elif has_ata or sys_vendor == "ATA":
            protocol = "SATA"
        elif "Transport protocol:   SAS" in info_out or sys_vendor in ("SEAGATE", "HGST", "TOSHIBA", "WDC"):
            protocol = "SAS"
        else:
            protocol = "SATA"

        model = d_info["sysfs_model"]
        m_mod = re.search(r'(?:Device Model|Model Number|Product):\s*(.*)', info_out)
        if m_mod:
            model = m_mod.group(1).strip()

        rec.update(protocol=protocol, model=model)

        # -------------------------------------------------------------
        # SCT ERC / TLER Probe (Auto-Trying SAT Pass-Through Variants)
        # -------------------------------------------------------------
        tler_display = "N/A"

        if protocol == "SATA":
            chosen_out = ""
            err_message = ""

            for probe_cmd in (
                ["smartctl", "-l", "scterc", dev_path],
                ["smartctl", "-d", "sat", "-l", "scterc", dev_path],
                ["smartctl", "-d", "sat,12", "-l", "scterc", dev_path],
            ):
                rc_e, out_e = run_cmd(probe_cmd, timeout=4)
                if "Read:" in out_e:
                    chosen_out = out_e
                    break
                elif not err_message and ("failed" in out_e.lower() or "denied" in out_e.lower()):
                    err_message = out_e.splitlines()[0].strip()

            if chosen_out:
                m_r = re.search(r'Read:\s*(\d+)', chosen_out)
                m_w = re.search(r'Write:\s*(\d+)', chosen_out)
                r_sec = float(m_r.group(1)) / 10.0 if m_r else 0.0
                w_sec = float(m_w.group(1)) / 10.0 if m_w else 0.0
                if r_sec > 0 or w_sec > 0:
                    tler_display = f"ACTIVE ({r_sec}s R / {w_sec}s W)"
                else:
                    tler_display = "DISABLED (0s / Infinite Recovery)"
                rec["tler"] = {"supported": True, "read_sec": r_sec, "write_sec": w_sec, "display": tler_display}
            else:
                err_clean = err_message or "Unsupported by drive firmware"
                tler_display = f"UNSUPPORTED / LOCKED ({err_clean})"
                rec["tler"] = {"supported": False, "read_sec": 0, "write_sec": 0, "display": tler_display}

        elif protocol == "SAS":
            rc_x, x_out = run_cmd(["smartctl", "-x", dev_path], timeout=5)
            m_rtl = re.search(r'Recovery Time Limit\s*\(ms\):\s*(\d+)', x_out, re.IGNORECASE)
            if m_rtl:
                rtl_ms = int(m_rtl.group(1))
                tler_display = f"SAS RTL: {round(rtl_ms / 1000.0, 1)}s"
            else:
                tler_display = "SAS (Default FW Recovery)"
            rec["tler"] = {"supported": True, "display": tler_display}

        tler_col = C_GREEN if "ACTIVE" in tler_display or "SAS" in tler_display else (C_YELLOW if "DISABLED" in tler_display else C_DIM)
        log_item("✓", f"{dev_path:<10} [{protocol:<4}]", f"{model:<22} (S/N: {C_BOLD}{serial:<16}{C_RESET}) | TLER: {tler_col}{tler_display}{C_RESET}", C_GREEN)
        drive_records.append(rec)

    return drive_records


# =====================================================================
# LAYER 5: OPENZFS SCRUB/RESILVER & ASHIFT AUDIT
# =====================================================================
def probe_zfs_engine() -> Dict[str, Any]:
    log_section("LAYER 5: OpenZFS Scrub/Resilver & ashift Audit")
    results = {}

    arc_file = Path("/proc/spl/kstat/zfs/arcstats")
    if arc_file.exists():
        stats = {}
        for line in arc_file.read_text().splitlines():
            p = line.split()
            if len(p) >= 3 and p[2].isdigit():
                stats[p[0]] = int(p[2])
        size_gb = round(stats.get("size", 0) / (1024**3), 2)
        c_max_gb = round(stats.get("c_max", 0) / (1024**3), 2)
        hits, misses = stats.get("hits", 0), stats.get("misses", 0)
        ratio = round(hits / (hits + misses) * 100, 2) if (hits + misses) > 0 else 100.0
        log_item("✓", "ZFS ARC Cache", f"{size_gb} GiB / {c_max_gb} GiB | Hit Ratio: {ratio}%", C_GREEN)
        results["arc"] = {"size_gb": size_gb, "hit_ratio": ratio}

    rc_zp, zp_out = run_cmd(["zpool", "status", "-p"], timeout=5)
    if rc_zp == 0:
        current_pool = "Unknown"
        for line in zp_out.splitlines():
            s_line = line.strip()
            if s_line.startswith("pool:"):
                current_pool = s_line.split(":", 1)[1].strip()
            elif s_line.startswith("scan:"):
                if "in progress" in s_line:
                    pct_m = re.search(r'([0-9\.]+)%\s*done', s_line)
                    rate_m = re.search(r'([0-9\.]+[KMGTP]?B/s)', s_line)
                    eta_m = re.search(r'([0-9]+h[0-9]+m|[0-9]+m)\s*to go', s_line)
                    pct = pct_m.group(1) if pct_m else "?"
                    rate = rate_m.group(1) if rate_m else "?"
                    eta = eta_m.group(1) if eta_m else "?"
                    log_item("⚡", f"Active Scan on '{current_pool}'", f"{pct}% complete | Speed: {rate} | ETA: {eta}", C_YELLOW)
                else:
                    log_item("✓", f"Scan State '{current_pool}'", s_line[:80], C_GREEN)

    rc_ashift, ashift_out = run_cmd(["zpool", "get", "-Hp", "ashift"], timeout=4)
    if rc_ashift == 0:
        for line in ashift_out.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                p_name, _, a_val = parts[:3]
                log_item("✓", f"Pool '{p_name}' ashift", f"{a_val} ({2**int(a_val)} byte alignment)", C_GREEN if a_val in ("12", "13") else C_YELLOW)

    return results


# =====================================================================
# DYNAMIC PHYSICAL TOPOLOGY TABLE (ANY DRIVE COUNT)
# =====================================================================
def print_master_inventory(slot_map: Dict[str, str], drives: List[Dict[str, Any]]):
    total = len(drives)
    log_section(f"MASTER PHYSICAL TOPOLOGY & TLER INVENTORY TABLE ({total} DRIVES DETECTED)")

    print(f"\n  {C_BOLD}{'Device':<10} {'SCSI (H:B:T:L)':<16} {'Proto':<6} {'Model':<22} {'Serial':<18} {'TLER Status':<32} {'Chassis Bay Location'}{C_RESET}")
    print(f"  {'-' * 138}")

    for d in drives:
        dev = d.get("device", "—")
        hbtl = d.get("hbtl", "—")
        proto = d.get("protocol", "—")
        model = (d.get("model") or "—")[:20]
        serial = (d.get("serial") or "—")[:16]
        tler = d.get("tler", {}).get("display", "N/A")[:30]
        location = slot_map.get(dev, "Unassigned / Direct Header")

        tler_col = C_GREEN if "ACTIVE" in tler or "SAS" in tler else (C_YELLOW if "DISABLED" in tler else C_DIM)
        loc_col = C_CYAN if "Inside" in location else (C_GREEN if "SAS3" in location or "SAS2" in location else (C_BLUE if "SGPIO" in location else C_DIM))

        print(f"  {dev:<10} {hbtl:<16} {proto:<6} {model:<22} {serial:<18} {tler_col}{tler:<32}{C_RESET} {loc_col}{location}{C_RESET}")


# =====================================================================
# MAIN
# =====================================================================
def main():
    print(f"\n{C_BOLD}{C_GREEN}============================================================================")
    print(f" Multi-Report Hardware Diagnostics Probe - TrueNAS SCALE & Linux (v4.1)")
    print(f" Host: {socket.gethostname()} | Date: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"============================================================================{C_RESET}")

    if not ensure_root_privileges():
        print(f"\n{C_RED}[!] Exiting: Diagnostic probe requires root or sudo privileges.{C_RESET}\n")
        sys.exit(1)

    dev_map = get_block_device_map()
    ses_data = probe_ses_enclosures(dev_map)
    exp_data = probe_sas_expanders()
    ctrl_data = probe_storage_controllers(dev_map)
    drive_data = probe_drive_diagnostics(dev_map)
    zfs_data = probe_zfs_engine()

    print_master_inventory(ses_data.get("slot_assignments", {}), drive_data)

    out_dir = Path("/reports") if (Path("/reports").exists() and os.access("/reports", os.W_OK)) else Path("./reports")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"hardware_probe_{socket.gethostname()}.json"

    dump = {
        "timestamp": datetime.now().isoformat(),
        "hostname": socket.gethostname(),
        "device_map": dev_map,
        "ses": ses_data,
        "expanders": exp_data,
        "controllers": ctrl_data,
        "drives": drive_data,
        "zfs": zfs_data
    }

    try:
        with open(out_file, "w", encoding="utf-8") as f:
            json.dump(dump, f, indent=2)
        print(f"\n{C_BOLD}{C_GREEN}[✓] Diagnostic probe complete! JSON archived to: {out_file}{C_RESET}\n")
    except Exception as e:
        print(f"\n{C_RED}[!] Failed writing JSON to {out_file}: {e}{C_RESET}\n")


if __name__ == "__main__":
    main()
