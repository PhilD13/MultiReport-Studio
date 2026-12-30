import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import deploy


def result(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


@contextlib.contextmanager
def mocked_launch(base, image_exists, stored_hash, exit_code):
    mocks = {
        "check_and_extract_local_archives": Mock(),
        "check_docker": Mock(),
        "get_target_ownership": Mock(return_value=(1000, 1000)),
        "check_and_load_offline_image": Mock(),
        "detect_network_mode": Mock(return_value="bridge"),
        "get_host_ip": Mock(return_value="localhost"),
        "read_env_port": Mock(return_value=8085),
        "get_own_container_id": Mock(return_value=None),
        "is_port_in_use": Mock(return_value=False),
        "update_env_file": Mock(),
        "write_access_files": Mock(),
        "calculate_dependency_hash": Mock(return_value="abcdef"),
        "get_stored_build_hash": Mock(return_value=stored_hash),
        "check_image_exists": Mock(return_value=image_exists),
        "run_docker_command": Mock(return_value=exit_code),
        "save_build_hash": Mock(),
        "self_heal_permissions": Mock(),
    }
    with (
        patch.multiple(deploy, BASE_DIR=base, **mocks),
        patch("deploy.os.chown"),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        yield mocks


class TestDeploymentPrivileges(unittest.TestCase):
    def setUp(self):
        prefix = patch.object(deploy, "_DOCKER_CMD_PREFIX", None)
        prefix.start()
        self.addCleanup(prefix.stop)

        # Keep the developer's own Docker settings and terminal out of these tests.
        config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(config_dir.cleanup)
        self.docker_config = Path(config_dir.name)
        environment = patch.dict("os.environ", {"DOCKER_CONFIG": config_dir.name})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("DOCKER_CONTEXT", "DOCKER_HOST"):
            os.environ.pop(name, None)
        terminal = patch("deploy.sys.stdin.isatty", return_value=True)
        terminal.start()
        self.addCleanup(terminal.stop)

    def test_available_docker_runs_without_elevation(self):
        with (
            patch("deploy.subprocess.run", return_value=result()) as run,
            patch("deploy.subprocess.call") as sudo,
        ):
            self.assertEqual(deploy.resolve_docker_command_prefix(), ["docker"])
            self.assertEqual(deploy.resolve_docker_command_prefix(), ["docker"])
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["docker", "info"])
        sudo.assert_not_called()

    def test_cached_sudo_is_used_when_direct_access_fails(self):
        with (
            patch("deploy.subprocess.run", side_effect=[result(1), result()]) as run,
            patch("deploy.shutil.which", return_value="/usr/bin/sudo"),
            patch("deploy.subprocess.call") as prompt,
        ):
            self.assertEqual(deploy.resolve_docker_command_prefix(), ["sudo", "docker"])
        self.assertEqual(run.call_args_list[1].args[0], ["sudo", "-n", "docker", "info"])
        prompt.assert_not_called()

    def test_sudo_authentication_acceptance_and_denial(self):
        for exit_code in (0, 1):
            with (
                self.subTest(exit_code=exit_code),
                patch.object(deploy, "_DOCKER_CMD_PREFIX", None),
                patch("deploy.subprocess.run", side_effect=[result(1), result(1)]),
                patch("deploy.shutil.which", return_value="/usr/bin/sudo"),
                patch("deploy.subprocess.call", return_value=exit_code) as prompt,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                if exit_code:
                    with self.assertRaises(SystemExit) as raised:
                        deploy.resolve_docker_command_prefix()
                    self.assertEqual(raised.exception.code, 1)
                else:
                    self.assertEqual(deploy.resolve_docker_command_prefix(), ["sudo", "docker"])
                prompt.assert_called_once_with(["sudo", "-v"])

    def test_elevated_commands_use_same_prefix_for_lookup_and_launch(self):
        deploy._DOCKER_CMD_PREFIX = ["sudo", "docker"]
        with (
            patch("deploy.subprocess.check_output", return_value="container-id\n") as output,
            patch("deploy.subprocess.call", return_value=0) as command,
        ):
            self.assertEqual(deploy.get_own_container_id(), "container-id")
            self.assertEqual(deploy.run_docker_command(["compose", "up", "-d"]), 0)
        self.assertEqual(output.call_args.args[0], [
            "sudo", "docker", "compose", "ps", "-q", deploy.SERVICE_NAME,
        ])
        self.assertEqual(command.call_args.args[0], ["sudo", "docker", "compose", "up", "-d"])

    def test_permission_denied_does_not_switch_custom_docker_context(self):
        cases = [
            ({"DOCKER_CONTEXT": "another-daemon"}, None),
            ({"DOCKER_HOST": "ssh://user@nas"}, None),
            ({}, {"currentContext": "rootless"}),
        ]
        for environment, config in cases:
            (self.docker_config / "config.json").write_text(json.dumps(config or {}))
            with (
                self.subTest(environment=environment, config=config),
                patch.dict("os.environ", environment),
                patch("deploy.subprocess.run", return_value=result(1)) as run,
                patch("deploy.subprocess.call") as prompt,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit):
                    deploy.resolve_docker_command_prefix()
                run.assert_called_once()
                prompt.assert_not_called()

    def test_default_context_and_socket_may_still_use_sudo(self):
        for environment in ({"DOCKER_CONTEXT": "default"}, {"DOCKER_HOST": "unix:///var/run/docker.sock"}):
            with (
                self.subTest(environment=environment),
                patch.object(deploy, "_DOCKER_CMD_PREFIX", None),
                patch.dict("os.environ", environment),
                patch("deploy.subprocess.run", side_effect=[result(1), result()]),
                patch("deploy.shutil.which", return_value="/usr/bin/sudo"),
            ):
                self.assertEqual(deploy.resolve_docker_command_prefix(), ["sudo", "docker"])

    def test_noninteractive_permission_denial_does_not_prompt_for_sudo(self):
        with (
            patch("deploy.sys.stdin.isatty", return_value=False),
            patch("deploy.subprocess.run", side_effect=[result(1), result(1)]),
            patch("deploy.shutil.which", return_value="/usr/bin/sudo"),
            patch("deploy.subprocess.call", return_value=1) as prompt,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(SystemExit):
                deploy.resolve_docker_command_prefix()
            prompt.assert_not_called()

    def test_stopped_service_is_started_after_daemon_check_fails(self):
        failure = subprocess.CalledProcessError(1, ["docker", "info"])
        with (
            patch("deploy.shutil.which", return_value="/usr/bin/tool"),
            patch("deploy.detect_os_distribution", return_value={}),
            patch("deploy.os.geteuid", return_value=1000),
            patch("deploy.subprocess.run", return_value=result()),
            patch("deploy.resolve_docker_command_prefix"),
            patch("deploy.check_output_docker", side_effect=[failure, "ready"]) as check,
            patch("deploy.subprocess.call", return_value=0) as command,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            deploy.check_docker()
        self.assertEqual(check.call_count, 2)
        command.assert_called_once_with(["sudo", "systemctl", "start", "docker"])

    def test_installation_elevates_host_install_commands(self):
        recipe = deploy.DISTRO_INSTALL_RECIPES["debian"]
        with (
            patch("deploy.Path") as path,
            patch("deploy.sys.stdin.isatty", return_value=True),
            patch("deploy.os.geteuid", return_value=1000),
            patch("deploy.shutil.which", return_value="/usr/bin/sudo"),
            patch("builtins.input", return_value="1"),
            patch("deploy.subprocess.call", return_value=0) as command,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            path.return_value.exists.return_value = False
            deploy.prompt_install_docker({"family": "debian", "pretty_name": "Debian"})
        self.assertEqual(command.call_args_list, [
            call(["sudo"] + cmd) for cmd in recipe["commands"]
        ])

    def test_open_does_not_require_docker_or_elevation(self):
        with (
            patch("deploy.sys.argv", ["deploy.py", "open"]),
            patch("deploy.ensure_executable_bits"),
            patch("deploy.check_and_extract_local_archives"),
            patch("deploy.check_docker") as check,
            patch("deploy.open_web_gui") as open_gui,
        ):
            with self.assertRaises(SystemExit) as exit_status:
                deploy.main()
        self.assertEqual(exit_status.exception.code, 0)
        check.assert_not_called()
        open_gui.assert_called_once()


class TestDeploymentBuildStatus(unittest.TestCase):
    def test_menu_test_action_has_no_stale_count_and_runs_tests(self):
        with (
            patch("deploy.detect_network_mode", return_value="bridge"),
            patch("deploy.get_host_ip", return_value="localhost"),
            patch("deploy.read_env_port", return_value=8085),
            patch("deploy.get_container_status_string", return_value="running"),
            patch("deploy.calculate_dependency_hash", return_value="abcdef"),
            patch("deploy.get_stored_build_hash", return_value="abcdef"),
            patch("deploy.check_image_exists", return_value=True),
            patch("deploy.get_target_ownership", return_value=(1000, 1000)),
            patch("deploy.run_container_tests") as run_tests,
            patch("builtins.input", side_effect=["5", "q"]),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            deploy.run_interactive_menu()
        self.assertIn("  [5] Run Container Unit Tests\n", output.getvalue())
        run_tests.assert_called_once_with([])

    def test_menu_displays_dependency_states(self):
        cases = [
            (True, "abcdef", True, "Up-to-date"),
            (True, "old", True, "Dependencies Modified"),
            (True, "", True, "Dependencies Modified"),
            (False, "abcdef", True, "Image Missing"),
            (True, "old", False, "Up-to-date"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for image_exists, stored_hash, has_source, expected in cases:
                with (
                    self.subTest(image_exists=image_exists, stored_hash=stored_hash, has_source=has_source),
                    patch("deploy.BASE_DIR", base / ("development" if has_source else "appliance")),
                    patch("deploy.detect_network_mode", return_value="bridge"),
                    patch("deploy.get_host_ip", return_value="localhost"),
                    patch("deploy.read_env_port", return_value=8085),
                    patch("deploy.get_container_status_string", return_value="running"),
                    patch("deploy.calculate_dependency_hash", return_value="abcdef"),
                    patch("deploy.get_stored_build_hash", return_value=stored_hash),
                    patch("deploy.check_image_exists", return_value=image_exists),
                    patch("deploy.get_target_ownership", return_value=(1000, 1000)),
                    patch("builtins.input", return_value="q"),
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):
                    if has_source:
                        (deploy.BASE_DIR / "src").mkdir(parents=True, exist_ok=True)
                    deploy.run_interactive_menu()
                    self.assertIn(expected, output.getvalue())

    def test_image_detection_queries_compose_images(self):
        for output, expected in (("image-id", True), ("", False)):
            with (
                self.subTest(output=output),
                patch("deploy.check_output_docker", return_value=output) as query,
            ):
                self.assertEqual(deploy.check_image_exists(), expected)
            query.assert_called_once_with(["compose", "images", "-q", deploy.SERVICE_NAME])

    def test_image_inspection_error_is_not_treated_as_missing(self):
        with patch("deploy.check_output_docker", side_effect=RuntimeError("permission denied")):
            with self.assertRaisesRegex(RuntimeError, "permission denied"):
                deploy.check_image_exists()

    def test_smart_launch_stops_when_image_cannot_be_checked(self):
        error = subprocess.CalledProcessError(1, ["docker"])
        with tempfile.TemporaryDirectory() as tmp, mocked_launch(Path(tmp), True, "abcdef", 0) as mocks:
            mocks["check_image_exists"].side_effect = error
            self.assertEqual(deploy.execute_smart_launch(), 1)
            mocks["run_docker_command"].assert_not_called()

    def test_smart_launch_rebuilds_when_needed_and_saves_only_on_success(self):
        cases = [
            (True, "abcdef", False, 0, False),
            (True, "old", False, 0, True),
            (False, "abcdef", False, 0, True),
            (True, "", False, 0, True),
            (True, "abcdef", True, 0, True),
            (True, "old", False, 1, True),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "src").mkdir()
            for image_exists, stored_hash, force_build, exit_code, builds in cases:
                with (
                    self.subTest(image_exists=image_exists, stored_hash=stored_hash,
                                 force_build=force_build, exit_code=exit_code),
                    mocked_launch(base, image_exists, stored_hash, exit_code) as mocks,
                ):
                    self.assertEqual(deploy.execute_smart_launch(force_build=force_build), exit_code)
                    self.assertEqual("--build" in mocks["run_docker_command"].call_args.args[0], builds)
                    if exit_code == 0:
                        mocks["save_build_hash"].assert_called_once_with("abcdef")
                        mocks["self_heal_permissions"].assert_called_once()
                    else:
                        mocks["save_build_hash"].assert_not_called()
                        mocks["self_heal_permissions"].assert_not_called()

    def test_appliance_launch_uses_base_compose_without_build_or_hash_save(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mocked_launch(Path(tmp), False, "", 0) as mocks,
        ):
            self.assertEqual(deploy.execute_smart_launch(force_build=True), 0)
        mocks["run_docker_command"].assert_called_once_with(["compose", "-f", "docker-compose.yaml", "up", "-d"])
        mocks["save_build_hash"].assert_not_called()


class TestInstallationLocation(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name) / "installation"
        self.source = self.parent / "multireport-appliance"
        self.source.mkdir(parents=True)
        for name in ("deploy.sh", "deploy.py", "docker-compose.yaml", "config/base/base_config.json"):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"new {name}")
        self.user_config = self.parent / "config/user/master_config.json"
        self.user_config.parent.mkdir(parents=True)
        self.user_config.write_text("existing user configuration")
        self.report = self.parent / "reports/multi_report_2026-01-01_000000.html"
        self.report.parent.mkdir()
        self.report.write_text("existing report")
        self.environment = self.parent / ".env"
        self.environment.write_text("PORT=9999\n")
        paths = {
            "BASE_DIR": self.source,
            "ENV_FILE": self.source / ".env",
            "BUILD_HASH_FILE": self.source / ".build_hash",
            "TXT_INFO_FILE": self.source / "ACCESS_INFO.txt",
            "HTML_INFO_FILE": self.source / "OPEN_WEB_UI.html",
            "OFFLINE_IMAGE_TAR": self.source / "multireport-image-offline.tar.gz",
            "COMPOSE_FILE": self.source / "docker-compose.yaml",
            "SERVICE_NAME": deploy.STANDARD_SERVICE_NAME,
        }
        patcher = patch.multiple(deploy, **paths)
        patcher.start()
        self.addCleanup(patcher.stop)

    def choose(self, answers, interactive=True):
        with (
            patch("deploy.sys.stdin.isatty", return_value=interactive),
            patch("builtins.input", side_effect=answers),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            result = deploy.confirm_installation_location()
        return result, output.getvalue()

    def assert_data_preserved(self):
        self.assertEqual(self.user_config.read_text(), "existing user configuration")
        self.assertEqual(self.report.read_text(), "existing report")
        self.assertEqual(self.environment.read_text(), "PORT=9999\n")

    def test_select_parent_copies_only_appliance_files_and_preserves_data(self):
        result, output = self.choose(["1", "y"])
        self.assertTrue(result)
        self.assertEqual(deploy.BASE_DIR, self.parent)
        self.assertEqual(deploy.ENV_FILE, self.environment)
        self.assertEqual((self.parent / "deploy.py").read_text(), "new deploy.py")
        self.assertEqual((self.parent / "config/base/base_config.json").read_text(), "new config/base/base_config.json")
        self.assertTrue((self.source / "deploy.py").exists())
        self.assertIn(str(self.user_config.parent), output)
        self.assertIn(str(self.parent / "reports"), output)
        self.assert_data_preserved()

    def test_stay_uses_separate_directory_only_after_confirmation(self):
        result, output = self.choose(["2", "y"])
        self.assertTrue(result)
        self.assertEqual(deploy.BASE_DIR, self.source)
        self.assertIn(str(self.source / "config"), output)
        self.assertFalse((self.parent / "deploy.py").exists())
        self.assert_data_preserved()

    def test_custom_directory_is_created_only_after_confirmation(self):
        target = self.parent.parent / "custom-installation"
        result, _ = self.choose(["3", str(target), "y"])
        self.assertTrue(result)
        self.assertEqual(deploy.BASE_DIR, target)
        self.assertEqual((target / "docker-compose.yaml").read_text(), "new docker-compose.yaml")
        self.assertFalse((target / "config/user").exists())
        self.assert_data_preserved()

    def test_cancel_and_noninteractive_stop_before_preflight(self):
        for interactive, answers, args in (
            (True, ["4"], []), (False, [], []), (True, ["4"], ["menu"]),
        ):
            with (
                self.subTest(interactive=interactive, args=args),
                patch("deploy.sys.stdin.isatty", return_value=interactive),
                patch("deploy.sys.argv", ["deploy.py", *args]),
                patch("builtins.input", side_effect=answers),
                patch("deploy.ensure_executable_bits") as permissions,
                patch("deploy.check_and_extract_local_archives") as extract,
                patch("deploy.check_docker") as docker,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(SystemExit) as stopped:
                    deploy.main()
                self.assertEqual(stopped.exception.code, 1)
                permissions.assert_not_called()
                extract.assert_not_called()
                docker.assert_not_called()
        self.assertFalse((self.parent / "deploy.py").exists())
        self.assert_data_preserved()

    def test_confirmed_parent_is_used_for_the_actual_launch(self):
        with (
            mocked_launch(self.source, False, "", 0) as mocks,
            patch("deploy.sys.stdin.isatty", return_value=True),
            patch("deploy.sys.argv", ["deploy.py"]),
            patch("builtins.input", side_effect=["1", "y"]),
        ):
            locations = []
            mocks["run_docker_command"].side_effect = lambda args: locations.append((deploy.BASE_DIR, args)) or 0
            with self.assertRaises(SystemExit) as stopped:
                deploy.main()
            self.assertEqual(stopped.exception.code, 0)
            self.assertEqual(locations, [
                (self.parent, ["compose", "-f", "docker-compose.yaml", "up", "-d"]),
            ])
        self.assert_data_preserved()

    def test_copy_failure_stops_before_docker_and_removes_temporary_file(self):
        with (
            patch("deploy.sys.stdin.isatty", return_value=True),
            patch("deploy.sys.argv", ["deploy.py"]),
            patch("builtins.input", side_effect=["1", "y"]),
            patch("deploy.os.link", side_effect=PermissionError("denied")),
            patch("deploy.check_docker") as docker,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            with self.assertRaises(SystemExit) as stopped:
                deploy.main()
        self.assertEqual(stopped.exception.code, 1)
        docker.assert_not_called()
        self.assertIn("denied", output.getvalue())
        self.assertEqual(list(self.parent.glob(".multireport-*")), [])
        self.assertFalse((self.parent / "deploy.sh").exists())
        self.assert_data_preserved()

    def test_conflicts_require_individual_choices_and_final_confirmation(self):
        launcher = self.parent / "deploy.py"
        compose = self.parent / "docker-compose.yaml"
        launcher.write_text("old launcher")
        compose.write_text("custom compose")
        result, _ = self.choose(["1", "r", "k", "c"])
        self.assertFalse(result)
        self.assertEqual(launcher.read_text(), "old launcher")
        self.assertEqual(compose.read_text(), "custom compose")
        self.assertFalse((self.parent / "deploy.sh").exists())

        old_owner = launcher.stat().st_uid, launcher.stat().st_gid
        result, _ = self.choose(["1", "r", "k", "y"])
        self.assertTrue(result)
        self.assertEqual(launcher.read_text(), "new deploy.py")
        self.assertEqual((launcher.stat().st_uid, launcher.stat().st_gid), old_owner)
        self.assertEqual(compose.read_text(), "custom compose")
        self.assert_data_preserved()

    def test_offline_archive_is_copied_only_when_requested(self):
        archive = self.source / "multireport-image-offline.tar.gz"
        archive.write_bytes(b"offline image")
        result, _ = self.choose(["1", "y", "y"])
        self.assertTrue(result)
        self.assertEqual((self.parent / archive.name).read_bytes(), b"offline image")
        self.assertEqual(archive.read_bytes(), b"offline image")
        self.assert_data_preserved()

    def test_conflicting_file_changed_after_approval_is_not_overwritten(self):
        launcher = self.parent / "deploy.py"
        launcher.write_text("old launcher")
        answers = iter(["1", "r"])

        def answer(prompt):
            if prompt.startswith("Proceed"):
                launcher.write_text("changed by another process")
                return "y"
            return next(answers)

        with (
            patch("deploy.sys.stdin.isatty", return_value=True),
            patch("builtins.input", side_effect=answer),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertFalse(deploy.confirm_installation_location())
        self.assertIn("File changed since approval", output.getvalue())
        self.assertEqual(launcher.read_text(), "changed by another process")
        self.assert_data_preserved()

    def test_custom_path_must_be_absolute(self):
        result, output = self.choose(["3", "relative/path"])
        self.assertFalse(result)
        self.assertIn("absolute path", output)
        self.assertFalse((self.parent / "deploy.py").exists())
        self.assert_data_preserved()

    def test_rejects_symbolic_link_destination_and_source_checkout(self):
        (self.parent / "deploy.sh").symlink_to(self.report)
        result, output = self.choose(["1"])
        self.assertFalse(result)
        self.assertIn("Symbolic link", output)
        self.assert_data_preserved()

        (self.parent / "deploy.sh").unlink()
        (self.parent / "src").mkdir()
        result, output = self.choose(["1"])
        self.assertFalse(result)
        self.assertIn("source checkout", output)
        self.assert_data_preserved()

    def test_no_prompt_without_parent_data_or_for_source_checkout(self):
        self.user_config.unlink()
        self.report.unlink()
        with patch("builtins.input") as prompt:
            self.assertTrue(deploy.confirm_installation_location())
        prompt.assert_not_called()
        self.user_config.write_text("existing user configuration")
        (self.source / "src").mkdir()
        with patch("builtins.input") as prompt:
            self.assertTrue(deploy.confirm_installation_location())
        prompt.assert_not_called()


class TestOfflineImageExport(unittest.TestCase):
    def test_export_handles_large_stderr_on_success_and_failure(self):
        runner = """
import contextlib
import gzip
import importlib.util
import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("deploy_under_test", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
archive = Path(sys.argv[2])
exit_code = int(sys.argv[3])
child = (
    "import sys; sys.stderr.buffer.write(b'x' * 262144 + b'end-marker'); "
    "sys.stdout.buffer.write(b'image-data'); sys.exit(" + str(exit_code) + ")"
)
with (
    patch.object(module, "OFFLINE_IMAGE_TAR", archive),
    patch.object(module, "check_output_docker", return_value=""),
    patch.object(module, "resolve_docker_command_prefix", return_value=[sys.executable, "-c", child]),
    patch.object(module, "get_target_ownership", return_value=(1000, 1000)),
    patch.object(module.os, "chown"),
    contextlib.redirect_stdout(io.StringIO()) as output,
):
    result = module.export_offline_image()
with gzip.open(archive, "rb") as compressed:
    data = compressed.read().decode()
print(json.dumps({"result": result, "data": data, "error_reported": "end-marker" in output.getvalue()}))
"""
        with tempfile.TemporaryDirectory() as tmp:
            for exit_code in (0, 7):
                with self.subTest(exit_code=exit_code):
                    completed = subprocess.run(
                        [sys.executable, "-c", runner, deploy.__file__, str(Path(tmp) / "image.tar.gz"), str(exit_code)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=True,
                    )
                    self.assertEqual(json.loads(completed.stdout), {
                        "result": exit_code,
                        "data": "image-data",
                        "error_reported": exit_code != 0,
                    })

    def test_copy_failure_stops_the_export_process(self):
        process = Mock(stdout=io.BytesIO(b"image-data"))
        process.poll.return_value = None
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("deploy.OFFLINE_IMAGE_TAR", Path(tmp) / "image.tar.gz"),
            patch("deploy.check_output_docker", return_value=""),
            patch("deploy.resolve_docker_command_prefix", return_value=["docker"]),
            patch("deploy.subprocess.Popen", return_value=process),
            patch("deploy.shutil.copyfileobj", side_effect=OSError("disk full")),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(deploy.export_offline_image(), 1)
        process.kill.assert_called_once()
        process.wait.assert_called_once()
        self.assertIn("disk full", output.getvalue())
