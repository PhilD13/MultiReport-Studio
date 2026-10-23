# Disaster Recovery: TrueNAS Configuration & Secret Seed

If a boot pool fails or a motherboard is replaced, restoring your TrueNAS configuration requires both your database and your master encryption key.

## What is Backed Up?
1. **The SQLite Configuration Database (`/data/freenas-v1.db`)**: Stores all storage pools, dataset configurations, SMB/NFS shares, network interfaces, and users.
2. **The Password Encryption Seed (`/data/pwenc_secret`)**: The master AES key used by TrueNAS to encrypt dataset encryption keys, cloud sync credentials, and root password hashes.

## How to Download on Demand
1. Navigate to **Configuration -> System Information**.
2. Scroll to **Card 5: TrueNAS Configuration & Security Keys Backup**.
3. Keep the checkbox **Include Password Encryption Seed (pwenc_secret)** checked.
4. Click **Download TrueNAS Backup (.tar.gz)**.
5. Your browser will download the compressed archive immediately. Store this file in a secure location.
