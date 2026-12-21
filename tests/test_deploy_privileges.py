import contextlib
import io
import subprocess
import unittest
from unittest.mock import Mock, call, patch

import deploy


def result(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class TestDeploymentPrivileges(unittest.TestCase):
    def setUp(self):
        deploy.DOCKER_COMMAND[:] = ["docker"]

    def tearDown(self):
        deploy.DOCKER_COMMAND[:] = ["docker"]

    def test_available_docker_runs_without_elevation(self):
        with (
            patch("deploy.shutil.which", return_value="/usr/bin/tool"),
            patch("deploy.detect_os_distribution", return_value={}),
            patch("deploy.subprocess.run", side_effect=[result(), result()]) as run,
            patch("deploy.request_elevation") as elevate,
        ):
            deploy.check_docker()
        elevate.assert_not_called()
        self.assertEqual(run.call_args.args[0], ["docker", "info"])
        self.assertEqual(deploy.docker_command("compose", "ps"), ["docker", "compose", "ps"])

    def test_permission_denied_requests_sudo_for_same_daemon(self):
        checks = [
            result(),
            result(1, stderr="permission denied while connecting to the Docker socket"),
            result(),
            result(),
        ]
        with (
            patch("deploy.shutil.which", return_value="/usr/bin/tool"),
            patch("deploy.detect_os_distribution", return_value={}),
            patch("deploy.subprocess.run", side_effect=checks) as run,
            patch("deploy.os.geteuid", return_value=1000),
            patch("deploy.using_default_local_docker", return_value=True),
            patch("deploy.request_elevation", return_value=True) as elevate,
        ):
            deploy.check_docker()
        elevate.assert_called_once_with("Accessing the local Docker daemon")
        prefix = ["sudo", "docker", "--host", "unix:///var/run/docker.sock"]
        self.assertEqual(run.call_args_list[-2].args[0], prefix + ["compose", "version"])
        self.assertEqual(run.call_args_list[-1].args[0], prefix + ["info"])
        self.assertEqual(deploy.docker_command("compose", "ps"), prefix + ["compose", "ps"])

    def test_elevated_launch_and_container_lookup_use_same_command(self):
        prefix = ["sudo", "docker", "--host", "unix:///var/run/docker.sock"]
        deploy.DOCKER_COMMAND[:] = prefix
        with patch("deploy.subprocess.check_output", return_value="container-id\n") as output:
            self.assertEqual(deploy.get_own_container_id(), "container-id")
        self.assertEqual(output.call_args.args[0], prefix + ["compose", "ps", "-q", deploy.SERVICE_NAME])

        with (
            patch("deploy.detect_network_mode", return_value="bridge"),
            patch("deploy.get_host_ip", return_value="localhost"),
            patch("deploy.read_env_port", return_value=8085),
            patch("deploy.get_own_container_id", return_value=None),
            patch("deploy.is_port_in_use", return_value=False),
            patch("deploy.update_env_file"),
            patch("deploy.write_access_files"),
            patch("deploy.calculate_dependency_hash", return_value="hash"),
            patch("deploy.get_stored_build_hash", return_value=""),
            patch("deploy.check_image_exists", return_value=False),
            patch("deploy.subprocess.call", return_value=0) as run,
            patch("deploy.save_build_hash"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(deploy.execute_smart_launch(), 0)
        self.assertEqual(run.call_args.args[0], prefix + ["compose", "up", "--build", "-d"])

    def test_custom_context_permission_denial_never_switches_daemons(self):
        with (
            patch("deploy.shutil.which", return_value="/usr/bin/tool"),
            patch("deploy.detect_os_distribution", return_value={}),
            patch("deploy.os.geteuid", return_value=1000),
            patch("deploy.subprocess.run", side_effect=[result(), result(1, stderr="permission denied")]),
            patch("deploy.using_default_local_docker", return_value=False),
            patch("deploy.request_elevation") as elevate,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            with self.assertRaises(SystemExit):
                deploy.check_docker()
        elevate.assert_not_called()
        self.assertIn("Refusing to switch Docker contexts", output.getvalue())

    def test_explicit_docker_context_is_not_replaced(self):
        with (
            patch.dict("os.environ", {"DOCKER_CONTEXT": "another-daemon"}, clear=True),
            patch("deploy.subprocess.run") as run,
        ):
            self.assertFalse(deploy.using_default_local_docker())
        run.assert_not_called()

    def test_stopped_service_is_started_only_after_approval(self):
        checks = [
            result(),
            result(1, stderr="Cannot connect to the Docker daemon"),
            result(3, stdout="inactive\n"),
            result(),
        ]
        with (
            patch("deploy.shutil.which", return_value="/usr/bin/tool"),
            patch("deploy.detect_os_distribution", return_value={}),
            patch("deploy.os.geteuid", return_value=1000),
            patch("deploy.subprocess.run", side_effect=checks),
            patch("deploy.subprocess.call", return_value=0) as command,
            patch("deploy.using_default_local_docker", return_value=True),
            patch("deploy.request_elevation", return_value=True) as elevate,
        ):
            deploy.check_docker()
        elevate.assert_called_once_with("Starting the stopped Docker service")
        command.assert_called_once_with(["sudo", "systemctl", "start", "docker"])

    def test_noninteractive_elevation_fails_without_sudo_or_input(self):
        with (
            patch("deploy.os.geteuid", return_value=1000),
            patch("deploy.sys.stdin.isatty", return_value=False),
            patch("deploy.subprocess.call") as command,
            patch("builtins.input") as ask,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertFalse(deploy.request_elevation("Accessing Docker"))
        command.assert_not_called()
        ask.assert_not_called()
        self.assertIn("non-interactive", output.getvalue())

    def test_denied_or_failed_elevation_stops_before_docker_commands(self):
        for answer, sudo_status in (("n", None), ("y", 1)):
            with (
                self.subTest(answer=answer),
                patch("deploy.os.geteuid", return_value=1000),
                patch("deploy.sys.stdin.isatty", return_value=True),
                patch("deploy.shutil.which", return_value="/usr/bin/sudo"),
                patch("builtins.input", return_value=answer),
                patch("deploy.subprocess.call", return_value=sudo_status) as command,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertFalse(deploy.request_elevation("Accessing Docker"))
            if answer == "n":
                command.assert_not_called()
            else:
                command.assert_called_once_with(["sudo", "-v"])

    def test_noninteractive_permission_denial_does_not_run_sudo(self):
        with (
            patch("deploy.shutil.which", return_value="/usr/bin/tool"),
            patch("deploy.detect_os_distribution", return_value={}),
            patch("deploy.os.geteuid", return_value=1000),
            patch("deploy.sys.stdin.isatty", return_value=False),
            patch("deploy.subprocess.run", side_effect=[result(), result(1, stderr="permission denied")]),
            patch("deploy.using_default_local_docker", return_value=True),
            patch("deploy.subprocess.call") as command,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            with self.assertRaises(SystemExit):
                deploy.check_docker()
        command.assert_not_called()
        self.assertIn("non-interactive", output.getvalue())

    def test_installation_elevates_only_host_install_commands(self):
        path = Mock()
        path.exists.return_value = False
        recipe = deploy.DISTRO_INSTALL_RECIPES["debian"]
        with (
            patch("deploy.Path", return_value=path),
            patch("deploy.sys.stdin.isatty", return_value=True),
            patch("deploy.os.geteuid", return_value=1000),
            patch("deploy.shutil.which", return_value="/usr/bin/sudo"),
            patch("builtins.input", side_effect=["1", "y"]),
            patch("deploy.subprocess.call", return_value=0) as command,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            deploy.prompt_install_docker({"family": "debian", "pretty_name": "Debian"})
        self.assertEqual(command.call_args_list, [
            call(["sudo", "-v"]),
            *(call(["sudo"] + cmd) for cmd in recipe["commands"]),
        ])

    def test_open_does_not_require_docker_or_elevation(self):
        with (
            patch("deploy.sys.argv", ["deploy.py", "open"]),
            patch("deploy.ensure_executable_bits"),
            patch("deploy.check_docker") as check,
            patch("deploy.open_web_gui") as open_gui,
        ):
            with self.assertRaises(SystemExit) as exit_status:
                deploy.main()
        self.assertEqual(exit_status.exception.code, 0)
        check.assert_not_called()
        open_gui.assert_called_once()


class TestDeploymentBuildStatus(unittest.TestCase):
    def setUp(self):
        deploy.DOCKER_COMMAND[:] = ["docker"]

    def test_menu_displays_dependency_states(self):
        cases = [
            (True, "abcdef", "\033[92m✓ Up-to-date\033[0m (SHA: abcdef)"),
            (True, "old", "\033[93m⚠️  Dockerfile / requirements.txt Modified (Rebuild recommended)"),
            (False, "abcdef", "\033[93m⚠️  Image Missing (Build Required)"),
            (True, "", "\033[93m⚠️  Build hash unavailable (Rebuild required)"),
        ]
        for image_exists, stored_hash, expected in cases:
            with (
                self.subTest(image_exists=image_exists, stored_hash=stored_hash),
                patch("deploy.detect_network_mode", return_value="bridge"),
                patch("deploy.get_host_ip", return_value="localhost"),
                patch("deploy.read_env_port", return_value=8085),
                patch("deploy.get_container_status_string", return_value="running"),
                patch("deploy.calculate_dependency_hash", return_value="abcdef"),
                patch("deploy.get_stored_build_hash", return_value=stored_hash),
                patch("deploy.check_image_exists", return_value=image_exists),
                patch("builtins.input", return_value="q"),
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                deploy.run_interactive_menu()
                self.assertIn(expected, output.getvalue())

    def test_image_detection_checks_image_not_container(self):
        cases = [
            (result(), True),
            (result(1, stderr="Error: No such image: image:latest"), False),
        ]
        for inspection, expected in cases:
            with (
                self.subTest(expected=expected),
                patch("deploy.subprocess.check_output", return_value="image:latest\n") as config,
                patch("deploy.subprocess.run", return_value=inspection) as inspect,
            ):
                self.assertEqual(deploy.check_image_exists(), expected)
            self.assertEqual(config.call_args.args[0], [
                "docker", "compose", "config", "--images", deploy.SERVICE_NAME,
            ])
            self.assertEqual(inspect.call_args.args[0], ["docker", "image", "inspect", "image:latest"])

    def test_image_inspection_error_is_not_treated_as_missing(self):
        with (
            patch("deploy.subprocess.check_output", return_value="image:latest\n"),
            patch("deploy.subprocess.run", return_value=result(1, stderr="permission denied")),
        ):
            with self.assertRaisesRegex(RuntimeError, "permission denied"):
                deploy.check_image_exists()

    def test_smart_launch_rebuilds_when_needed_and_saves_only_on_success(self):
        cases = [
            (True, "abcdef", False, 0, False),
            (True, "old", False, 0, True),
            (False, "abcdef", False, 0, True),
            (True, "", False, 0, True),
            (True, "abcdef", True, 0, True),
            (True, "old", False, 1, True),
        ]
        for image_exists, stored_hash, force_build, exit_code, builds in cases:
            with (
                self.subTest(image_exists=image_exists, stored_hash=stored_hash,
                             force_build=force_build, exit_code=exit_code),
                patch("deploy.detect_network_mode", return_value="bridge"),
                patch("deploy.get_host_ip", return_value="localhost"),
                patch("deploy.read_env_port", return_value=8085),
                patch("deploy.get_own_container_id", return_value=None),
                patch("deploy.is_port_in_use", return_value=False),
                patch("deploy.update_env_file"),
                patch("deploy.write_access_files"),
                patch("deploy.calculate_dependency_hash", return_value="abcdef"),
                patch("deploy.get_stored_build_hash", return_value=stored_hash),
                patch("deploy.check_image_exists", return_value=image_exists),
                patch("deploy.subprocess.call", return_value=exit_code) as command,
                patch("deploy.save_build_hash") as save,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(deploy.execute_smart_launch(force_build=force_build), exit_code)
                self.assertEqual("--build" in command.call_args.args[0], builds)
                if exit_code == 0:
                    save.assert_called_once_with("abcdef")
                else:
                    save.assert_not_called()
