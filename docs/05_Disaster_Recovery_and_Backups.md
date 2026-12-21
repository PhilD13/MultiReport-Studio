# Disaster Recovery: TrueNAS Configuration & Secret Seed

If your boot pool experiences media failure, your motherboard fails, or you migrate to new server hardware, restoring your TrueNAS environment requires both your configuration database and your master encryption seed.

---

## What is Included in the Backup Archive?

MultiReport Studio packages your disaster recovery bundle into a single compressed `.tar.gz` archive containing two critical files:

1. **The SQLite Configuration Database (`/data/freenas-v1.db`)**:
   - Stores all ZFS pool import topology and dataset configurations.
   - All SMB, NFS, and iSCSI share configurations and access control lists (ACLs).
   - Network interfaces, VLANs, static IPs, and bridge configurations.
   - User accounts, SSH keys, scheduled tasks, and system settings.
2. **The Password Encryption Seed (`/data/pwenc_secret`)**:
   - The master AES encryption key used by TrueNAS middlewared.
   - Used to decrypt dataset encryption keys, stored cloud sync credentials (AWS, Backblaze, Google Drive), and root password hashes.

> **Security Warning:**
> Keep your backup archive in a secure, encrypted location. Anyone with access to both `freenas-v1.db` and `pwenc_secret` can decrypt all stored passwords and access encrypted ZFS datasets.

---

## How MultiReport Extracts the Backup

Because MultiReport Studio executes inside an isolated Docker container with root pass-through privileges, it bridges into the host mount namespace using Linux `nsenter`:

```bash
nsenter -t 1 -m tar -czf - -C /data freenas-v1.db pwenc_secret
```

This bypasses container filesystem isolation and directly packages the host's active TrueNAS database without requiring SSH access or TrueNAS web GUI authentication.

---

## Downloading on Demand

1. Navigate to **Configuration -> System Information**.
2. Scroll to **Card 6: TrueNAS Configuration & Security Keys Backup**.
3. Keep the checkbox **Include Password Encryption Seed (pwenc_secret)** checked.
4. Click **Download TrueNAS Backup (.tar.gz)**.
5. Verify that your browser saved `truenas_config_<hostname>_<timestamp>.tar.gz`, and move it to secure, encrypted storage.

The filename uses the TrueNAS host's actual hostname, not the container hostname or
the configured MultiReport display name. If the host hostname cannot be determined,
backup creation fails with an error instead of using an ambiguous name.

The archive is prepared in memory and sent to the browser; MultiReport Studio does not
intentionally save a new configuration archive on the server or email it. The download
itself is not encrypted, so use a protected connection. A download request does not
confirm that the browser saved the file, and memory, swap, or crash dumps may retain
traces of its contents.

Configuration archives created by older versions remain on the server. Previous
backups were saved to `/reports`, or to the project's `reports` directory when
`/reports` was unavailable. Check those locations even if a different reports
directory is now configured. Reports Viewer lists configuration archives in its
configured directory or `backups` subdirectory separately and warns about them; it
does not delete or secure them. Move any needed backups to secure storage and remove
the unprotected server copies. They may be accessible via the reports service.

---

## Full System Restoration Runbook

If you ever need to restore your TrueNAS server after hardware replacement:

1. Install a clean, fresh instance of **TrueNAS SCALE** on your new boot device.
2. Complete the initial setup wizard and log in to the official TrueNAS Web GUI.
3. In TrueNAS, navigate to **System Settings -> General -> Manage Configuration**.
4. Click **Upload Config**.
5. Select the `truenas_config_<hostname>_<timestamp>.tar.gz` archive downloaded from MultiReport.
6. TrueNAS will unpack the database, restore the encryption seed, import all ZFS pools, reinstate network interfaces, and automatically reboot.
7. Upon reboot, your server will be running in its exact prior configuration.
