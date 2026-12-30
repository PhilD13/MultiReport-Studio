#!/usr/bin/env python3
"""
deploy.py
Pre-flight launcher, service orchestrator, distro-aware installer, air-gapped image loader,
and test runner for MultiReport Studio.
Supports:
  - Graceful rootless execution (no forced sudo; prompts cleanly via 'sudo -v' only if blocked)
  - Automatic directory ownership inheritance (my_user:apps / my_user:admin) and self-healing chown
  - Local .zip archive detection and safe in-place extraction (strictly protecting /config/user/ and /reports/)
  - Air-gapped / offline image loading (multireport-image-offline.tar.gz) and export-image command
  - SHA-256 dependency build hashing (Dockerfile + requirements.txt)
  - Dedicated interactive management menu ('./deploy.sh menu') and CLI subcommands ('test', 'build', 'restart', etc.)

Usage:
    ./deploy.sh              # Smart hands-off launch (pulls/builds only if needed)
    ./deploy.sh menu         # Interactive management dashboard
    ./deploy.sh test         # Runs automated unit tests inside container
    ./deploy.sh restart      # Recreates container to reload mounts cleanly
    ./deploy.sh build        # Forces a clean local image rebuild (--build)
    ./deploy.sh logs         # Follows live container logs (-f)
    ./deploy.sh down         # Stops the container stack
    ./deploy.sh status       # Checks current service and network status
    ./deploy.sh open         # Opens Web GUI in default browser
    ./deploy.sh export-image # Exports multireport-image-offline.tar.gz for sneakernet/offline use
    ./deploy.sh chown        # Re-applies dataset ownership (uid:gid) to all files
"""

import os
import json
import re
import sys
import gzip
import filecmp
import socket
import hashlib
import shutil
import stat
import tempfile
import zipfile
import subprocess
import webbrowser
from pathlib import Path
from typing import List, Tuple, Optional, Dict, Any

# --- Configuration & Paths ---
BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
BUILD_HASH_FILE = BASE_DIR / ".build_hash"
TXT_INFO_FILE = BASE_DIR / "ACCESS_INFO.txt"
HTML_INFO_FILE = BASE_DIR / "OPEN_WEB_UI.html"
OFFLINE_IMAGE_TAR = BASE_DIR / "multireport-image-offline.tar.gz"

DEFAULT_PORT = 8085
STANDARD_SERVICE_NAME = "multireport-studio"


def ensure_executable_bits() -> None:
    """Ensures launcher scripts retain the executable bit across file edits and git pulls."""
    for fname in ("deploy.sh", "deploy.py"):
        fpath = BASE_DIR / fname
        if fpath.exists():
            try:
                current_mode = fpath.stat().st_mode
                fpath.chmod(current_mode | 0o755)
            except OSError:
                pass


def find_compose_file() -> Path:
    """Finds docker-compose.yaml or docker-compose.yml in project root."""
    for cand in ("docker-compose.yaml", "docker-compose.yml"):
        p = BASE_DIR / cand
        if p.exists() and p.is_file():
            return p
    return BASE_DIR / "docker-compose.yaml"


COMPOSE_FILE = find_compose_file()


def detect_service_name() -> str:
    """Dynamically parses compose file to find the primary container service name."""
    if COMPOSE_FILE.exists():
        try:
            content = COMPOSE_FILE.read_text(encoding="utf-8")
            m = re.search(r"^services:\s*\n\s+([a-zA-Z0-9_\-]+):", content, re.MULTILINE)
            if m:
                return m.group(1).strip()
        except Exception:
            pass
    return STANDARD_SERVICE_NAME


SERVICE_NAME = detect_service_name()


def _set_installation_directory(directory: Path) -> None:
    global BASE_DIR, ENV_FILE, BUILD_HASH_FILE, TXT_INFO_FILE, HTML_INFO_FILE
    global OFFLINE_IMAGE_TAR, COMPOSE_FILE, SERVICE_NAME
    BASE_DIR = directory
    ENV_FILE = directory / ".env"
    BUILD_HASH_FILE = directory / ".build_hash"
    TXT_INFO_FILE = directory / "ACCESS_INFO.txt"
    HTML_INFO_FILE = directory / "OPEN_WEB_UI.html"
    OFFLINE_IMAGE_TAR = directory / "multireport-image-offline.tar.gz"
    COMPOSE_FILE = find_compose_file()
    SERVICE_NAME = detect_service_name()


def _location_choice(prompt: str, choices: set[str]) -> str:
    while True:
        try:
            answer = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nInstallation cancelled.")
            return ""
        if not answer or answer in choices:
            return answer
        print("Invalid choice. Please try again, or press Enter to cancel.")


def _parent_data_paths(directory: Path) -> list[Path]:
    candidates = (directory / "config" / "user", directory / "reports")
    return [
        path for path in candidates
        if path.is_dir() and any(item.name != ".gitkeep" for item in path.iterdir())
    ]


