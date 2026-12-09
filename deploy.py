#!/usr/bin/env python3
"""
deploy.py
Pre-flight launcher, service orchestrator, and test runner for MultiReport Studio.
Supports smart build detection (SHA-256 dependency hashing), automated root escalation,
permission self-healing, hands-off launch by default, dedicated management menu ('./deploy.sh menu'),
and direct CLI subcommands ('test', 'restart', 'build', 'logs', 'down', 'status', 'open').

Usage:
    ./deploy.sh              # Default: smart hands-off launch (builds only if needed)
    ./deploy.sh menu         # Interactive management dashboard
    ./deploy.sh test         # Runs automated unit tests inside container
    ./deploy.sh restart      # Recreates/restarts container to reload live mounts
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


def ensure_root_privileges() -> None:
    """Verifies elevated privileges. Auto-escalates via sudo if available."""
    if os.geteuid() != 0:
        if shutil.which("sudo"):
            print("\033[1;33m[!] Elevated privileges (sudo) required for storage container operations.\033[0m")
            print("\033[1;36m[*] Escalating with sudo...\033[0m")
            sys.exit(subprocess.call(["sudo", sys.executable] + sys.argv))
        else:
            print("\033[1;31m[ERROR] This deployment script requires root or sudo privileges.\033[0m")
            sys.exit(1)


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


def check_docker() -> None:
    """Verifies Docker CLI, Compose plugin, and active Docker daemon."""
    try:
        subprocess.run(
            ["docker", "compose", "version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    except FileNotFoundError:
        print("\n[ERROR] 'docker' command was not found on this system.")
        print("  - If running on TrueNAS, ensure you are on TrueNAS SCALE 24.10+ or newer.")
        print("  - If running on generic Linux (Debian/Ubuntu/Fedora), install Docker via:")
        print("    curl -fsSL https://get.docker.com | sh\n")
        sys.exit(1)
    except subprocess.CalledProcessError:
        print("\n[ERROR] 'docker compose' plugin is unavailable.")
        print("  Please verify Docker Compose is installed and functional.\n")
        sys.exit(1)

    try:
        subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    except subprocess.CalledProcessError:
        print("\n[ERROR] Docker daemon is not running or current user lacks docker group permissions.")
        print("  Try executing with 'sudo ./deploy.sh' or check systemctl status docker.\n")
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
    try:
        out = subprocess.check_output(
            ["docker", "compose", "images", "-q", SERVICE_NAME],
            cwd=BASE_DIR,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return bool(out)
    except Exception:
        return False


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
    try:
        out = subprocess.check_output(
            ["docker", "compose", "ps", "-q", SERVICE_NAME],
            cwd=BASE_DIR,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out if out else None
    except Exception:
        return None


def get_container_status_string() -> str:
    """Returns human-readable status of the container."""
    container_id = get_own_container_id()
    if not container_id:
        return "\033[91m○ STOPPED\033[0m"
    try:
        state = subprocess.check_output(
            ["docker", "inspect", "--format", "{{.State.Status}} (Up since {{.State.StartedAt}})", container_id],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return f"\033[92m● RUNNING\033[0m ({state[:35]}...)"
    except Exception:
        return "\033[92m● RUNNING\033[0m"


def get_own_bound_port(container_id: str, network_mode: str) -> int | None:
    """Determines which port our existing container is already using."""
    try:
        if network_mode == "bridge":
            out = subprocess.check_output(
                ["docker", "port", container_id],
                stderr=subprocess.DEVNULL,
                text=True,
            )
            m = re.search(r":(\d+)", out)
            return int(m.group(1)) if m else None
        else:
            out = subprocess.check_output(
                ["docker", "inspect", "--format", "{{range .Config.Env}}{{println .}}{{end}}", container_id],
                stderr=subprocess.DEVNULL,
                text=True,
            )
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
        cmd = ["docker", "compose", "exec", SERVICE_NAME, "python3", "-m", "unittest", "discover", "tests"]
        if test_args:
            cmd.extend(test_args)
        print(f"[*] Executing unit tests in running container ({SERVICE_NAME})...\n")
    else:
        cmd = ["docker", "compose", "run", "--rm", SERVICE_NAME, "python3", "-m", "unittest", "discover", "tests"]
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

    compose_cmd = ["docker", "compose", "up", "-d"]
    if needs_build:
        print(f"[*] Dependencies modified or image missing (SHA: {current_hash}) -> Building container...")
        compose_cmd.insert(3, "--build")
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
            subprocess.call(["docker", "compose", "down"], cwd=BASE_DIR)
        elif choice == "4":
            execute_smart_launch(force_build=True)
        elif choice == "5":
            run_container_tests([])
        elif choice == "6":
            subprocess.call(["docker", "compose", "logs", "-f", "--tail", "100"], cwd=BASE_DIR)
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
    ensure_root_privileges()
    check_docker()

    raw_args = sys.argv[1:]

    # 1. Interactive Menu Subcommand: './deploy.sh menu'
    if raw_args and raw_args[0] == "menu":
        run_interactive_menu()
        sys.exit(0)

    # 2. Test Runner Subcommand: './deploy.sh test'
    if raw_args and raw_args[0] == "test":
        ret = run_container_tests(raw_args[1:])
        sys.exit(ret)

    # 3. Open Browser Subcommand: './deploy.sh open'
    if raw_args and raw_args[0] == "open":
        open_web_gui()
        sys.exit(0)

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
    cmd = ["docker", "compose"] + raw_args
    ret = subprocess.call(cmd, cwd=BASE_DIR)
    sys.exit(ret)


if __name__ == "__main__":
    main()
