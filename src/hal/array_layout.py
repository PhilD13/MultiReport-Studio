"""Parses which array and vdev each disk belongs to (ZFS and mdadm)."""

import re
from typing import Dict, Tuple

_VDEV_PREFIXES = ("mirror-", "raidz", "draid", "spare-", "replacing-")


def disk_name(member: str) -> str:
    """Reduces a member path or partition (/dev/sda2, nvme0n1p3) to its disk name."""
    name = member.rsplit("/", 1)[-1]
    match = re.match(r"^(nvme\d+n\d+|mmcblk\d+)(?:p\d+)?$", name) or re.match(r"^([a-z]+)\d*$", name)
    return match.group(1) if match else name


def parse_zpool_layout(output: str) -> Dict[str, Tuple[str, str]]:
    """Maps disk name to (pool, vdev) from `zpool status -LP` output."""
    layout: Dict[str, Tuple[str, str]] = {}
    pool = vdev = ""
    vdev_indent = 0
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("pool:"):
            pool = stripped.split(":", 1)[1].strip()
            vdev = f"{pool}:root"
            continue
        if not pool or not stripped:
            continue
        token = stripped.split()[0]
        indent = len(line.expandtabs()) - len(line.expandtabs().lstrip())
        if token.startswith(_VDEV_PREFIXES):
            # spare-N and replacing-N are nested inside the vdev they belong to.
            if not (token.startswith(("spare-", "replacing-")) and indent > vdev_indent):
                vdev, vdev_indent = f"{pool}:{token}", indent
        elif token.startswith("/dev/"):
            # A disk at or above the current vdev's indent is a single-disk vdev.
            own = indent <= vdev_indent
            layout[disk_name(token)] = (pool, f"{pool}:{disk_name(token)}" if own else vdev)
        elif token in ("logs", "cache", "spares", "special", "dedup", pool):
            vdev, vdev_indent = f"{pool}:{token}", indent + 2
    return layout


def parse_mdstat(text: str) -> Tuple[Dict[str, Tuple[str, str]], Dict[str, str]]:
    """Returns disk name -> (array, array) and array -> activity from /proc/mdstat."""
    layout: Dict[str, Tuple[str, str]] = {}
    activity: Dict[str, str] = {}
    current = ""
    for line in text.splitlines():
        header = re.match(r"^(md\w+)\s*:\s*(.*)$", line)
        if header:
            current = header.group(1)
            activity[current] = "idle"
            for member in re.findall(r"(\S+?)\[\d+\]", header.group(2)):
                layout[disk_name(member)] = (current, current)
        elif current:
            match = re.search(r"\b(check|resync|recovery|reshape)\s*=\s*(\S+)", line)
            if match:
                if match.group(2) in ("PENDING", "DELAYED"):
                    activity[current] = "paused" if match.group(1) == "check" else "resilver"
                else:
                    activity[current] = "scrub" if match.group(1) == "check" else "resilver"
    return layout, activity
