"""Package a published release image and minimal appliance files."""

import gzip
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path


def main() -> None:
    ref = os.environ["GITHUB_REF_NAME"]
    if os.environ["GITHUB_REF_TYPE"] != "tag" or not ref.startswith("v"):
        raise ValueError("A v-prefixed release tag is required")

    tags = json.loads(os.environ["METADATA_JSON"])["tags"]
    version = ref[1:]
    matches = [tag for tag in tags if tag.rsplit(":", 1)[-1] == version]
    if len(matches) != 1:
        raise ValueError(f"No unique published image tag matches {ref}")
    primary = matches[0]
    image_name = primary.rsplit(":", 1)[0]
    if any(tag.rsplit(":", 1)[0] != image_name for tag in tags):
        raise ValueError("All release tags must refer to the same image")

    selected = primary
    for channel in ("beta", "rc", "latest"):
        channel_tag = f"{image_name}:{channel}"
        if channel_tag in tags:
            selected = channel_tag
            break

    subprocess.run(["docker", "pull", primary], check=True)
    for tag in tags:
        if tag != primary:
            subprocess.run(["docker", "tag", primary, tag], check=True)

    offline_path = Path("multireport-image-offline.tar.gz")
    try:
        process = subprocess.Popen(["docker", "save", *tags], stdout=subprocess.PIPE)
        try:
            if process.stdout is None:
                raise RuntimeError("Docker save output pipe was not created")
            with process.stdout as stream, gzip.open(offline_path, "wb") as archive:
                shutil.copyfileobj(stream, archive)
            code = process.wait()
        except (OSError, RuntimeError):
            process.kill()
            process.wait()
            raise
        if code:
            raise subprocess.CalledProcessError(code, process.args)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        offline_path.unlink(missing_ok=True)
        raise

    compose_path = Path("docker-compose.yaml")
    compose, replacements = re.subn(
        r"(\$\{APP_IMAGE:-)[^}]+}",
        lambda match: match.group(1) + selected + "}",
        compose_path.read_text(encoding="utf-8"),
    )
    if replacements != 1:
        raise ValueError("Expected exactly one APP_IMAGE default in docker-compose.yaml")

    with tarfile.open("multireport-appliance.tar.gz", "w:gz") as archive:
        for path in ("deploy.sh", "deploy.py", "APPLIANCE-START-HERE.txt", "config/base/base_config.json"):
            archive.add(path, arcname=path)
        data = compose.encode("utf-8")
        info = tarfile.TarInfo("docker-compose.yaml")
        info.mode = compose_path.stat().st_mode & 0o777
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))

    print(f"Packaged {primary}; appliance defaults to {selected}.")


if __name__ == "__main__":
    main()