def _copy_installation_file(source: Path, destination: Path, previous: Optional[os.stat_result]) -> None:
    """Copy one approved file without copying metadata or overwriting unapproved files."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".multireport-", delete=False) as output:
            temporary = Path(output.name)
            with source.open("rb") as input_file:
                shutil.copyfileobj(input_file, output)
            if previous is not None:
                current = os.fstat(output.fileno())
                if (current.st_uid, current.st_gid) != (previous.st_uid, previous.st_gid):
                    os.fchown(output.fileno(), previous.st_uid, previous.st_gid)
            os.fchmod(output.fileno(), stat.S_IMODE(source.stat().st_mode))
        if previous is not None:
            current = destination.lstat()
            if (not stat.S_ISREG(current.st_mode)
                    or (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_ctime_ns, current.st_size)
                    != (previous.st_dev, previous.st_ino, previous.st_mtime_ns, previous.st_ctime_ns, previous.st_size)):
                raise OSError(f"File changed since approval: {destination}")
            os.replace(temporary, destination)
        else:
            os.link(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def confirm_installation_location() -> bool:
    """Ask before installing an appliance beneath existing application data."""
    if (BASE_DIR / "src").exists():
        return True
    try:
        parent_data = _parent_data_paths(BASE_DIR.parent)
    except OSError as exc:
        print(f"[ERROR] Cannot check the parent directory for existing data: {exc}")
        return False
    if not parent_data:
        return True

    print("\n[!] Possible existing application data was found one directory above.")
    print(f"    Current installation directory: {BASE_DIR}")
    for path in parent_data:
        print(f"    Existing data: {path}")
    print(f"    Installing here would use: {BASE_DIR / 'config'} and {BASE_DIR / 'reports'}")
    if not sys.stdin.isatty():
        print("[ERROR] An interactive location choice is required. No installation was started.")
        return False

    print("\n  [1] Use the parent directory")
    print("  [2] Stay here and use separate data")
    print("  [3] Choose another directory")
    print("  [4] Cancel")
    choice = _location_choice("Choose [1-4] (Enter cancels): ", {"1", "2", "3", "4"})
    if choice in ("", "4"):
        print("Installation cancelled.")
        return False
    if choice == "1":
        target = BASE_DIR.parent
    elif choice == "2":
        target = BASE_DIR
    else:
        try:
            entered = input("Enter an absolute installation directory (Enter cancels): ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nInstallation cancelled.")
            return False
        if not entered:
            print("Installation cancelled.")
            return False
        target = Path(entered).expanduser()
        if not target.is_absolute():
            print("[ERROR] The installation directory must be an absolute path.")
            return False

    try:
        target = target.resolve()
        if target == Path(target.anchor):
            raise ValueError("The filesystem root cannot be used as the installation directory")
        if target.exists() and not target.is_dir():
            raise ValueError(f"Installation destination is not a directory: {target}")
        if target != BASE_DIR and ((target / "src").exists() or (target / "docker-compose.override.yaml").exists()):
            raise ValueError(f"The destination contains a source checkout or Compose override: {target}")

        copies: list[tuple[Path, Path, Optional[os.stat_result]]] = []
        if target != BASE_DIR:
            files = ["deploy.sh", "deploy.py", "docker-compose.yaml", "config/base/base_config.json"]
            if (BASE_DIR / "APPLIANCE-START-HERE.txt").exists():
                files.append("APPLIANCE-START-HERE.txt")
            offline = BASE_DIR / "multireport-image-offline.tar.gz"
            if offline.exists():
                print(f"\nAn offline image archive is present: {offline}")
                copy_offline = _location_choice("Copy it to the selected directory? [y/n/cancel]: ", {"y", "n", "c"})
                if copy_offline in ("", "c"):
                    print("Installation cancelled.")
                    return False
                if copy_offline == "y":
                    files.append(offline.name)
            for name in files:
                source = BASE_DIR / name
                destination = target / name
                if source.is_symlink() or not source.is_file():
                    raise ValueError(f"Required appliance file is missing or is a symbolic link: {source}")
                for part in (destination, *destination.relative_to(target).parents):
                    candidate = part if part.is_absolute() else target / part
                    if candidate != target and candidate.is_symlink():
                        raise ValueError(f"Symbolic link in destination path: {candidate}")
                previous = None
                if destination.exists():
                    if not destination.is_file():
                        raise ValueError(f"Destination is not a regular file: {destination}")
                    if filecmp.cmp(source, destination, shallow=False):
                        continue
                    print(f"\nFile already exists and differs: {destination}")
                    print("Replacing it preserves ownership but may change filesystem ACLs.")
                    decision = _location_choice(
                        "Replace it, keep the existing file, or cancel? [r/k/c]: ", {"r", "k", "c"}
                    )
                    if decision in ("", "c"):
                        print("Installation cancelled.")
                        return False
                    if decision == "k":
                        print(f"Keeping {destination}; the existing file may differ from this release.")
                        continue
                    previous = destination.stat()
                copies.append((source, destination, previous))

        print(f"\nSelected installation directory: {target}")
        print(f"Configuration: {target / 'config'}")
        print(f"Reports:       {target / 'reports'}")
        if target != BASE_DIR:
            print("Existing user configuration, reports and .env files will not be copied or removed.")
            for _, destination, previous in copies:
                print(f"  {'Replace' if previous else 'Copy'}: {destination}")
        print("The deployment may adjust ownership of configuration and report files.")
        print("An existing container for this installation may be recreated.")
        confirmed = _location_choice("Proceed with this installation? [y/cancel]: ", {"y", "c"})
        if confirmed != "y":
            print("Installation cancelled.")
            return False
        if target != BASE_DIR:
            target.mkdir(parents=True, exist_ok=True)
            for source, destination, previous in copies:
                _copy_installation_file(source, destination, previous)
            _set_installation_directory(target)
            print(f"Future commands should use: {target / 'deploy.sh'}")
        return True
    except (OSError, ValueError) as exc:
        print(f"[ERROR] Could not prepare the installation location: {exc}")
        print("Installation stopped. Previously approved files may have been copied; user data was not moved.")
        return False


# ==============================================================================
# PERMISSION RESOLUTION & SELF-HEALING OWNERSHIP (UID:GID)
# ==============================================================================

def get_target_ownership() -> Tuple[int, int]:
    """
    Resolves the intended non-root UID:GID for project files.
    Priority:
      1. Explicit APP_UID / APP_GID in .env or environment
      2. Directory stat ownership (e.g. my_user:apps on TrueNAS datasets)
      3. Caller's SUDO_UID / SUDO_GID if running elevated
      4. Current process getuid() / getgid()
    """
    env_uid = os.environ.get("APP_UID")
    env_gid = os.environ.get("APP_GID")

    dir_stat = BASE_DIR.stat()
    dir_uid = dir_stat.st_uid
    dir_gid = dir_stat.st_gid

    sudo_uid = os.environ.get("SUDO_UID")
    sudo_gid = os.environ.get("SUDO_GID")

    if env_uid and env_uid.isdigit():
        target_uid = int(env_uid)
    elif dir_uid != 0:
        target_uid = dir_uid
    elif sudo_uid and sudo_uid.isdigit():
        target_uid = int(sudo_uid)
    else:
        target_uid = os.getuid()

    if env_gid and env_gid.isdigit():
        target_gid = int(env_gid)
    elif dir_gid != 0:
        target_gid = dir_gid
    elif sudo_gid and sudo_gid.isdigit():
        target_gid = int(sudo_gid)
    else:
        target_gid = os.getgid()

    return target_uid, target_gid


def self_heal_permissions() -> None:
    """
    Re-applies non-root dataset ownership to generated files and persistent directories.
    Guarantees files never remain locked as root:root.
    """
    target_uid, target_gid = get_target_ownership()
    targets = [
        ENV_FILE,
        BUILD_HASH_FILE,
        TXT_INFO_FILE,
        HTML_INFO_FILE,
        BASE_DIR / "config",
        BASE_DIR / "reports",
    ]

    for t in targets:
        if t.exists():
            try:
                os.chown(t, target_uid, target_gid)
                if t.is_dir():
                    for root, dirs, files in os.walk(t):
                        for d in dirs:
                            try:
                                os.chown(os.path.join(root, d), target_uid, target_gid)
                            except OSError:
                                pass
                        for f in files:
                            try:
                                os.chown(os.path.join(root, f), target_uid, target_gid)
                            except OSError:
                                pass
            except (PermissionError, OSError):
                pass


# ==============================================================================
# GRACEFUL DOCKER ELEVATION CHECK
# ==============================================================================

_DOCKER_CMD_PREFIX: Optional[List[str]] = None


def custom_docker_target() -> Optional[str]:
    """Names the non-default Docker context or endpoint in use, if any."""
    context = os.environ.get("DOCKER_CONTEXT")
    if not context or context == "default":
        host = os.environ.get("DOCKER_HOST")
        if host:
            return None if host == "unix:///var/run/docker.sock" else "DOCKER_HOST"
        if not context:
            try:
                config_dir = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
                context = json.loads((config_dir / "config.json").read_text(encoding="utf-8")).get("currentContext")
            except (OSError, ValueError, AttributeError, RuntimeError):
                return None
    return f"Docker context '{context}'" if context and context != "default" else None


def resolve_docker_command_prefix() -> List[str]:
    """
    Determines whether Docker can be executed rootlessly or requires sudo.
    Returns:
      ["docker"] if rootless access is available.
      ["sudo", "docker"] if elevated access is required.
    """
    global _DOCKER_CMD_PREFIX
    if _DOCKER_CMD_PREFIX is not None:
        return _DOCKER_CMD_PREFIX

    # 1. Test rootless / current user access directly
    try:
        res = subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if res.returncode == 0:
            _DOCKER_CMD_PREFIX = ["docker"]
            return _DOCKER_CMD_PREFIX
    except FileNotFoundError:
        pass

    # sudo would drop these settings and act on a different daemon.
    target = custom_docker_target()
    if target:
        print(f"\033[1;31m[ERROR] Cannot reach the Docker daemon selected by {target}.\033[0m")
        print("Check that it is running and that your user can access it. sudo was not used.")
        sys.exit(1)

    # 2. Test cached / passwordless sudo
    if shutil.which("sudo"):
        try:
            res = subprocess.run(
                ["sudo", "-n", "docker", "info"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if res.returncode == 0:
                _DOCKER_CMD_PREFIX = ["sudo", "docker"]
                return _DOCKER_CMD_PREFIX
        except Exception:
            pass

        # 3. Prompt user for elevation
        if not sys.stdin.isatty():
            print("\033[1;31m[ERROR] Docker access requires sudo, and this session cannot prompt for a password.\033[0m")
            print("Run the launcher from a terminal, or with sudo.")
            sys.exit(1)
        print("\033[1;33m[!] Docker daemon access requires elevated privileges.\033[0m")
        print("\033[1;36m[*] Requesting sudo authentication...\033[0m")
        ret = subprocess.call(["sudo", "-v"])
        if ret == 0:
            _DOCKER_CMD_PREFIX = ["sudo", "docker"]
            return _DOCKER_CMD_PREFIX
        else:
            print("\033[1;31m[ERROR] Elevation was cancelled or denied.\033[0m")
            sys.exit(1)

    _DOCKER_CMD_PREFIX = ["docker"]
    return _DOCKER_CMD_PREFIX


def run_docker_command(args: List[str], **kwargs) -> int:
    """Executes a docker/compose command using the resolved elevation prefix."""
    prefix = resolve_docker_command_prefix()
    cmd = prefix + args
    return subprocess.call(cmd, cwd=BASE_DIR, **kwargs)


def check_output_docker(args: List[str], **kwargs) -> str:
    """Runs a docker/compose command and returns its stripped stdout."""
    prefix = resolve_docker_command_prefix()
    cmd = prefix + args
    return subprocess.check_output(cmd, cwd=BASE_DIR, text=True, stderr=subprocess.DEVNULL, **kwargs).strip()


# ==============================================================================
# LOCAL ARCHIVE & AIR-GAPPED OFFLINE DETECTOR
# ==============================================================================

def unpack_local_zip(zip_path: Path) -> bool:
    """
    Safely extracts a local release zip in-place into BASE_DIR.
    Features:
      - Strips top-level GitHub directory wrappers (e.g. MultiReport-Studio-main/).
      - Strictly protects /config/user/, /reports/, and .env from being overwritten.
      - Updates application code (src/, docs/, tests/) and config/base/base_config.json.
    """
    print("\n" + "=" * 68)
    print(f"  📦 Local Release Archive Detected: \033[1;36m{zip_path.name}\033[0m")
    print(f"  Target Destination: {BASE_DIR}")
    print("=" * 68)

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            namelist = zf.namelist()
            if not namelist:
                print("  [!] Error: Zip archive is empty.")
                return False

            first_entry = namelist[0].split("/")[0] + "/"
            has_wrapper = all(name.startswith(first_entry) for name in namelist if name.strip())

            updated_files = 0
            preserved_files = 0

            for member in namelist:
                if has_wrapper:
                    clean_rel = member[len(first_entry):]
                else:
                    clean_rel = member

                if not clean_rel or clean_rel.endswith("/"):
                    continue

                dest_file = BASE_DIR / clean_rel

                # STRICT PRESERVATION RULES
                is_protected = (
                    clean_rel.startswith("config/user/")
                    or clean_rel.startswith("reports/")
                    or clean_rel == ".env"
                )

                if is_protected and dest_file.exists():
                    preserved_files += 1
                    continue

                dest_file.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as source, open(dest_file, "wb") as target:
                    shutil.copyfileobj(source, target)
                updated_files += 1

            print(f"  [✓] Application Code (src/, docs/, tests/)   -> Updated ({updated_files} files)")
            print(f"  [✓] Base Blueprint (config/base/)            -> Updated")
            print(f"  [🔒] User Configuration (config/user/)       -> PRESERVED ({preserved_files} kept intact)")
            print(f"  [🔒] Generated Reports & Diagnostics         -> PRESERVED")
            print("=" * 68 + "\n")
            return True

    except Exception as e:
        print(f"  [ERROR] Failed to extract archive {zip_path.name}: {e}")
        return False


def check_and_extract_local_archives() -> None:
    """Checks if core application files are missing and inspects for a local *.zip to unpack."""
    has_app_files = (BASE_DIR / "src" / "main.py").exists() or (BASE_DIR / "docker-compose.yaml").exists()

    local_zips = sorted(BASE_DIR.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not has_app_files and local_zips:
        unpack_local_zip(local_zips[0])


def check_and_load_offline_image() -> bool:
    """
    Detects multireport-image-offline.tar.gz and loads it directly into Docker cache
    using 'docker load -i ...'. Enables zero-internet air-gapped deployments.
    """
    if not OFFLINE_IMAGE_TAR.exists():
        return False

    print("\n" + "=" * 68)
    print(f"  📦 Offline Container Bundle Detected: \033[1;36m{OFFLINE_IMAGE_TAR.name}\033[0m")
    print("  Importing pre-built layers into local Docker image cache...")
    print("=" * 68)

    ret = run_docker_command(["load", "-i", str(OFFLINE_IMAGE_TAR)])
    if ret == 0:
        print("  [✓] Pre-built container image loaded successfully (Air-Gapped Mode)!\n")
        return True
    else:
        print("  [!] Warning: 'docker load' failed. Continuing to standard pre-flight.")
        return False


def display_offline_rescue_screen() -> None:
    """Displays a beginner-friendly rescue guide if an offline server is missing its image."""
    print("\n" + "=" * 68)
    print("  📦 Offline Server Detected (No Internet Connection)")
    print("=" * 68)
    print("  MultiReport Studio needs its pre-compiled container image.")
    print("  Because this server cannot reach the internet to build or pull:\n")
    print("  1. On any connected computer (laptop, phone, PC):")
    print("     👉 Open: https://github.com/phil-degruy/multireport-studio/releases/latest")
    print("     👉 Download: 'multireport-image-offline.tar.gz'\n")
    print(f"  2. Copy that file into this directory:")
    print(f"     {BASE_DIR}/\n")
    print("  3. Run ./deploy.sh again.")
    print("     The script will auto-detect the image and install it in seconds!")
    print("=" * 68 + "\n")


# ==============================================================================
# OS DISTRIBUTION & DOCKER TOOLCHAIN DETECTION
# ==============================================================================

def detect_os_distribution() -> dict:
    """Parses /etc/os-release to identify host Linux distribution and packaging family."""
    info = {"id": "generic", "id_like": "", "name": "Linux", "pretty_name": "Generic Linux", "family": "generic"}
    for p in (Path("/etc/host-os-release"), Path("/etc/os-release"), Path("/usr/lib/os-release")):
        if p.exists():
            try:
                content = p.read_text(encoding="utf-8", errors="replace")
                for line in content.splitlines():
                    if "=" in line:
                        k, v = line.split("=", 1)
                        clean_v = v.strip().strip('"').strip("'")
                        if k == "ID":
                            info["id"] = clean_v.lower()
                        elif k == "ID_LIKE":
                            info["id_like"] = clean_v.lower()
                        elif k == "NAME":
                            info["name"] = clean_v
                        elif k == "PRETTY_NAME":
                            info["pretty_name"] = clean_v
                break
            except Exception:
                pass

    dist_id = info["id"]
    id_like = info["id_like"]

    if dist_id in ("pop", "ubuntu", "linuxmint", "mint", "zorin", "elementary") or "ubuntu" in id_like:
        info["family"] = "ubuntu"
    elif dist_id in ("debian", "raspbian") or "debian" in id_like:
        info["family"] = "debian"
    elif dist_id in ("fedora", "rhel", "centos", "rocky", "almalinux") or "fedora" in id_like or "rhel" in id_like:
        info["family"] = "fedora"
    elif dist_id in ("arch", "manjaro", "endeavouros") or "arch" in id_like:
        info["family"] = "arch"
    elif dist_id in ("suse", "opensuse", "opensuse-leap", "opensuse-tumbleweed") or "suse" in id_like:
        info["family"] = "suse"

    return info


DISTRO_INSTALL_RECIPES = {
    "ubuntu": {
        "label": "Ubuntu / Pop!_OS / Linux Mint (APT Native)",
        "commands": [
            ["apt-get", "update"],
            ["apt-get", "install", "-y", "docker.io", "docker-compose-v2"],
            ["systemctl", "enable", "--now", "docker"],
        ],
        "shell_command": "sudo apt update && sudo apt install -y docker.io docker-compose-v2 && sudo systemctl enable --now docker",
    },
    "debian": {
        "label": "Debian GNU/Linux (APT Native)",
        "commands": [
            ["apt-get", "update"],
            ["apt-get", "install", "-y", "docker.io", "docker-compose-plugin"],
            ["systemctl", "enable", "--now", "docker"],
        ],
        "shell_command": "sudo apt update && sudo apt install -y docker.io docker-compose-plugin && sudo systemctl enable --now docker",
    },
    "fedora": {
        "label": "Fedora / RHEL / Rocky / AlmaLinux (DNF Native)",
        "commands": [
            ["dnf", "install", "-y", "moby-engine", "docker-compose"],
            ["systemctl", "enable", "--now", "docker"],
        ],
        "shell_command": "sudo dnf install -y moby-engine docker-compose && sudo systemctl enable --now docker",
    },
    "arch": {
        "label": "Arch Linux / Manjaro (Pacman)",
        "commands": [
            ["pacman", "-Sy", "--noconfirm", "docker", "docker-compose"],
            ["systemctl", "enable", "--now", "docker"],
        ],
        "shell_command": "sudo pacman -Sy --noconfirm docker docker-compose && sudo systemctl enable --now docker",
    },
    "suse": {
        "label": "openSUSE / SLES (Zypper)",
        "commands": [
            ["zypper", "install", "-y", "docker", "docker-compose"],
            ["systemctl", "enable", "--now", "docker"],
        ],
        "shell_command": "sudo zypper install -y docker docker-compose && sudo systemctl enable --now docker",
    },
}


def prompt_install_docker(distro: dict) -> None:
    """Interactively installs or displays verified distro-native Docker packages."""
    family = distro.get("family", "generic")
    pretty = distro.get("pretty_name", "Linux")
    recipe = DISTRO_INSTALL_RECIPES.get(family)

    print("\n" + "=" * 68)
    print("  [ERROR] Docker and/or Docker Compose was not found on this system.")
    print("  MultiReport Studio requires Docker & Docker Compose to run.")
    print("=" * 68)
    print(f"  Detected Platform: \033[1;36m{pretty}\033[0m")

    # TrueNAS SCALE detection
    if Path("/etc/version").exists() or "truenas" in pretty.lower():
        print("\n  TrueNAS SCALE Notice:")
        print("  - Docker is included natively in TrueNAS SCALE 24.10+ (Electric Eel).")
        print("  - If running on TrueNAS SCALE, verify systemd service: 'systemctl status docker'\n")
        sys.exit(1)

    if not recipe:
        print("\n  Manual Installation Required:")
        print("  Install 'docker' and 'docker-compose' using your distribution package manager.\n")
        sys.exit(1)

    print(f"  Native Package Recommendation: {recipe['label']}")
    print(f"  Command: \033[1;32m{recipe['shell_command']}\033[0m")
    print("=" * 68)

    if not sys.stdin.isatty():
        sys.exit(1)

    print("\nOptions:")
    print(f"  [1] Auto-install native packages now ({recipe['label']})")
    print("  [2] Select a different distribution")
    print("  [q] Quit and install manually")

    choice = input("\nSelect an option [1, 2, q]: ").strip().lower()

    target_recipe = None
    if choice == "1":
        target_recipe = recipe
    elif choice == "2":
        print("\nSupported Distribution Families:")
        keys = list(DISTRO_INSTALL_RECIPES.keys())
        for i, k in enumerate(keys, 1):
            print(f"  [{i}] {DISTRO_INSTALL_RECIPES[k]['label']}")
        sel = input("Select distribution number [1-5]: ").strip()
        if sel.isdigit() and 1 <= int(sel) <= len(keys):
            target_recipe = DISTRO_INSTALL_RECIPES[keys[int(sel) - 1]]
        else:
            print("[!] Invalid selection. Exiting.")
            sys.exit(1)
    else:
        print("\nPlease run the recommended command above, then re-run ./deploy.sh\n")
        sys.exit(1)

    print(f"\n[*] Executing native installation for {target_recipe['label']}...")
    for cmd in target_recipe["commands"]:
        print(f"  -> Running: {' '.join(cmd)}")
        if os.geteuid() != 0 and shutil.which("sudo"):
            cmd = ["sudo"] + cmd
        ret = subprocess.call(cmd)
        if ret != 0:
            print(f"\n[ERROR] Command failed with code {ret}. Please complete installation manually.")
            sys.exit(ret)

    print("\n[✓] Docker and Docker Compose successfully installed!\n")


def check_docker() -> None:
    """Verifies Docker CLI, Compose plugin, and active Docker daemon."""
    docker_bin = shutil.which("docker")
    distro = detect_os_distribution()

    if not docker_bin:
        prompt_install_docker(distro)

    # Check for docker compose plugin
    try:
        subprocess.run(
            ["docker", "compose", "version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        print("\n[ERROR] 'docker compose' (v2 plugin) was not found.")
        prompt_install_docker(distro)

    # Verify Docker daemon is running; attempt start if stopped
    resolve_docker_command_prefix()
    try:
        check_output_docker(["info"])
    except subprocess.CalledProcessError:
        if shutil.which("systemctl"):
            print("[*] Docker daemon is stopped. Attempting 'systemctl start docker'...")
            sys_cmd = ["systemctl", "start", "docker"]
            if os.geteuid() != 0 and shutil.which("sudo"):
                sys_cmd = (["sudo"] if sys.stdin.isatty() else ["sudo", "-n"]) + sys_cmd
            subprocess.call(sys_cmd)

        try:
            check_output_docker(["info"])
        except subprocess.CalledProcessError:
            print("\n[ERROR] Docker daemon is not active. Please start it via: sudo systemctl start docker\n")
            sys.exit(1)


# ==============================================================================
# HASHING, BUILD DETECTION & NETWORK UTILITIES
# ==============================================================================

def calculate_dependency_hash() -> str:
    """Computes a SHA-256 signature across Dockerfile and requirements.txt."""
    hasher = hashlib.sha256()
    for fname in ("Dockerfile", "requirements.txt"):
        fpath = BASE_DIR / fname
        if fpath.exists():
            hasher.update(fpath.read_bytes())
        else:
            hasher.update(b"missing")
    return hasher.hexdigest()[:16]


def get_stored_build_hash() -> str:
    """Reads the last recorded build hash from .build_hash if present."""
    if BUILD_HASH_FILE.exists():
        try:
            return BUILD_HASH_FILE.read_text(encoding="utf-8").strip()
        except Exception:
            pass
    return ""


def save_build_hash(current_hash: str) -> None:
    """Saves the current build hash to .build_hash with open permissions."""
    try:
        BUILD_HASH_FILE.write_text(current_hash, encoding="utf-8")
        target_uid, target_gid = get_target_ownership()
        try:
            os.chown(BUILD_HASH_FILE, target_uid, target_gid)
            BUILD_HASH_FILE.chmod(0o666)
        except OSError:
            pass
    except OSError:
        pass


def check_image_exists() -> bool:
    """
    Checks whether the Docker image for our service has already been built.
    Raises if Docker cannot be queried, so a failure is never read as "missing".
    """
    return bool(check_output_docker(["compose", "images", "-q", SERVICE_NAME]))


def detect_network_mode() -> str:
    """Inspects compose file to determine if 'host' or 'bridge' mode is used."""
    if COMPOSE_FILE.exists():
        try:
            content = COMPOSE_FILE.read_text(encoding="utf-8")
            if re.search(r"^\s*network_mode:\s*['\"]?host['\"]?", content, re.MULTILINE):
                return "host"
        except Exception:
            pass
    return "bridge"


def get_host_ip() -> str:
    """Detects the primary routed LAN IP address of this host machine."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        pass

    try:
        host_name = socket.gethostname()
        ip_cand = socket.gethostbyname(host_name)
        if ip_cand and not ip_cand.startswith("127."):
            return ip_cand
    except Exception:
        pass

    return "localhost"


