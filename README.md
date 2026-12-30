# MultiReport Studio for TrueNAS SCALE & Linux

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
[![Python: 3.12](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED.svg)](https://www.docker.com/)
[![Platform](https://img.shields.io/badge/Platform-TrueNAS%20SCALE%20%7C%20Linux-orange.svg)](https://www.truenas.com/)

A self-contained, high-performance, pure-Python web application and hardware diagnostic appliance engineered for TrueNAS SCALE and enterprise Linux storage servers.

Built with **Python 3.12**, **NiceGUI** (FastAPI + Starlette + Quasar + Vue 3), and **Docker**, it replaces the legacy 15,000-line Bash toolchain with an asynchronous, event-driven engine that compiles comprehensive storage reports in **~9 seconds** (compared to ~7 minutes for legacy shell scripts), while providing real-time Apache ECharts thermal telemetry, physical chassis mapping, and disaster recovery backups.

---

## Key Features

- **Pure-Python Native Storage Engine**: Generates responsive, inline-styled HTML storage reports and dispatches them via SMTP or OAuth 2.0 in ~9 seconds with zero shell dependencies.
- **Physical Chassis Catalog & Backplane Mapper**: Data-driven chassis catalog with built-in templates for:
  - **Supermicro**: SC847 4U (36-Bay), CSE829 2U (12+4+2), SC836 3U (16-Bay), SC846 4U (24-Bay), and SC826 2U (12-Bay).
  - **Dell PowerEdge**: R740xd series (24SFF All-SAS/SATA, 24SFF with 4/8/12 NVMe splits, 12LFF Front, 12LFF + 2 Rear FlexBay, and 12LFF + 4 Mid-plane + 2 Rear).
  - **QNAP Expansion**: REXP-1220U-RP (12-Bay) and TS-879U-RP (8-Bay).
  - **45Drives**: Storinator S45 (45 Top-Loading Bays).
  - **Custom User Presets**: One-click **"Save as New Preset"** exports any custom layout to `/config/user/presets/` permanently.
- **Cold-Boot Snapshot Caching (`/config/user/cache/`)**: Automatically caches hardware topology and telemetry snapshots to persistent storage, mounting the web GUI in **< 30 milliseconds** on boot.
- **Hardware Drift Auditor**: Continuously audits physical controller slots to detect moved, replaced, missing, or unassigned drives using physical serial numbers and canonical hardware addresses.
- **Real-Time Thermal Monitoring**: 3-second background polling ring buffers rendering multi-series curves via Apache ECharts with warning (45°C) and critical (50°C) threshold bands, outlier scoping, and a scalable Fleet Thermal Density Heatmap Matrix.
- **Long-Term Drive Trends**: Local SQLite history of drive temperatures and available SMART metrics, with configurable retention, charts, CSV export, and database backup.
- **Protocol-Aware Failure Triage (SMART Urgent Matrix)**: High-impact diagnostic matrix separating SATA ATA registers (05, 188, 194, 197, 198, 199), SAS SCSI Grown Defect Lists and Error Counter Logs, and NVMe health logs.
- **Custom Drive Overrides & Defect Baselines**: Per-drive baseline offsets across 5 critical attributes (05, 197, 198, 199, 188) to eliminate alert fatigue without sacrificing sensitivity to new defects.
- **Non-Destructive LBA Read Slamming**: Direct unbuffered I/O reads (`dd iflag=direct`) bypassing the Linux page cache to force drive controllers to remap weak sectors.
- **OpenZFS ABI Parity & ZFS Wizard**: Real-time comparison between container userspace (`zfsutils-linux`) and host kernel module (`/dev/zfs`), ZFS ARC cache sizing/hit ratios, and one-click pool scrub/clear fault isolation.
- **Disaster Recovery (TrueNAS Config & Key Backup)**: One-click on-demand download of your TrueNAS SQLite database (`/data/freenas-v1.db`) and master encryption seed (`/data/pwenc_secret`) as a `.tar.gz` bundle.
- **Integrated Help & Documentation Browser**: Built-in Markdown reader with live full-text keyword search and hot-reloading from `./docs`.

---

## Architecture & Technology Stack

```text
multireport-studio/
├── Dockerfile              # Python 3.12-slim-trixie + smartmontools 7.5 + OpenZFS 2.3.x
├── docker-compose.yaml     # Privileged bridge container with host socket mounts & tmpfs scratch
├── deploy.sh               # Shell entrypoint wrapper
├── deploy.py               # Pre-flight port conflict scanner, launcher & test runner
├── LICENSE                 # GNU General Public License v3 (GPLv3)
├── requirements.txt        # NiceGUI, Pydantic v2, Requests, Google APIs, Jinja2, psutil
├── docs/                   # Markdown guides rendered in the Help & Docs view
│   ├── 01_Getting_Started.md
│   ├── 02_Server_and_Email_Setup.md
│   ├── 03_Chassis_Mapping_and_Geometry.md
│   ├── 04_SAS_vs_SATA_Diagnostics.md
│   ├── 05_Disaster_Recovery_and_Backups.md
│   ├── 06_Chassis_Catalog_and_Dell_R740xd.md
│   ├── 07_Troubleshooting_and_FAQ.md
│   ├── 08_Custom_Drive_Overrides_and_Baselines.md
│   └── 09_Thermal_Telemetry_and_Heatmap.md
└── src/
    ├── main.py             # NiceGUI application, navigation, FastAPI endpoints
    ├── config/             # Pydantic models, defaults, two-tier manager with .bak failover
    ├── hal/                # Hardware Abstraction Layer (live.py, simulator.py, smart_decoder.py)
    ├── process/            # Task supervisor, scheduler, telemetry, safety checker
    ├── core/
    │   ├── cache.py        # Persistent cold-boot state snapshot caching
    │   ├── chassis/        # Chassis engine, models, catalog, locator, drift auditor
    │   ├── reporting/      # Report collector, evaluator, compiler, Jinja2 template
    │   ├── selftest/       # Pure-Python S.M.A.R.T. coordinator & 14-day rotation planner
    │   └── smr/            # 82-rule pure-Python SMR/CMR detection engine
    ├── ui/                 # NiceGUI views (Dashboard, Diagnostics, Reports, Config Hub, Help)
    └── utils/              # Notifications (SMTP/XOAUTH2), System Info, System Dump
```

---

## Deployment on TrueNAS SCALE & Linux

### Prerequisites
- TrueNAS SCALE (24.x, 25.x, or newer) or generic Linux (Debian, Ubuntu, Fedora, Proxmox)
- Docker & Docker Compose installed on host

---

### Appliance Installation

For a clean installation, download `multireport-appliance.tar.gz` from the
GitHub Release and extract it into a **new, empty** application directory:

```bash
tar -xzf multireport-appliance.tar.gz
./deploy.sh
```

The appliance bundle contains the launcher, Compose file, start guide and base configuration,
but no source-code mounts or development override. It pulls the published image;
the beta release uses `ghcr.io/phild13/multireport-studio:beta`. The image
includes the application, tests and built-in documentation.
The published GHCR package must be public for unauthenticated pulls; otherwise
sign in to GHCR with an account that can access it.

Some graphical extractors create an extra subdirectory. Put the launcher and
Compose file in the intended application directory beside its existing
`config/` and `reports/`, not inside that extra directory. The bundled
`APPLIANCE-START-HERE.txt` has additional guidance.

When existing user data or reports are detected one directory above an appliance
launcher, installation pauses before Docker checks. Choose the parent, the
current directory, another absolute path, or cancel. The launcher shows the
selected paths, asks separately about conflicting files, and requires final
confirmation. It copies only appliance files; it never moves user data. The
launcher may still apply its usual ownership repair to the selected config and
reports directories. The prompt will reappear while data remains in the parent
directory. If a location choice is needed, non-interactive installation stops
instead of choosing automatically.

For an offline installation, also download `multireport-image-offline.tar.gz`
from the **same release** and place it in the application directory before
running `./deploy.sh`. The launcher loads it into Docker automatically.
Keep `config/user/`, `reports/` and `.env` when updating an existing installation.
Do not extract a new appliance bundle over an existing directory without first
backing up its configuration.

The `beta` tag can move to a newer beta. To update an online appliance, run
`docker compose -f docker-compose.yaml pull` and then `./deploy.sh`. If an
older offline image archive is present, move it out of the application directory
first; otherwise the launcher will load that older archive again. Set `APP_IMAGE`
in `.env` to select a specific published image instead.

### Source Checkout (Development)

#### 1. Choose or Create an Application Dataset
In TrueNAS SCALE under **Datasets**, select your pool (e.g., `Pool1`) and ensure you have an `apps` or `docker_apps` dataset.

#### 2. Clone the Repository
Source checkouts include `docker-compose.override.yaml` and use local builds and
live source mounts. By default, local builds use the separate
`multireport-studio:dev` image tag. Use the appliance bundle above to test a clean
installation.
Open an SSH terminal to your server and clone the project:
```bash
cd /mnt/Pool1/docker_apps   # Adjust to your pool path
git clone https://github.com/<your-username>/multireport-studio.git
cd multireport-studio
```

#### 3. Launch via the Pre-Flight Deploy Manager
Launch the stack using the smart deployment manager:
```bash
./deploy.sh
```
*`deploy.sh` runs as the invoking user, audits your host network, avoids port collisions, writes `.env`, generates `OPEN_WEB_UI.html` (clickable over SMB/NFS shares), and brings up the container via Docker Compose.*

The container restarts automatically on server boot (`restart: unless-stopped`),
so after the initial install you do not need the command line or have to remember
to start it. It stays off only if you stop or remove it yourself.

When access to the default local Docker daemon is denied, the launcher uses `sudo`
for Docker commands. It uses cached or passwordless `sudo` without asking, and
otherwise prompts for your password. If the Docker service is stopped and `systemctl`
is available, the launcher tries to start it, using `sudo` if needed. It asks before
installing host packages. In non-interactive sessions, it never prompts and reports
an error if it cannot continue. Custom Docker contexts and endpoints are never
silently switched to a different daemon. On TrueNAS, use its supported Docker
installation rather than installing host packages through the launcher. Docker group
membership is not required if sudo is available.

For start, stop, restart and other commands, or the menu (`./deploy.sh menu`), see
[Launching the Management Menu](#launching-the-management-menu).

Alternatively, use standard Docker Compose:
```bash
sudo docker compose up --build -d
```

#### 4. Access the Web GUI
Open your browser to:
```text
http://<YOUR-SERVER-IP>:8085
```

The application opens directly with dynamic server name branding in the header and browser tab.

---

## Hardware Permissions & Volume Topology

Because low-level ATA/SCSI ioctl commands, raw block inspection, and TrueNAS middleware communication are required, the container executes with elevated privileges:

```yaml
services:
  multireport-studio:
    privileged: true
    network_mode: "bridge"
    pid: "host"
    security_opt:
      - apparmor:unconfined
    ports:
      - "${PORT:-8085}:8080"
    tmpfs:
      - /tmp:size=512M,mode=1777
    volumes:
      - /dev:/dev                                                # Raw block devices & controllers
      - /sys:/sys                                                # Kernel block metrics & locate LEDs
      - /run/udev:/run/udev:ro                                  # Udev database for drive serials
      - /var/run/middleware/middlewared.sock:/var/run/middleware/middlewared.sock:ro  # TrueNAS API
      - /usr/sbin:/host/sbin:ro                                 # Host LSI HBA tools (sas2ircu/sas3ircu)
      - /usr/local/sbin:/host/local_sbin:ro
      - /usr/bin:/host/bin:ro
      - /usr/local/bin:/host/local_bin:ro
      - /etc/version:/etc/version:ro                            # TrueNAS version string
      - /etc/os-release:/etc/host-os-release:ro                 # Host release codename
      - /etc/localtime:/etc/localtime:ro                        # Timezone synchronization
      - /etc/timezone:/etc/timezone:ro
      - ./src:/app/src                                          # Live code mount
      - ./config:/config                                        # Persistent user configuration
      - ./reports:/reports                                      # Archived HTML reports & backups
      - ./docs:/app/docs:ro                                     # Live documentation mount
      - ./tests:/app/tests:ro                                   # Test suite mount
```

---

## Maintenance & Common Operations

### Executing Automated Unit Tests
Run the unit tests directly inside the container environment:
```bash
./deploy.sh test
```
Or directly via Docker Compose:
```bash
sudo docker compose exec multireport-studio python3 -m unittest discover tests
```

### Launching the Management Menu
To open the interactive terminal management dashboard, run this in the installation folder:
```bash
./deploy.sh menu
```
The same tasks are also available as direct commands:

| Command | What it does |
|---|---|
| `./deploy.sh` or `./deploy.sh up -d` | Start the application, building the image if needed |
| `./deploy.sh restart` | Recreate the container, building the image if needed |
| `./deploy.sh build` | Build the image and start the application (source checkout) |
| `./deploy.sh up --build -d` | Run Docker Compose with `--build` directly |
| `./deploy.sh stop` / `./deploy.sh start` | Stop the container, then start it again |
| `./deploy.sh down` | Stop and remove the container; configuration and reports are kept |
| `./deploy.sh pause` / `./deploy.sh unpause` | Suspend the running container, then resume it |
| `./deploy.sh logs` | Show container logs |
| `./deploy.sh status` | Show the container state and web address |
| `./deploy.sh test` | Run the unit tests |

The **Dependencies** status reports whether the image is up to date, the Dockerfile
or requirements changed, the image is missing, or the local build hash is unavailable.
Choose **Start / Update Application** to rebuild automatically when needed.

### Pulling Updates
```bash
cd /mnt/Pool1/docker_apps/multireport-studio
git pull
./deploy.sh up --build -d
```

### Checking Container Logs
```bash
./deploy.sh logs
# or
sudo docker compose logs -f --tail 50
```

### Verifying Toolchain Versions
```bash
# Verify Python version (3.12)
sudo docker compose exec multireport-studio python3 --version

# Verify smartmontools (v7.5)
sudo docker compose exec multireport-studio smartctl --version

# Verify OpenZFS userspace version
sudo docker compose exec multireport-studio zfs --version
```

---

## Acknowledgments & Community Heritage

MultiReport Studio stands on the shoulders of the TrueNAS Community.

Special thanks and acknowledgment are extended to **joeschmuck** on the TrueNAS Community forums, the original author and long-time maintainer of the classic `multi_report.sh` Bash script. For over a decade, `multi_report.sh` served as the foundational bedrock for storage health reporting, disk identification, and automated S.M.A.R.T. monitoring across thousands of FreeNAS and TrueNAS installations worldwide.

MultiReport Studio was conceived as an architectural evolution of that legacy—transitioning from shell scripts to an asynchronous, pure-Python 3.12 native application and visual web suite. It is built upon the collaborative discussions, technical exchanges, and ongoing shared contributions between joeschmuck and the project author.

Gratitude is also extended to the broader TrueNAS and OpenZFS communities for their invaluable feedback, testing datasets, and hardware quirk reports.

---

## License

MultiReport Studio is free and open-source software licensed under the **GNU General Public License v3.0 (GPLv3)**.

See the [LICENSE](LICENSE) file for the complete license terms and conditions.
