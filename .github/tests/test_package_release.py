import contextlib
import gzip
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("package_release", ROOT / ".github/scripts/package_release.py")
assert SPEC is not None and SPEC.loader is not None
package_release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(package_release)


class TestReleasePackaging(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        for path in ("deploy.sh", "deploy.py", "docker-compose.yaml", "APPLIANCE-START-HERE.txt", "config/base/base_config.json"):
            target = self.directory / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / path, target)

    def package(self, ref, tags, save_code=0):
        process = Mock(stdout=io.BytesIO(b"image-data"), args=["docker", "save", *tags])
        process.wait.return_value = save_code
        environment = {
            "GITHUB_REF_TYPE": "tag",
            "GITHUB_REF_NAME": ref,
            "METADATA_JSON": json.dumps({"tags": tags}),
        }
        with (
            contextlib.chdir(self.directory),
            patch.dict(os.environ, environment),
            patch.object(package_release.subprocess, "run") as run,
            patch.object(package_release.subprocess, "Popen", return_value=process) as popen,
        ):
            package_release.main()
        return run, popen

    def test_beta_bundle_contains_matching_image_tags_and_minimal_appliance(self):
        image = "ghcr.io/phild13/multireport-studio"
        tags = [f"{image}:5.0.0-beta.1", f"{image}:beta"]
        run, popen = self.package("v5.0.0-beta.1", tags)

        self.assertEqual(run.call_args_list, [
            call(["docker", "pull", tags[0]], check=True),
            call(["docker", "tag", tags[0], tags[1]], check=True),
        ])
        popen.assert_called_once_with(["docker", "save", *tags], stdout=subprocess.PIPE)
        with gzip.open(self.directory / "multireport-image-offline.tar.gz", "rb") as archive:
            self.assertEqual(archive.read(), b"image-data")
        with tarfile.open(self.directory / "multireport-appliance.tar.gz") as archive:
            self.assertEqual(set(archive.getnames()), {
                "deploy.sh", "deploy.py", "docker-compose.yaml", "APPLIANCE-START-HERE.txt",
                "config/base/base_config.json",
            })
            compose = archive.extractfile("docker-compose.yaml")
            assert compose is not None
            self.assertIn(f"${{APP_IMAGE:-{image}:beta}}", compose.read().decode())
            self.assertTrue(archive.getmember("deploy.sh").mode & 0o111)

    def test_stable_and_alpha_bundles_select_available_release_tags(self):
        image = "ghcr.io/example/project"
        for ref, tags, selected in (
            ("v1.2.3", [f"{image}:1.2.3", f"{image}:1.2", f"{image}:latest"], f"{image}:latest"),
            ("v1.2.3-alpha.1", [f"{image}:1.2.3-alpha.1"], f"{image}:1.2.3-alpha.1"),
        ):
            with self.subTest(ref=ref):
                self.package(ref, tags)
                with tarfile.open(self.directory / "multireport-appliance.tar.gz") as archive:
                    compose = archive.extractfile("docker-compose.yaml")
                    assert compose is not None
                    self.assertIn(f"${{APP_IMAGE:-{selected}}}", compose.read().decode())

    @unittest.skipUnless(shutil.which("docker"), "Docker CLI is required to validate Compose")
    def test_appliance_bundle_renders_without_development_mounts(self):
        image = "ghcr.io/phild13/multireport-studio"
        self.package("v5.0.0-beta.1", [f"{image}:5.0.0-beta.1", f"{image}:beta"])
        target = self.directory / "appliance"
        target.mkdir()
        with tarfile.open(self.directory / "multireport-appliance.tar.gz") as archive:
            archive.extractall(target, filter="data")
        environment = os.environ.copy()
        environment.pop("APP_IMAGE", None)
        result = subprocess.run(
            ["docker", "compose", "-f", "docker-compose.yaml", "config", "--format", "json"],
            cwd=target, env=environment, capture_output=True, text=True, check=True,
        )
        service = json.loads(result.stdout)["services"]["multireport-studio"]
        self.assertEqual(service["image"], f"{image}:beta")
        self.assertNotIn("build", service)
        self.assertNotIn("/app/src", [mount["target"] for mount in service["volumes"]])
        self.assertFalse((target / "config/user").exists())

    def test_invalid_image_or_failed_export_does_not_produce_release_artifacts(self):
        with self.assertRaisesRegex(ValueError, "No unique published image"):
            self.package("v5.0.0-beta.1", ["ghcr.io/example/project:beta"])
        with self.assertRaises(subprocess.CalledProcessError):
            self.package("v5.0.0-beta.1", ["ghcr.io/example/project:5.0.0-beta.1"], save_code=1)
        self.assertFalse((self.directory / "multireport-image-offline.tar.gz").exists())
        self.assertFalse((self.directory / "multireport-appliance.tar.gz").exists())


if __name__ == "__main__":
    unittest.main()