def is_port_in_use(port: int) -> bool:
    """Tests if a TCP port can be bound on all network interfaces."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return False
        except OSError:
            return True


def get_own_container_id() -> str | None:
    """Returns container ID if this service is currently running."""
    try:
        out = check_output_docker(["compose", "ps", "-q", SERVICE_NAME])
        return out if out else None
    except Exception:
        return None


def get_container_status_string() -> str:
    """Returns human-readable status of the container."""
    container_id = get_own_container_id()
    if not container_id:
        return "\033[91m○ STOPPED\033[0m"
    try:
        state = check_output_docker(["inspect", "--format", "{{.State.Status}} (Up since {{.State.StartedAt}})", container_id])
        return f"\033[92m● RUNNING\033[0m ({state[:35]}...)"
    except Exception:
        return "\033[92m● RUNNING\033[0m"


def get_own_bound_port(container_id: str, network_mode: str) -> int | None:
    """Determines which port our existing container is already using."""
    try:
        if network_mode == "bridge":
            out = check_output_docker(["port", container_id])
            m = re.search(r":(\d+)", out)
            return int(m.group(1)) if m else None
        else:
            out = check_output_docker(["inspect", "--format", "{{range .Config.Env}}{{println .}}{{end}}", container_id])
            m = re.search(r"^PORT=(\d+)", out, re.MULTILINE)
            return int(m.group(1)) if m else None
    except Exception:
        return None


def read_env_port() -> int:
    """Reads PORT from .env if present, otherwise returns DEFAULT_PORT."""
    if ENV_FILE.exists():
        try:
            content = ENV_FILE.read_text(encoding="utf-8")
            m = re.search(r"^PORT=(\d+)", content, re.MULTILINE)
            if m:
                return int(m.group(1))
        except Exception:
            pass
    return DEFAULT_PORT


def update_env_file(port: int, host_ip: str) -> None:
    """Safely updates PORT and HOST_IP in .env with dataset ownership."""
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    updates = {"PORT": str(port), "HOST_IP": host_ip}
    found = set()

    for i, line in enumerate(lines):
        for key, val in updates.items():
            if line.startswith(f"{key}="):
                lines[i] = f"{key}={val}"
                found.add(key)

    for key, val in updates.items():
        if key not in found:
            lines.append(f"{key}={val}")

    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    target_uid, target_gid = get_target_ownership()
    try:
        os.chown(ENV_FILE, target_uid, target_gid)
    except OSError:
        pass


def write_access_files(port: int, host_ip: str, network_mode: str) -> None:
    """Generates ACCESS_INFO.txt and OPEN_WEB_UI.html with dataset ownership."""
    network_url = f"http://{host_ip}:{port}"
    local_url = f"http://localhost:{port}"

    txt_content = (
        f"MultiReport Studio - Access Information\n"
        f"======================================\n"
        f"Service Name  : {SERVICE_NAME}\n"
        f"Network Mode  : {network_mode}\n"
        f"Assigned Port : {port}\n"
        f"Network URL   : {network_url}\n"
        f"Local URL     : {local_url}\n\n"
        f"Tip: If accessing this folder over an SMB/NFS share,\n"
        f"double-click OPEN_WEB_UI.html to open the application directly in your browser.\n"
    )
    TXT_INFO_FILE.write_text(txt_content, encoding="utf-8")

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta http-equiv="refresh" content="0; url={network_url}">
  <title>Launching MultiReport Studio...</title>
</head>
<body style="font-family: system-ui, -apple-system, sans-serif; padding: 2.5rem; line-height: 1.6; background-color: #f8fafc; color: #0f172a;">
  <div style="max-width: 600px; margin: 0 auto; background: white; padding: 2rem; border-radius: 8px; border: 1px solid #cbd5e1; box-shadow: 0 4px 12px rgba(0,0,0,0.05);">
    <h2 style="color: #0284c7; margin-top: 0;">MultiReport Studio</h2>
    <p>Application is running on port <strong>{port}</strong> ({network_mode} mode).</p>
    <p>If your browser does not redirect automatically, click below:</p>
    <ul>
      <li><strong>Network Access (LAN):</strong> <a href="{network_url}" style="color: #0284c7; font-weight: bold;">{network_url}</a></li>
      <li><strong>Local Access:</strong> <a href="{local_url}" style="color: #64748b;">{local_url}</a></li>
    </ul>
  </div>
</body>
</html>
"""
    HTML_INFO_FILE.write_text(html_content, encoding="utf-8")
    target_uid, target_gid = get_target_ownership()

    for f in (TXT_INFO_FILE, HTML_INFO_FILE):
        try:
            os.chown(f, target_uid, target_gid)
            f.chmod(0o666)
        except OSError:
            pass


