#!/usr/bin/env python3
"""
deploy.py
Pre-flight launcher, service orchestrator, distro-aware installer, and test runner for MultiReport Studio.
Supports smart build detection (SHA-256 dependency hashing), on-demand privilege escalation,
native distro-specific Docker installation (preventing get.docker.com repository corruption),
permission self-healing, hands-off launch by default, dedicated management menu ('./deploy.sh menu'),
and direct CLI subcommands ('test', 'restart', 'build', 'logs', 'down', 'status', 'open').

Usage:
    ./deploy.sh              # Default: smart hands-off launch (builds only if needed)
    ./deploy.sh menu         # Interactive management dashboard
    ./deploy.sh test         # Runs automated unit tests inside container
    ./deploy.sh restart      # Recreates container to reload live mounts
    ./deploy.sh build        # Forces a clean image rebuild (--build)
    ./deploy.sh logs         # Follows live container logs (-f)
    ./deploy.sh down         # Stops the container stack
    ./deploy.sh status       # Checks current service and network status
    ./deploy.sh open         # Opens Web GUI in default browser
"""

import os
import re
import sys
import socket
import hashlib
import shutil
import subprocess
import webbrowser
from pathlib import Path

# --- Configuration & Paths ---
BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
BUILD_HASH_FILE = BASE_DIR / ".build_hash"
TXT_INFO_FILE = BASE_DIR / "ACCESS_INFO.txt"
HTML_INFO_FILE = BASE_DIR / "OPEN_WEB_UI.html"

DEFAULT_PORT = 8085
STANDARD_SERVICE_NAME = "multireport-studio"
DOCKER_COMMAND = ["docker"]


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


def request_elevation(reason: str) -> bool:
    """Ask before authenticating for a specific privileged operation."""
    if os.geteuid() == 0:
        return True
    if not sys.stdin.isatty():
        print(f"[ERROR] {reason} requires elevation; cannot prompt in a non-interactive session.")
        return False
    if not shutil.which("sudo"):
        print(f"[ERROR] {reason} requires sudo, but sudo is not installed.")
        return False
    try:
        answer = input(f"{reason} requires sudo. Continue? [y/N]: ").strip().lower()
    except EOFError:
        answer = ""
    if answer not in ("y", "yes"):
        print("[ERROR] Elevation declined.")
        return False
    if subprocess.call(["sudo", "-v"]) != 0:
        print("[ERROR] Sudo authentication failed.")
        return False
    return True


def privileged_command(command: list[str]) -> list[str]:
    return command if os.geteuid() == 0 else ["sudo"] + command


def docker_command(*args: str) -> list[str]:
    return DOCKER_COMMAND + list(args)


def using_default_local_docker() -> bool:
    """Only fall back to sudo when it can be pinned to the same local daemon."""
    if os.environ.get("DOCKER_HOST"):
        return False
    if os.environ.get("DOCKER_CONTEXT"):
        return False
    result = subprocess.run(
        ["docker", "context", "show"], capture_output=True, text=True, check=False
    )
    return result.returncode == 0 and result.stdout.strip() == "default"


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
        print("  - Docker & Docker Compose are included natively in TrueNAS SCALE 24.10+ (Electric Eel).")
        print("  - If running on TrueNAS SCALE, verify systemd service: 'systemctl status docker'\n")
        sys.exit(1)

    if not recipe:
        print("\n  Manual Installation Required:")
        print("  Install 'docker' and 'docker-compose' using your distribution package manager.\n")
        sys.exit(1)

    print(f"  Native Package Recommendation: {recipe['label']}")
    print(f"  Command: \033[1;32m{recipe['shell_command']}\033[0m")
    print("=" * 68)

    # If running non-interactively, print commands and exit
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

    if not request_elevation("Installing Docker host packages"):
        sys.exit(1)

    print(f"\n[*] Executing native installation for {target_recipe['label']}...")
    for cmd in target_recipe["commands"]:
        print(f"  -> Running: {' '.join(cmd)}")
        ret = subprocess.call(privileged_command(cmd))
        if ret != 0:
            print(f"\n[ERROR] Command failed with code {ret}. Please complete installation manually.")
            sys.exit(ret)

    print("\n[✓] Docker and Docker Compose successfully installed!\n")


