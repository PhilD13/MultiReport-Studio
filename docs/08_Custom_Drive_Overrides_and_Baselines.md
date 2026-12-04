# Custom Drive Overrides & Defect Baselines

In enterprise storage arrays with dozens or hundreds of drives, older disks frequently accumulate benign historical artifacts:
* A drive with 90,000 hours may have **8 latched pending sectors** that pass full surface scans and ZFS scrubs.
* A drive in a backplane that suffered a loose cable 3 years ago may permanently retain **58 UltraDMA CRC errors** that drive firmware never resets.

Without a baseline system, monitoring tools fire `*CRITICAL ERROR*` emails every single morning for non-critical, historical artifacts—causing **alert fatigue** that leads administrators to overlook genuine drive failures.

---

## 1. Supported Defect Baseline Offsets

Under **Configuration -> Custom Drive Overrides**, MultiReport Studio provides per-serial baseline offsets across 5 critical attributes:

1. **Reallocated Sector Offset (05)**: Acknowledges known factory or historical reallocated sectors.
2. **Current Pending Sector Offset (197)**: Acknowledges latched pending sectors residing in unallocated or vendor-reserved space.
3. **Offline Uncorrectable Offset (198)**: Acknowledges historical offline uncorrectable read events.
4. **UltraDMA CRC Error Offset (199)**: Acknowledges communication CRC errors caused by old damaged cables or backplane slots.
5. **Command Timeout Offset (188)**: Acknowledges historical controller timeout events from previous server backplanes.

---

## 2. How the `[Ack]` Mechanism Works

When you set an offset equal to the drive's current raw defect count:

$$\text{Net Monitored Defect} = \max(0, \text{Raw S.M.A.R.T. Value} - \text{Offset})$$

* **When Net Defect = 0**:
  - The attribute displays as e.g. **`8 [Ack]`** or **`2336 [Ack]`** in a soft yellow/amber cell (`#fef08a`).
  - The drive's status transitions to **`ACKNOWLEDGED BASELINE`**.
  - The physical bay on the visual chassis map illuminates **amber** instead of red.
  - The overall storage report status remains **`ALL HEALTHY`**, keeping routine email reports clean.
* **Delta Alerting (Preserved Sensitivity)**:
  - If a baselined drive ever develops a **new** defect (e.g. pending sectors jump from 8 to 9, or CRC errors jump from 58 to 60):
  - MultiReport immediately calculates the net increase: **`9 (+1)`**.
  - Because a *new* fault has occurred, MultiReport instantly escalates to an alarm state and alerts you via email!

---

## 3. Setting Overrides & Localized Saving

1. Navigate to **Configuration -> Custom Drive Overrides**.
2. Drives with active defects or existing offsets are displayed automatically. (Check *Show all drives* to inspect clean drives).
3. On the target drive card:
   - Click the **`Set Offset = Raw (<count>)`** button next to the attribute you wish to baseline.
   - The net monitored indicator immediately flips to `0 Defects [Ack <count>]`.
   - The top card badge immediately updates to **`ACKNOWLEDGED BASELINE`** (amber).
   - A green **`[Save Drive]`** button appears in the card's header row.
4. Click **`[Save Drive]`** to commit that specific drive's configuration to disk without having to scroll to the top of the page.
5. You can also click **`Save Overrides`** in the top action bar to batch-save all drives across the page at once.

---

## 4. The "Prune Phantom Overrides" Tool

In the top action bar, the **`Prune Phantom Overrides`** button cleans up configuration bloat:
* It checks all saved overrides against live hardware.
* Any override entry where all offsets are zero, or where timeout offsets are below the global warning threshold ($< 5$), is automatically purged from `master_config.json`.
