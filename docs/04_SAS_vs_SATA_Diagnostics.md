# SAS vs. SATA Protocol Diagnostics & Firmware Rules

Enterprise storage arrays frequently mix SATA and SAS drives across the same SAS expander backplane. These protocols handle drive health, error reporting, and timeout recovery through completely different microcode architectures.

---

## 1. The ATA (SATA) Attribute Architecture

SATA drives communicate using the ATA/ATAPI Command Set. Health is tracked via numbered S.M.A.R.T. registers (Attributes 1 through 254):

* **Attribute 05 (Reallocated_Sector_Ct)**: Count of physical sectors that failed verification and were remapped to spare reserve tracks.
* **Attribute 197 (Current_Pending_Sector)**: "Weak" or unstable sectors awaiting reallocation. A drive *cannot* reallocate a pending sector during a read; it requires a subsequent **WRITE** command to test the surface and trigger reallocation.
* **Attribute 198 (Offline_Uncorrectable)**: Uncorrectable read errors encountered during background offline routines.
* **Attribute 199 (UDMA_CRC_Error_Count)**: Communication checksum errors between the drive controller and the HBA. Almost always caused by a damaged SATA cable, loose backplane caddy connection, or backplane trace noise. **Drive firmware never resets Attribute 199 to 0.**

### Manufacturer Quirks & Multi-Word Register Packing
Modern drive vendors often pack multiple metrics into a single 48-bit ATA raw integer:

* **Seagate Attribute 188 (`Command_Timeout`)**:
  - Raw value is a 48-bit integer packing three 16-bit words: `Word 1 (Total Timeouts) | Word 2 (>5s Timeouts) | Word 3 (>7s Timeouts)`.
  - Example raw value: `219,046,674,483` (`0x3300330033`). Un-patched monitoring tools report 219 billion timeouts.
  - MultiReport Studio applies a bitwise mask (`raw & 0xFFFF`), accurately extracting **51 timeouts**.
* **Seagate Attribute 9 (`Power_On_Hours`)**:
  - Older Exos/IronWolf firmware packs high-order millisecond or timestamp words into the upper 32 bits, causing tools to report trillions of hours.
  - MultiReport Studio strips the high-order bits, restoring the true operational runtime (e.g. `46,025 hrs`).

---

## 2. The SCSI (SAS) Error Architecture

SAS drives **do not use numbered ATA attributes**. If a diagnostic tool tries to read "Attribute 05" on a SAS drive, it will return nothing. SAS drives report health via standardized SCSI Log Pages:

* **SCSI Grown Defect List (G-List)**:
  - Accessible via `smartctl -x` or SCSI Log Page `0x37`.
  - Represents the true hardware reallocated sector count on SAS drives.
  - MultiReport Studio automatically maps the G-List count into the *Realloc* column for SAS drives.
* **SCSI Error Counter Log (Log Page 0x03)**:
  - Tracks cumulative uncorrected errors across three distinct operations: **Read**, **Write**, and **Verify**.
  - MultiReport Studio sums these counters to compute the *Uncorrectable* metric.
* **SAS PHY Event Counters (Log Page 0x18)**:
  - Tracks physical link degradation across the serial SAS bus: Invalid DWORD counts, Running Disparity errors, and Loss of DWORD Synchronization.
  - MultiReport Studio flags elevated PHY errors with a yellow `[PHY Errors]` micro-badge.

> **Why do SAS drives show "—" for Pending (197) and UDMA CRC (199)?**
> SAS drives do not have SATA UltraDMA links (they communicate over point-to-point serial differential PHY pairs) and their firmware handles pending sector remaps internally without exposing an ATA pending queue. Showing `—` is protocol-accurate.

---

## 3. SCT ERC / TLER (Error Recovery Control)

In a ZFS array, drive timeout behavior is critical to pool stability:

### The Consumer SATA Timeout Hazard:
* When a desktop/consumer SATA drive encounters a weak sector, its default firmware enters a deep recovery loop, retrying the read for **30 to 120+ seconds**.
* Linux and ZFS expect a response within **8 to 10 seconds**.
* When the drive fails to respond, ZFS assumes the drive is dead, marks it `FAULTED`, and drops it from the vdev.

### The Enterprise Solution:
* **TLER (Time-Limited Error Recovery)** / **ERC (Error Recovery Control)** commands the drive to give up on a failed read within **7.0 seconds**.
* The drive immediately reports an uncorrectable read error to ZFS.
* ZFS uses parity from the remaining vdev members to recalculate the missing data in milliseconds, and issues a **WRITE** back to the drive.
* That write prompts the drive to rewrite or remap the bad block, keeping the vdev 100% online.

MultiReport Studio audits SCT ERC across all SATA drives:
* **Active**: `ACTIVE (7.0s R / 7.0s W)` (Safe for ZFS).
* **Disabled**: `DISABLED` (High risk of vdev dropouts during bad sector encounters; flagged with `[TLER: OFF]`).
* **Auto-Enforce**: Under **Configuration -> Global Drive Thresholds**, enabling *TLER Auto-Enforce* commands MultiReport Studio to automatically configure 7.0s limits across all supported SATA drives on startup and schedule.
