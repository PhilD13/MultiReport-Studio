# Chassis Catalog & Dell PowerEdge R740xd Configurations

Multi-Report GUI features a decoupled, data-driven chassis preset catalog supporting major enterprise server platforms from **Dell PowerEdge**, **Supermicro**, and **45Drives**.

---

## Physical Layout Differences: Dell vs. Supermicro

Server manufacturers use different conventions for physical drive bay numbering:

| Parameter | Dell PowerEdge Standard | Supermicro Standard |
| :--- | :--- | :--- |
| **Numbering Direction** | **Row-Major**: Left-to-right across the row, then down to Row 2. | **Column-Major**: Bottom-to-top up the column, then right to Col 2. |
| **Origin Point** | **Top-Left**: Bay 00 is in the upper-left corner. | **Bottom-Left**: Bay 00 is in the lower-left corner. |
| **Drive Orientation** | **Vertical** (2.5" SFF) or **Horizontal** (3.5" LFF). | **Horizontal** (3.5" LFF) or **Vertical** (2.5" SFF). |
| **Indexing Base** | Typically `0`-indexed (`Bay 00`). | Typically `0`-indexed (`Slot 00`). |

---

## Dell PowerEdge R740xd Preset Library

The catalog includes 7 pre-configured templates for the Dell PowerEdge R740xd family:

### 1. 24SFF Configurations (2.5" Front Caddies)
- **R740xd 24SFF (All SAS/SATA/SSD)**: 24 x 2.5" front hot-swap bays (2 rows $\times$ 12 columns).
- **R740xd 24SFF (20 SAS/SATA + 4 NVMe)**: Bays 00–19 configured for SAS/SATA; Bays 20–23 configured for PCIe U.2 NVMe Express Flash.
- **R740xd 24SFF (16 SAS/SATA + 8 NVMe)**: Bays 00–15 SAS/SATA; Bays 16–23 NVMe.
- **R740xd 24SFF (12 SAS/SATA + 12 NVMe)**: Bays 00–11 SAS/SATA; Bays 12–23 NVMe.

### 2. 12LFF Configurations (3.5" Front Caddies)
- **R740xd 12LFF (Front Only)**: 12 x 3.5" front hot-swap bays (3 rows $\times$ 4 columns).
- **R740xd 12LFF Front + 2LFF Rear FlexBay**: 12 Front 3.5" bays + 2 Rear 3.5" FlexBay caddies (Bays 12–13).
- **R740xd 12LFF Front + 4LFF Mid-Plane + 2LFF Rear (18LFF)**: 12 Front 3.5" bays + 4 Mid-Chassis Internal 3.5" bays (under the fan tray) + 2 Rear FlexBays.

---

## Supermicro Preset Library

- **Supermicro SC847 4U (36-Bay)**: 24 Front ($6 \times 4$) + 12 Rear ($3 \times 4$) + 2 Internal SATADOM boot slots.
- **Supermicro CSE829 2U (12+4+2)**: 12 Front ($3 \times 4$) + 4 Mid-Chassis Internal Sleds ($1 \times 4$) + 2 Rear Boot SSDs ($1 \times 2$).
- **Supermicro SC846 4U (24-Bay Front)**: 24 Front bays ($6 \times 4$) + 2 Boot slots.
- **Supermicro SC826 2U (12-Bay Front)**: 12 Front bays ($3 \times 4$) + 2 Boot slots.

---

## Saving Custom User Presets

If your server has a custom enclosure or JBOD shelf layout:
1. Open **Configuration $\rightarrow$ Chassis & Bay Layout**.
2. Add or modify compartments, rows, columns, and bay labels.
3. Click **Save as New Preset** in the top action bar.
4. Enter your custom **Vendor**, **Model Name**, and **Form Factor**.
5. The layout will be saved to `/config/user/presets/{id}.json` and will appear permanently in the **Vendor Catalog** under **Custom User Presets**.
