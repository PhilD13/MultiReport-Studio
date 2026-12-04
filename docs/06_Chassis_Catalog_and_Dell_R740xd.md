# Chassis Catalog & Enterprise Enclosure Presets

MultiReport Studio features a decoupled, data-driven chassis preset catalog supporting major enterprise storage platforms from **Supermicro**, **QNAP**, **Dell PowerEdge**, and **45Drives**.

---

## Vendor Geometry Reference

| Vendor / Platform | Numbering Progression | Origin Corner | Indexing Base |
| :--- | :--- | :--- | :--- |
| **Supermicro Standard** | **Column-Major**: Up Col 1, then right to Col 2 | **Bottom-Left** | `0`-indexed (`Slot 00`) |
| **QNAP Enterprise** | **Row-Major**: Across Row 1, then up to Row 2 | **Bottom-Left** | `1`-indexed (`Bay 01`) |
| **Dell PowerEdge** | **Row-Major**: Across Row 1, then down to Row 2 | **Top-Left** | `0`-indexed (`Bay 00`) |
| **45Drives Storinator** | **Row-Major**: Top-loading rows left-to-right | **Top-Left** | `1`-indexed (`Slot 01`) |

---

## Supported Vendor Catalog Library

### 1. Supermicro Presets
- **Supermicro SC847 4U (36-Bay)**:
  - 24 Front hot-swap bays (6 rows $\times$ 4 columns, Column-Major).
  - 12 Rear hot-swap bays (3 rows $\times$ 4 columns).
  - 2 Internal SATADOM boot slots.
- **Supermicro CSE829 2U (12+4+2)**:
  - 12 Front SAS3 hot-swap bays (3 rows $\times$ 4 columns).
  - 4 Mid-Chassis Internal Drive Sleds (under the top lid, wired to HBA targets 0–3).
  - 2 Rear Hot-Swap Boot Sleds (connected to onboard SATA headers).
- **Supermicro SC836 3U (16-Bay)**: 16 Front 3.5" hot-swap bays (4 rows $\times$ 4 columns).
- **Supermicro SC846 4U (24-Bay)**: 24 Front 3.5" hot-swap bays (6 rows $\times$ 4 columns).
- **Supermicro SC826 2U (12-Bay)**: 12 Front 3.5" hot-swap bays (3 rows $\times$ 4 columns).

### 2. QNAP Expansion Presets
- **QNAP REXP-1220U-RP 2U (12-Bay)**:
  - 12 Front 3.5" hot-swap bays (3 rows $\times$ 4 columns).
  - Row-Major numbering starting bottom-left at `Bay 01` (Top: 09..12, Mid: 05..08, Bottom: 01..04).
  - Full support for direct in-band SCSI SEND DIAGNOSTIC (`sg_ses`) locate LED actuation over `/dev/sgX`.
- **QNAP TS-879U-RP 2U (8-Bay)**: 8 Front 3.5" bays (2 rows $\times$ 4 columns, Row-Major starting bottom-left).

### 3. Dell PowerEdge R740xd Presets
- **R740xd 24SFF (All SAS/SATA/SSD)**: 24 x 2.5" front hot-swap bays (2 rows $\times$ 12 columns).
- **R740xd 24SFF (20 SAS/SATA + 4 NVMe)**: Bays 00–19 SAS/SATA; Bays 20–23 PCIe U.2 NVMe Express Flash.
- **R740xd 24SFF (16 SAS/SATA + 8 NVMe)**: Bays 00–15 SAS/SATA; Bays 16–23 NVMe.
- **R740xd 24SFF (12 SAS/SATA + 12 NVMe)**: Bays 00–11 SAS/SATA; Bays 12–23 NVMe.
- **R740xd 12LFF (Front Only)**: 12 x 3.5" front bays (3 rows $\times$ 4 columns).
- **R740xd 12LFF Front + 2LFF Rear FlexBay**: 12 Front bays + 2 Rear FlexBay caddies (Bays 12–13).
- **R740xd 18LFF (Front + Mid-Plane + Rear)**: 12 Front 3.5" + 4 Mid-Chassis internal bays + 2 Rear FlexBays.

### 4. 45Drives Presets
- **45Drives Storinator S45 (45 Bays)**: 45 Top-Loading 3.5" bays (3 rows $\times$ 15 columns) + 2 internal M.2 boot slots.

---

## Saving Custom User Presets

If your server has a custom enclosure or custom JBOD shelf layout:

1. Open **Configuration -> Chassis & Bay Layout**.
2. Add or modify compartments, rows, columns, and bay labels.
3. Click **Save as New Preset** in the top action bar.
4. Enter your custom **Vendor**, **Model Name**, and **Form Factor**.
5. The layout will be permanently saved to `/config/user/presets/{id}.json`.
6. It will appear permanently in the **Vendor Catalog** under **Custom User Presets** for future deployments.
