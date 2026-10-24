# Multi-Report GUI for TrueNAS SCALE

A self-contained, high-performance, pure-Python web application and hardware diagnostic suite engineered for TrueNAS SCALE storage systems.

Built with **Python 3.12**, **NiceGUI** (FastAPI + Starlette + Quasar + Vue 3), and **Docker**, it replaces the legacy 15,000-line Bash toolchain with an asynchronous, event-driven engine that compiles comprehensive storage reports in **~9 seconds** (compared to ~7 minutes for legacy shell scripts), while providing real-time Apache ECharts thermal telemetry, physical chassis mapping, and disaster recovery backups.

---

## Key Features

- **Pure-Python Native Storage Engine**: Generates responsive, inline-styled HTML storage reports and dispatches them via SMTP or OAuth 2.0 in ~9 seconds with zero shell dependencies.
- **Physical Chassis Catalog & Backplane Mapper**: Data-driven chassis catalog with built-in templates for:
  - **Supermicro**: SC847 4U (36-Bay), CSE829 2U (12+4+2), SC846 4U (24-Bay), and SC826 2U (12-Bay).
  - **Dell PowerEdge**: R740xd series (24SFF All-SAS/SATA, 24SFF with 4/8/12 NVMe splits, 12LFF Front, 12LFF + 2 Rear FlexBay, and 12LFF + 4 Mid-plane + 2 Rear).
  - **45Drives**: Storinator S45 (45 Top-Loading Bays).
  - **Custom User Presets**: One-click **"Save as New Preset"** exports any custom layout to `/config/user/presets/` permanently.
- **Hardware Drift Auditor**: Continuously audits physical controller slots to detect moved, replaced, missing, or unassigned drives using physical serial numbers.
- **Real-Time Thermal Monitoring**: 3-second background polling ring buffers rendering multi-series curves via Apache ECharts with warning (45°C) and critical (50°C) threshold bands.
- **Protocol-Aware Failure Triage (SMART Urgent Matrix)**: High-impact diagnostic matrix separating SATA ATA registers (05, 194, 197, 198, 199), SAS SCSI Grown Defect Lists and Error Counter Logs, and NVMe health logs.
- **Non-Destructive LBA Read Slamming**: Direct unbuffered I/O reads (`dd iflag=direct`) bypassing the Linux page cache to force drive controllers to remap weak sectors.
- **OpenZFS ABI Parity & ZFS Wizard**: Real-time comparison between container userspace (`zfsutils-linux`) and host kernel module (`/dev/zfs`), ZFS ARC cache sizing/hit ratios, and one-click pool scrub/clear fault isolation.
- **Disaster Recovery (TrueNAS Config & Key Backup)**: One-click on-demand download of your TrueNAS SQLite database (`/data/freenas-v1.db`) and master encryption seed (`/data/pwenc_secret`) as a `.tar.gz` bundle.
- **Integrated Help & Documentation Browser**: Built-in Markdown reader with live search filtering and hot-reloading from `./docs`.

---

## Architecture & Technology Stack


```
multireport-gui/
├── Dockerfile # Python 3.12-slim-trixie + smartmontools 7.5 + OpenZFS 2.3.9
├── docker-compose.yml # Privileged host pass-through & tmpfs scratch isolation
├── entrypoint.sh # Container runtime bootstrapper
├── requirements.txt # NiceGUI, Pydantic v2, Requests, Google APIs
├── docs/ # Markdown guides rendered in the Help & Docs view
│ ├── 01_Getting_Started.md
│ ├── 02_Server_and_Email_Setup.md
│ ├── 03_Chassis_Mapping_and_Geometry.md
│ ├── 04_SAS_vs_SATA_Diagnostics.md
│ ├── 05_Disaster_Recovery_and_Backups.md
│ ├── 06_Chassis_Catalog_and_Dell_R740xd.md
│ └── 07_Troubleshooting_and_FAQ.md
└── src/
├── main.py # NiceGUI application, 6-tab navigation, FastAPI endpoints
├── config/ # Pydantic schema models, defaults, two-tier manager
├── hal/ # Hardware Abstraction Layer (live.py, simulator.py, base.py)
├── process/ # Task supervisor, scheduler, telemetry, safety checker
├── core/
│ ├── chassis/ # Chassis engine, models, catalog, locator, drift auditor
│ ├── reporting/ # Report collector, evaluator, compiler, Jinja2 template
│ ├── selftest/ # Pure-Python S.M.A.R.T. coordinator & 14-day rotation planner
│ └── smr/ # 82-rule pure-Python SMR/CMR detection engine
├── ui/ # NiceGUI views (Dashboard, Diagnostics, Reports, Config Hub, Help)
└── utils/ # Notifications (SMTP/XOAUTH2), System Info, System Dump
```
---

