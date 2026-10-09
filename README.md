# Multi-Report GUI for TrueNAS SCALE

A self-contained, lightweight, modern web interface and hardware diagnostic suite encapsulating the mature `multi_report.sh` and `drive_selftest.sh` toolchain.

Built with **Python**, **NiceGUI**, and **Docker**, it replaces legacy SSH CLI text menus with high-density administrative forms, real-time Apache ECharts thermal monitoring, focused LBA slamming, and automated scheduling.

---

## Key Features

* **Zero-Redraw Architecture**: Built on NiceGUI (FastAPI + Quasar + Vue 3) in pure Python. Eliminates full-page reruns and manages state reactively over WebSockets.
* **Unified State Management**: Consolidates legacy fragmented config files into a single typed `master_config.json` with automatic backwards-compatible synchronization to `multi_report_config.txt`.
* **Hardware Abstraction Layer (HAL) & Simulator Mode**: Toggle between production hardware pass-through and a synthetic storage array to test and preview without physical disks.
* **Real-Time Thermal Telemetry**: Continuous background polling (every 3 seconds) rendering multi-line temperature curves via Apache ECharts with warning (45°C/50°C) reference lines.
* **SMART Health Urgent Failure Matrix**: High-impact failure triage table monitoring Reallocated Sectors (05), Pending Sectors (197), Offline Uncorrectable (198), and UDMA CRC Errors (199).
* **Focused LBA Slamming & Surface Sweeps**: Direct unbuffered IO (`dd iflag=direct`) targeting weak sectors to force controller reallocations, non-destructive `badblocks` sweeps, and destructive multi-pass burn-in.
* **Safety Interlocks**: Automatic detection of OS/boot disks and active ZFS pool members, plus a modal confirmation dialog requiring manual typing of the drive's exact serial number to unlock destructive write tests.
* **Interactive ZFS Troubleshooting Wizard**: Parses `zpool status -v` to separate cable/RAM checksum faults from physical disk IO errors, tracks active scrubs/resilvers, and provides single-click `zpool scrub` and `zpool clear` remediation.
* **Automated Background Scheduler**: Containerized cron-free scheduler (Daily, Weekly, or Custom) with live countdowns and automatic report email dispatch.
* **Isolated Reports Viewer**: Standalone iframe report viewer powered by a dedicated FastAPI streaming route, complete with print stylesheets and HTML downloads.
* **Single-Click Diagnostic Support Dump**: One-click generation of a sanitized `.tar.gz` bundle containing `zpool status`, `smartctl -x` for all drives, `lsscsi`, and kernel storage logs (`dmesg`), with passwords redacted for TrueNAS community forum troubleshooting.

---

## Deployment on TrueNAS SCALE

### Prerequisites
* TrueNAS SCALE (22.x, 23.x, 24.x, or 25.x Fangtooth)
* SSH access to your TrueNAS CLI
* Docker & Docker Compose installed on host

---

### Quick Start (5-Step Setup Guide)

#### 1. Create the Application Dataset
In the TrueNAS SCALE Web GUI:
* Navigate to **Datasets** -> Select your storage pool (e.g. `Pool1`).
* Click **Add Dataset** and name it `multireport-gui` (or place it inside an existing `apps` dataset).
* Set **Dataset Preset** to **Generic** (standard POSIX permissions).

#### 2. Download the Project Files
Open an SSH terminal to your TrueNAS server, navigate to your dataset path, and get the files:

* **Option A: Via Git Clone** (Recommended):
  ```bash
  cd /mnt/Pool1/docker_apps   # Adjust to your dataset path
  git clone https://github.com/<your-username>/multireport-gui.git
  cd multireport-gui


* **Option B: Via ZIP Download:**

    Download the repository ZIP from GitHub, copy it over, extract the contents into your dataset folder, and enter the directory:
    ```bash

    cd /mnt/Pool1/docker_apps/multireport-gui


#### 3. Export TrueNAS Host Mail Settings

Inside the multireport-gui directory on your TrueNAS terminal, run this one-line command to export your TrueNAS system email credentials to the persistent config folder:

```bash
mkdir -p config/user && midclt call mail.config > config/user/mail_config.json && chmod 600 config/user/mail_config.json
```
This allows the container's mailer to securely route reports through your established TrueNAS SMTP server without having to re-enter passwords.

#### 4. Build and Launch the Container

