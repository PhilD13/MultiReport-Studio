# SAS vs. SATA Protocol Diagnostics

Enterprise storage servers frequently mix SATA and SAS drives on the same backplane. These protocols report health through entirely different registers.

## SATA (ATA) Attributes
- **Attribute 05**: Reallocated Sectors Count (Sectors mapped to factory spares).
- **Attribute 197**: Current Pending Sector Count (Unstable sectors awaiting remap).
- **Attribute 198**: Offline Uncorrectable Sectors.
- **Attribute 199**: UltraDMA CRC Error Count (Damaged SATA cable or backplane trace).

## SAS (SCSI) Error Logs
SAS drives **do not use numbered ATA attributes**:
- **SCSI Grown Defect List**: The true hardware reallocated sector count (`scsi_grown_defect_list`).
- **SCSI Error Counter Log**: Cumulative uncorrected read, write, and verify errors (`scsi_error_counter_log`).
- **Registers 197 & 199**: Displayed as `—` because SAS manages pending remaps in firmware and communicates over serial PHY links rather than UltraDMA.