# ==============================================================================
# CONTAINER LAUNCH & TESTING RUNNERS
# ==============================================================================

def execute_smart_launch(force_build: bool = False, force_recreate: bool = False) -> int:
    """
    Core smart launch pipeline:
      - Automatically detects and unpacks local *.zip if app files are missing
      - Checks for offline image bundle (multireport-image-offline.tar.gz)
      - Audits ports and updates .env
      - Uses pre-built image or builds locally
      - Performs self-healing chown pass on dataset files
    """
    check_and_extract_local_archives()
    check_docker()

    # Pre-create persistent folders with dataset ownership before Docker touches them
    target_uid, target_gid = get_target_ownership()
    for d_path in (BASE_DIR / "config", BASE_DIR / "reports"):
        d_path.mkdir(parents=True, exist_ok=True)
        try:
            os.chown(d_path, target_uid, target_gid)
        except OSError:
            pass

    # Check for offline image bundle on air-gapped systems
    check_and_load_offline_image()

    network_mode = detect_network_mode()
    host_ip = get_host_ip()
    desired_port = read_env_port()

    container_id = get_own_container_id()
    own_port = get_own_bound_port(container_id, network_mode) if container_id else None

    port = desired_port
    while is_port_in_use(port) and port != own_port:
        print(f"[Pre-flight] Port {port} is occupied on this host. Scanning {port + 1}...")
        port += 1

    update_env_file(port, host_ip)
    write_access_files(port, host_ip, network_mode)

    # Dependency staleness check
    current_hash = calculate_dependency_hash()
    stored_hash = get_stored_build_hash()
    try:
        image_exists = check_image_exists()
    except (subprocess.CalledProcessError, OSError):
        print("[ERROR] Could not check for the container image, so nothing was built or started.")
        print("Run 'docker compose images' in this folder to see Docker's error.")
        return 1

    # If src/ does not exist, run in Appliance Mode (no local override mount)
    has_local_src = (BASE_DIR / "src").exists()
    compose_args = ["compose"]
    if not has_local_src:
        compose_args.extend(["-f", "docker-compose.yaml"])

    needs_build = force_build or (has_local_src and (not image_exists or (current_hash != stored_hash)))

    compose_cmd = compose_args + ["up", "-d"]
    if needs_build and has_local_src:
        print(f"[*] Dependencies modified or image missing (SHA: {current_hash}) -> Building container...")
        compose_cmd.insert(len(compose_args) + 1, "--build")
    elif force_recreate or container_id:
        compose_cmd.append("--force-recreate")

    print(f"\n[Pre-flight] Service: {SERVICE_NAME} | Mode: {network_mode} | Port: {port}")
    print(f"[Pre-flight] Generated {TXT_INFO_FILE.name} and {HTML_INFO_FILE.name}")
    print(f"[Pre-flight] Web GUI URL: http://{host_ip}:{port}\n")

    ret = run_docker_command(compose_cmd)
    if ret == 0:
        if has_local_src:
            save_build_hash(current_hash)
        self_heal_permissions()
        print("\n" + "=" * 62)
        print("  🚀 MultiReport Studio is online!")
        print(f"  👉 Access Web GUI: http://{host_ip}:{port}")
        print("=" * 62 + "\n")
    elif not image_exists and not has_local_src:
        display_offline_rescue_screen()

    return ret