## Deployment on TrueNAS SCALE

### Prerequisites
- TrueNAS SCALE (24.x, 25.x Fangtooth / Goldeye, or newer)
- SSH access to your TrueNAS CLI
- Docker & Docker Compose installed on host

---

### Installation (Quick Start)

#### 1. Choose or Create an Application Dataset
In the TrueNAS SCALE Web GUI under **Datasets**, select your pool (e.g., `Pool1` or `Pool2`) and ensure you have an `apps` or `docker_apps` dataset.

#### 2. Clone the Repository
Open an SSH terminal to your TrueNAS server and clone the project:
```bash
cd /mnt/Pool1/docker_apps   # Adjust to your pool path
git clone https://github.com/<your-username>/multireport-gui.git
cd multireport-gui
```
3. Build and Start the Container

Launch the container:
```bash

sudo docker compose up --build -d
```
4. Access the Web GUI

Open your browser to:
```text

http://<YOUR-TRUENAS-IP>:8080
```

The application will open directly to the Quick-Start Setup Wizard.

    Enter your server name, email recipient, and report schedule.
    Click Save & Proceed to Chassis Layout to review and auto-detect your physical backplanes.

Hardware Permissions & Volume Topology

Because low-level ATA/SCSI ioctl commands, raw block inspection, and TrueNAS middleware communication are required, the container executes with elevated privileges:

```
services:
  multireport-gui:
    privileged: true
    network_mode: "host"
    pid: "host"
    security_opt:
      - apparmor:unconfined
    tmpfs:
      - /tmp:size=512M,mode=1777
    volumes:
      - /dev:/dev                                                # Raw block devices & controllers
      - /sys:/sys:ro                                            # Kernel block queue metrics & DMI
      - /run/udev:/run/udev:ro                                  # Udev database for drive serials
      - /var/run/middleware/middlewared.sock:/var/run/middleware/middlewared.sock:ro  # TrueNAS API
      - /usr/sbin:/host/sbin:ro                                 # Host LSI HBA tools (sas2ircu/sas3ircu)
      - /usr/local/sbin:/host/local_sbin:ro
      - /usr/bin:/host/bin:ro
      - /usr/local/bin:/host/local_bin:ro
      - /etc/version:/etc/version:ro                            # TrueNAS version string
      - /etc/os-release:/etc/host-os-release:ro                 # TrueNAS release codename
      - /etc/localtime:/etc/localtime:ro                        # Timezone synchronization
      - /etc/timezone:/etc/timezone:ro
      - ./src:/app/src                                          # Live code mount
      - ./config:/config                                        # Persistent user configuration
      - ./reports:/reports                                      # Archived HTML reports & backups
      - ./docs:/app/docs:ro                                     # Live documentation mount
      
```
Here is the complete documentation update, including a modernized README.md reflecting the pure-Python native appliance and new guides for the docs/ directory.
Step 1: Replace README.md

Replace your project root README.md with this updated file:
code Markdown

# Multi-Report GUI for TrueNAS SCALE

A self-contained, high-performance, pure-Python web application and hardware diagnostic suite engineered for TrueNAS SCALE storage systems.

Built with **Python 3.12**, **NiceGUI** (FastAPI + Starlette + Quasar + Vue 3), and **Docker**, it replaces the legacy 15,000-line Bash toolchain with an asynchronous, event-driven engine that compiles comprehensive storage reports in **~9 seconds** (compared to ~7 minutes for legacy shell scripts), while providing real-time Apache ECharts thermal telemetry, physical chassis mapping, and disaster recovery backups.