Start the application container in the background:
```bash
docker compose up --build -d
```
5. Complete First-Run Web Setup

    Open your web browser to:
    ```text

    http://<YOUR-TRUENAS-IP>:8080

    The Welcome Setup Dialog will appear automatically.

    Enter your destination email address and click Save & Complete Setup.

    Multi-Report is ready! Open the Console & Tasks tab and click Run Multi-Report to test your first run.

---
#### Hardware Permissions & Volume Topology

Because low-level ATA/SCSI ioctl commands and raw block inspection are required, the container executes with elevated privileges:
```yaml

privileged: true
network_mode: "host"
security_opt:
  - apparmor:unconfined
volumes:
  - /dev:/dev                         # Raw block devices and controllers
  - /sys:/sys:ro                     # Kernel block queue metrics & SES topology
  - /run/udev:/run/udev:ro           # Udev cache for physical serial extraction
  - /etc/version:/etc/version:ro     # Host TrueNAS OS version identification
  - /etc/localtime:/etc/localtime:ro # Synchronize container time with host clock
  - /etc/timezone:/etc/timezone:ro
  - ./src:/app/src                   # Live code mount
  - ./legacy:/app/legacy             # Script files and historical CSV databases
  - ./config:/config                 # Persistent master_config.json
  - ./reports:/reports               # Archived HTML reports and support dumps
  - ./DS_Logs:/DS_Logs               # S.M.A.R.T. self-test execution logs
```
#### Email & TrueNAS SMTP Configuration

sendemail.py integrates directly with your TrueNAS system email settings. To export your host mail settings into the container:
```bash

midclt call mail.config > config/mail_config.json
chmod 600 config/mail_config.json
```
The application will serve these credentials through its internal midclt compatibility shim, authenticate over SSL/TLS, and dispatch reports automatically.

#### Architecture Overview
```text

multireport-gui/
├── Dockerfile                   # Debian base with smartmontools, lsscsi, and ZFS utils
├── docker-compose.yml           # Privileged host pass-through configuration
├── entrypoint.sh                # Container runtime bootstrapper & symlink generator
├── requirements.txt             # NiceGUI, Pydantic v2, and Google API dependencies
├── legacy/                      # Core Bash & Python storage scripts
│   ├── multi_report.sh          # Mature reporting core script
│   ├── drive_selftest.sh        # S.M.A.R.T. test scheduler
│   ├── render_case.py           # Chassis & disk layout visualizer
│   ├── sendemail.py             # TrueNAS SMTP/OAuth mailer
│   └── smr-check.sh             # SMR drive database detection engine
├── src/
│   ├── main.py                  # NiceGUI app, tabbed navigation, and FastAPI endpoints
│   ├── config/
│   │   ├── models.py            # Pydantic schema models
│   │   ├── manager.py           # Two-tier configuration engine & auto-migration
│   │   ├── defaults.json        # Shipped default blueprint
│   │   └── bridge.py            # Dynamic Bash configuration serializer
│   ├── hal/
│   │   ├── base.py              # Hardware Abstraction Layer interface
│   │   ├── live.py              # Live smartctl, lsblk, and zpool parser
│   │   └── simulator.py         # Synthetic offline mock dataset
│   ├── process/
│   │   ├── supervisor.py        # Asynchronous child subprocess manager & PID tracker
│   │   ├── scheduler.py         # Background automated scheduler
│   │   ├── telemetry.py         # 3-second thermal ring-buffer scraper
│   │   └── test_runner.py       # LBA slamming and surface testing engine
│   ├── ui/
│   │   └── views/
│   │       ├── reports_viewer.py        # Dynamic iframe report renderer
│   │       ├── terminal_console.py      # Real-time WebSocket terminal log
│   │       ├── config_zpool.py          # Zpool/ZFS Settings (Screenshot 1)
│   │       ├── config_global_drives.py  # Global Drive Settings (Screenshot 3)
│   │       ├── config_custom_drives.py  # Custom Drive Overrides (Screenshot 2)
│   │       ├── config_scheduler.py      # Automated schedule triggers & email
│   │       └── diagnostics_wizard.py    # ECharts, Urgent Matrix, LBA Slammer & ZFS Wizard
│   └── utils/
│       └── system_dump.py       # Sanitized support bundle generator (.tar.gz)
```

> For a detailed log of upstream script patches and container solutions, see [docs/LEGACY_MODIFICATIONS.md](docs/LEGACY_MODIFICATIONS.md).



