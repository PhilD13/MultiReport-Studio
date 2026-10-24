# Troubleshooting & Frequently Asked Questions

---

### Q1: The web UI doesn't reactively update when I change a setting.
- **Cause**: NiceGUI streams UI events over a persistent WebSocket connection. If you access the server through a reverse proxy (e.g. Nginx, Cloudflare, Traefik) that lacks WebSocket headers or has aggressive timeouts, the socket may disconnect.
- **Resolution**:
  1. Open Developer Tools (**F12**) $\rightarrow$ **Console** tab. Filter by **Errors** only.
  2. If you see `WebSocket connection failed` or `Mixed Content`:
     - In Nginx, ensure `proxy_set_header Upgrade $http_upgrade;` and `proxy_set_header Connection "upgrade";` are enabled.
     - If using HTTPS via a domain, ensure you are not connecting to an unencrypted `ws://` WebSocket endpoint.
     - Test in a Private/Incognito window with ad-blockers disabled.

---

### Q2: Why does Gmail test email fail with "Connection unexpectedly closed"?
- **Cause**: Port and security protocol mismatch.
  - **Port 465** requires **`SSL`** (Implicit TLS).
  - **Port 587** requires **`TLS`** (STARTTLS).
- **Resolution**:
  - If using `smtp.gmail.com`: Set Port to **587** and Security to **TLS**.
  - Google requires a 16-character **App Password**; regular account passwords will be rejected.

---

### Q3: Why does a SAS drive display "—" for Pending and UDMA CRC errors?
- **Cause**: SAS (SCSI) drives do not have ATA Attributes 197 (Current Pending) or 199 (UDMA CRC).
- **Explanation**: SAS drives manage pending sectors internally in controller firmware and communicate over serial PHY links rather than UltraDMA. Reallocated sectors are tracked via the **SCSI Grown Defect List**, and read/write errors are tracked via the **SCSI Error Counter Log**. Displaying `—` is accurate for SAS drives.

---

### Q4: How do I verify my OpenZFS userspace matches the TrueNAS host kernel?
- Open **Configuration $\rightarrow$ System Information**.
- Review **Card 2: OpenZFS Storage Engine Parity**.
- A green badge reading **`MATCHED 1:1`** confirms that your container's `zfsutils-linux` matches the host kernel module (e.g. `v2.3.9`), preventing ioctl version conflicts.

---

### Q5: How do I restore from a TrueNAS configuration backup?
1. In the web GUI under **Configuration $\rightarrow$ System Information**, click **Download TrueNAS Backup (.tar.gz)**.
2. If your TrueNAS host OS ever fails or you migrate to new hardware, perform a fresh installation of TrueNAS SCALE on the boot device.
3. In the official TrueNAS Web GUI, navigate to **System Settings $\rightarrow$ General $\rightarrow$ Manage Configuration $\rightarrow$ Upload Config**.
4. Upload the downloaded `.tar.gz` bundle. TrueNAS will restore all datasets, users, network settings, and encryption keys, and reboot into your configured state.