---

## Key Features

- **Pure-Python Native Storage Engine**: Generates responsive, inline-styled HTML storage reports and dispatches them via SMTP or OAuth 2.0 in ~9 seconds with zero shell dependencies.
- **Physical Chassis Catalog & Backplane Mapper**: Data-driven chassis catalog with built-in templates for:
  - **Supermicro**: SC847 4U (36-Bay), CSE829 2U (12+4+2), SC846 4U (24-Bay), and SC826 2U (12-Bay).
  - **Dell PowerEdge**: R740xd series (24SFF All-SAS/SATA, 24SFF with 4/8/12 NVMe splits, 12LFF Front, 12LFF + 2 Rear FlexBay, and 12LFF + 4 Mid-plane + 2 Rear).
  - **45Drives**: Storinator S45 (45 Top-Loading Bays).
  - **Custom User Presets**: One-click **"Save as New Preset"** exports any custom layout to `/config/user/presets/` permanently.
- **Hardware Drift Auditor**: Continuously audits physical controller slots to detect moved, replaced, missing, or unassigned drives using physical serial numbers.
- **Real-Time Thermal Monitoring**: 3-second background polling ring buffers rendering multi-series curves via Apache ECharts with warning (45°C) and critical (50°C) threshold bands.
- **Protocol-Aware Failure Triage (SMART Urgent Matrix)**: High-impact diagnostic matrix separating SATA ATA registers (05, 194, 197, 198, 199), SAS SCSI Grown Defect Lists and Error Counter Logs, and NVMe health logs.
- **Non-Destructive LBA Read Slamming**: Direct unbuffered I/O reads (`dd iflag=direct`) bypassing the Linux page cache to force drive controllers to remap weak sectors.
- **OpenZFS ABI Parity & ZFS Wizard**: Real-time comparison between container userspace (`zfsutils-linux`) and host kernel module (`/dev/zfs`), ZFS ARC cache sizing/hit ratios, and one-click pool scrub/clear fault isolation.
- **Disaster Recovery (TrueNAS Config & Key Backup)**: One-click on-demand download of your TrueNAS SQLite database (`/data/freenas-v1.db`) and master encryption seed (`/data/pwenc_secret`) as a `.tar.gz` bundle.
- **Integrated Help & Documentation Browser**: Built-in Markdown reader with live search filtering and hot-reloading from `./docs`.

---

## Architecture & Technology Stack

multireport-gui/
├── Dockerfile # Python 3.12-slim-trixie + smartmontools 7.5 + OpenZFS 2.3.9
├── docker-compose.yml # Privileged host pass-through & tmpfs scratch isolation
├── entrypoint.sh # Container runtime bootstrapper
├── requirements.txt # NiceGUI, Pydantic v2, Requests, Google APIs
├── docs/ # Markdown guides rendered in the Help & Docs view
│ ├── 01_Getting_Started.md
│ ├── 02_Server_and_Email_Setup.md
│ ├── 03_Chassis_Mapping_and_Geometry.md
│ ├── 04_SAS_vs_SATA_Diagnostics.md
│ ├── 05_Disaster_Recovery_and_Backups.md
│ ├── 06_Chassis_Catalog_and_Dell_R740xd.md
│ └── 07_Troubleshooting_and_FAQ.md
└── src/
├── main.py # NiceGUI application, 6-tab navigation, FastAPI endpoints
├── config/ # Pydantic schema models, defaults, two-tier manager
├── hal/ # Hardware Abstraction Layer (live.py, simulator.py, base.py)
├── process/ # Task supervisor, scheduler, telemetry, safety checker
├── core/
│ ├── chassis/ # Chassis engine, models, catalog, locator, drift auditor
│ ├── reporting/ # Report collector, evaluator, compiler, Jinja2 template
│ ├── selftest/ # Pure-Python S.M.A.R.T. coordinator & 14-day rotation planner
│ └── smr/ # 82-rule pure-Python SMR/CMR detection engine
├── ui/ # NiceGUI views (Dashboard, Diagnostics, Reports, Config Hub, Help)
└── utils/ # Notifications (SMTP/XOAUTH2), System Info, System Dump
code Code

---