def run_container_tests(test_args: list[str]) -> int:
    """Executes the unit test suite inside the container environment."""
    container_id = get_own_container_id()
    if container_id:
        cmd = ["compose", "exec", SERVICE_NAME, "python3", "-m", "unittest", "discover", "tests"]
        if test_args:
            cmd.extend(test_args)
        print(f"[*] Executing unit tests in running container ({SERVICE_NAME})...\n")
    else:
        cmd = ["compose", "run", "--rm", SERVICE_NAME, "python3", "-m", "unittest", "discover", "tests"]
        if test_args:
            cmd.extend(test_args)
        print(f"[*] Executing unit tests in one-shot container ({SERVICE_NAME})...\n")

    ret = run_docker_command(cmd)
    self_heal_permissions()
    return ret


def export_offline_image() -> int:
    """Exports container image to multireport-image-offline.tar.gz for air-gapped systems."""
    print("\n" + "=" * 68)
    print("  📦 Exporting Container Image for Sneakernet / Air-Gapped Use")
    print(f"  Output Archive: {OFFLINE_IMAGE_TAR.name}")
    print("=" * 68)

    image_tag = f"{SERVICE_NAME}:latest"
    try:
        out = check_output_docker(["compose", "images", SERVICE_NAME])
        for line in out.splitlines():
            if SERVICE_NAME in line:
                parts = line.split()
                if len(parts) >= 2:
                    image_tag = f"{parts[1]}:{parts[2]}" if len(parts) >= 3 else parts[1]
                    break
    except Exception:
        pass

    cmd = ["save", image_tag]
    prefix = resolve_docker_command_prefix()
    full_cmd = prefix + cmd

    try:
        with tempfile.TemporaryFile() as stderr_file:
            p1 = subprocess.Popen(full_cmd, stdout=subprocess.PIPE, stderr=stderr_file)
            try:
                if p1.stdout is None:
                    raise RuntimeError("Docker save output pipe was not created")
                with p1.stdout as image_stream, gzip.open(OFFLINE_IMAGE_TAR, "wb") as f_out:
                    shutil.copyfileobj(image_stream, f_out)
                returncode = p1.wait()

                if returncode != 0:
                    stderr_file.seek(0)
                    err = stderr_file.read().decode("utf-8", errors="replace")
                    print(f"  [ERROR] Image export failed: {err}")
                    return returncode
            finally:
                if p1.poll() is None:
                    p1.kill()
                    p1.wait()

        target_uid, target_gid = get_target_ownership()
        try:
            os.chown(OFFLINE_IMAGE_TAR, target_uid, target_gid)
        except OSError:
            pass
        size_mb = round(OFFLINE_IMAGE_TAR.stat().st_size / (1024 * 1024), 1)
        print(f"  [✓] Successfully exported {OFFLINE_IMAGE_TAR.name} ({size_mb} MB)!")
        print(f"  You can now copy this file to an offline server to install in seconds.\n")
        return 0
    except Exception as e:
        print(f"  [ERROR] Exception during export: {e}")
        return 1


