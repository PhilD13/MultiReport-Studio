#!/usr/bin/env python3
import os
import sys
import subprocess
import re

# Ensure script runs with root/sudo privileges
if os.geteuid() != 0:
    print("Please run this script with sudo (e.g., sudo python3 map_disks.py)")
    sys.exit(1)

print("Scanning system HBAs for backplane slots and serial numbers...")
print("------------------------------------------------------------------")

hba_serials = set()

def get_command_path(cmd):
    """Checks if a command is available in the system path."""
    path = subprocess.run(["which", cmd], capture_output=True, text=True)
    return cmd if path.returncode == 0 else None

def process_lsi_tool(tool):
    global hba_serials
    list_proc = subprocess.run([tool, "list"], capture_output=True, text=True)
    if list_proc.returncode != 0:
        return

    # Dynamically extract all numeric controller indexes from tool list
    indexes = re.findall(r'^\s*(\d+)\s+', list_proc.stdout, re.MULTILINE)

    for index in indexes:
        display_proc = subprocess.run([tool, index, "display"], capture_output=True, text=True)
        if display_proc.returncode != 0:
            continue

        # Skip empty controllers that aren't handling disks
        if "Serial" not in display_proc.stdout:
            continue

        print(f"Active Controller found via {tool} -> Index: {index}")
        print("==================================================================")

        # Dynamic chassis indicator: see if maximum reported slots cross 11
        is_large_backplane = any(int(slot) > 11 for slot in re.findall(r'Slot\s*#\s*:\s*(\d+)', display_proc.stdout))

        seen_keys = set()
        blocks = re.split(r'(Device is a Hard disk|Enclosure information)', display_proc.stdout)

        for i in range(1, len(blocks), 2):
            block_content = blocks[i+1] if (i+1) < len(blocks) else ""

            enc_match = re.search(r'Enclosure\s*#\s*:\s*(\d+)', block_content)
            slot_match = re.search(r'Slot\s*#\s*:\s*(\d+)', block_content)
            model_match = re.search(r'Model Number\s*:\s*(.*)', block_content)
            serial_match = re.search(r'Serial (?:No|Number)\s*:\s*(.*)', block_content)

            if enc_match and slot_match and model_match and serial_match:
                enc = enc_match.group(1).strip()
                slot = int(slot_match.group(1).strip())
                model = model_match.group(1).strip()
                serial = serial_match.group(1).strip()

                if not serial or serial == "N/A":
                    serial = f"N/A-{slot}"

                # De-duplicate dual-path multi-links to the same bay
                unique_key = f"{enc}_{slot}_{serial}"
                if unique_key in seen_keys:
                    continue
                seen_keys.add(unique_key)

                # Geometry Logic Math
                if enc == "2":
                    rows = 6 if is_large_backplane else 3
                    col_num = (slot // rows) + 1
                    row_num = (slot % rows) + 1
                    phys_pos = f"Front Bay -> Col {col_num}, Row {row_num}"
                elif enc == "1":
                    # Internal 4-bay layout handler
                    internal_slot = slot - 4 + 1 if slot >= 4 else slot + 1
                    phys_pos = f"Internal Mid-Chassis Bay: {internal_slot}"
                elif enc == "3":
                    rows = 3
                    col_num = (slot // rows) + 1
                    row_num = (slot % rows) + 1
                    phys_pos = f"Rear Bay -> Col {col_num}, Row {row_num}"
                else:
                    phys_pos = f"Slot: {slot}"

                if "SAS2X" in model or "SAS3x" in model:
                    phys_pos = "Expander Internal Chip"

                display_serial = "N/A" if serial.startswith("N/A-") else serial
                if display_serial != "N/A":
                    hba_serials.add(display_serial)

                print(f"  -> Slot Address [Enc: {enc}, Slot: {slot}] ({phys_pos}) | Model: {model} | Serial: {display_serial}")
        print()

# Process SAS2 controllers if available
sas2_cmd = get_command_path("sas2ircu")
if sas2_cmd:
    process_lsi_tool(sas2_cmd)

# Process SAS3 controllers if available
sas3_cmd = get_command_path("sas3ircu")
if sas3_cmd:
    process_lsi_tool(sas3_cmd)


# ==================================================================
# Motherboard/Onboard Direct-Attached Drive Detection
# ==================================================================
print("Checking Motherboard Onboard SATA/NVMe (Non-HBA) Connections...")
print("==================================================================")

try:
    block_devices = os.listdir('/sys/block/')
except FileNotFoundError:
    block_devices = []

mb_drives_found = 0

for dev_name in sorted(block_devices):
    if not (dev_name.startswith('sd') or dev_name.startswith('nvme')):
        continue
    if re.match(r'^(loop|dm-|md)', dev_name):
        continue

    smart_proc = subprocess.run(["smartctl", "-i", f"/dev/{dev_name}"], capture_output=True, text=True)
    if smart_proc.returncode != 0:
        continue

    model = ""
    serial = ""
    for line in smart_proc.stdout.splitlines():
        if "Device Model:" in line or "Model Number:" in line:
            model = line.split(":", 1)[1].strip()
        if "Serial Number:" in line:
            serial = line.split(":", 1)[1].strip()

    if serial:
        is_duplicate = False
        for hba_s in hba_serials:
            if hba_s in serial or serial in hba_s:
                is_duplicate = True
                break

        if not is_duplicate:
            print(f"  -> OS Device: /dev/{dev_name} (Direct Motherboard SATA/Rear Kit) | Model: {model} | Serial: {serial}")
            mb_drives_found += 1

# If no drives were flagged as onboard fallback paths, explicitly output None
if mb_drives_found == 0:
    print("  -> None found")
print()
