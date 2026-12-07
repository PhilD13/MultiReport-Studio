#!/usr/bin/env python3
"""
deploy.py
Pre-flight launcher, service orchestrator, and test runner for MultiReport Studio.
Supports both 'bridge' and 'host' networking modes on TrueNAS SCALE and generic Linux servers.

Usage:
    ./deploy.py              # Default: launches or updates stack (docker compose up -d)
    ./deploy.py up -d
    ./deploy.py restart
    ./deploy.py down
    ./deploy.py logs -f
    ./deploy.py test         # Runs automated unit tests inside the container
    ./deploy.py test -v      # Runs unit tests with verbose output
"""

import os
import re
import socket
import subprocess
import sys
from pathlib import Path

# --- Configuration & Paths ---
BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
TXT_INFO_FILE = BASE_DIR / "ACCESS_INFO.txt"
HTML_INFO_FILE = BASE_DIR / "OPEN_WEB_UI.html"

DEFAULT_PORT = 8085
STANDARD_SERVICE_NAME = "multireport-studio"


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
        print("  Try executing with 'sudo ./deploy.py' or check systemctl status docker.\n")
        sys.exit(1)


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
    """Returns container ID if this service is already active."""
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


def get_own_bound_port(container_id: str, network_mode: str) -> int | None:
    """Determines which port our existing container is already using so restarts preserve it."""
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
    """Executes the test suite inside the container environment."""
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


def main() -> None:
    check_docker()

    raw_args = sys.argv[1:] if len(sys.argv) > 1 else ["up", "-d"]

    # Handle './deploy.py test' subcommand
    if raw_args and raw_args[0] == "test":
        ret = run_container_tests(raw_args[1:])
        sys.exit(ret)

    compose_args = raw_args
    network_mode = detect_network_mode()
    host_ip = get_host_ip()
    desired_port = read_env_port()

    # Check if existing container is already running so restarts preserve its port
    container_id = get_own_container_id()
    own_port = get_own_bound_port(container_id, network_mode) if container_id else None

    port = desired_port
    # Only scan for port conflicts if creating or starting containers
    if compose_args[0] not in ("down", "stop", "rm", "logs", "ps"):
        while is_port_in_use(port) and port != own_port:
            print(f"[Pre-flight] Port {port} is occupied on this host. Scanning {port + 1}...")
            port += 1

    update_env_file(port, host_ip)
    write_access_files(port, host_ip, network_mode)

    print(f"\n[Pre-flight] Service: {SERVICE_NAME} | Mode: {network_mode} | Port: {port}")
    print(f"[Pre-flight] Generated {TXT_INFO_FILE.name} and {HTML_INFO_FILE.name}")
    print(f"[Pre-flight] Web GUI URL: http://{host_ip}:{port}\n")

    cmd = ["docker", "compose"] + compose_args
    ret = subprocess.call(cmd, cwd=BASE_DIR)
    if ret == 0 and compose_args[0] in ("up", "start"):
        print("\n" + "=" * 62)
        print("  🚀 MultiReport Studio is online!")
        print(f"  👉 Access Web GUI: http://{host_ip}:{port}")
        print("=" * 62 + "\n")

    sys.exit(ret)


if __name__ == "__main__":
    main()