def open_web_gui() -> None:
    """Launches the default web browser to the local application URL."""
    host_ip = get_host_ip()
    port = read_env_port()
    url = f"http://{host_ip}:{port}"
    print(f"[*] Opening browser to {url}...")
    try:
        webbrowser.open(url)
    except Exception as e:
        print(f"[!] Could not open browser automatically: {e}")


# ==============================================================================
# INTERACTIVE TERMINAL DASHBOARD MENU
# ==============================================================================

def run_interactive_menu() -> None:
    """Interactive terminal dashboard menu for MultiReport Studio."""
    while True:
        network_mode = detect_network_mode()
        host_ip = get_host_ip()
        port = read_env_port()
        url = f"http://{host_ip}:{port}"
        status_str = get_container_status_string()
        current_hash = calculate_dependency_hash()
        stored_hash = get_stored_build_hash()
        try:
            image_exists = check_image_exists()
        except (subprocess.CalledProcessError, OSError):
            image_exists = None
        target_uid, target_gid = get_target_ownership()

        if image_exists is None:
            img_status = "\033[91m✗ Could not check (run 'docker compose images')\033[0m"
        elif not image_exists:
            img_status = "\033[93m⚠️  Image Missing (Build/Pull Required)\033[0m"
        elif (BASE_DIR / "src").exists() and current_hash != stored_hash:
            img_status = f"\033[93m⚠️  Dependencies Modified (Rebuild recommended)\033[0m"
        else:
            img_status = f"\033[92m✓ Up-to-date\033[0m"

        print("\n" + "=" * 68)
        print("  🚀 MultiReport Studio — Management Dashboard")
        print("=" * 68)
        print(f"  • Service Name  : {SERVICE_NAME}")
        print(f"  • Container     : {status_str}")
        print(f"  • Network & Port: {network_mode} (Host Port {port} -> Container 8080)")
        print(f"  • Web GUI URL   : \033[1;34m{url}\033[0m")
        print(f"  • Image Status  : {img_status}")
        print(f"  • Ownership     : UID {target_uid} : GID {target_gid} (Dataset aligned)")
        print("=" * 68)
        print("  [1] Start / Update Application (Smart launch)")
        print("  [2] Recreate Container (up -d --force-recreate for ZFS mounts)")
        print("  [3] Stop Container Stack (down)")
        print("  [4] Full Clean Image Rebuild (--build --no-cache)")
        print("  [5] Run Container Unit Tests")
        print("  [6] View Live Container Logs (logs -f)")
        print("  [7] Open Web GUI in Browser (xdg-open)")
        print("  [8] Export Offline Container Image (.tar.gz for Sneakernet)")
        print("  [9] Re-apply Permissions (Self-healing chown to dataset)")
        print("  [q] Exit Menu")
        print("=" * 68)

        choice = input("Select an option [1-9, q]: ").strip().lower()

        if choice == "1":
            execute_smart_launch()
        elif choice == "2":
            execute_smart_launch(force_recreate=True)
        elif choice == "3":
            run_docker_command(["compose", "down"])
        elif choice == "4":
            execute_smart_launch(force_build=True)
        elif choice == "5":
            run_container_tests([])
        elif choice == "6":
            run_docker_command(["compose", "logs", "-f", "--tail", "100"])
        elif choice == "7":
            open_web_gui()
        elif choice == "8":
            export_offline_image()
        elif choice == "9":
            self_heal_permissions()
            print("[✓] Re-applied dataset ownership permissions to all files.")
        elif choice in ("q", "quit", "exit"):
            print("\nExiting MultiReport Studio management menu.\n")
            break
        else:
            print("\n[!] Invalid selection. Please enter 1-9 or q.")