## Deployment on TrueNAS SCALE

### Prerequisites
- TrueNAS SCALE (24.x, 25.x Fangtooth / Goldeye, or newer)
- SSH access to your TrueNAS CLI
- Docker & Docker Compose installed on host

---

### Installation (Quick Start)

#### 1. Choose or Create an Application Dataset
In the TrueNAS SCALE Web GUI under **Datasets**, select your pool (e.g., `Pool1` or `Pool2`) and ensure you have an `apps` or `docker_apps` dataset.

#### 2. Clone the Repository
Open an SSH terminal to your TrueNAS server and clone the project:
```bash
cd /mnt/Pool1/docker_apps   # Adjust to your pool path
git clone https://github.com/<your-username>/multireport-gui.git
cd multireport-gui

3. Build and Start the Container

Launch the container:
code Bash

sudo docker compose up --build -d

4. Access the Web GUI

Open your browser to:
code Text

http://<YOUR-TRUENAS-IP>:8080

    The application will open directly to the Quick-Start Setup Wizard.

    Enter your server name, email recipient, and report schedule.

    Click Save & Proceed to Chassis Layout to review and auto-detect your physical backplanes.

Hardware Permissions & Volume Topology

Because low-level ATA/SCSI ioctl commands, raw block inspection, and TrueNAS middleware communication are required, the container executes with elevated privileges:
code Yaml

services:
  multireport-gui:
    privileged: true
    network_mode: "host"
    pid: "host"
    security_opt:
      - apparmor:unconfined
    tmpfs:
      - /tmp:size=512M,mode=1777
    volumes:
      - /dev:/dev                                                # Raw block devices & controllers
      - /sys:/sys:ro                                            # Kernel block queue metrics & DMI
      - /run/udev:/run/udev:ro                                  # Udev database for drive serials
      - /var/run/middleware/middlewared.sock:/var/run/middleware/middlewared.sock:ro  # TrueNAS API
      - /usr/sbin:/host/sbin:ro                                 # Host LSI HBA tools (sas2ircu/sas3ircu)
      - /usr/local/sbin:/host/local_sbin:ro
      - /usr/bin:/host/bin:ro
      - /usr/local/bin:/host/local_bin:ro
      - /etc/version:/etc/version:ro                            # TrueNAS version string
      - /etc/os-release:/etc/host-os-release:ro                 # TrueNAS release codename
      - /etc/localtime:/etc/localtime:ro                        # Timezone synchronization
      - /etc/timezone:/etc/timezone:ro
      - ./src:/app/src                                          # Live code mount
      - ./config:/config                                        # Persistent user configuration
      - ./reports:/reports                                      # Archived HTML reports & backups
      - ./docs:/app/docs:ro                                     # Live documentation mount
```
Email & Outgoing Mail Authentication

Under Configuration -> Server & Email Setup, you can configure mail delivery in two ways:

- Auto-Import from TrueNAS (Recommended):

  - If you already configured mail in TrueNAS (System Settings-> General Email), click Auto-Import from TrueNAS.

  - The engine automatically pulls your outgoing server, port, credentials, or Google/Microsoft OAuth 2.0 tokens over the host socket.

Gmail with an App Password:

- Outgoing Server: smtp.gmail.com | Port: 587 | Security: TLS

    - User: your_email@gmail.com

    - Password: Your 16-character Google App Password generated at myaccount.google.com/apppasswords.

- OAuth 2.0 (XOAUTH2):

    - Built-in support for Google and Microsoft 365 OAuth tokens, automatically exchanging refresh tokens for short-lived access tokens via SASL XOAUTH2.

Maintenance & Common Operations
Pulling Updates
```bash

cd /mnt/Pool1/docker_apps/multireport-gui
git pull
sudo docker compose restart
```
Checking Container Logs
```bash

sudo docker compose logs -f --tail 50
```
Verifying Toolchain Versions
```bash

# Verify Python version (3.12)
sudo docker compose exec multireport-gui python3 --version

# Verify smartmontools (v7.5)
sudo docker compose exec multireport-gui smartctl --version

# Verify OpenZFS userspace version (v2.3.9)
sudo docker compose exec multireport-gui zfs --version
```

---