def check_docker() -> None:
    """Verify Docker access, requesting elevation only when necessary."""
    DOCKER_COMMAND[:] = ["docker"]
    docker_bin = shutil.which("docker")
    distro = detect_os_distribution()

    if not docker_bin:
        prompt_install_docker(distro)
        if not shutil.which("docker"):
            print("[ERROR] Docker was not found after installation.")
            sys.exit(1)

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
        try:
            subprocess.run(
                ["docker", "compose", "version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
        except (subprocess.CalledProcessError, FileNotFoundError):
            print("[ERROR] Docker Compose was not found after installation.")
            sys.exit(1)

    attempted_start = False
    while True:
        result = subprocess.run(
            docker_command("info"), stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, check=False,
        )
        if result.returncode == 0:
            return
        error = result.stderr.strip()
        lowered = error.lower()

        if ("permission denied" in lowered or "access denied" in lowered) and DOCKER_COMMAND == ["docker"] and os.geteuid() != 0:
            if not using_default_local_docker():
                print("[ERROR] Docker access was denied. Refusing to switch Docker contexts with sudo.")
                print(error)
                sys.exit(1)
            if not request_elevation("Accessing the local Docker daemon"):
                sys.exit(1)
            DOCKER_COMMAND[:] = ["sudo", "docker", "--host", "unix:///var/run/docker.sock"]
            compose = subprocess.run(
                docker_command("compose", "version"),
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=False,
            )
            if compose.returncode != 0:
                print("[ERROR] Docker Compose is unavailable through sudo.")
                print(compose.stderr.strip())
                sys.exit(1)
            continue

        if (
            not attempted_start
            and "cannot connect to the docker daemon" in lowered
            and shutil.which("systemctl")
            and using_default_local_docker()
        ):
            status = subprocess.run(
                ["systemctl", "is-active", "docker"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
            )
            if status.stdout.strip() in ("inactive", "failed"):
                if not request_elevation("Starting the stopped Docker service"):
                    sys.exit(1)
                if subprocess.call(privileged_command(["systemctl", "start", "docker"])) != 0:
                    print("[ERROR] Failed to start the Docker service.")
                    sys.exit(1)
                attempted_start = True
                continue

        print("[ERROR] Docker daemon access failed.")
        if error:
            print(error)
        sys.exit(1)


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
    """Saves the current build hash to .build_hash."""
    try:
        BUILD_HASH_FILE.write_text(current_hash, encoding="utf-8")
        os.chmod(BUILD_HASH_FILE, 0o666)
    except OSError:
        pass


def check_image_exists() -> bool:
    """Checks whether the Docker image for our service has already been built."""
    image = subprocess.check_output(
        docker_command("compose", "config", "--images", SERVICE_NAME),
        cwd=BASE_DIR,
        text=True,
    ).strip()
    if not image or "\n" in image:
        raise RuntimeError(f"Could not determine the Docker image for {SERVICE_NAME}.")
    result = subprocess.run(
        docker_command("image", "inspect", image),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return True
    if "no such image" in result.stderr.lower():
        return False
    raise RuntimeError(f"Could not inspect Docker image {image}: {result.stderr.strip()}")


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
    """Authoritatively tests if a TCP port can be bound on all network interfaces."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return False
        except OSError:
            return True


def get_own_container_id() -> str | None:
    """Returns container ID if this service is currently running."""
    out = subprocess.check_output(
        docker_command("compose", "ps", "-q", SERVICE_NAME),
        cwd=BASE_DIR,
        text=True,
    ).strip()
    return out if out else None


def get_container_status_string() -> str:
    """Returns human-readable status of the container."""
    container_id = get_own_container_id()
    if not container_id:
        return "\033[91m○ STOPPED\033[0m"
    state = subprocess.check_output(
        docker_command("inspect", "--format", "{{.State.Status}} (Up since {{.State.StartedAt}})", container_id),
        text=True,
    ).strip()
    return f"\033[92m● RUNNING\033[0m ({state[:35]}...)"


def get_own_bound_port(container_id: str, network_mode: str) -> int | None:
    """Determines which port our existing container is already using."""
    if network_mode == "bridge":
        out = subprocess.check_output(docker_command("port", container_id), text=True)
        m = re.search(r":(\d+)", out)
        return int(m.group(1)) if m else None
    out = subprocess.check_output(
        docker_command("inspect", "--format", "{{range .Config.Env}}{{println .}}{{end}}", container_id),
        text=True,
    )
    m = re.search(r"^PORT=(\d+)", out, re.MULTILINE)
    return int(m.group(1)) if m else None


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
    """Safely updates PORT and HOST_IP in .env with open permissions for dataset shares."""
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
    try:
        os.chmod(ENV_FILE, 0o666)
    except OSError:
        pass


def write_access_files(port: int, host_ip: str, network_mode: str) -> None:
    """Generates ACCESS_INFO.txt and OPEN_WEB_UI.html in the project root directory."""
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

    for f in (TXT_INFO_FILE, HTML_INFO_FILE):
        try:
            os.chmod(f, 0o666)
        except OSError:
            pass


def run_container_tests(test_args: list[str]) -> int:
    """Executes the unit test suite inside the container environment."""
    container_id = get_own_container_id()
    if container_id:
        cmd = docker_command("compose", "exec", SERVICE_NAME, "python3", "-m", "unittest", "discover", "tests")
        if test_args:
            cmd.extend(test_args)
        print(f"[*] Executing unit tests in running container ({SERVICE_NAME})...\n")
    else:
        cmd = docker_command("compose", "run", "--rm", SERVICE_NAME, "python3", "-m", "unittest", "discover", "tests")
        if test_args:
            cmd.extend(test_args)
        print(f"[*] Executing unit tests in one-shot container ({SERVICE_NAME})...\n")

    return subprocess.call(cmd, cwd=BASE_DIR)


def execute_smart_launch(force_build: bool = False, force_recreate: bool = False) -> int:
    """
    Core smart launch pipeline: audits ports, detects dependency changes,
    builds if needed, and uses 'up -d' to recreate container cleanly for ZFS mounts.
    """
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
    image_exists = check_image_exists()

    needs_build = force_build or not image_exists or (current_hash != stored_hash)

    compose_cmd = docker_command("compose", "up", "-d")
    if needs_build:
        print(f"[*] Dependencies modified or image missing (SHA: {current_hash}) -> Building container...")
        compose_cmd.insert(len(DOCKER_COMMAND) + 2, "--build")
    elif force_recreate or container_id:
        compose_cmd.append("--force-recreate")

    print(f"\n[Pre-flight] Service: {SERVICE_NAME} | Mode: {network_mode} | Port: {port}")
    print(f"[Pre-flight] Generated {TXT_INFO_FILE.name} and {HTML_INFO_FILE.name}")
    print(f"[Pre-flight] Web GUI URL: http://{host_ip}:{port}\n")

    ret = subprocess.call(compose_cmd, cwd=BASE_DIR)
    if ret == 0:
        save_build_hash(current_hash)
        print("\n" + "=" * 62)
        print("  🚀 MultiReport Studio is online!")
        print(f"  👉 Access Web GUI: http://{host_ip}:{port}")
        print("=" * 62 + "\n")

    return ret


def open_web_gui() -> None:
    """Launches the default web browser to the local or LAN application URL."""
    host_ip = get_host_ip()
    port = read_env_port()
    url = f"http://{host_ip}:{port}"
    print(f"[*] Opening browser to {url}...")
    try:
        webbrowser.open(url)
    except Exception as e:
        print(f"[!] Could not open browser automatically: {e}")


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
        image_exists = check_image_exists()

        if not image_exists:
            img_status = "\033[93m⚠️  Image Missing (Build Required)\033[0m"
        elif not stored_hash:
            img_status = "\033[93m⚠️  Build hash unavailable (Rebuild required)\033[0m"
        elif current_hash != stored_hash:
            img_status = f"\033[93m⚠️  Dockerfile / requirements.txt Modified (Rebuild recommended)\033[0m"
        else:
            img_status = f"\033[92m✓ Up-to-date\033[0m (SHA: {current_hash})"

        print("\n" + "=" * 68)
        print("  🚀 MultiReport Studio — Management Dashboard")
        print("=" * 68)
        print(f"  • Service Name  : {SERVICE_NAME}")
        print(f"  • Container     : {status_str}")
        print(f"  • Network & Port: {network_mode} (Host Port {port} -> Container 8080)")
        print(f"  • Web GUI URL   : \033[1;34m{url}\033[0m")
        print(f"  • Dependencies  : {img_status}")
        print("=" * 68)
        print("  [1] Start / Update Application (Smart Launch with auto-build)")
        print("  [2] Recreate Container (up -d --force-recreate for ZFS mounts)")
        print("  [3] Stop Container Stack (down)")
        print("  [4] Full Clean Rebuild (--build --no-cache)")
        print("  [5] Run Container Unit Tests (28 tests)")
        print("  [6] View Live Container Logs (logs -f)")
        print("  [7] Open Web GUI in Browser (xdg-open)")
        print("  [8] Check Status & Ports")
        print("  [q] Exit Menu")
        print("=" * 68)

        choice = input("Select an option [1-8, q]: ").strip().lower()

        if choice == "1":
            execute_smart_launch()
        elif choice == "2":
            execute_smart_launch(force_recreate=True)
        elif choice == "3":
            subprocess.call(docker_command("compose", "down"), cwd=BASE_DIR)
        elif choice == "4":
            execute_smart_launch(force_build=True)
        elif choice == "5":
            run_container_tests([])
        elif choice == "6":
            subprocess.call(docker_command("compose", "logs", "-f", "--tail", "100"), cwd=BASE_DIR)
        elif choice == "7":
            open_web_gui()
        elif choice == "8":
            continue
        elif choice in ("q", "quit", "exit"):
            print("\nExiting MultiReport Studio management menu.\n")
            break
        else:
            print("\n[!] Invalid selection. Please enter 1-8 or q.")


def main() -> None:
    ensure_executable_bits()
    raw_args = sys.argv[1:]

    if raw_args and raw_args[0] == "open":
        open_web_gui()
        sys.exit(0)

    check_docker()

    # 1. Interactive Menu Subcommand: './deploy.sh menu'
    if raw_args and raw_args[0] == "menu":
        run_interactive_menu()
        sys.exit(0)

    # 2. Test Runner Subcommand: './deploy.sh test'
    if raw_args and raw_args[0] == "test":
        ret = run_container_tests(raw_args[1:])
        sys.exit(ret)

    # 4. Status Subcommand: './deploy.sh status'
    if raw_args and raw_args[0] == "status":
        host_ip = get_host_ip()
        port = read_env_port()
        print(f"\nService       : {SERVICE_NAME}")
        print(f"Status        : {get_container_status_string()}")
        print(f"Web GUI URL   : http://{host_ip}:{port}\n")
        sys.exit(0)

    # 5. Build Subcommand: './deploy.sh build'
    if raw_args and raw_args[0] == "build":
        ret = execute_smart_launch(force_build=True)
        sys.exit(ret)

    # 6. Recreate / Restart Subcommand: './deploy.sh restart'
    if raw_args and raw_args[0] == "restart":
        ret = execute_smart_launch(force_recreate=True)
        sys.exit(ret)

    # 7. Default Zero-Touch Execution: './deploy.sh' (no args) or './deploy.sh up'
    if not raw_args or raw_args == ["up", "-d"] or raw_args == ["up"]:
        ret = execute_smart_launch()
        sys.exit(ret)

    # 8. Standard Passthrough for Docker Compose commands (logs, down, ps, etc.)
    cmd = docker_command("compose", *raw_args)
    ret = subprocess.call(cmd, cwd=BASE_DIR)
    sys.exit(ret)


if __name__ == "__main__":
    main()
