# Getting Started with MultiReport Studio

Welcome to **MultiReport Studio**, a high-performance, containerized storage diagnostic appliance and hardware visualization suite engineered specifically for TrueNAS SCALE and enterprise Linux storage servers.

Built with **Python 3.12**, **NiceGUI** (FastAPI + Starlette + Quasar + Vue 3), and **Docker**, it replaces the legacy 15,000-line shell toolchain with an asynchronous, event-driven engine that compiles comprehensive storage reports in **~9 seconds** (compared to ~7 minutes for legacy scripts), while providing real-time Apache ECharts thermal telemetry, physical chassis backplane mapping, and disaster recovery backups.

---

## Key Capabilities

- **Pure-Python Native Reporting Engine**: Generates responsive, inline-styled HTML storage reports and dispatches them via SMTP or OAuth 2.0 in ~9 seconds with zero shell dependencies.
- **Cold-Boot Snapshot Caching (`/config/user/cache/`)**: Automatically caches hardware topology and telemetry snapshots to persistent storage. On container boot or restart, the web GUI renders in **< 30 milliseconds** before background hardware bus scans even begin.
- **Physical Chassis & Backplane Mapper**: Data-driven chassis catalog with built-in templates for Supermicro (SC847 36-Bay, CSE829 2U 12+4+2, SC836 16-Bay), QNAP (REXP-1220U-RP, TS-879U-RP), Dell PowerEdge R740xd series, and 45Drives.
- **One-Click In-Browser S.M.A.R.T. Exports**: Download raw machine-readable JSON (`smartctl -x --json`) or human-readable text (`smartctl -x`) directly to your computer with a single click—no SSH or terminal access required.
- **Hardware Drift Auditor**: Continuously audits physical controller slots to detect moved, replaced, missing, or unassigned drives using immutable physical hardware addresses.
- **Real-Time Thermal Monitoring**: High-density fleet monitoring featuring outlier filtering (`Top Outliers & Alarms`), full fleet curves, shaded boundary envelopes, and an interactive **Fleet Thermal Density Matrix** designed to scale from 12 to 500+ drives.
- **Protocol-Aware Failure Triage**: Urgent diagnostic matrix distinguishing SATA ATA registers (05, 188, 194, 197, 198, 199), SAS SCSI Grown Defect Lists and Error Counter Logs, and NVMe health logs.
- **Persistent Custom Drive Overrides**: Acknowledge historical hardware quirks (latched pending sectors, replaced cable CRC errors) without triggering ongoing alarm emails.
- **Active Navigation Retention**: Full browser URL hash routing (`/#reports`, `/#diagnostics`, `/#chassis`, etc.) and session memory keep you on your active view across browser refreshes (F5).

---

## Application Navigation Tour

The application is organized into six primary navigation tabs across the top header:

1. **Dashboard**:
   - High-level overview of active ZFS storage pools (capacity, fragmentation, I/O error counters).
   - Interactive visual chassis drive bay map with live color-coded health LEDs.
   - Physical bay inspection modal supporting hardware locate LED actuation, in-band Pin 11 activity strobing, and one-click S.M.A.R.T. downloads.
   - Discovered block device telemetry table.

2. **Diagnostics & Thermals**:
   - Real-time rolling thermal curves rendered with Apache ECharts with warning (45°C) and critical (50°C) threshold bands.
   - Fleet Thermal Density Heatmap Matrix providing at-a-glance status across all drives.
   - S.M.A.R.T. Health Urgent Failure Matrix with a suspect-drives-only filter toggle.
   - Diagnostic Testing Suite: Focused LBA read slamming, non-destructive surface read sweeps (`badblocks -sv`), S.M.A.R.T. self-tests, NVMe device self-tests, and two-factor serial-locked destructive burn-in.
   - Universal OpenZFS Pool Wizard: Start/stop pool scrubs, clear transient checksum errors (`zpool clear`), and inspect live vdev topologies.
   - One-Click Sanitized Diagnostic Support Dump (`.tar.gz`).