def main() -> None:
    raw_args = sys.argv[1:]

    if (not raw_args or raw_args[0] in ("up", "start", "build", "restart", "menu")):
        if not confirm_installation_location():
            sys.exit(1)

    ensure_executable_bits()

    # Check for local .zip extraction before running commands
    check_and_extract_local_archives()

    # 1. Interactive Menu Subcommand: './deploy.sh menu'
    if raw_args and raw_args[0] == "menu":
        run_interactive_menu()
        sys.exit(0)

    # 2. Test Runner Subcommand: './deploy.sh test'
    if raw_args and raw_args[0] == "test":
        ret = run_container_tests(raw_args[1:])
        sys.exit(ret)

    # 3. Export Offline Image Subcommand: './deploy.sh export-image'
    if raw_args and raw_args[0] in ("export-image", "export"):
        ret = export_offline_image()
        sys.exit(ret)

    # 4. Self-Healing Chown Subcommand: './deploy.sh chown'
    if raw_args and raw_args[0] == "chown":
        self_heal_permissions()
        print("[✓] Dataset ownership (uid:gid) re-applied.")
        sys.exit(0)

    # 5. Open Browser Subcommand: './deploy.sh open'
    if raw_args and raw_args[0] == "open":
        open_web_gui()
        sys.exit(0)

    # 6. Status Subcommand: './deploy.sh status'
    if raw_args and raw_args[0] == "status":
        host_ip = get_host_ip()
        port = read_env_port()
        print(f"\nService       : {SERVICE_NAME}")
        print(f"Status        : {get_container_status_string()}")
        print(f"Web GUI URL   : http://{host_ip}:{port}\n")
        sys.exit(0)

    # 7. Build Subcommand: './deploy.sh build'
    if raw_args and raw_args[0] == "build":
        ret = execute_smart_launch(force_build=True)
        sys.exit(ret)

    # 8. Recreate / Restart Subcommand: './deploy.sh restart'
    if raw_args and raw_args[0] == "restart":
        ret = execute_smart_launch(force_recreate=True)
        sys.exit(ret)

    # 9. Default Zero-Touch Execution: './deploy.sh' (no args) or './deploy.sh up'
    if not raw_args or raw_args == ["up", "-d"] or raw_args == ["up"]:
        ret = execute_smart_launch()
        sys.exit(ret)

    # 10. Standard Passthrough for Docker Compose commands (logs, down, ps, etc.)
    check_docker()
    ret = run_docker_command(["compose"] + raw_args)
    self_heal_permissions()
    sys.exit(ret)


if __name__ == "__main__":
    main()
