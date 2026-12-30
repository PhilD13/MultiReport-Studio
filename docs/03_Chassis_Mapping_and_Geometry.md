# Chassis Mapping & Physical Backplane Geometry

Accurate disk replacement requires knowing the exact physical bay a failing drive occupies. MultiReport Studio pairs a data-driven layout engine with direct hardware actuator commands to eliminate rack-side guesswork.

---

## 1. Locked Grid Geometry (210px Standard)

Browser responsiveness often breaks server rack mental models: when a browser window is resized, responsive cards wrap unpredictably, breaking column and row relationships.

MultiReport Studio locks all visual drive bay grids inside horizontal scroll containers using fixed **210px column dimensions**:

```css
display: grid;
grid-template-columns: repeat(cols, 210px);
gap: 8px;
```

Cards never wrap based on browser window width. Column 1 on your screen is always Column 1 on your server, whether viewing on a laptop or a widescreen workstation.

---

## 2. Server Geometry: Row-Major vs. Column-Major

Server manufacturers use different conventions for physical drive bay numbering:

| Specification | Supermicro Standard | QNAP Enterprise Standard | Dell PowerEdge Standard |
| :--- | :--- | :--- | :--- |
| **Numbering Progression** | **Column-Major**: Bottom-to-top up the column, then right to Col 2. | **Row-Major**: Left-to-right across the row, then up to Row 2. | **Row-Major**: Left-to-right across the row, then down to Row 2. |
| **Origin Point** | **Bottom-Left**: Slot 00 is lower-left. | **Bottom-Left**: Bay 01 is lower-left (1-indexed). | **Top-Left**: Bay 00 is upper-left. |
| **Indexing Base** | `0`-indexed (`Slot 00`) | `1`-indexed (`Bay 01`) | `0`-indexed (`Bay 00`) |

### Quick Grid Transforms
Under **Configuration -> Chassis & Bay Layout**, each compartment features quick transform buttons:
* **Flip Row <-> Col (`swap_calls`)**: Transposes matrix orientation between row-major and column-major order.
* **Invert Top <-> Bottom (`swap_vert`)**: Inverts vertical row origin.
* **Invert Left <-> Right (`swap_horiz`)**: Inverts horizontal column origin.

---

## 3. 3-Point Orientation Calibration

If you install a server into an unfamiliar rack or JBOD shelf, use the **3-Point Orientation Calibration** tool in the Chassis Builder:

1. Select your target backplane from the **Target Backplane / Shelf** dropdown.
2. Click **Blink 00 (Origin)**:
   - MultiReport blinks hardware Slot 0. Look at your server: whichever physical caddy illuminates is your layout origin corner.
3. Click **Blink 01 (Vector)**:
   - If the caddy directly *above* Slot 00 illuminates -> your backplane is **Column-Major** (Supermicro).
   - If the caddy directly to the *right* of Slot 00 illuminates -> your backplane is **Row-Major** (Dell / QNAP).
4. Click **Blink Last (Corner)**:
   - Blinks the highest-numbered hardware slot to confirm boundary limits.
5. Use the quick transform buttons to match your screen layout to the physical server.

Each calibration button illuminates an amber lightbulb icon with a 60-second auto-off countdown timer to prevent leaving locate LEDs blinking permanently in the datacenter.

---

## 4. Observed Hardware Addressing

Bay labels describe the physical layout. Hardware addresses are observations and can change after a reboot, bus reset, or hardware change; they are not permanent identities. An enclosure WWN and its hardware slot number can help identify a bay when available. Other addresses may require manual verification:

* **SCSI Enclosure Services (SES)**: `Enc:<WWN_or_ID> Slot:<NUM>`
  - Example: `Enc:0x5003048001dc1a3f Slot:0` (Identifies expander WWN and physical slot number).
* **HBA Direct Targets**: `HBA:<PCI_BDF> Target:<NUM>`
  - Example: `HBA:0000:02:00.0 Target:2` (Mid-chassis internal sled wired to HBA channel).
* **Motherboard SATA / AHCI**: `AHCI:<PCI_BDF> Port:<NUM>`
  - Example: `AHCI:0000:00:1f.2 Port:1` (an observed AHCI controller and ATA port). The controller panel shows ports only when the kernel reports them; otherwise the port is unavailable. An ATA port does not, by itself, identify a physical chassis bay.
* **PCIe NVMe Slots**: `NVMe:<PCI_BDF> NS:<NUM>`
  - Example: `NVMe:0000:01:00.0 NS:1` (U.2 / M.2 PCIe carrier slot).

Use **Review Bay Assignments** in the layout builder to inspect proposed corrections before saving. Proposals require an identifiable enclosure and unambiguous numbered slots; assignments without enough evidence remain unchanged and can be edited manually. Check the physical labels and addresses before approving a proposal.

The drift audit reports ambiguous or duplicate identities as **Unresolved**, rather than assuming a controller address still identifies the same bay. Bays saved with a physical position — an enclosure WWN and slot, a motherboard SATA port, a direct SAS phy, or an NVMe PCI address — are checked against it, so swapping or recabling drives shows as drift. Recommended layouts record these addresses, including for custom-preset bays that only name a serial. When a drive is present but cannot be compared (for example, no address was saved, or only the controller's PCI address changed), it reports the limitation as information rather than a drift alarm. To record missing addresses, run auto-detect again and adopt the recommendation after reviewing it, or use **Edit Bay Assignments** and reselect the drive.

When detected external drives lack an enclosure WWN, the review may offer a controller-local group for a saved shelf whose WWN is visible. Select it only after physically verifying the shelf, drives, and slots. Review the proposed changes, then save or cancel; the selection applies only to the current scan. Controller and enclosure numbers can change and are not saved as the shelf's identity. A later scan may require verification again, and the detected group may still be listed as a possible unassociated shelf.

---

A newly detected shelf is named with the last four characters of its enclosure WWN, for example `QNAP REXP-1220U-RP (ID 1A3F)`, so the name stays the same when Linux renumbers hosts or controllers. A shelf without a WWN gets no ID. Names already saved in a layout are not changed.

## 5. Standby Expansion Shelf Lifecycle

External SAS JBOD shelves (e.g. QNAP REXP-1220U-RP, Supermicro SC836) are often powered down when backup archives or secondary pools are idle.

MultiReport Studio continuously monitors expander WWNs on the SCSI bus:
* **When Powered Off / In Standby**:
  - The shelf collapses into an informational card displaying its backplane WWN.
  - The slot drift auditor **skips** auditing the offline shelf, preventing hundreds of false "MISSING DRIVE" alarms.
  - In email reports, the shelf renders as a clean `[STANDBY SHELF]` row noting that the unit is powered off.
* **When Powered Back On**:
  - The shelf is re-detected on the bus and immediately unfolds back into its full interactive grid across the Dashboard and Case Builder.
  - If a shelf has a saved WWN, its enclosure identifier must be visible before the grid is restored. A live drive serial alone does not prove which shelf contains it; unavailable enclosure identifiers require further verification.
