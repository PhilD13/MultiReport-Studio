# Chassis Mapping & Physical Backplane Geometry

Accurate server rack alignment requires knowing the exact physical bay a failing drive occupies.

## Supermicro Column-Major Geometry
Supermicro enterprise chassis (such as the 36-Bay SC847 and 12-Bay CSE829) number drive bays in **column-major order starting from the bottom-left corner example**:
- **Bay 00**: Bottom-left corner (Column 1, Row 1).
- **Bay 01**: The drive directly above Bay 00 (Column 1, Row 2).
- **Bay 06**: The bottom drive of the second column (Column 2, Row 1).

Multi-Report locks visual grid columns (`repeat(cols, 175px)`) inside horizontal scroll containers to ensure cards never wrap dynamically based on browser width, preserving the spatial relationship between your monitor and your server rack.

## Enclosure ID Routing (`Enc: #`) Examples:
In this example when scanning LSI / Broadcom HBAs in a chassis:
- **`Enc: 2`**: Front primary hot-swap backplane.
- **`Enc: 1`**: Mid-chassis internal drive sleds (under the chassis lid).
- **`Enc: 3`**: Rear hot-swap backplane (e.g. SC847 rear 12-bay array).
- **`Onboard`**: Direct motherboard SATA headers, SATADOMs, and M.2 NVMe slots.
