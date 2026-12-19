"""Unit and integration tests for package runtime health check probes and 'drift health'."""

import sys
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

from drift.config.workspace_config import WorkspaceConfig, WorkspaceSectionConfig
from drift.core.constants import (
    PACKAGE_CONFIG_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_HOOKS_DIR_NAME,
    DRIFT_INTERNAL_HOOKS_DIR_NAME,
    PackageTier,
)
from drift.core.state_registry import load_state_registry, save_state_registry
from drift.primitives.package_health import (
    run_one_package_health_probe,
    run_primitive_health_checks,
)
from drift.hooks.lifecycle_hooks import HookExecFlags
from drift.models import PackageHealthStatus, HealthResult
from drift.cli.argparse_backend import run_argparse_cli


class TestPackageHealth(unittest.TestCase):
    def setUp(self):
        self.original_environ = dict(os.environ)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name).resolve()

        self.drift_root = self.base_path / "drift_workspace"
        self.system_target_dir = self.base_path / "system_home"

        # Override HOME environment variable for the duration of the test
        os.environ["HOME"] = str(self.system_target_dir)

        self.config_dir = self.drift_root / "config"
        self.source_dir = self.drift_root / "src"
        self.render_dir = self.drift_root / "render"
        self.install_dir = self.drift_root / "install"
        self.backup_dir = self.drift_root / "backup"

        for d in [self.config_dir, self.source_dir, self.render_dir, self.install_dir, self.backup_dir, self.system_target_dir]:
            d.mkdir(parents=True, exist_ok=True)

        (self.config_dir / "drift_workspace.toml").write_text(f"""
[workspace]
default_target_directory = "{self.system_target_dir.as_posix()}"
[packages]
[packages.enable]
DEFAULT = true
""", encoding="utf-8")

        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry
        self.workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            workspace=WorkspaceSectionConfig(
                default_target_directory=self.system_target_dir,
            ),
            packages_enable={"pkg_a": True},
            render_engine_configs=RenderEngineRegistry([
                RenderEngineConfig(
                    name="envst",
                    suffix="envst",
                    render_command=("internal",),
                )
            ])
        )

    def tearDown(self):
        self.temp_dir.cleanup()
        os.environ.clear()
        os.environ.update(self.original_environ)

    def test_health_one_package_pass(self):
        """Verifies that a passing health probe hook returns HEALTHY status with output and correct CWD."""
        pkg = "pkg_healthy"
        pkg_install_dir = self.install_dir / pkg
        scripts_dir = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        scripts_dir.mkdir(parents=True, exist_ok=True)

        hook_script = scripts_dir / "health_check.sh"
        hook_script.write_text(f"""#!/bin/sh
echo "OK: $drift_package_name is running in $(pwd)"
exit 0
""", encoding="utf-8")
        hook_script.chmod(0o755)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"

        [hooks]
        health = "drift_hooks/health_check.sh"
        """, encoding="utf-8")

        res = run_one_package_health_probe(self.workspace_config, pkg)
        self.assertEqual(res.status, PackageHealthStatus.HEALTHY, msg=res.error_message)
        self.assertEqual(res.exit_code, 0)
        self.assertIn(f"OK: {pkg} is running in ", res.stdout)
        self.assertIn(f"{pkg}/{DRIFT_INTERNAL_DIR_NAME}/{DRIFT_INTERNAL_HOOKS_DIR_NAME}", res.stdout)
        self.assertGreaterEqual(res.duration_ms, 0.0)

    def test_health_one_package_fail(self):
        """Verifies that a failing health probe hook returns UNHEALTHY status with stderr."""
        pkg = "pkg_unhealthy"
        pkg_install_dir = self.install_dir / pkg
        scripts_dir = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        hook_script = scripts_dir / "health_check.sh"
        hook_script.write_text("""#!/bin/sh
