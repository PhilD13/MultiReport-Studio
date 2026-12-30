# Troubleshooting & Frequently Asked Questions

---

### Q1: The web UI doesn't reactively update when I change a setting.
* **Cause**: NiceGUI streams UI events over a persistent WebSocket connection. If you access the server through a reverse proxy (e.g. Nginx, Cloudflare, Traefik, TrueNAS web proxy) that lacks WebSocket headers or has aggressive timeouts, the socket will drop.
* **Resolution**:
  1. Open Developer Tools (**F12**) -> **Console** tab. Filter by **Errors** only.
  2. If you see `WebSocket connection failed` or `Mixed Content`:
     - In Nginx, ensure `proxy_set_header Upgrade $http_upgrade;` and `proxy_set_header Connection "upgrade";` are enabled.
     - If using HTTPS via a domain, ensure you are not connecting to an unencrypted `ws://` WebSocket endpoint.
     - Test in a Private/Incognito window with ad-blockers disabled.

---

### Q2: Why does Gmail test email fail with "Connection unexpectedly closed"?
* **Cause**: Port and security encryption protocol mismatch.
  - **Port 465** requires **`SSL`** (Implicit TLS).
  - **Port 587** requires **`TLS`** (STARTTLS).
* **Resolution**:
  - If using `smtp.gmail.com`: Set Port to **587** and Security to **TLS**.
  - Google requires a 16-character **App Password**; regular account passwords will be rejected. Generate one at [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords).

---

### Q3: Why does a SAS drive display "—" for Pending and UDMA CRC errors?
* **Cause**: SAS (SCSI) drives do not have ATA Attributes 197 (Current Pending) or 199 (UDMA CRC).
* **Explanation**: SAS drives manage pending sectors internally in controller firmware and communicate over point-to-point differential serial PHY links rather than UltraDMA. Reallocated sectors are tracked via the **SCSI Grown Defect List (G-List)**, and read/write errors are tracked via the **SCSI Error Counter Log**. Displaying `—` is accurate for SAS drives.

---

### Q4: Why does `smartctl` report 219 billion command timeouts or trillions of hours on Seagate drives?
* **Cause**: Seagate packs multiple integers into a single 48-bit raw register.
* **Explanation**: 
  - **Attribute 188 (`Command_Timeout`)**: A 48-bit integer packing three 16-bit words: Total Timeouts, Timeouts $> 5$s, and Timeouts $> 7$s (e.g. raw `219,046,674,483` = `0x3300330033` = 51 timeouts in each bucket).
  - **Attribute 9 (`Power_On_Hours`)**: Older firmware packs millisecond timestamps into the high 32 bits.
* **MultiReport Solution**: The built-in `SmartJsonDecoder` applies bitwise masking (`raw & 0xFFFF`), extracting the true integer count (e.g. 51 timeouts) matching Seagate's onboard FARM telemetry.

---

### Q5: Why did read-only `badblocks` pass with 0 errors on a drive showing 8 pending sectors?
* **Cause**: Hard drives **never** reallocate or clear pending sectors during read operations.
* **Explanation**: 
  - Attribute 197 (`Current_Pending_Sector`) indicates a weak sector awaiting verification. When `badblocks -sv` reads the disk, it only issues read commands. If the drive recovers the sector via ECC or read retries, Linux sees a successful read, but the drive keeps the sector flagged as pending.
  - Hard drive microcode requires a **WRITE** command to test and resolve a pending sector.
  - If the sector is in unallocated ZFS space or in the vendor-reserved System Area, host reads will never find it.
* **Resolution**: If the drive passes full surface sweeps and long self-tests without error, acknowledge the count in **Configuration -> Custom Drive Overrides** using `pending_sectors_offset`.

---

### Q6: Why does an external expansion chassis show as "Standby / Powered Off"?
* **Cause**: MultiReport Studio monitors SCSI Enclosure Services (SES) WWNs in `/sys/class/enclosure/`.
* **Explanation**: When an external JBOD shelf (e.g. QNAP REXP-1220U-RP, Supermicro SC836) is powered down, MultiReport detects the link state and collapses the shelf into an informational standby card. It intentionally **skips** slot drift auditing for that shelf, preventing dozens of false "MISSING DRIVE" alarms.

---

### Q7: How do I export raw SMART data (.json or .txt) without using SSH?
* Open **Diagnostics & Thermals** -> **Section 3: Drive Surface Sweeps & Diagnostics**.
* Select your target drive from the dropdown.
* Click **Export SMART (.json)** for machine-readable telemetry, or **Export SMART (.txt)** for human-readable diagnostics.
* Your browser will download the file immediately. You can also export directly from the **Bay Details Modal** on the Dashboard.

---

### Q8: How do I run the automated unit test suite inside the container?
* On your TrueNAS host CLI, in the installation folder, run:
  ```bash
  ./deploy.sh test
  ```
* This runs the automated unit tests against the container's Python 3.12 environment.

---

### Q9: How do I start, stop, or restart the application from the command line?
* You normally do not need to. The container restarts automatically on server boot unless you stop or remove it.
* In the installation folder, open the menu:
  ```bash
  ./deploy.sh menu
  ```
* Or run a command directly: `./deploy.sh restart`, `./deploy.sh up -d`, `./deploy.sh stop`, `./deploy.sh start`, `./deploy.sh down` (remove the container; configuration and reports are kept), `./deploy.sh pause`, `./deploy.sh unpause`, or `./deploy.sh logs`.
* If `sudo` is needed for Docker, the launcher uses it if already cached or passwordless, and otherwise asks for your password.
