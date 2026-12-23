# Thermal Telemetry, Outlier Filtering & Density Heatmap

Drive thermals directly influence enterprise storage reliability: sustained temperatures above **45°C** accelerate bearing wear and lubricant evaporation, while temperatures exceeding **50°C** double annual failure rates.

MultiReport Studio combines real-time Apache ECharts rolling curves with high-density visual heatmaps engineered to scale from 12 to 500+ drives.

---

## 1. The High-Density "Spaghetti Graph" Problem

In arrays with 26 to 200+ drives:
* Plotting 200 raw time-series lines on a single 2D line graph creates visual noise ("spaghetti charting") where lines cluster on top of each other.
* A standard single-column tooltip listing 50 or 200 drives stretches off the screen and becomes unusable.

MultiReport Studio resolves this through **Outlier Scoping**, **Encapsulated Tooltip Pills**, and **Density Heatmaps**.

---

## 2. Multi-Mode Telemetry Scoping

Above the line chart in **Diagnostics & Thermals**, use the **Scope** toolbar to tailor visualization:

1. **🔥 Top Outliers & Alarms (Recommended)** *(Default)*:
   - Ranks all drives by temperature and plots **only the top 10 hottest drives**, plus **any drive meeting or exceeding the 45°C warning threshold**.
   - Eliminates visual clutter while ensuring every drive needing attention is clearly visible.
2. **📈 All Monitored Drives**:
   - Plots raw time-series curves for every drive in the fleet (ideal for smaller 12–24 bay servers).
3. **📊 Fleet Envelope (Min/Avg/Max)**:
   - Calculates the fleet thermal boundary across time:
     - A green line for the **Fleet Minimum**.
     - A bold dashed blue line for the **Fleet Average**.
     - A red line for the **Fleet Maximum**.
     - Individual red lines for any drive exceeding 45°C.
4. **Pool Scoping Dropdown**:
   - Filter telemetry curves to a specific ZFS storage pool (e.g. `Pool: tank` vs `Pool: backup-pool`).

---

## 3. Encapsulated Tooltip Pills

Hovering over the chart reveals a responsive multi-column grid popup:
* Each drive is rendered as an **encapsulated card pill** with its own background tint and internal border.
* The colored marker dot, drive name (`/dev/sda`), and temperature (`38°C`) are enclosed in their own visual container, physically preventing the eye from confusing temperatures with adjacent columns.
* Tooltips are automatically sorted in descending order (`order: valueDesc`) so the hottest drives appear at the top.
* Tooltips are strictly confined inside the chart boundaries (`confine: true`), flipping below your cursor when approaching the top edge of your browser window.

---

## 4. The Fleet Thermal Density Heatmap Matrix

Directly below the line chart, the **Fleet Thermal Density Matrix** provides instant visual triage across hundreds of bays at a glance:

```text
[ /dev/sda  38°C ]  [ /dev/sdb  38°C ]  [ /dev/sdc  37°C ]  [ /dev/sdd  38°C ] ...
```

* **Color-Coded Status Cells**:
  - **Green**: Optimal cooling ($< 38^\circ\text{C}$).
  - **Blue**: Normal operating temperature ($38^\circ\text{C} - 44^\circ\text{C}$).
  - **Amber**: Warning threshold exceeded ($45^\circ\text{C} - 49^\circ\text{C}$).
  - **Red**: Critical thermal alarm ($\ge 50^\circ\text{C}$).
  - **Grey**: Drive in low-power spindown standby.
* **Spotting Airflow & Fan Failures**:
  - A failed chassis fan or blocked baffle in an enterprise JBOD immediately reveals itself as a cluster of amber/red cells in a specific row.
* **Interactive Diagnostics Binding**:
  - Clicking any cell in the heatmap matrix **automatically selects that drive** in Section 3's diagnostic test suite and S.M.A.R.T. export tools below.

---

## 5. Dynamic Canvas Controls & Fullscreen Dialog

* **`[ ↕ ]` Canvas Height Toggle**: Switches the inline chart between Compact mode (`h-96`, 384px) and Expanded deep-dive mode (`h-[560px]`).
* **`[ ⛶ ]` Fullscreen Modal Dialog**: Opens the chart into a dedicated `96vw x 86vh` modal dialog with high-resolution axis scaling—ideal for monitoring temperature spikes during active ZFS pool scrubs or heavy burn-in passes.

---

## 6. Long-Term Drive Trends

The **Drive Trends** tab charts a selected drive's temperature or available SMART
health metrics. Filter by pool, drive, metric and range, and select **Refresh** to
find newly recorded drives. Temperature charts show minimum, average and maximum;
SMART values are the last available reading in each period. All timestamps are UTC.
Gaps mean readings were unavailable, not zero. Drives with missing or duplicate
serial numbers, sleeping drives and virtual drives are excluded from history.

Collection is enabled by default and uses existing telemetry readings, without
additional drive polls. In **Configuration**, use **Long-Term Drive History** to
disable collection or change retention. The defaults are 30 days of hourly and
365 days of daily summaries; shortening retention requires confirmation and
older data is removed during a subsequent collection flush. Disabling collection
does not delete existing history. Up to about a minute of recent readings can be
lost if the application stops before the next flush.

History is stored in `/config/user/drive_history.sqlite3` (beside the user
configuration). Simulation uses a separate `drive_history_simulated.sqlite3`.
**Export CSV** downloads the selected drive and time range, including all
recorded metrics, for use in a spreadsheet. **Download History Backup** creates
a consistent SQLite snapshot of the active database while the app is running.
Include the user configuration directory in regular backups.
