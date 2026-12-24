import os
import sys
import json
import tempfile
import unittest
import subprocess
from io import StringIO
from pathlib import Path
from contextlib import nullcontext
from unittest.mock import patch

from drift.cli import main
from tests.test_utils import TestCaseUtilityMixin


class TestCLI(TestCaseUtilityMixin, unittest.TestCase):


    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = os.path.join(self.temp_dir.name, "drift_workspace")
        os.makedirs(self.drift_root, exist_ok=True)

        # Initialize Git in the temporary directory
        subprocess.run(["git", "init"], cwd=self.drift_root, check=True, capture_output=True)

        self.system_target_dir = os.path.join(self.temp_dir.name, "system_home")
        os.makedirs(self.system_target_dir, exist_ok=True)

        # Create config and env file
        self.config_dir = os.path.join(self.drift_root, "config")
        os.makedirs(self.config_dir, exist_ok=True)
        with open(os.path.join(self.config_dir, "drift_workspace.toml"), "w", encoding="utf-8") as f:
            f.write(f"""
            [workspace]
            source_directory = "src"
            render_directory = "render"
            default_target_directory = "{Path(self.system_target_dir).as_posix()}"
            default_install_method = "copy"

            [packages.enable]
            pkg_a = true
            pkg_b = false
            """)

        # Create packages
        self.src_dir = os.path.join(self.drift_root, "src")
        os.makedirs(self.src_dir, exist_ok=True)

        for pkg in ("pkg_a", "pkg_b"):
            pkg_path = os.path.join(self.src_dir, pkg)
            os.makedirs(pkg_path, exist_ok=True)
            with open(os.path.join(pkg_path, "drift_package.toml"), "w", encoding="utf-8") as f:
                f.write(f"""
                [package]
                name = "{pkg}"
                enable_render = true
                """)
            with open(os.path.join(pkg_path, "file.txt"), "w", encoding="utf-8") as f:
                f.write(f"Hello from {pkg}")

        from drift.primitives.workspace_repair import repair_drift_workspace
        repair_drift_workspace(Path(self.drift_root))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_cli_help(self) -> None:
        """Verifies that the CLI help option displays correctly."""
        stdout = StringIO()
        stderr = StringIO()

        original_stdout = sys.stdout
        original_stderr = sys.stderr
        sys.stdout = stdout
        sys.stderr = stderr

        try:
            with self.assertRaises(SystemExit) as cm:
                main(["--help"])
            self.assertEqual(cm.exception.code, 0)
        finally:
            sys.stdout = original_stdout
            sys.stderr = original_stderr

        self.assertIn("drift: Decoupled Two-Stage Git-Backed Dotfiles Manager", stdout.getvalue())

    def test_cli_render_all_packages(self) -> None:
        """Verifies that running 'render' without a package argument renders all enabled packages."""
        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            main(["-C", self.drift_root, "render"])
        finally:
            sys.stdout = original_stdout

        self.assertIn_stripped("✨ Successfully rendered 1 package(s): pkg_a", stdout.getvalue())
        self.assertNotIn("pkg_b", stdout.getvalue())

        # pkg_a is enabled -> should be rendered
        self.assertTrue(os.path.exists(os.path.join(self.drift_root, "render", "pkg_a", "file.txt")))
        # pkg_b is disabled -> should NOT be rendered
        self.assertFalse(os.path.exists(os.path.join(self.drift_root, "render", "pkg_b", "file.txt")))

    def test_cli_render_single_package(self) -> None:
        """Verifies that running 'render <package>' renders only that specific package."""
        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            main(["-C", self.drift_root, "render", "pkg_b"])
        finally:
            sys.stdout = original_stdout

        self.assertIn_stripped("✨ Successfully rendered 1 package(s): pkg_b", stdout.getvalue())

        # pkg_b was explicitly requested -> should be rendered even if disabled in bulk
        self.assertTrue(os.path.exists(os.path.join(self.drift_root, "render", "pkg_b", "file.txt")))
        # pkg_a was not requested -> should NOT be rendered
        self.assertFalse(os.path.exists(os.path.join(self.drift_root, "render", "pkg_a", "file.txt")))

    def test_cli_render_nonexistent_package_raises_error(self) -> None:
        """Verifies that rendering a non-existent package exits with an error."""
        stderr = StringIO()
        original_stderr = sys.stderr
        sys.stderr = stderr

        try:
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root, "render", "nonexistent_pkg"])
            self.assertEqual(cm.exception.code, 1)
        finally:
            sys.stderr = original_stderr

        self.assertIn("❌ [ERROR]", stderr.getvalue())
        self.assertIn("packages not found", stderr.getvalue())
        self.assertIn("nonexistent_pkg", stderr.getvalue())

    def test_cli_render_failure_does_not_print_success_message(self) -> None:
        """Verifies that when rendering fails, CLI exits with error code and does not print success."""
        # Enable var render engine in drift_workspace.local.toml
        (Path(self.drift_root) / "config" / "drift_workspace.local.toml").write_text("""
        [render.var]
        suffix = "var"
        render_command = "internal"
        """)

        # Create a package with broken template (var engine with undefined variable)
        broken_pkg = Path(self.drift_root) / "src" / "broken_pkg"
        broken_pkg.mkdir(parents=True, exist_ok=True)
        (broken_pkg / "drift_package.toml").write_text("[package]\ninstall_method='symlink'\n")
        (broken_pkg / "bad.var").write_text("Hello $UNDEFINED_TEST_VARIABLE_XYZ_999\n")

        stdout = StringIO()
        stderr = StringIO()
        original_stdout, original_stderr = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = stdout, stderr

        try:
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root, "render", "broken_pkg"])
            self.assertEqual(cm.exception.code, 1)
        finally:
            sys.stdout, sys.stderr = original_stdout, original_stderr

        self.assertNotIn("Successfully rendered", stdout.getvalue())
        self.assertIn("❌ [ERROR]", stderr.getvalue())
        self.assertIn("broken_pkg", stderr.getvalue())

    def test_argparse_backend_explicitly(self) -> None:
        """Explicitly tests the argparse CLI backend fallback."""
        from drift.cli import run_argparse_cli

        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            run_argparse_cli(["-C", self.drift_root, "render", "pkg_a"])
        finally:
            sys.stdout = original_stdout

        self.assertIn_stripped("✨ Successfully rendered 1 package(s): pkg_a", stdout.getvalue())

    def test_render_outside_workspace_raises_friendly_error(self) -> None:
        """Verifies that running render outside any drift workspace prints our friendly error message."""
        with tempfile.TemporaryDirectory() as non_git_dir_path:
            stderr = StringIO()
            original_stderr = sys.stderr
            sys.stderr = stderr

            try:
                with self.assertRaises(SystemExit) as cm:
                    main(["-C", non_git_dir_path, "render"])
                self.assertEqual(cm.exception.code, 2)
            finally:
                sys.stderr = original_stderr

            self.assertIn_stripped("No Drift workspace found", stderr.getvalue())
            self.assertIn_stripped("drift init", stderr.getvalue())
            self.assertIn_stripped("drift clone <url>", stderr.getvalue())
            self.assertIn_stripped("-C <workspace_dir>", stderr.getvalue())

    def test_cli_stage(self) -> None:
        """Verifies that running 'stage' stages the package into install directory."""
        # 1. Initialize the workspace properly to setup directories and git repos
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root, "init", "--force"])
            main(["-C", self.drift_root, "render", "pkg_a"])

        # 3. Stage package a
        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            main(["-C", self.drift_root, "stage", "pkg_a"])
        finally:
            sys.stdout = original_stdout

        # Verify that pkg_a files are copied to install/
        self.assertTrue(os.path.exists(os.path.join(self.drift_root, "install", "pkg_a", "file.txt")))

    def test_cli_stage_dry_run(self) -> None:
        """Verifies that running 'stage --dry-run' previews changes without modifying install directory."""
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root, "init", "--force"])
            main(["-C", self.drift_root, "render", "pkg_a"])

        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "stage", "pkg_a", "--dry-run"])

        self.assertIn("[DRY-RUN]", stdout.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.drift_root, "install", "pkg_a", "file.txt")))

    def test_cli_render_commit(self) -> None:
        """Verifies that running 'render-commit' commits sandbox changes."""
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root, "init", "--force"])
            main(["-C", self.drift_root, "render", "pkg_a"])

        render_dir = os.path.join(self.drift_root, "render")
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=render_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=render_dir, check=True, capture_output=True)

        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            main(["-C", self.drift_root, "render-commit", "-m", "Manual templates commit", "pkg_a"])
        finally:
            sys.stdout = original_stdout

        # Verify commit worked in render repo
        res = subprocess.run(["git", "log", "-n", "1", "--oneline"], cwd=render_dir, capture_output=True, text=True, check=True)
        self.assertIn("Manual templates commit", res.stdout)

    def test_cli_apply(self) -> None:
        """Verifies that running 'apply' deploys files to target directories."""
        # Write a drift_package.toml with target_directory outside drift_root
        pkg_path = os.path.join(self.src_dir, "pkg_a")
        target_dir = os.path.join(self.temp_dir.name, "system_home")
        os.makedirs(target_dir, exist_ok=True)
        with open(os.path.join(pkg_path, "drift_package.toml"), "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "pkg_a"
            enable_render = true
            target_directory = "{Path(target_dir).as_posix()}"
            """)

        # 1. Initialize, render, stage, then apply
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root, "init", "--force"])
            main(["-C", self.drift_root, "render", "pkg_a"])
            main(["-C", self.drift_root, "stage", "pkg_a"])

        # 2. Run apply CLI
        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            main(["-C", self.drift_root, "apply", "pkg_a"])
        finally:
            sys.stdout = original_stdout

        # Verify that pkg_a files are applied/deployed to system target (simulating system_home)
        if sys.platform == "win32":
            self.assertTrue(os.path.exists(os.path.join(target_dir, "file.txt")))
        else:
            self.assertTrue(os.path.islink(os.path.join(target_dir, "file.txt")))

    def test_cli_install_commit(self) -> None:
        """Verifies that running 'install-commit' commits install state changes."""
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root, "init", "--force"])
            main(["-C", self.drift_root, "render", "pkg_a"])
            main(["-C", self.drift_root, "stage", "pkg_a"])

        install_dir = os.path.join(self.drift_root, "install")
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=install_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=install_dir, check=True, capture_output=True)

        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            main(["-C", self.drift_root, "install-commit", "-m", "Manual state commit", "pkg_a"])
        finally:
            sys.stdout = original_stdout

        # Verify commit worked in install repo
        res = subprocess.run(["git", "log", "-n", "1", "--oneline"], cwd=install_dir, capture_output=True, text=True, check=True)
        self.assertIn("Manual state commit", res.stdout)

    def test_cli_reverse_sync(self) -> None:
        """Verifies that running 'reverse-sync' synchronizes changes from host back to install/."""
        # Setup: Render and Stage pkg_a
        pkg_path = os.path.join(self.src_dir, "pkg_a")
        target_dir = os.path.join(self.temp_dir.name, "system_home_reverse")
        os.makedirs(target_dir, exist_ok=True)
        with open(os.path.join(pkg_path, "drift_package.toml"), "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "pkg_a"
            enable_render = true
            install_method = "copy"
            target_directory = "{Path(target_dir).as_posix()}"
            """)

        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root, "init", "--force"])
            main(["-C", self.drift_root, "render", "pkg_a"])
            main(["-C", self.drift_root, "stage", "pkg_a"])
            main(["-C", self.drift_root, "apply", "pkg_a"])

        # Simulate host change
        target_file = os.path.join(target_dir, "file.txt")
        with open(target_file, "w", encoding="utf-8") as f:
            f.write("modified on host")

        # Run reverse-sync CLI
        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            main(["-C", self.drift_root, "reverse-sync", "pkg_a"])
        finally:
            sys.stdout = original_stdout

        # Verify that pkg_a files in install/ are updated
        install_file = os.path.join(self.drift_root, "install", "pkg_a", "file.txt")
        with open(install_file, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "modified on host")
        self.assertIn_stripped("✨ Successfully reverse-synced 1 package(s): pkg_a", stdout.getvalue())

    def test_cli_new_with_target_and_method(self) -> None:
        """Verifies that 'new' command with target and method options works in both Typer and Argparse backends."""
        from drift.cli import run_argparse_cli

        # 1. Test Typer Backend (main)
        with patch("sys.stdout", StringIO()):
            main(["-C", self.drift_root, "new", "typer_pkg", "--target", "/tmp/typer_target", "--method", "copy"])
        typer_config_file = os.path.join(self.src_dir, "typer_pkg", "drift_package.toml")
        self.assertTrue(os.path.isfile(typer_config_file))
        with open(typer_config_file, "r", encoding="utf-8") as f:
            content = f.read()
            self.assertIn('target_directory = "/tmp/typer_target"', content)
            self.assertIn('install_method = "copy"', content)

        # 2. Test Argparse Backend fallback
        with patch("sys.stdout", StringIO()):
            run_argparse_cli(["-C", self.drift_root, "new", "argparse_pkg", "--target", "/tmp/argparse_target", "--method", "copy"])
        argparse_config_file = os.path.join(self.src_dir, "argparse_pkg", "drift_package.toml")
        self.assertTrue(os.path.isfile(argparse_config_file))
        with open(argparse_config_file, "r", encoding="utf-8") as f:
            content = f.read()
            self.assertIn('target_directory = "/tmp/argparse_target"', content)
            self.assertIn('install_method = "copy"', content)

    @unittest.skipIf(sys.platform == "win32", "Sudo/root checks do not apply to Windows")
    @patch.dict(os.environ, {"SUDO_USER": "testuser"})
    def test_cli_sudo_user_prohibited(self) -> None:
        """Verifies that running under sudo on a user-owned workspace is prohibited and exits with 1."""
        stderr = StringIO()
        original_stderr = sys.stderr
        sys.stderr = stderr

        try:
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root, "render"])
            self.assertEqual(cm.exception.code, 1)
        finally:
            sys.stderr = original_stderr

        self.assertIn("Running Drift under 'sudo' on a user-owned workspace is prohibited", stderr.getvalue())
        self.assertIn("Target Path Mismatch", stderr.getvalue())
        self.assertIn("sudo chown -R root:root", stderr.getvalue())

    @unittest.skipIf(sys.platform == "win32", "Sudo/root checks do not apply to Windows")
    @patch.dict(os.environ, {"SUDO_USER": "testuser"})
    @patch("drift.cli.actions.is_directory_owned_by_root", return_value=True)
    def test_cli_sudo_user_allowed_when_workspace_owned_by_root(self, mock_is_root_owned) -> None:
        """Verifies that running under sudo is allowed when the drift workspace is owned by root."""
        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        try:
            main(["-C", self.drift_root, "render"])
        finally:
            sys.stdout = original_stdout

    @unittest.skipIf(sys.platform == "win32", "Sudo/root checks do not apply to Windows")
    @patch("os.getuid", return_value=0, create=True)
    @patch("getpass.getuser", return_value="testuser")
    def test_cli_root_privilege_prohibited(self, mock_getuser, mock_getuid) -> None:
        """Verifies that running with root privilege for a non-root user on user-owned workspace is prohibited."""
        stderr = StringIO()
        original_stderr = sys.stderr
        sys.stderr = stderr

        env_no_sudo = {k: v for k, v in os.environ.items() if k not in ("SUDO_USER", "SUDO_UID")}
        try:
            with patch.dict(os.environ, env_no_sudo, clear=True):
                with self.assertRaises(SystemExit) as cm:
                    main(["-C", self.drift_root, "render"])
                self.assertEqual(cm.exception.code, 1)
        finally:
            sys.stderr = original_stderr

        self.assertIn("Running Drift under 'sudo' on a user-owned workspace is prohibited", stderr.getvalue())

    @unittest.skipIf(sys.platform == "win32", "Sudo/root checks do not apply to Windows")
    @patch("os.getuid", return_value=0, create=True)
    @patch("getpass.getuser", return_value="root")
    def test_cli_real_root_allowed(self, mock_getuser, mock_getuid) -> None:
        """Verifies that the actual 'root' user (without sudo) is allowed to run the program."""
        stdout = StringIO()
        original_stdout = sys.stdout
        sys.stdout = stdout

        env_no_sudo = {k: v for k, v in os.environ.items() if k not in ("SUDO_USER", "SUDO_UID")}
        try:
            with patch.dict(os.environ, env_no_sudo, clear=True):
                main(["-C", self.drift_root, "render"])
        finally:
            sys.stdout = original_stdout

        self.assertIn_stripped("✨ Successfully rendered 1 package(s): pkg_a", stdout.getvalue())


    def test_cli_no_hooks_flags_across_commands(self) -> None:
        """Verifies that both --no-hooks and --no-hook flags pass no_hooks=True to action handlers."""
        from drift.cli import run_argparse_cli

        commands_to_test = [
            ("render", "drift.cli.cli_handlers.execute_render", "drift.cli.cli_handlers.execute_render", ["render"]),
            ("apply", "drift.cli.cli_handlers.execute_apply", "drift.cli.cli_handlers.execute_apply", ["apply"]),
            ("deploy", "drift.cli.cli_handlers.execute_deploy", "drift.cli.cli_handlers.execute_deploy", ["deploy"]),
            ("adopt", "drift.cli.cli_handlers.execute_adopt", "drift.cli.cli_handlers.execute_adopt", ["adopt", "pkg_a"]),
            ("add", "drift.cli.cli_handlers.execute_add", "drift.cli.cli_handlers.execute_add", ["add", "pkg_a", "/dev/null"]),
            ("uninstall", "drift.cli.cli_handlers.execute_uninstall", "drift.cli.cli_handlers.execute_uninstall", ["uninstall", "pkg_a"]),
            ("rollback", "drift.cli.cli_handlers.execute_rollback", "drift.cli.cli_handlers.execute_rollback", ["rollback"]),
            ("gc", "drift.cli.cli_handlers.execute_gc", "drift.cli.cli_handlers.execute_gc", ["gc"]),
        ]

        for flag in ["--no-hooks", "--no-hook"]:
            for cmd_name, typer_target, argparse_target, cmd_args in commands_to_test:
                with patch(typer_target) as mock_typer_action:
                    with patch("sys.stdout", StringIO()):
                        main(["-C", self.drift_root] + cmd_args + [flag])
                    self.assertTrue(mock_typer_action.called, f"Typer {cmd_name} with {flag} was not called")
                    _, kwargs = mock_typer_action.call_args
                    self.assertTrue(kwargs.get("no_hooks"), f"Typer {cmd_name} with {flag} did not pass no_hooks=True")

                with patch(argparse_target) as mock_argparse_action:
                    with patch("sys.stdout", StringIO()):
                        run_argparse_cli(["-C", self.drift_root] + cmd_args + [flag])
                    self.assertTrue(mock_argparse_action.called, f"Argparse {cmd_name} with {flag} was not called")
                    _, kwargs = mock_argparse_action.call_args
                    self.assertTrue(kwargs.get("no_hooks"), f"Argparse {cmd_name} with {flag} did not pass no_hooks=True")

    def test_cli_no_deps_flag_across_commands(self) -> None:
        """Verifies that --no-deps flag passes no_deps=True."""
        from drift.cli import run_argparse_cli

        commands_to_test = [
            ("stage", "drift.cli.cli_handlers.execute_stage", ["stage"]),
            ("apply", "drift.cli.cli_handlers.execute_apply", ["apply"]),
            ("deploy", "drift.cli.cli_handlers.execute_deploy", ["deploy"]),
            ("uninstall", "drift.cli.cli_handlers.execute_uninstall", ["uninstall", "pkg_a"]),
        ]

        for flag in ["--no-deps"]:
            for cmd_name, target_action, cmd_args in commands_to_test:
                with patch(target_action) as mock_action:
                    with patch("sys.stdout", StringIO()):
                        main(["-C", self.drift_root] + cmd_args + [flag])
                    self.assertTrue(mock_action.called, f"Typer {cmd_name} with {flag} was not called")
                    _, kwargs = mock_action.call_args
                    self.assertTrue(
                        kwargs.get("no_deps"),
                        f"Typer {cmd_name} with {flag} did not pass no_deps=True",
                    )

                with patch(target_action) as mock_action:
                    with patch("sys.stdout", StringIO()):
                        run_argparse_cli(["-C", self.drift_root] + cmd_args + [flag])
                    self.assertTrue(mock_action.called, f"Argparse {cmd_name} with {flag} was not called")
                    _, kwargs = mock_action.call_args
                    self.assertTrue(
                        kwargs.get("no_deps"),
                        f"Argparse {cmd_name} with {flag} did not pass no_deps=True",
                    )

    def test_install_command_stub_guidance(self) -> None:
        """Verifies that 'drift install' prints didactic guidance and exits with code 1."""
        from drift.cli.argparse_backend import run_argparse_cli
        from drift.cli.schema import build_completion_schema

        # 1. Schema verifies install is hidden
        schema = build_completion_schema()
        self.assertIn("install", schema.commands)
        self.assertTrue(schema.commands["install"].hidden)

        # 2. Argparse execution prints guidance to stderr and exits 1
        stderr_capture = StringIO()
        with patch("sys.stderr", stderr_capture):
            with self.assertRaises(SystemExit) as ctx:
                run_argparse_cli(["install", "pkg_a"])
            self.assertEqual(ctx.exception.code, 1)
        output = stderr_capture.getvalue()
        self.assertIn("'drift install' is not a Drift command", output)
        self.assertIn("drift deploy [pkgs]", output)
        self.assertIn("drift apply [pkgs]", output)

        # 3. Typer execution prints guidance and exits 1
        stderr_capture = StringIO()
        with patch("sys.stderr", stderr_capture):
            with self.assertRaises(SystemExit) as ctx:
                main(["install", "pkg_a"])
            self.assertEqual(ctx.exception.code, 1)
        output = stderr_capture.getvalue()
        self.assertIn("'drift install' is not a Drift command", output)
        self.assertIn("drift deploy [pkgs]", output)
        self.assertIn("drift apply [pkgs]", output)

        # 4. JSON mode output across both backends
        for runner in (run_argparse_cli, main):
            stderr_capture = StringIO()
            with patch("sys.stderr", stderr_capture):
                with self.assertRaises(SystemExit) as ctx:
                    runner(["--json", "install"])
                self.assertEqual(ctx.exception.code, 1)
            payload = json.loads(stderr_capture.getvalue())
            self.assertEqual(payload["command"], "install")
            self.assertEqual(payload["status"], "FAILED")
            self.assertEqual(payload["error_message"], "'drift install' is not a Drift command.")
            self.assertNotIn("error", payload)

    def test_cli_apply_dry_run_flag_across_backends(self) -> None:
        """Verifies that --dry-run and -n flags on apply pass dry_run=True to execute_apply."""
        from drift.cli import run_argparse_cli

        for flag in ["--dry-run", "-n"]:
            with patch("drift.cli.cli_handlers.execute_apply") as mock_action:
                with patch("sys.stdout", StringIO()):
                    main(["-C", self.drift_root, "apply", flag, "pkg_a"])
                self.assertTrue(mock_action.called, f"Typer apply with {flag} was not called")
                _, kwargs = mock_action.call_args
                self.assertTrue(kwargs.get("dry_run"), f"Typer apply with {flag} did not pass dry_run=True")

            with patch("drift.cli.cli_handlers.execute_apply") as mock_action:
                with patch("sys.stdout", StringIO()):
                    run_argparse_cli(["-C", self.drift_root, "apply", flag, "pkg_a"])
                self.assertTrue(mock_action.called, f"Argparse apply with {flag} was not called")
                _, kwargs = mock_action.call_args
                self.assertTrue(kwargs.get("dry_run"), f"Argparse apply with {flag} did not pass dry_run=True")

    def test_cli_reinstall_flags_across_backends(self) -> None:
        """Verifies that --reinstall and -r flags on deploy and apply pass reinstall=True."""
        from drift.cli import run_argparse_cli

        for cmd, handler_target in [("deploy", "execute_deploy"), ("apply", "execute_apply")]:
            for flag in ["--reinstall", "-r"]:
                with patch(f"drift.cli.cli_handlers.{handler_target}") as mock_action:
                    with patch("sys.stdout", StringIO()):
                        main(["-C", self.drift_root, cmd, flag, "pkg_a"])
                    self.assertTrue(mock_action.called, f"Typer {cmd} with {flag} was not called")
                    _, kwargs = mock_action.call_args
                    self.assertTrue(kwargs.get("reinstall"), f"Typer {cmd} with {flag} did not pass reinstall=True")

                with patch(f"drift.cli.cli_handlers.{handler_target}") as mock_action:
                    with patch("sys.stdout", StringIO()):
                        run_argparse_cli(["-C", self.drift_root, cmd, flag, "pkg_a"])
                    self.assertTrue(mock_action.called, f"Argparse {cmd} with {flag} was not called")
                    _, kwargs = mock_action.call_args
                    self.assertTrue(kwargs.get("reinstall"), f"Argparse {cmd} with {flag} did not pass reinstall=True")

    def test_cli_apply_dry_run(self) -> None:
        """Verifies that running 'apply --dry-run' prints the install plan and leaves target unmodified."""
        pkg_path = os.path.join(self.src_dir, "pkg_a")
        target_dir = os.path.join(self.temp_dir.name, "system_home_dry")
        os.makedirs(target_dir, exist_ok=True)
        with open(os.path.join(pkg_path, "drift_package.toml"), "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "pkg_a"
            enable_render = true
            target_directory = "{Path(target_dir).as_posix()}"
            """)

        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root, "init", "--force"])
            main(["-C", self.drift_root, "render", "pkg_a"])
            main(["-C", self.drift_root, "stage", "pkg_a"])

        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "apply", "--dry-run", "pkg_a"])

        output = stdout.getvalue()
        self.assertIn("[DRY-RUN] Package Install Simulation Plan", output)
        self.assertIn("Package 'pkg_a':", output)
        if sys.platform == "win32":
            self.assertIn("[CREATE_COPY]", output)
        else:
            self.assertIn("[CREATE_SYMLINK]", output)
        self.assertIn("1 to create", output)
        self.assertIn("zero host mutations performed", output)

        # Verify that file was NOT created or linked on host
        self.assertFalse(os.path.exists(os.path.join(target_dir, "file.txt")))

    def test_cli_apply_dry_run_json(self) -> None:
        """Verifies that running 'apply --dry-run --json' outputs structured JSON with the plan."""
        pkg_path = os.path.join(self.src_dir, "pkg_a")
        target_dir = os.path.join(self.temp_dir.name, "system_home_dry_json")
        os.makedirs(target_dir, exist_ok=True)
        with open(os.path.join(pkg_path, "drift_package.toml"), "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "pkg_a"
            enable_render = true
            target_directory = "{Path(target_dir).as_posix()}"
            """)

        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root, "init", "--force"])
            main(["-C", self.drift_root, "render", "pkg_a"])
            main(["-C", self.drift_root, "stage", "pkg_a"])

        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "apply", "--dry-run", "--json", "pkg_a"])

        data = json.loads(stdout.getvalue())
        self.assertEqual(data["command"], "apply")
        self.assertEqual(data["status"], "SUCCESS")
        self.assertEqual(len(data["packages"]), 1)
        self.assertEqual(data["packages"][0]["package"], "pkg_a")
        self.assertIn("plan", data["packages"][0])
        self.assertGreaterEqual(len(data["packages"][0]["plan"]["actions"]), 1)
        self.assertFalse(os.path.exists(os.path.join(target_dir, "file.txt")))

    def test_cli_render_dry_run(self) -> None:
        """Verifies that running 'render --dry-run' outputs structured action simulation and does not write to render/."""
        render_file = os.path.join(self.drift_root, "render", "pkg_a", "file.txt")
        self.assertFalse(os.path.exists(render_file))

        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "render", "--dry-run", "pkg_a"])

        output = stdout.getvalue()
        self.assertIn("[DRY-RUN] Planned Render Operations (src/ -> render/):", output)
        self.assertIn("Package 'pkg_a':", output)
        self.assertIn("[CREATE_COPY]", output)
        self.assertIn("[WRITE_CONFIG]", output)
        self.assertIn("[WRITE_CACHE]", output)
        self.assertIn("src/pkg_a/file.txt -> render/pkg_a/file.txt", output)
        self.assertIn("1 config, 1 cache, 2 to create", output)
        self.assertIn("Render simulation completed for 1 package(s): pkg_a", output)
        self.assertNotIn("Successfully rendered", output)

        # Verify that render/pkg_a/file.txt was NOT created
        self.assertFalse(os.path.exists(render_file))

    def test_cli_render_dry_run_json(self) -> None:
        """Verifies that running 'render --dry-run --json' outputs structured JSON with action list."""
        render_file = os.path.join(self.drift_root, "render", "pkg_a", "file.txt")
        self.assertFalse(os.path.exists(render_file))

        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "render", "--dry-run", "--json", "pkg_a"])

        data = json.loads(stdout.getvalue())
        self.assertEqual(data["command"], "render")
        self.assertEqual(data["status"], "SUCCESS")
        self.assertTrue(data.get("dry_run"))
        self.assertEqual(len(data["packages"]), 1)
        self.assertEqual(data["packages"][0]["package"], "pkg_a")
        actions = data["packages"][0]["actions"]
        self.assertGreaterEqual(len(actions), 1)
        action_types = [a["action_type"] for a in actions]
        self.assertIn("CREATE_COPY", action_types)
        self.assertFalse(os.path.exists(render_file))

    def test_install_command_stub_guidance_with_dry_run(self) -> None:
        """Verifies that 'drift install --dry-run' prints didactic guidance and exits with code 1."""
        from drift.cli import run_argparse_cli

        stderr_capture = StringIO()
        with patch("sys.stderr", stderr_capture):
            with self.assertRaises(SystemExit) as ctx:
                run_argparse_cli(["install", "--dry-run", "pkg_a"])
            self.assertEqual(ctx.exception.code, 1)
        output = stderr_capture.getvalue()
        self.assertIn("'drift install' is not a Drift command", output)

    def test_cli_render_dry_run_flags_across_backends(self) -> None:
        """Verifies that --dry-run and -n flags on render pass dry_run=True."""
        from drift.cli import run_argparse_cli

        for cmd, handler_target in [("render", "execute_render")]:
            for flag in ["--dry-run", "-n"]:
                with patch(f"drift.cli.cli_handlers.{handler_target}") as mock_action:
                    with patch("sys.stdout", StringIO()):
                        main(["-C", self.drift_root, cmd, flag, "pkg_a"])
                    self.assertTrue(mock_action.called, f"Typer {cmd} with {flag} was not called")
                    _, kwargs = mock_action.call_args
                    self.assertTrue(kwargs.get("dry_run"), f"Typer {cmd} with {flag} did not pass dry_run=True")

                with patch(f"drift.cli.cli_handlers.{handler_target}") as mock_action:
                    with patch("sys.stdout", StringIO()):
                        run_argparse_cli(["-C", self.drift_root, cmd, flag, "pkg_a"])
                    self.assertTrue(mock_action.called, f"Argparse {cmd} with {flag} was not called")
                    _, kwargs = mock_action.call_args
                    self.assertTrue(kwargs.get("dry_run"), f"Argparse {cmd} with {flag} did not pass dry_run=True")

    def test_cli_deploy_dry_run_flags_across_backends(self) -> None:
        """Verifies that --dry-run and -n flags on deploy route to execute_plan."""
        from drift.cli import run_argparse_cli

        for flag in ["--dry-run", "-n"]:
            with patch("drift.cli.cli_handlers.execute_plan") as mock_action:
                with patch("sys.stdout", StringIO()):
                    main(["-C", self.drift_root, "deploy", flag, "pkg_a"])
                self.assertTrue(mock_action.called, f"Typer deploy with {flag} was not called")
                _, kwargs = mock_action.call_args
                self.assertEqual(kwargs.get("command_name"), "deploy")
                self.assertTrue(kwargs.get("options").dry_run)

            with patch("drift.cli.cli_handlers.execute_plan") as mock_action:
                with patch("sys.stdout", StringIO()):
                    run_argparse_cli(["-C", self.drift_root, "deploy", flag, "pkg_a"])
                self.assertTrue(mock_action.called, f"Argparse deploy with {flag} was not called")
                _, kwargs = mock_action.call_args
                self.assertEqual(kwargs.get("command_name"), "deploy")
                self.assertTrue(kwargs.get("options").dry_run)

    def test_cli_no_cache_flags_across_backends(self) -> None:
        """Verifies that -c, --clean, and --no-cache flags on render and deploy pass no_cache=True."""
        from drift.cli import run_argparse_cli

        for cmd, handler_target in [("render", "execute_render"), ("deploy", "execute_deploy")]:
            for flag in ["-c", "--clean", "--no-cache"]:
                with patch(f"drift.cli.cli_handlers.{handler_target}") as mock_action:
                    with patch("sys.stdout", StringIO()):
                        main(["-C", self.drift_root, cmd, flag, "pkg_a"])
                    self.assertTrue(mock_action.called, f"Typer {cmd} with {flag} was not called")
                    _, kwargs = mock_action.call_args
                    self.assertTrue(kwargs.get("no_cache"), f"Typer {cmd} with {flag} did not pass no_cache=True")

                with patch(f"drift.cli.cli_handlers.{handler_target}") as mock_action:
                    with patch("sys.stdout", StringIO()):
                        run_argparse_cli(["-C", self.drift_root, cmd, flag, "pkg_a"])
                    self.assertTrue(mock_action.called, f"Argparse {cmd} with {flag} was not called")
                    _, kwargs = mock_action.call_args
                    self.assertTrue(kwargs.get("no_cache"), f"Argparse {cmd} with {flag} did not pass no_cache=True")

    def test_cli_render_with_hooks_flag_across_backends(self) -> None:
        """Verifies that --with-hooks and --with-hook flags on render and plan pass with_hooks=True."""
        from drift.cli import run_argparse_cli

        for flag in ["--with-hooks", "--with-hook"]:
            with patch("drift.cli.cli_handlers.execute_render") as mock_action:
                with patch("sys.stdout", StringIO()):
                    main(["-C", self.drift_root, "render", flag, "pkg_a"])
                self.assertTrue(mock_action.called, f"Typer render with {flag} was not called")
                _, kwargs = mock_action.call_args
                self.assertTrue(kwargs.get("with_hooks"), f"Typer render with {flag} did not pass with_hooks=True")

            with patch("drift.cli.cli_handlers.execute_render") as mock_action:
                with patch("sys.stdout", StringIO()):
                    run_argparse_cli(["-C", self.drift_root, "render", flag, "pkg_a"])
                self.assertTrue(mock_action.called, f"Argparse render with {flag} was not called")
                _, kwargs = mock_action.call_args
                self.assertTrue(kwargs.get("with_hooks"), f"Argparse render with {flag} did not pass with_hooks=True")

            with patch("drift.cli.cli_handlers.execute_plan") as mock_plan:
                with patch("sys.stdout", StringIO()):
                    main(["-C", self.drift_root, "plan", flag, "pkg_a"])
                self.assertTrue(mock_plan.called, f"Typer plan with {flag} was not called")
                _, kwargs = mock_plan.call_args
                self.assertTrue(kwargs["options"].with_hooks, f"Typer plan with {flag} did not pass with_hooks=True")

            with patch("drift.cli.cli_handlers.execute_plan") as mock_plan:
                with patch("sys.stdout", StringIO()):
                    run_argparse_cli(["-C", self.drift_root, "plan", flag, "pkg_a"])
                self.assertTrue(mock_plan.called, f"Argparse plan with {flag} was not called")
                _, kwargs = mock_plan.call_args
                self.assertTrue(kwargs["options"].with_hooks, f"Argparse plan with {flag} did not pass with_hooks=True")

    def test_cli_render_mutually_exclusive_hooks_flags(self) -> None:
        """Verifies that passing both --no-hook[s] and --with-hook[s] fails across both backends for render and plan."""
        from drift.cli import run_argparse_cli

        for cmd in ("render", "plan"):
            for no_flag, with_flag in (("--no-hooks", "--with-hooks"), ("--no-hook", "--with-hook")):
                with patch("sys.stderr", StringIO()), patch("sys.stdout", StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        run_argparse_cli(["-C", self.drift_root, cmd, no_flag, with_flag, "pkg_a"])
                    self.assertEqual(ctx.exception.code, 2)

                with patch("sys.stderr", StringIO()), patch("sys.stdout", StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        main(["-C", self.drift_root, cmd, no_flag, with_flag, "pkg_a"])
                    self.assertIn(ctx.exception.code, (1, 2))


    def test_cli_dry_run_verbose_filtering_across_commands(self) -> None:
        """Verifies that render/stage/apply --dry-run filter out SKIP_IDENTICAL when not verbose, and show them with -v across both backends."""
        from drift.cli import run_argparse_cli

        pkg_path = os.path.join(self.src_dir, "pkg_a")
        target_dir = os.path.join(self.temp_dir.name, "system_home_verbose_test")
        os.makedirs(target_dir, exist_ok=True)
        with open(os.path.join(pkg_path, "drift_package.toml"), "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "pkg_a"
            enable_render = true
            target_directory = "{Path(target_dir).as_posix()}"
            """)

        # Execute full real pipeline once so all layers are synchronized and committed clean
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root, "init", "--force"])
            render_dir = os.path.join(self.drift_root, "render")
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=render_dir, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=render_dir, check=True, capture_output=True)
            install_dir = os.path.join(self.drift_root, "install")
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=install_dir, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=install_dir, check=True, capture_output=True)

            main(["-C", self.drift_root, "render", "pkg_a"])
            main(["-C", self.drift_root, "render-commit", "-m", "Initial render", "pkg_a"])
            main(["-C", self.drift_root, "stage", "pkg_a"])
            main(["-C", self.drift_root, "install-commit", "-m", "Initial install", "pkg_a"])
            main(["-C", self.drift_root, "apply", "pkg_a"])

        # 1. Render --dry-run: files are identical
        # Non-verbose (Typer)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "render", "--dry-run", "pkg_a"])
        out = stdout.getvalue()
        self.assertNotIn("SKIP_IDENTICAL", out)
        self.assertIn("4 up-to-date", out)

        # Verbose (Typer)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "render", "--dry-run", "-v", "pkg_a"])
        out = stdout.getvalue()
        self.assertIn("SKIP_IDENTICAL", out)

        # Non-verbose (Argparse)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            run_argparse_cli(["-C", self.drift_root, "render", "--dry-run", "pkg_a"])
        out = stdout.getvalue()
        self.assertNotIn("SKIP_IDENTICAL", out)
        self.assertIn("4 up-to-date", out)

        # Verbose (Argparse)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            run_argparse_cli(["-C", self.drift_root, "render", "--dry-run", "-v", "pkg_a"])
        out = stdout.getvalue()
        self.assertIn("SKIP_IDENTICAL", out)

        # 2. Stage --dry-run when all files are identical
        # Non-verbose (Typer)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "stage", "--dry-run", "pkg_a"])
        out = stdout.getvalue()
        self.assertIn("No changes to stage. All files are up-to-date.", out)

        # Now introduce a new file in render so stage plan has both a mutation and a skip
        render_new = os.path.join(self.drift_root, "render", "pkg_a", "extra.txt")
        with open(render_new, "w", encoding="utf-8") as f:
            f.write("extra staged content")

        # Non-verbose with mutation (Typer)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "stage", "--dry-run", "-f", "pkg_a"])
        out = stdout.getvalue()
        self.assertIn("CREATE_COPY", out)
        self.assertNotIn("SKIP_IDENTICAL", out)
        self.assertIn("1 to create", out)
        self.assertIn("up-to-date", out)

        # Verbose with mutation (Typer)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "stage", "--dry-run", "-f", "-v", "pkg_a"])
        out = stdout.getvalue()
        self.assertIn("CREATE_COPY", out)
        self.assertIn("SKIP_IDENTICAL", out)
        self.assertIn("1 to create", out)
        self.assertIn("up-to-date", out)

        # Verbose with mutation (Argparse)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            run_argparse_cli(["-C", self.drift_root, "stage", "-n", "-f", "-v", "pkg_a"])
        out = stdout.getvalue()
        self.assertIn("CREATE_COPY", out)
        self.assertIn("SKIP_IDENTICAL", out)

        # Clean up the extra render file
        os.remove(render_new)

        # 3. Apply --dry-run: files are identical
        # Non-verbose (Typer)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "apply", "--dry-run", "pkg_a"])
        out = stdout.getvalue()
        self.assertNotIn("SKIP_IDENTICAL", out)
        self.assertIn("1 up-to-date", out)

        # Verbose (Typer)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root, "apply", "--dry-run", "-v", "pkg_a"])
        out = stdout.getvalue()
        self.assertIn("SKIP_IDENTICAL", out)
        self.assertIn("1 up-to-date", out)

        # Verbose (Argparse)
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            run_argparse_cli(["-C", self.drift_root, "apply", "--dry-run", "-v", "pkg_a"])
        out = stdout.getvalue()
        self.assertIn("SKIP_IDENTICAL", out)

    def test_cli_adopt_no_render_and_no_reverse_sync_flags_across_backends(self) -> None:
        """Verifies that --no-render, --with-render, --no-reverse-sync, and --no-sync flags on adopt propagate and enforce mutual exclusion across Typer and Argparse backends."""
        from drift.cli import run_argparse_cli

        # 1. Default (none of the flags set)
        for runner in (main, run_argparse_cli):
            with patch("drift.cli.cli_handlers.execute_adopt") as mock_action:
                with patch("sys.stdout", StringIO()):
                    runner(["-C", self.drift_root, "adopt", "pkg_a"])
                self.assertTrue(mock_action.called)
                _, kwargs = mock_action.call_args
                self.assertFalse(kwargs.get("no_render"))
                self.assertFalse(kwargs.get("with_render"))
                self.assertFalse(kwargs.get("no_reverse_sync"))

        # 2. --no-render
        for runner in (main, run_argparse_cli):
            with patch("drift.cli.cli_handlers.execute_adopt") as mock_action:
                with patch("sys.stdout", StringIO()):
                    runner(["-C", self.drift_root, "adopt", "--no-render", "pkg_a"])
                self.assertTrue(mock_action.called)
                _, kwargs = mock_action.call_args
                self.assertTrue(kwargs.get("no_render"))
                self.assertFalse(kwargs.get("with_render"))
                self.assertFalse(kwargs.get("no_reverse_sync"))

        # 2b. --with-render
        for runner in (main, run_argparse_cli):
            with patch("drift.cli.cli_handlers.execute_adopt") as mock_action:
                with patch("sys.stdout", StringIO()):
                    runner(["-C", self.drift_root, "adopt", "--with-render", "pkg_a"])
                self.assertTrue(mock_action.called)
                _, kwargs = mock_action.call_args
                self.assertFalse(kwargs.get("no_render"))
                self.assertTrue(kwargs.get("with_render"))
                self.assertFalse(kwargs.get("no_reverse_sync"))

        # 2c. Mutual exclusion of --no-render and --with-render across both backends
        with patch("sys.stderr", StringIO()), patch("sys.stdout", StringIO()):
            with self.assertRaises(SystemExit) as ctx_arg:
                run_argparse_cli(["-C", self.drift_root, "adopt", "--no-render", "--with-render", "pkg_a"])
            self.assertEqual(ctx_arg.exception.code, 2)

        with patch("sys.stderr", StringIO()), patch("sys.stdout", StringIO()):
            with self.assertRaises(SystemExit) as ctx_typ:
                main(["-C", self.drift_root, "adopt", "--no-render", "--with-render", "pkg_a"])
            self.assertIn(ctx_typ.exception.code, (1, 2))

        # 3. --no-reverse-sync and --no-sync
        for flag in ("--no-reverse-sync", "--no-sync"):
            for runner in (main, run_argparse_cli):
                with patch("drift.cli.cli_handlers.execute_adopt") as mock_action:
                    with patch("sys.stdout", StringIO()):
                        runner(["-C", self.drift_root, "adopt", flag, "pkg_a"])
                    self.assertTrue(mock_action.called)
                    _, kwargs = mock_action.call_args
                    self.assertFalse(kwargs.get("no_render"))
                    self.assertFalse(kwargs.get("with_render"))
                    self.assertTrue(kwargs.get("no_reverse_sync"))

        # 4. Verify actions.execute_adopt constructs AdoptOptions with no_render / with_render / no_reverse_sync
        #    and prints res.format_text(verbose=...) when dry_run=True and not json_mode
        with patch("drift.primitives.adopt_repo.run_primitive_adopt_drifts") as mock_prim:
            from drift.models import AdoptResult, AdoptStatus, PackageAdoptResult
            mock_prim.return_value = AdoptResult(
                command="adopt",
                status=AdoptStatus.UP_TO_DATE,
                packages=[PackageAdoptResult(package="pkg_a", status=AdoptStatus.UP_TO_DATE)],
                dry_run=True,
            )
            mock_out = StringIO()
            with patch("sys.stdout", mock_out):
                main(["-C", self.drift_root, "adopt", "--dry-run", "--no-render", "--no-sync", "pkg_a"])
            self.assertTrue(mock_prim.called)
            _, prim_kwargs = mock_prim.call_args
            opts = prim_kwargs.get("options")
            self.assertIsNotNone(opts)
            self.assertTrue(opts.dry_run)
            self.assertTrue(opts.no_render)
            self.assertFalse(opts.with_render)
            self.assertTrue(opts.no_reverse_sync)
            self.assertIn("[DRY-RUN] No drifted packages found", mock_out.getvalue())

            mock_prim.reset_mock()
            with patch("sys.stdout", StringIO()):
                main(["-C", self.drift_root, "adopt", "--dry-run", "--with-render", "pkg_a"])
            self.assertTrue(mock_prim.called)
            _, prim_kwargs_wr = mock_prim.call_args
            opts_wr = prim_kwargs_wr.get("options")
            self.assertIsNotNone(opts_wr)
            self.assertTrue(opts_wr.dry_run)
            self.assertFalse(opts_wr.no_render)
            self.assertTrue(opts_wr.with_render)
            self.assertFalse(opts_wr.get_hook_flags().dry_run)

    def test_cli_deploy_and_apply_rollback_flag_across_backends(self) -> None:
        """Verifies --rollback {auto,always,yes,never,no} on deploy and apply across Typer and Argparse backends."""
        from drift.cli import run_argparse_cli
        from drift.core.constants import RollbackPolicy

        # 1. Default rollback is None on both deploy and apply
        for runner in (main, run_argparse_cli):
            with patch("drift.cli.cli_handlers.execute_deploy") as mock_deploy:
                with patch("sys.stdout", StringIO()):
                    runner(["-C", self.drift_root, "deploy", "pkg_a"])
                self.assertTrue(mock_deploy.called)
                self.assertIsNone(mock_deploy.call_args.kwargs.get("rollback"))

            with patch("drift.cli.cli_handlers.execute_apply") as mock_apply:
                with patch("sys.stdout", StringIO()):
                    runner(["-C", self.drift_root, "apply", "pkg_a"])
                self.assertTrue(mock_apply.called)
                self.assertIsNone(mock_apply.call_args.kwargs.get("rollback"))

        # 2. All valid --rollback values route and normalize to RollbackPolicy
        expected_map = {
            "auto": RollbackPolicy.AUTO,
            "always": RollbackPolicy.ALWAYS,
            "yes": RollbackPolicy.ALWAYS,
            "never": RollbackPolicy.NEVER,
            "no": RollbackPolicy.NEVER,
        }
        for flag_val, expected_policy in expected_map.items():
            for runner in (main, run_argparse_cli):
                with patch("drift.cli.cli_handlers.execute_deploy") as mock_deploy:
                    with patch("sys.stdout", StringIO()):
                        runner(["-C", self.drift_root, "deploy", "--rollback", flag_val, "pkg_a"])
                    self.assertEqual(mock_deploy.call_args.kwargs.get("rollback"), expected_policy)

                with patch("drift.cli.cli_handlers.execute_apply") as mock_apply:
                    with patch("sys.stdout", StringIO()):
                        runner(["-C", self.drift_root, "apply", "--rollback", flag_val, "pkg_a"])
                    self.assertEqual(mock_apply.call_args.kwargs.get("rollback"), expected_policy)

        # 3. Invalid --rollback value exits with code 1 (ExitCode.GENERAL_ERROR) across both backends
        for cmd in ("deploy", "apply"):
            for runner in (main, run_argparse_cli):
                with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        runner(["-C", self.drift_root, cmd, "--rollback", "invalid_choice", "pkg_a"])
                    self.assertEqual(cm.exception.code, 1)

    def test_cli_adhoc_and_gc_flags_across_backends(self) -> None:
        """Verifies --adhoc/--ad-hoc on deploy/plan/uninstall and --gc on deploy across Typer and Argparse backends."""
        from drift.cli import run_argparse_cli

        # 1. --adhoc and --ad-hoc on deploy and uninstall
        for flag in ("--adhoc", "--ad-hoc"):
            for runner in (main, run_argparse_cli):
                with patch("drift.cli.cli_handlers.execute_deploy") as mock_deploy:
                    with patch("sys.stdout", StringIO()):
                        runner(["-C", self.drift_root, "deploy", flag, "pkg_b"])
                    self.assertTrue(mock_deploy.called)
                    self.assertTrue(mock_deploy.call_args.kwargs.get("adhoc"))

                with patch("drift.cli.cli_handlers.execute_uninstall") as mock_uninstall:
                    with patch("sys.stdout", StringIO()):
                        runner(["-C", self.drift_root, "uninstall", flag, "pkg_a"])
                    self.assertTrue(mock_uninstall.called)
                    self.assertTrue(mock_uninstall.call_args.kwargs.get("adhoc"))

        # 2. --gc on deploy
        for runner in (main, run_argparse_cli):
            with patch("drift.cli.cli_handlers.execute_deploy") as mock_deploy:
                with patch("sys.stdout", StringIO()):
                    runner(["-C", self.drift_root, "deploy", "--gc"])
                self.assertTrue(mock_deploy.called)
                self.assertTrue(mock_deploy.call_args.kwargs.get("gc"))

        # 3. Verify --help on deploy, plan, and uninstall documents --adhoc and --force inner parts
        for cmd in ("deploy", "plan", "uninstall"):
            for runner in (main, run_argparse_cli):
                stdout = StringIO()
                with patch("sys.stdout", stdout), patch("sys.stderr", StringIO()):
                    with self.assertRaises(SystemExit) as cm:
                        runner([cmd, "--help"])
                    self.assertEqual(cm.exception.code, 0)
                help_out = stdout.getvalue()
                self.assertIn_stripped("--adhoc", help_out)
                self.assertIn_stripped("--no-deps", help_out)

    def test_cli_hook_command_lifecycle_custom_and_from_tier_across_backends(self) -> None:
        """Verifies 'drift hook <pkg> <hook_name>' with [hooks.custom], multi-command steps, and --from-tier/--from across Typer and Argparse backends."""
        from drift.cli import run_argparse_cli
        from drift.core.constants import PackageTier

        # 1. Verify flag routing (--from-tier, --from) across both backends
        for flag in ("--from-tier", "--from"):
            for tier_val, expected_tier in (
                ("source", PackageTier.SOURCE),
                ("render", PackageTier.RENDER),
                ("install", PackageTier.INSTALL),
            ):
                for runner in (main, run_argparse_cli):
                    with patch("drift.cli.cli_handlers.execute_hook") as mock_hook:
                        with patch("sys.stdout", StringIO()):
                            runner(["-C", self.drift_root, "hook", "pkg_a", "post_install", flag, tier_val])
                        self.assertTrue(mock_hook.called)
                        self.assertEqual(mock_hook.call_args.args[1], "pkg_a")
                        self.assertEqual(mock_hook.call_args.args[2], "post_install")
                        self.assertEqual(mock_hook.call_args.kwargs.get("from_tier"), expected_tier)

        # 2. End-to-end execution of custom hook [hooks.custom] from source tier (including --json and text output)
        pkg_a_dir = Path(self.src_dir) / "pkg_a"
        hooks_dir = pkg_a_dir / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        marker_file = Path(self.system_target_dir) / "custom_reload_marker.txt"
        step2_marker = Path(self.system_target_dir) / "custom_reload_step2.txt"
        custom_script = hooks_dir / "reload.sh"
        custom_script.write_text(
            f"#!/bin/sh\necho \"CUSTOM_RELOAD:$1:$drift_hook_name:$drift_hook_tier\" > \"{marker_file.as_posix()}\"\n",
            encoding="utf-8",
        )
        custom_script.chmod(0o755)

        (pkg_a_dir / "drift_package.toml").write_text(
            f"""
            [package]
            name = "pkg_a"
            enable_render = true
            target_directory = "{Path(self.system_target_dir).as_posix()}"

            [hooks.custom]
            reload = ["drift_hooks/reload.sh fast", "sh -c 'echo reload_done > {step2_marker.as_posix()}'"]
            """,
            encoding="utf-8",
        )

        # Live execution from source tier with text output across both backends
        for runner in (main, run_argparse_cli):
            for f in (marker_file, step2_marker):
                if f.exists():
                    f.unlink()
            out = StringIO()
            with patch("sys.stdout", out):
                runner(["-C", self.drift_root, "hook", "pkg_a", "reload", "--from-tier", "source"])
            self.assertIn_stripped("Successfully executed hook 'reload'", out.getvalue())
            self.assertTrue(marker_file.is_file())
            self.assertTrue(step2_marker.is_file())
            self.assertEqual(
                marker_file.read_text(encoding="utf-8").strip(),
                "CUSTOM_RELOAD:fast:reload:source",
            )
            self.assertEqual(step2_marker.read_text(encoding="utf-8").strip(), "reload_done")

        # Live execution from source tier with --json
        marker_file.unlink()
        json_out = StringIO()
        with patch("sys.stdout", json_out):
            main(["-C", self.drift_root, "--json", "hook", "pkg_a", "reload", "--from-tier", "source"])
        payload = json.loads(json_out.getvalue())
        self.assertEqual(payload["command"], "hook")
        self.assertEqual(payload["status"], "SUCCESS")
        self.assertEqual(payload["hook_name"], "reload")
        self.assertEqual(payload["tier"], "source")
        self.assertEqual(payload["package_tier_dir"], pkg_a_dir.resolve().as_posix())
        self.assertNotIn("pkg_tier_dir", payload)
        self.assertEqual(len(payload["steps"]), 2)
        expected_compiled_hook = (Path(self.drift_root) / "render" / "pkg_a" / ".drift" / "hooks" / "reload.sh").resolve().as_posix()
        self.assertEqual(payload["steps"][0]["executable_path"], expected_compiled_hook)
        self.assertTrue(all("resolved_target" not in s for s in payload["steps"]))
        self.assertTrue(marker_file.is_file())
        self.assertEqual(
            marker_file.read_text(encoding="utf-8").strip(),
            "CUSTOM_RELOAD:fast:reload:source",
        )

        # 3. Unknown hook name or invalid --from-tier exits with code (1, 2) across both backends
        for runner in (main, run_argparse_cli):
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                with self.assertRaises(SystemExit) as cm_bad_tier:
                    runner(["-C", self.drift_root, "hook", "pkg_a", "reload", "--from-tier", "invalid_tier"])
                self.assertIn(cm_bad_tier.exception.code, (1, 2))

            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                with self.assertRaises(SystemExit) as cm_bad_hook:
                    runner(["-C", self.drift_root, "hook", "pkg_a", "nonexistent_custom_hook", "--from-tier", "source"])
                self.assertEqual(cm_bad_hook.exception.code, 2)

    def test_drift_cli_context_frozen_immutability_and_movable_subcommand_flags(self) -> None:
        """Verifies DriftCLIContext is frozen, validates field types, short-circuits unchanged rebinds, and merges movable flags."""
        from dataclasses import FrozenInstanceError
        from drift.cli.argparse_backend import run_argparse_cli
        from drift.cli.cli_handlers import DriftCLIContext
        from drift.core.exceptions import ConfigError

        base_ctx = DriftCLIContext(directory=self.drift_root)
        self.assertTrue(bool(base_ctx))

        # 1. Frozen immutability
        with self.assertRaises(FrozenInstanceError):
            base_ctx.json_mode = True  # type: ignore[misc]

        # 2. Type validation aggregates all invalid fields
        with self.assertRaises(ConfigError) as cm_err:
            DriftCLIContext(directory=123, json_mode="yes")  # type: ignore[arg-type]
        self.assertIn("directory", str(cm_err.exception))
        self.assertIn("json_mode", str(cm_err.exception))

        # 3. Identity-preserving short-circuit vs immutable OR-merging
        self.assertIs(base_ctx.with_subcommand_flags(), base_ctx)
        rebound = base_ctx.with_subcommand_flags(json_mode=True, trace=True)
        self.assertIsNot(rebound, base_ctx)
        self.assertTrue(rebound.json_mode)
        self.assertTrue(rebound.raw_errors)
        self.assertTrue(rebound.verbose)
        self.assertFalse(base_ctx.json_mode)
        self.assertIs(rebound.with_subcommand_flags(json_mode=True), rebound)

        # 4. Movable --json placed after subcommand works across both Typer and Argparse backends
        for runner in (main, run_argparse_cli):
            buf = StringIO()
            with patch("sys.stdout", buf), patch("sys.stderr", StringIO()):
                runner(["-C", self.drift_root, "status", "--json"])
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["command"], "status")

    def test_stage_and_deploy_no_hooks_skips_missing_hook_preflight(self) -> None:
        """Verifies --no-hooks skips hook existence pre-flight across render/stage/deploy on both CLI backends."""
        from drift.cli.argparse_backend import run_argparse_cli

        pkg_dir = Path(self.drift_root) / "src" / "pkg_a"
        target_dir = Path(self.temp_dir.name).resolve() / "missing_hook_target"
        target_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "drift_package.toml").write_text(
            f'[package]\nname = "pkg_a"\ninstall_method = "copy"\n'
            f'target_directory = "{target_dir.as_posix()}"\n\n'
            f'[hooks]\npost_install = "drift_hooks/does_not_exist.sh"\n',
            encoding="utf-8",
        )

        # Without --no-hooks, deploy fails (HookMissingError)
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()), self.assertRaises(SystemExit) as cm:
            main(["-C", self.drift_root, "deploy", "pkg_a"])
        self.assertNotEqual(cm.exception.code, 0)

        # With --no-hooks, render -> stage --no-hooks and deploy --no-hooks succeed across both backends
        for runner in (main, run_argparse_cli):
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                runner(["-C", self.drift_root, "render", "--no-hooks", "pkg_a"])
                runner(["-C", self.drift_root, "stage", "--dry-run", "--no-hooks", "pkg_a"])
                runner(["-C", self.drift_root, "stage", "--dry-run", "--no-hook", "pkg_a"])
                runner(["-C", self.drift_root, "deploy", "--no-hooks", "pkg_a"])
        self.assertTrue((target_dir / "file.txt").is_file())

    def test_cli_dual_backend_parity_diff_status_plan_adopt_clone_and_hook_exit_codes(self) -> None:
        """Verifies dual-backend (Typer + Argparse) CLI parity across diff, status -l, plan --adhoc, adopt mutex, clone, and hook exit codes (2 & 7)."""
        import shutil
        from drift.cli.argparse_backend import run_argparse_cli

        # 1. diff (-t, -s, --stat), status -l, and plan --adhoc across both backends
        for runner in (main, run_argparse_cli):
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                runner(["-C", self.drift_root, "diff", "-t", "--stat", "pkg_a"])
                runner(["-C", self.drift_root, "diff", "-s", "pkg_a"])
                runner(["-C", self.drift_root, "status", "-l"])
                runner(["-C", self.drift_root, "disable", "pkg_a"])
                runner(["-C", self.drift_root, "plan", "--adhoc", "pkg_a"])
                runner(["-C", self.drift_root, "enable", "pkg_a"])
                runner(["-C", self.drift_root, "adopt", "--dry-run", "--with-render", "pkg_a"])

            # Mutually exclusive --no-render and --with-render rejected with exit 2
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()), self.assertRaises(SystemExit) as cm_mut:
                runner(["-C", self.drift_root, "adopt", "--no-render", "--with-render", "pkg_a"])
            self.assertEqual(cm_mut.exception.code, 2)

        # 2. Unconfigured hook exits 2 (CONFIG_ERROR); HookResult(status="SKIPPED") exits 7 (HOOK_SKIPPED) on both backends
        from drift.models import HookResult
        from drift.core.constants import PackageTier

        for runner in (main, run_argparse_cli):
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()), self.assertRaises(SystemExit) as cm_unconf:
                runner(["-C", self.drift_root, "hook", "pkg_a", "probe"])
            self.assertEqual(cm_unconf.exception.code, 2)

            skipped_res = HookResult(
                package="pkg_a",
                hook_name="probe",
                status="SKIPPED",
                tier=PackageTier.SOURCE,
                package_tier_dir=Path(self.drift_root) / "src" / "pkg_a",
            )
            with (
                patch("drift.hooks.trigger_hook.run_primitive_trigger_hook", return_value=skipped_res),
                patch("sys.stdout", StringIO()),
                patch("sys.stderr", StringIO()),
                self.assertRaises(SystemExit) as cm_skip,
            ):
                runner(["-C", self.drift_root, "hook", "pkg_a", "probe"])
            self.assertEqual(cm_skip.exception.code, 7)

        # 3. Broken workspace (legacy root drift_package.toml in install/): 'drift hook' aborts with ExitCode 2
        legacy_pkg_dir = Path(self.drift_root) / "install" / "pkg_broken_legacy"
        legacy_pkg_dir.mkdir(parents=True, exist_ok=True)
        (legacy_pkg_dir / "drift_package.toml").write_text('[package]\nname = "pkg_broken_legacy"\n', encoding="utf-8")
        try:
            for runner in (main, run_argparse_cli):
                with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()), self.assertRaises(SystemExit) as cm_brk:
                    runner(["-C", self.drift_root, "hook", "pkg_a", "probe", "--from", "source"])
                self.assertEqual(cm_brk.exception.code, 2)
        finally:
            shutil.rmtree(legacy_pkg_dir)

        # 4. 'drift clone' via Typer main(...) with -b / --depth / --no-repair
        clone_dest = Path(self.temp_dir.name).resolve() / "typer_clone_dest"

        def _fake_git_clone(cmd, **_kwargs):
            (clone_dest / "config").mkdir(parents=True, exist_ok=True)
            (clone_dest / "config" / "drift_workspace.toml").write_text("[workspace]\n[packages.enable]\n", encoding="utf-8")
            res = subprocess.CompletedProcess(cmd, 0, "", "")
            return res

        with patch("drift.primitives.workspace_clone.run_command", side_effect=_fake_git_clone) as mock_clone_cmd, patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            main(["clone", "https://example.com/repo.git", clone_dest.as_posix(), "-b", "main", "--depth", "1", "--no-repair", "--json"])
            called_args = mock_clone_cmd.call_args[0][0]
            self.assertIn("--branch", called_args)
            self.assertIn("main", called_args)
            self.assertIn("--depth", called_args)
            self.assertIn("1", called_args)

        # 5. Q5A (#2): 'drift plan --with-hooks --json' suppresses hook stdout streaming so JSON output stays pure
        hooks_dir = Path(self.drift_root) / "src" / "pkg_a" / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        probe_script = hooks_dir / "noisy_probe.py"
        probe_script.write_text('import sys\nprint("NOISY_HOOK_STDOUT_LINE")\nsys.exit(0)\n', encoding="utf-8")
        pkg_toml = Path(self.drift_root) / "src" / "pkg_a" / "drift_package.toml"
        orig_toml = pkg_toml.read_text(encoding="utf-8")
        pkg_toml.write_text(orig_toml + '\n[hooks]\nprobe = "drift_hooks/noisy_probe.py"\n', encoding="utf-8")
        try:
            for runner in (main, run_argparse_cli):
                out_buf = StringIO()
                with patch("sys.stdout", out_buf), patch("sys.stderr", StringIO()):
                    runner(["-C", self.drift_root, "plan", "--with-hooks", "--json", "pkg_a"])
                raw_json = out_buf.getvalue()
                self.assertNotIn("NOISY_HOOK_STDOUT_LINE", raw_json.splitlines()[0])
                parsed_preview = json.loads(raw_json)
                self.assertEqual(parsed_preview["status"], "SUCCESS")
        finally:
            pkg_toml.write_text(orig_toml, encoding="utf-8")
            shutil.rmtree(hooks_dir)

    def test_cli_render_and_reverse_sync_accurate_package_summaries(self) -> None:
        """Verifies render and reverse-sync report exact rendered/synced, skipped, failed, and empty package lists."""
        import shutil
        from drift.cli import run_argparse_cli
        from drift.cli.cli_handlers import _format_render_summary, _format_reverse_sync_summary
        from drift.models import (
            PackageRenderResult,
            PackageReverseSyncResult,
            RenderResult,
            ReverseSyncResult,
        )

        # 1. Pure formatter unit coverage across all edge cases
        root_p = Path(self.drift_root).resolve()
        self.assertEqual(
            _format_render_summary(RenderResult(packages=[]))[1],
            "ℹ️  No enabled packages to render.",
        )
        self.assertEqual(
            _format_render_summary(
                RenderResult(
                    packages=[
                        PackageRenderResult(package="pkg_only_skip", drift_root=root_p, status="SKIPPED", skip_reason="os mismatch"),
                    ]
                )
            )[1],
            "ℹ️  No packages rendered (skipped 1: pkg_only_skip).",
        )
        self.assertEqual(
            _format_render_summary(
                RenderResult(
                    packages=[
                        PackageRenderResult(package="pkg_a", drift_root=root_p, status="SUCCESS"),
                        PackageRenderResult(package="pkg_skip", drift_root=root_p, status="SKIPPED", skip_reason="os mismatch"),
                    ]
                )
            )[1],
            "✨ Successfully rendered 1 package(s): pkg_a (skipped 1: pkg_skip)",
        )
        self.assertEqual(
            _format_reverse_sync_summary(ReverseSyncResult(packages=[]))[1],
            "ℹ️  No enabled installed packages to reverse-sync.",
        )
        self.assertEqual(
            _format_reverse_sync_summary(
                ReverseSyncResult(
                    packages=[
                        PackageReverseSyncResult(package="pkg_skip", target_directory="/tmp", status="SKIPPED"),
                        PackageReverseSyncResult(package="pkg_fail", target_directory="", status="FAILED", error_message="bad toml"),
                    ]
                )
            )[1],
            "ℹ️  No packages reverse-synced (skipped 1: pkg_skip; failed 1: pkg_fail).",
        )
        self.assertEqual(
            _format_reverse_sync_summary(
                ReverseSyncResult(
                    packages=[
                        PackageReverseSyncResult(package="pkg_a", target_directory="/tmp", status="SUCCESS"),
                        PackageReverseSyncResult(package="pkg_skip", target_directory="/tmp", status="SKIPPED"),
                    ]
                )
            )[1],
            "✨ Successfully reverse-synced 1 package(s): pkg_a (skipped 1: pkg_skip)",
        )

        # 2. End-to-end render: mix of enabled + requirement-skipped package across both CLI backends
        skip_pkg_dir = Path(self.src_dir) / "pkg_skip"
        skip_pkg_dir.mkdir(parents=True, exist_ok=True)
        (skip_pkg_dir / "drift_package.toml").write_text(
            '[package]\nname = "pkg_skip"\n[package.requirements]\nos = ["plan9_nonexistent"]\n',
            encoding="utf-8",
        )
        ws_cfg = Path(self.drift_root) / "config" / "drift_workspace.toml"
        orig_ws = ws_cfg.read_text(encoding="utf-8")
        ws_cfg.write_text(
            "[workspace]\nsource_directory = 'src'\n[packages.enable]\npkg_a = true\npkg_skip = true\npkg_b = false\n",
            encoding="utf-8",
        )
        try:
            for runner in (main, run_argparse_cli):
                # Mixed rendered + skipped
                buf_mix = StringIO()
                with patch("sys.stdout", buf_mix), patch("sys.stderr", StringIO()):
                    runner(["-C", self.drift_root, "render"])
                self.assertIn_stripped("✨ Successfully rendered 1 package(s): pkg_a (skipped 1: pkg_skip)", buf_mix.getvalue())

                # Explicitly targeting only the skipped package -> must NOT claim "Successfully rendered"
                buf_skip = StringIO()
                with patch("sys.stdout", buf_skip), patch("sys.stderr", StringIO()):
                    runner(["-C", self.drift_root, "render", "pkg_skip"])
                self.assertIn_stripped("ℹ️ No packages rendered (skipped 1: pkg_skip).", buf_skip.getvalue())
                self.assertNotIn("Successfully rendered", buf_skip.getvalue())

                # Dry-run with mixed rendered + skipped -> shows SKIPPED detail and single summary line
                buf_dry = StringIO()
                with patch("sys.stdout", buf_dry), patch("sys.stderr", StringIO()):
                    runner(["-C", self.drift_root, "render", "--dry-run"])
                self.assertIn_stripped("Package 'pkg_skip': SKIPPED", buf_dry.getvalue())
                self.assertIn_stripped(
                    "Render simulation completed for 1 package(s): pkg_a (skipped 1: pkg_skip)",
                    buf_dry.getvalue(),
                )
                self.assertNotIn("Successfully rendered", buf_dry.getvalue())

            # Zero enabled packages -> clear info message
            ws_cfg.write_text(
                "[workspace]\nsource_directory = 'src'\n[packages.enable]\npkg_a = false\npkg_b = false\npkg_skip = false\n",
                encoding="utf-8",
            )
            for runner in (main, run_argparse_cli):
                buf_empty = StringIO()
                with patch("sys.stdout", buf_empty), patch("sys.stderr", StringIO()):
                    runner(["-C", self.drift_root, "render"])
                self.assertIn_stripped("ℹ️ No enabled packages to render.", buf_empty.getvalue())
                self.assertNotIn("Successfully rendered", buf_empty.getvalue())

            # 3. End-to-end reverse-sync: 0 enabled installed packages, then 1 enabled installed package (unfiltered)
            for runner in (main, run_argparse_cli):
                buf_rs_empty = StringIO()
                with patch("sys.stdout", buf_rs_empty), patch("sys.stderr", StringIO()):
                    runner(["-C", self.drift_root, "reverse-sync"])
                self.assertIn_stripped("ℹ️ No enabled installed packages to reverse-sync.", buf_rs_empty.getvalue())
                self.assertNotIn("Successfully reverse-synced", buf_rs_empty.getvalue())

            ws_cfg.write_text(
                "[workspace]\nsource_directory = 'src'\n[packages.enable]\npkg_a = true\npkg_b = false\n",
                encoding="utf-8",
            )
            target_dir = Path(self.temp_dir.name) / "rs_target"
            target_dir.mkdir(parents=True, exist_ok=True)
            pkg_a_toml = Path(self.src_dir) / "pkg_a" / "drift_package.toml"
            orig_pkg_a = pkg_a_toml.read_text(encoding="utf-8")
            pkg_a_toml.write_text(
                f'[package]\nname = "pkg_a"\ninstall_method = "copy"\ntarget_directory = "{target_dir.as_posix()}"\n',
                encoding="utf-8",
            )
            try:
                with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                    main(["-C", self.drift_root, "render", "pkg_a"])
                    main(["-C", self.drift_root, "stage", "pkg_a"])
                    main(["-C", self.drift_root, "apply", "pkg_a"])

                for runner in (main, run_argparse_cli):
                    buf_rs_all = StringIO()
                    with patch("sys.stdout", buf_rs_all), patch("sys.stderr", StringIO()):
                        runner(["-C", self.drift_root, "reverse-sync"])
                    self.assertIn_stripped("✨ Successfully reverse-synced 1 package(s): pkg_a", buf_rs_all.getvalue())
            finally:
                pkg_a_toml.write_text(orig_pkg_a, encoding="utf-8")
        finally:
            ws_cfg.write_text(orig_ws, encoding="utf-8")
            shutil.rmtree(skip_pkg_dir, ignore_errors=True)

    def test_cli_gc_modified_flags_and_plan_gc_dual_backends(self) -> None:
        """BUG-086 & BUG-087: Verifies `drift gc` modified flags and `drift plan --gc` / `deploy --dry-run --gc` across Typer and Argparse."""
        from drift.cli.argparse_backend import run_argparse_cli
        from drift.utils.git_utils import configure_repo_git_user

        ws_cfg = Path(self.drift_root) / "config" / "drift_workspace.toml"
        orig_ws = ws_cfg.read_text(encoding="utf-8")
        pkg_a_toml = Path(self.src_dir) / "pkg_a" / "drift_package.toml"
        orig_pkg_a = pkg_a_toml.read_text(encoding="utf-8")
        target_dir = Path(self.temp_dir.name).resolve() / "gc_cli_target"
        target_dir.mkdir(parents=True, exist_ok=True)
        for repo_name in ("render", "install"):
            configure_repo_git_user(
                Path(self.drift_root) / repo_name,
                user_name="test_user",
                user_email="test@example.com",
            )
        try:
            ws_cfg.write_text(
                "[workspace]\nsource_directory = 'src'\n[packages.enable]\npkg_a = true\npkg_b = false\n",
                encoding="utf-8",
            )
            pkg_a_toml.write_text(
                f'[package]\nname = "pkg_a"\ninstall_method = "copy"\ntarget_directory = "{target_dir.as_posix()}"\n',
                encoding="utf-8",
            )
            (Path(self.src_dir) / "pkg_a" / "item.txt").write_text("v1\n", encoding="utf-8")

            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                main(["-C", self.drift_root, "deploy", "pkg_a"])

            # Disable pkg_a and modify its host file
            ws_cfg.write_text(
                "[workspace]\nsource_directory = 'src'\n[packages.enable]\npkg_a = false\npkg_b = false\n",
                encoding="utf-8",
            )
            host_item = target_dir / "item.txt"
            host_item.write_text("user_edit\n", encoding="utf-8")

            # Both backends: `drift gc --dry-run`, `drift plan --gc`, and `drift deploy --dry-run --gc` exit 3 on modified orphan
            for runner in (main, run_argparse_cli):
                for argv in (
                    ["-C", self.drift_root, "gc", "--dry-run"],
                    ["-C", self.drift_root, "plan", "--gc"],
                    ["-C", self.drift_root, "deploy", "--dry-run", "--gc"],
                ):
                    with self.subTest(runner=runner.__name__, argv=argv):
                        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                            with self.assertRaises(SystemExit) as cm:
                                runner(argv)
                            self.assertEqual(cm.exception.code, 3)

                # `drift plan --gc --force` succeeds (exit 0) and renders Garbage Collection Preview
                buf_plan = StringIO()
                with patch("sys.stdout", buf_plan), patch("sys.stderr", StringIO()):
                    runner(["-C", self.drift_root, "plan", "--gc", "--force"])
                self.assertIn_stripped("Garbage Collection Preview (--gc):", buf_plan.getvalue())
                self.assertIn_stripped("Orphan package to uninstall (1): pkg_a", buf_plan.getvalue())

                # `drift gc --dry-run --keep-modified` succeeds (exit 0) and prints dry-run summary
                buf_gc = StringIO()
                with patch("sys.stdout", buf_gc), patch("sys.stderr", StringIO()):
                    runner(["-C", self.drift_root, "gc", "--dry-run", "--keep-modified"])
                self.assertIn_stripped("Orphan package to uninstall (1): pkg_a", buf_gc.getvalue())

                # Mutual exclusion: --keep-modified + --remove-modified fails with exit code 2
                with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                    with self.assertRaises(SystemExit) as cm_mutex:
                        runner(["-C", self.drift_root, "gc", "--keep-modified", "--remove-modified"])
                    self.assertEqual(cm_mutex.exception.code, 2)

            # Live `drift gc --keep-modified` succeeds and preserves user's modified file
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                run_argparse_cli(["-C", self.drift_root, "gc", "--keep-modified"])
            self.assertEqual(host_item.read_text(encoding="utf-8"), "user_edit\n")
        finally:
            ws_cfg.write_text(orig_ws, encoding="utf-8")
            pkg_a_toml.write_text(orig_pkg_a, encoding="utf-8")
            (Path(self.src_dir) / "pkg_a" / "item.txt").unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()