echo "ERROR: Daemon unreachable on port 8080" >&2
exit 2
""", encoding="utf-8")
        hook_script.chmod(0o755)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"

        [hooks]
        health = "drift_hooks/health_check.sh"
        """, encoding="utf-8")

        res = run_one_package_health_probe(
            self.workspace_config, pkg, flags=HookExecFlags(streaming=False)
        )
        self.assertEqual(res.status, PackageHealthStatus.UNHEALTHY)
        self.assertEqual(res.exit_code, 2)
        self.assertIn("ERROR: Daemon unreachable on port 8080", res.stderr)

    def test_health_one_package_timeout(self):
        """Verifies that a probe exceeding its timeout returns TIMEOUT status."""
        pkg = "pkg_timeout"
        pkg_install_dir = self.install_dir / pkg
        scripts_dir = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        hook_script = scripts_dir / "health_check.sh"
        hook_script.write_text("""#!/bin/sh
sleep 10
exit 0
""", encoding="utf-8")
        hook_script.chmod(0o755)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"

        [hooks]
        health = "drift_hooks/health_check.sh"
        """, encoding="utf-8")

        res = run_one_package_health_probe(self.workspace_config, pkg, timeout_override=1)
        self.assertEqual(res.status, PackageHealthStatus.TIMEOUT)
        self.assertIsNotNone(res.error_message)
        assert res.error_message is not None
        self.assertIn("timed out", res.error_message.lower())

    def test_health_missing_hook_file(self):
        """Verifies that a configured hook whose file is missing returns MISSING_HOOK."""
        pkg = "pkg_missing"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"

        [hooks]
        health = "drift_hooks/non_existent.sh"
        """, encoding="utf-8")

        res = run_one_package_health_probe(self.workspace_config, pkg)
        self.assertEqual(res.status, PackageHealthStatus.MISSING_HOOK)

    def test_health_no_hook_configured(self):
        """Verifies that a package without a health hook configured returns NO_HOOK."""
        pkg = "pkg_no_hook"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        """, encoding="utf-8")

        res = run_one_package_health_probe(self.workspace_config, pkg)
        self.assertEqual(res.status, PackageHealthStatus.NO_HOOK)

    def test_health_not_installed(self):
        """Verifies that querying health for an uninstalled package returns NOT_INSTALLED."""
        res = run_one_package_health_probe(self.workspace_config, "non_existent_pkg")
        self.assertEqual(res.status, PackageHealthStatus.NOT_INSTALLED)

    def test_health_runs_without_sudo_elevation(self):
        """Verifies that a health probe runs without sudo even if sudo = true on the package."""
        pkg = "pkg_sudo_health"
        pkg_install_dir = self.install_dir / pkg
        scripts_dir = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        hook_script = scripts_dir / "health_check.sh"
        hook_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        hook_script.chmod(0o755)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        sudo = true

        [hooks]
        health = "drift_hooks/health_check.sh"
        """, encoding="utf-8")

        with patch("drift.hooks.lifecycle_hooks.run_command") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "OK"
            mock_run.return_value.stderr = ""
            res = run_one_package_health_probe(self.workspace_config, pkg)
            called_cmd = mock_run.call_args[0][0]
            self.assertNotEqual(called_cmd[0], "sudo")
            if sys.platform == "win32":
                self.assertIn("bash", called_cmd[0].lower())
                self.assertEqual(called_cmd[-1], PureWindowsPath(hook_script).as_posix())
            else:
                self.assertEqual(called_cmd[0], hook_script.as_posix())
            self.assertEqual(res.status, PackageHealthStatus.HEALTHY)

    def test_primitive_health_checks_aggregation(self):
        """Verifies multi-package health check aggregation across passing, failing, and skipped packages."""
        # 1. Setup pkg1: passing
        pkg1 = "pkg1"
        (self.install_dir / pkg1 / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / pkg1 / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / pkg1 / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "h.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (self.install_dir / pkg1 / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg1}"
        install_method = "copy"
        [hooks]
        health = "drift_hooks/h.sh"
        """, encoding="utf-8")

        # 2. Setup pkg2: failing
        pkg2 = "pkg2"
        (self.install_dir / pkg2 / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / pkg2 / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / pkg2 / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "h.sh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        (self.install_dir / pkg2 / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg2}"
        install_method = "copy"
        [hooks]
        health = "drift_hooks/h.sh"
        """, encoding="utf-8")

        # 3. Setup pkg3: no hook
        pkg3 = "pkg3"
        (self.install_dir / pkg3 / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / pkg3 / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg3}"
        install_method = "copy"
        """, encoding="utf-8")

        # Setup state.toml
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg1, "installed")
        registry.set_package_state(pkg2, "installed")
        registry.set_package_state(pkg3, "installed")
        save_state_registry(registry)

        # Run all
        all_res = run_primitive_health_checks(self.workspace_config)
        self.assertEqual(all_res.status, "FAILED")
        self.assertEqual(all_res.healthy_count, 1)
        self.assertEqual(all_res.unhealthy_count, 1)
        self.assertEqual(all_res.skipped_count, 1)
        self.assertEqual(len(all_res.packages), 3)

        # Run only pkg1
        pkg1_res = run_primitive_health_checks(self.workspace_config, package_names=[pkg1])
        self.assertEqual(pkg1_res.status, "SUCCESS")
        self.assertEqual(pkg1_res.healthy_count, 1)
        self.assertEqual(pkg1_res.unhealthy_count, 0)
        self.assertEqual(pkg1_res.skipped_count, 0)

        # Verify format_text formatting
        text_out = all_res.format_text()
        self.assertIn("HEALTHY", text_out)
        self.assertIn("UNHEALTHY", text_out)
        self.assertIn("NO_HOOK", text_out)
        self.assertIn("Health Summary: 1 Healthy, 1 Unhealthy, 1 Skipped", text_out)

    def test_cli_health_json_output(self):
        """Verifies CLI execution with --json output mode."""
        pkg = "cli_pkg"
        pkg_install_dir = self.install_dir / pkg
        scripts_dir = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        hook_script = scripts_dir / "health_check.sh"
        hook_script.write_text("#!/bin/sh\necho 'CLI Health OK'\nexit 0\n", encoding="utf-8")
        hook_script.chmod(0o755)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"

        [hooks]
        health = "drift_hooks/health_check.sh"
        """, encoding="utf-8")

        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "installed")
        save_state_registry(registry)

        with patch("sys.stdout.write") as mock_stdout:
            run_argparse_cli(["-C", self.drift_root.as_posix(), "health", pkg, "--json"])
            # Collect stdout calls
            output = "".join(call.args[0] for call in mock_stdout.call_args_list)
            data = json.loads(output)
            self.assertEqual(data["command"], "health")
            self.assertEqual(data["status"], "SUCCESS")
            self.assertEqual(data["healthy_count"], 1)
            self.assertEqual(data["packages"][0]["package"], pkg)
            self.assertEqual(data["packages"][0]["status"], "HEALTHY")

    def test_health_with_templated_hook(self):
        """Verifies that a templated health hook (e.g. health.sh.envst) is automatically rendered before execution."""
        pkg = "pkg_templated_health"
        pkg_src_dir = self.source_dir / pkg
        scripts_dir = pkg_src_dir / "drift_hooks"
        scripts_dir.mkdir(parents=True, exist_ok=True)

        # Templated health script
        hook_template = scripts_dir / "health_check.sh.envst"
        hook_template.write_text(
            '#!/bin/sh\necho "HEALTH_${drift_package_name}_${APP_PORT}"\nexit 0\n',
            encoding="utf-8"
        )

        (pkg_src_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"

        [env.override]
        APP_PORT = "9090"

        [hooks]
        health = "drift_hooks/health_check.sh"
        """, encoding="utf-8")

        res = run_one_package_health_probe(self.workspace_config, pkg, from_tier=PackageTier.SOURCE)
        self.assertEqual(res.status, PackageHealthStatus.HEALTHY)
        self.assertEqual(res.exit_code, 0)
        self.assertIn("HEALTH_pkg_templated_health_9090", res.stdout)

    def test_health_from_tier_cli(self):
        """Verifies CLI execution with --from source, --from render, and --from install."""
        pkg = "pkg_cli_from_tier"
        pkg_src_dir = self.source_dir / pkg
        scripts_dir = pkg_src_dir / "drift_hooks"
        scripts_dir.mkdir(parents=True, exist_ok=True)

        hook_script = scripts_dir / "health_check.sh"
        hook_script.write_text("#!/bin/sh\necho 'Source Health OK'\nexit 0\n", encoding="utf-8")
        hook_script.chmod(0o755)

        (pkg_src_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"

        [hooks]
        health = "drift_hooks/health_check.sh"
        """, encoding="utf-8")

        # 1. From source succeeds when package exists only in src/
        with patch("sys.stdout.write") as mock_stdout:
            run_argparse_cli(["-C", self.drift_root.as_posix(), "health", pkg, "--from", "source", "--json"])
            output = "".join(call.args[0] for call in mock_stdout.call_args_list)
            data = json.loads(output)
            self.assertEqual(data["status"], "SUCCESS")
            self.assertEqual(data["packages"][0]["status"], "HEALTHY")

        # 2. From install returns NOT_INSTALLED when package is not yet in install/
        with patch("sys.stdout.write") as mock_stdout:
            run_argparse_cli(["-C", self.drift_root.as_posix(), "health", pkg, "--from", "install", "--json"])
            output = "".join(call.args[0] for call in mock_stdout.call_args_list)
            data = json.loads(output)
            self.assertEqual(data["packages"][0]["status"], "NOT_INSTALLED")

    def test_health_install_vs_source_behavior(self):
        """Verifies that from-install runs static file directly without render, and from-source compiles template."""
        pkg = "pkg_dual_stage"
        pkg_src_dir = self.source_dir / pkg
        pkg_install_dir = self.install_dir / pkg
        
        # Source has template
        (pkg_src_dir / "drift_hooks").mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_hooks" / "health.sh.envst").write_text(
            '#!/bin/sh\necho "SRC_OUTPUT_${drift_package_name}"\nexit 0\n',
            encoding="utf-8"
        )
        (pkg_src_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        [hooks]
        health = "drift_hooks/health.sh"
        """, encoding="utf-8")

        # Install has static script with different text
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME).mkdir(parents=True, exist_ok=True)
        install_hook = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "health.sh"
        install_hook.write_text(
            '#!/bin/sh\necho "INSTALL_STATIC_OUTPUT"\nexit 0\n',
            encoding="utf-8"
        )
        install_hook.chmod(0o755)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        [hooks]
        health = "drift_hooks/health.sh"
        """, encoding="utf-8")

        # 1. from_tier=PackageTier.INSTALL -> executes static file directly
        res_install = run_one_package_health_probe(self.workspace_config, pkg, from_tier=PackageTier.INSTALL)
        self.assertEqual(res_install.status, PackageHealthStatus.HEALTHY)
        self.assertIn("INSTALL_STATIC_OUTPUT", res_install.stdout)
        self.assertNotIn("SRC_OUTPUT", res_install.stdout)
        self.assertEqual(res_install.hook_path, install_hook.as_posix())

        # 2. from_tier=PackageTier.SOURCE -> renders template and executes from render/
        res_src = run_one_package_health_probe(self.workspace_config, pkg, from_tier=PackageTier.SOURCE)
        self.assertEqual(res_src.status, PackageHealthStatus.HEALTHY)
        self.assertIn("SRC_OUTPUT_pkg_dual_stage", res_src.stdout)
        self.assertNotIn("INSTALL_STATIC_OUTPUT", res_src.stdout)
        self.assertIsNotNone(res_src.hook_path)
        assert res_src.hook_path is not None
        self.assertIn("/render/", Path(res_src.hook_path).as_posix())

    def test_package_tier_enum(self):
        """Verifies PackageTier parsing from various string aliases."""
        from drift.core.constants import PackageTier
        self.assertEqual(PackageTier.from_str("source"), PackageTier.SOURCE)
        self.assertEqual(PackageTier.from_str("src"), PackageTier.SOURCE)
        self.assertEqual(PackageTier.from_str(PackageTier.SOURCE), PackageTier.SOURCE)

        self.assertEqual(PackageTier.from_str("render"), PackageTier.RENDER)
        self.assertEqual(PackageTier.from_str("rendered"), PackageTier.RENDER)
        self.assertEqual(PackageTier.from_str(PackageTier.RENDER), PackageTier.RENDER)

        self.assertEqual(PackageTier.from_str("install"), PackageTier.INSTALL)
        self.assertEqual(PackageTier.from_str("installed"), PackageTier.INSTALL)
        self.assertEqual(PackageTier.from_str(PackageTier.INSTALL), PackageTier.INSTALL)

        with self.assertRaises(ValueError):
            PackageTier.from_str("unknown_tier")

    def test_health_strict_tier_float_timeout_source_discrimination_and_flags(self):
        """Verifies float --timeout on both CLI backends, strict PackageTier, SOURCE error discrimination, and flags."""
        from io import StringIO
        from drift.cli import main
        from drift.core.exceptions import ConfigError

        # 1. Raw string from_tier rejected by both run_one_package_health_probe and run_primitive_health_checks
        with self.assertRaises(ConfigError):
            run_one_package_health_probe(self.workspace_config, "any_pkg", from_tier="source")  # type: ignore[arg-type]
        with self.assertRaises(ConfigError):
            run_primitive_health_checks(self.workspace_config, from_tier="install")  # type: ignore[arg-type]

        # 2. SOURCE tier discrimination:
        #    (a) Missing src/<pkg> -> NO_HOOK
        res_missing_src = run_one_package_health_probe(
            self.workspace_config, "ghost_src_pkg", from_tier=PackageTier.SOURCE
        )
        self.assertEqual(res_missing_src.status, PackageHealthStatus.NO_HOOK)

        #    (b) Dotfile-only src/<pkg> without drift_package.toml -> NO_HOOK
        dot_only_dir = self.source_dir / "dot_only_pkg"
        dot_only_dir.mkdir(parents=True, exist_ok=True)
        (dot_only_dir / "dot-bashrc").write_text("# bashrc\n", encoding="utf-8")
        res_dot_only = run_one_package_health_probe(
            self.workspace_config, "dot_only_pkg", from_tier=PackageTier.SOURCE
        )
        self.assertEqual(res_dot_only.status, PackageHealthStatus.NO_HOOK)

        #    (c) Broken package.hook_file FileNotFoundError inside PackageConfig loading -> ERROR (NOT NO_HOOK!)
        broken_cfg_dir = self.source_dir / "broken_cfg_pkg"
        broken_cfg_dir.mkdir(parents=True, exist_ok=True)
        (broken_cfg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "broken_cfg_pkg"\nhook_file = "missing_config_hook.py"\n',
            encoding="utf-8",
        )
        res_broken_cfg = run_one_package_health_probe(
            self.workspace_config, "broken_cfg_pkg", from_tier=PackageTier.SOURCE
        )
        self.assertEqual(res_broken_cfg.status, PackageHealthStatus.ERROR)
        self.assertIsNotNone(res_broken_cfg.error_message)
        self.assertIn("missing_config_hook.py", res_broken_cfg.error_message or "")

        # 3. Missing SYSTEM_BINARY and missing INTERNAL_SCRIPT report MISSING_HOOK with populated hook_path
        missing_bin_pkg = "missing_bin_pkg"
        missing_bin_dir = self.install_dir / missing_bin_pkg / DRIFT_INTERNAL_DIR_NAME
        missing_bin_dir.mkdir(parents=True, exist_ok=True)
        (missing_bin_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{missing_bin_pkg}"\n[hooks]\nhealth = "nonexistent_drift_health_bin_xyz --check"\n',
            encoding="utf-8",
        )
        res_missing_bin = run_one_package_health_probe(
            self.workspace_config, missing_bin_pkg, from_tier=PackageTier.INSTALL
        )
        self.assertEqual(res_missing_bin.status, PackageHealthStatus.MISSING_HOOK)
        self.assertEqual(res_missing_bin.hook_path, "nonexistent_drift_health_bin_xyz")

        missing_script_pkg = "missing_script_pkg"
        missing_script_dir = self.install_dir / missing_script_pkg / DRIFT_INTERNAL_DIR_NAME
        missing_script_dir.mkdir(parents=True, exist_ok=True)
        (missing_script_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{missing_script_pkg}"\n[hooks]\nhealth = "drift_hooks/absent_probe.py"\n',
            encoding="utf-8",
        )
        res_missing_script = run_one_package_health_probe(
            self.workspace_config, missing_script_pkg, from_tier=PackageTier.INSTALL
        )
        self.assertEqual(res_missing_script.status, PackageHealthStatus.MISSING_HOOK)
        expected_absent = (
            self.install_dir / missing_script_pkg / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "absent_probe.py"
        ).as_posix()
        self.assertEqual(res_missing_script.hook_path, expected_absent)

        # 4. dry_run=True on SOURCE skips health execution & leaves render/<pkg> untouched even for templated config;
        #    load_envs=False skips package [env.override] injection during live execution
        env_pkg = "env_health_pkg"
        env_src_dir = self.source_dir / env_pkg
        (env_src_dir / "drift_hooks").mkdir(parents=True, exist_ok=True)
        (env_src_dir / "drift_hooks" / "probe.py").write_text(
            "import os, sys\nprint(os.environ.get('HEALTH_GATED_ENV', 'ENV_NOT_LOADED'))\nsys.exit(0)\n",
            encoding="utf-8",
        )
        (env_src_dir / "drift_package.envst.toml").write_text(
            f'[package]\nname = "{env_pkg}"\n[env.override]\nHEALTH_GATED_ENV = "ENV_LOADED"\n'
            f'[hooks]\nhealth = "drift_hooks/probe.py"\n',
            encoding="utf-8",
        )
        res_dry_src = run_one_package_health_probe(
            self.workspace_config,
            env_pkg,
            from_tier=PackageTier.SOURCE,
            flags=HookExecFlags(dry_run=True),
        )
        self.assertEqual(res_dry_src.status, PackageHealthStatus.NO_HOOK)
        self.assertFalse((self.render_dir / env_pkg).exists())

        res_no_env = run_one_package_health_probe(
            self.workspace_config,
            env_pkg,
            from_tier=PackageTier.SOURCE,
            flags=HookExecFlags(load_envs=False),
        )
        self.assertEqual(res_no_env.status, PackageHealthStatus.HEALTHY)
        self.assertIn("ENV_NOT_LOADED", res_no_env.stdout)

        # 5. Fractional --timeout 2.5 accepted by both Argparse and Typer CLI backends
        with (self.config_dir / "drift_workspace.toml").open("a", encoding="utf-8") as ws_f:
            ws_f.write('\n[render.envst]\nsuffix = "envst"\nrender_command = ["internal"]\n')

        with patch("sys.stdout", StringIO()) as out_argparse, patch("sys.stderr", StringIO()):
            run_argparse_cli(
                ["-C", self.drift_root.as_posix(), "health", env_pkg, "--from", "source", "--timeout", "2.5", "--json"]
            )
            parsed_argparse = json.loads(out_argparse.getvalue())
            self.assertEqual(parsed_argparse["packages"][0]["status"], "HEALTHY")

        with patch("sys.stdout", StringIO()) as out_typer, patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root.as_posix(), "health", env_pkg, "--from", "source", "--timeout", "2.5", "--json"])
            parsed_typer = json.loads(out_typer.getvalue())
            self.assertEqual(parsed_typer["packages"][0]["status"], "HEALTHY")
            self.assertNotIn("target_directory", parsed_typer["packages"][0])

    @unittest.skipIf(sys.platform == "win32", "POSIX shell sourcing test")
    def test_health_honors_canonical_hook_cwd_with_uncreated_target_dir(self):
        """Verifies internal health hooks run in script_path.parent across all tiers even when target_directory does not exist."""
        from drift.render.render_package import render_package
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install

        pkg = "pkg_canonical_cwd"
        uncreated_target = self.base_path / "never_created_target_dir"
        self.assertFalse(uncreated_target.exists())

        pkg_src = self.source_dir / pkg
        hooks_dir = pkg_src / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "helper.sh").write_text('HELPER_TAG="SIBLING_HELPER_OK"\n', encoding="utf-8")
        health_sh = hooks_dir / "health.sh"
        health_sh.write_text(
            '#!/bin/sh\n. ./helper.sh\necho "CWD=$(pwd)|TARGET=${drift_package_target_dir}|${HELPER_TAG}"\n',
            encoding="utf-8",
        )
        health_sh.chmod(0o755)
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg}"\ntarget_directory = "{uncreated_target.as_posix()}"\n'
            f'[hooks]\nhealth = "drift_hooks/health.sh"\n',
            encoding="utf-8",
        )

        # 1. SOURCE tier: compiles to render/<pkg>/.drift/hooks and runs with cwd = render/<pkg>/.drift/hooks
        res_src = run_one_package_health_probe(self.workspace_config, pkg, from_tier=PackageTier.SOURCE)
        self.assertEqual(res_src.status, PackageHealthStatus.HEALTHY)
        self.assertIn("SIBLING_HELPER_OK", res_src.stdout)
        self.assertIn(f"TARGET={uncreated_target.as_posix()}", res_src.stdout)
        self.assertIn(f"render/{pkg}/{DRIFT_INTERNAL_DIR_NAME}/{DRIFT_INTERNAL_HOOKS_DIR_NAME}", res_src.stdout)
        self.assertNotIn("target_directory", res_src.to_dict())

        # 2. RENDER tier & 3. INSTALL tier (with target_directory still non-existent on disk!)
        render_package(self.workspace_config, pkg_src)
        res_ren = run_one_package_health_probe(self.workspace_config, pkg, from_tier=PackageTier.RENDER)
        self.assertEqual(res_ren.status, PackageHealthStatus.HEALTHY)
        self.assertIn("SIBLING_HELPER_OK", res_ren.stdout)

        run_primitive_4_stage_render_to_install(self.workspace_config, target_pkgs=[pkg])
        self.assertFalse(uncreated_target.exists())
        res_ins = run_one_package_health_probe(self.workspace_config, pkg, from_tier=PackageTier.INSTALL)
        self.assertEqual(res_ins.status, PackageHealthStatus.HEALTHY)
        self.assertIn("SIBLING_HELPER_OK", res_ins.stdout)
        self.assertIn(f"install/{pkg}/{DRIFT_INTERNAL_DIR_NAME}/{DRIFT_INTERNAL_HOOKS_DIR_NAME}", res_ins.stdout)

    def test_health_reports_legacy_root_metadata_as_error_without_workspace_abort(self):
        """Verifies 'drift health' does not abort via assert_workspace_healthy and reports legacy root config as ERROR."""
        from io import StringIO

        legacy_pkg = "pkg_legacy_root_cfg"
        legacy_dir = self.install_dir / legacy_pkg
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{legacy_pkg}"\n',
            encoding="utf-8",
        )

        with patch("sys.stdout", StringIO()) as out_json, patch("sys.stderr", StringIO()):
            with self.assertRaises(SystemExit) as cm_arg:
                run_argparse_cli(["-C", self.drift_root.as_posix(), "health", legacy_pkg, "--json"])
            self.assertEqual(cm_arg.exception.code, 6)
            payload = json.loads(out_json.getvalue())
            self.assertEqual(payload["packages"][0]["status"], "ERROR")
            self.assertIn("drift repair", payload["packages"][0]["error_message"])

        from drift.cli import main

        with patch("sys.stdout", StringIO()) as out_typer, patch("sys.stderr", StringIO()):
            with self.assertRaises(SystemExit) as cm_typ:
                main(["-C", self.drift_root.as_posix(), "health", legacy_pkg, "--json"])
            self.assertEqual(cm_typ.exception.code, 6)
            payload_typ = json.loads(out_typer.getvalue())
            self.assertEqual(payload_typ["packages"][0]["status"], "ERROR")

    def test_health_missing_hook_fails_with_exit_6_and_timeout_minus_one_and_external_cwd(self):
        """Verifies Q4A (MISSING_HOOK fails with exit 6), --timeout -1 override + invalid timeout rejection, and EXTERNAL_SCRIPT cwd."""
        from io import StringIO
        from drift.cli import main

        # 1. MISSING_HOOK counts as unhealthy and exits with code 6 on both CLI backends
        pkg_missing = "pkg_missing_health_hook"
        (self.install_dir / pkg_missing / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / pkg_missing / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_missing}"\n[hooks]\nhealth = "drift_hooks/does_not_exist.sh"\n',
            encoding="utf-8",
        )
        state_file = self.install_dir / "state.toml"
        reg = load_state_registry(state_file)
        reg.set_package_state(pkg_missing, "installed")
        save_state_registry(reg)

        res_missing = run_primitive_health_checks(self.workspace_config, package_names=[pkg_missing])
        self.assertEqual(res_missing.status, "FAILED")
        self.assertEqual(res_missing.unhealthy_count, 1)
        self.assertEqual(res_missing.skipped_count, 0)
        self.assertEqual(res_missing.packages[0].status, PackageHealthStatus.MISSING_HOOK)

        for runner in (main, run_argparse_cli):
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                with self.assertRaises(SystemExit) as cm_miss:
                    runner(["-C", self.drift_root.as_posix(), "health", pkg_missing])
                self.assertEqual(cm_miss.exception.code, 6)

        # 2. EXTERNAL_SCRIPT probe runs with cwd = pkg_tier_dir AND -t -1 disables short package timeout
        ext_probe = self.base_path / "external_health_probe.py"
        ext_probe.write_text(
            "import os, pathlib, sys, time\n"
            "time.sleep(0.25)\n"
            "print('EXT_CWD=' + pathlib.Path(os.getcwd()).resolve().as_posix())\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        pkg_ext = "pkg_ext_health"
        pkg_ext_install = self.install_dir / pkg_ext
        (pkg_ext_install / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_ext_install / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_ext}"\n[hooks]\ntimeout = 0.05\nhealth = "{ext_probe.as_posix()}"\n',
            encoding="utf-8",
        )
        reg.set_package_state(pkg_ext, "installed")
        save_state_registry(reg)

        # Without override, 0.05s timeout triggers TIMEOUT
        res_to = run_primitive_health_checks(self.workspace_config, package_names=[pkg_ext])
        self.assertEqual(res_to.packages[0].status, PackageHealthStatus.TIMEOUT)

        # With -t -1 (disable timeout), probe completes and reports cwd == pkg_ext_install
        for runner in (main, run_argparse_cli):
            with patch("sys.stdout", StringIO()) as out_ok, patch("sys.stderr", StringIO()):
                runner(["-C", self.drift_root.as_posix(), "health", pkg_ext, "-t", "-1", "--json"])
                parsed = json.loads(out_ok.getvalue())
                self.assertEqual(parsed["status"], "SUCCESS")
                self.assertEqual(parsed["packages"][0]["status"], "HEALTHY")
                self.assertIn(f"EXT_CWD={pkg_ext_install.as_posix()}", parsed["packages"][0]["stdout"])

        # Invalid CLI timeout values (0, -2) exit with code 2 on both backends and emit a clean error without empty package context
        for bad_to in ("0", "-2"):
            for runner in (main, run_argparse_cli):
                with patch("sys.stdout", StringIO()) as out_bad, patch("sys.stderr", StringIO()) as err_bad:
                    with self.assertRaises(SystemExit) as cm_bad_to:
                        runner(["-C", self.drift_root.as_posix(), "health", pkg_ext, "--timeout", bad_to])
                    self.assertEqual(cm_bad_to.exception.code, 2)
                    combined = out_bad.getvalue() + err_bad.getvalue()
                    self.assertIn("CLI --timeout", combined)
                    self.assertNotIn("for package ''", combined)

    def test_health_workspace_settings_hook_timeout_precedence(self):
        """Verifies [settings] hook_timeout acts as workspace default for health probes and is overridden by [hooks] timeout or CLI --timeout."""
        from drift.config.workspace_config import SettingsConfig
        from drift.core.state_registry import load_state_registry, save_state_registry

        slow_probe = self.base_path / "slow_ws_timeout_probe.py"
        slow_probe.write_text(
            "import sys, time\n"
            "time.sleep(0.25)\n"
            "print('OK')\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        reg = load_state_registry(self.install_dir / "state.toml")

        # 1. Package without [hooks] timeout inherits workspace [settings] hook_timeout (None = unlimited by default)
        pkg_inherit = "pkg_ws_inherit"
        pkg_inherit_install = self.install_dir / pkg_inherit
        (pkg_inherit_install / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_inherit_install / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_inherit}"\n[hooks]\nhealth = "{slow_probe.as_posix()}"\n',
            encoding="utf-8",
        )
        reg.set_package_state(pkg_inherit, "installed")

        # 2. Package explicitly disabling timeout with [hooks] timeout = false ignores short workspace hook_timeout
        pkg_disable = "pkg_ws_disable"
        pkg_disable_install = self.install_dir / pkg_disable
        (pkg_disable_install / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_disable_install / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_disable}"\n[hooks]\ntimeout = false\nhealth = "{slow_probe.as_posix()}"\n',
            encoding="utf-8",
        )
        reg.set_package_state(pkg_disable, "installed")
        save_state_registry(reg)

        # Default workspace (hook_timeout=None): probe completes without timing out
        res_unlimited = run_primitive_health_checks(self.workspace_config, package_names=[pkg_inherit])
        self.assertEqual(res_unlimited.packages[0].status, PackageHealthStatus.HEALTHY)

        # Workspace with short [settings] hook_timeout = 0.05: inheriting package times out, explicit false package succeeds
        ws_short = WorkspaceConfig(
            self.drift_root,
            workspace=self.workspace_config.workspace,
            settings=SettingsConfig(hook_timeout=0.05),
            packages_enable=self.workspace_config.packages_enable,
        )
        res_ws_short = run_primitive_health_checks(ws_short, package_names=[pkg_inherit, pkg_disable])
        self.assertEqual(res_ws_short.packages[0].status, PackageHealthStatus.TIMEOUT)
        self.assertEqual(res_ws_short.packages[1].status, PackageHealthStatus.HEALTHY)

        # CLI / primitive timeout_override = -1 overrides workspace [settings] hook_timeout = 0.05
        res_override_off = run_primitive_health_checks(ws_short, package_names=[pkg_inherit], timeout_override=-1)
        self.assertEqual(res_override_off.packages[0].status, PackageHealthStatus.HEALTHY)

    def test_metadata_probes_in_health_hook_add_and_adopt_do_not_leak_phase1_info_logs(self):
        """Verifies non-render commands (health --from source, hook --from source, add, adopt) load source config silently."""
        import logging
        from io import StringIO
        from drift.core.constants import set_test_mode
        from drift.hooks.trigger_hook import run_primitive_trigger_hook
        from drift.primitives.add_resource import prepare_add_resources
        from drift.adopt.adopt_plan import _resolve_package_source_context
        from drift.render.render_package import render_package

        pkg = "pkg_quiet_probe"
        pkg_src = self.source_dir / pkg
        hooks_dir = pkg_src / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        probe_py = hooks_dir / "probe.py"
        probe_py.write_text("import sys\nprint('OK')\nsys.exit(0)\n", encoding="utf-8")
        target_dir = self.base_path / "quiet_probe_target"
        target_dir.mkdir(parents=True, exist_ok=True)
        sample_host_file = target_dir / "new_file.txt"
        sample_host_file.write_text("hello\n", encoding="utf-8")

        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg}"\ntarget_directory = "{target_dir.as_posix()}"\n'
            f'[hooks]\nhealth = "drift_hooks/probe.py"\n'
            f'[hooks.custom]\nping = "drift_hooks/probe.py"\n',
            encoding="utf-8",
        )
        # Pre-render once so subsequent source config compilations hit SKIP_IDENTICAL
        render_package(self.workspace_config, pkg_src)

        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                # 1. health --from source
                with self.assertLogs("drift", level="DEBUG") as cm_health:
                    res_h = run_one_package_health_probe(self.workspace_config, pkg, from_tier=PackageTier.SOURCE)
                self.assertEqual(res_h.status, PackageHealthStatus.HEALTHY)
                health_info = [r.getMessage() for r in cm_health.records if r.levelno >= logging.INFO]
                self.assertFalse(any("SKIP_IDENTICAL" in m for m in health_info))

                # 2. hook --from source
                with self.assertLogs("drift", level="DEBUG") as cm_hook:
                    res_hook = run_primitive_trigger_hook(
                        self.workspace_config,
                        pkg,
                        "ping",
                        from_tier=PackageTier.SOURCE,
                        flags=HookExecFlags(streaming=False),
                    )
                self.assertEqual(res_hook.status, "SUCCESS")
                hook_info = [r.getMessage() for r in cm_hook.records if r.levelno >= logging.INFO]
                self.assertFalse(any("SKIP_IDENTICAL" in m for m in hook_info))

                # 3. add_resource planning
                with self.assertLogs("drift", level="DEBUG") as cm_add:
                    add_plan = prepare_add_resources(
                        self.workspace_config,
                        pkg,
                        [sample_host_file],
                        dry_run=True,
                    )
                self.assertEqual(len(add_plan.actions), 1)
                add_info = [r.getMessage() for r in cm_add.records if r.levelno >= logging.INFO]
                self.assertFalse(any("SKIP_IDENTICAL" in m for m in add_info))

                # 4. adopt source-context resolution (even with dry_run=False)
                with self.assertLogs("drift", level="DEBUG") as cm_adopt:
                    _resolve_package_source_context(self.workspace_config, pkg, dry_run=False)
                adopt_info = [r.getMessage() for r in cm_adopt.records if r.levelno >= logging.INFO]
                self.assertFalse(any("SKIP_IDENTICAL" in m for m in adopt_info))
        finally:
            set_test_mode(True, enable_logging=False)


if __name__ == "__main__":
    unittest.main()