3. **Reports Viewer**:
   - Standalone archive browser for all historical HTML storage reports.
   - In-place reactive refresh button that loads newly compiled reports without full browser reloads.
   - Print to PDF and HTML download buttons.
   - **Delete** removes the report being shown, **Delete Several** removes the ticked
     items, and **Clear Category** removes everything in the selected category (with
     **All Reports** selected, that includes diagnostics and archives). Each lists the
     files and asks for confirmation first.
   - **Report Retention** offers the same limit and pruning confirmation as
     **Configuration → System & Diagnostics**.
   - Under **Configuration → S.M.A.R.T. & MultiReport**, **Execute Plan Natively**
     saves a storage report after the manual plan. **Email the report** is selected
     by default; clear it to save without emailing. Explicitly requested email
     bypasses the alarm-only filter, but email delivery must be enabled.
   - Automatic test days are independent of report email days. A report is saved
     after an automatic test plan, even when it is not an email day. A scheduled
     report is also generated on report days when no tests are scheduled; it
     explains why no tests were selected. The existing execution time and missed-run
     catch-up setting apply to both.
   - Existing installations whose schedule was disabled keep automatic testing
     disabled after upgrading. Review the test days and confirm **Enable Automatic
     Testing** before tests can start. Thereafter, disabling report frequency
     disables scheduled report email, not automatic testing.
   - Automatic short tests can be paused for 1–30 days (7 by default) and resume
     automatically. The pause does not affect manual test plans or long tests.
   - A Diagnostics run saves a report before starting and updates it during
     and after monitoring. S.M.A.R.T. and NVMe results are correlated with
     the prior drive log; command success alone is not a passed drive test.
     Results remain **unverified** when the log or status is inconclusive,
     including when no prior log entry is available for comparison.
   - The long-test queue preview distinguishes unavailable SMART data, standby
     drives, missing self-test logs, and passed tests whose date cannot be
     estimated. It also checks ATA extended history when available, without
     intentionally waking standby drives. Dates estimated from drive power-on
     hours are approximate.
   - New reports, diagnostic bundles, and report subdirectories use the owner and group of
     their parent reports directory. Set that directory's host UID and GID before generating
     reports; existing files and directories are not automatically repaired, although a
     file overwritten by a new report will use that ownership. The container must be
     permitted to set that ownership, or report creation will fail.
   - Under **Configuration → System & Diagnostics**, choose a storage-report retention
     limit (60 by default), then select **Preview and Enable Pruning**. Confirm the
     listed existing reports before they are deleted and automatic pruning begins.
     Changing the directory or limit requires a new confirmation. **Disable Pruning**
     turns it off and selects **Keep All**; re-enabling requires selecting a limit and
     a new preview. Diagnostic reports, backups, and emailed copies
     are not affected.

4. **Console & Tasks**:
   - Live streaming execution log console supporting both newline and carriage-return (`\r`) progress updates (e.g. `badblocks` percentage and `dd` passes).
   - Immediate manual trigger for the native Multi-Report compilation and email dispatch pipeline.
   - Process group abort control (`SIGINT` / `SIGKILL`).

5. **Configuration**:
   - Unified settings suite: Quick-Start Setup, Server Identity & Email, System & Diagnostics, Chassis & Bay Layout Builder, Zpool / ZFS Thresholds, Global Drive Thresholds & TLER, Custom Drive Overrides, and System Information.

6. **Help & Docs**:
   - Built-in documentation reader with live search filtering rendering Markdown guides directly from `./docs`.

### Pop-up notices

Every pop-up has an **OK** button. Success notices close after 6 seconds and information notices after 10 seconds. Green results of checks you run (such as Check Hardware Drift or Send Test Email) close after 10 seconds. Warnings, errors, and any other check result stay until you select **OK**.

The **bell** in the header lists the last 50 pop-ups shown in your browser, and its badge counts unread warnings and errors. Turn on **Keep all pop-ups until dismissed** at the top of that list to stop any of them closing on their own. Scheduled background jobs are not listed there; they report through email and the application logs.
