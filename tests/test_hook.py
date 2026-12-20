import os
import sys
import shutil
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch, MagicMock

from drift.core.constants import DRIFT_INTERNAL_DIR_NAME, PACKAGE_CONFIG_FILE_NAME, PackageTier
from drift.config.workspace_config import WorkspaceConfig, WorkspaceSectionConfig
from drift.config.package_config import PackageConfig, PackageSectionConfig
from drift.config.package_hooks import PackageHooks
from drift.hooks.trigger_hook import run_primitive_trigger_hook
from drift.hooks.lifecycle_hooks import HookExecFlags
from drift.core.exceptions import ConfigError
from drift.cli import main, run_argparse_cli
from tests.test_utils import make_package_hooks


class TestPackageHook(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = (Path(self.temp_dir.name) / "drift_workspace").resolve()
        self.drift_root.mkdir(parents=True, exist_ok=True)
        self.target_dir = (Path(self.temp_dir.name) / "target_home").resolve()
        self.target_dir.mkdir(parents=True, exist_ok=True)

        self.workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            workspace=WorkspaceSectionConfig(
                default_target_directory=self.target_dir,
            ),
            packages_enable={"pkg_hook": True},
            packages_enable_default=False
        )

        # Setup source pkg
        self.src_pkg_dir = self.drift_root / "src" / "pkg_hook"
        self.src_pkg_dir.mkdir(parents=True, exist_ok=True)
        self.drift_hooks_dir = self.src_pkg_dir / "drift_hooks"
        self.drift_hooks_dir.mkdir(parents=True, exist_ok=True)

        # Config with various hooks
        (self.src_pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "pkg_hook"
        install_method = "copy"
        target_directory = "{self.target_dir.as_posix()}"

        [hooks]
        prepare_source = "drift_hooks/prepare_source.sh"
        post_render = "drift_hooks/post_render.sh"
        pre_install = "drift_hooks/pre_install.sh"
        post_install = "drift_hooks/post_install.sh"
        pre_update = "drift_hooks/pre_update.sh"
        post_update = "drift_hooks/post_update.sh"
        pre_uninstall = "drift_hooks/pre_uninstall.sh"
        post_uninstall = "drift_hooks/post_uninstall.sh"
        health = "drift_hooks/health.sh"
        """, encoding="utf-8")

        # Create all hook scripts
        (self.drift_hooks_dir / "prepare_source.sh").write_text("#!/bin/sh\necho 'PREPARE_SOURCE' > prepare_source_out.txt\n", encoding="utf-8")
        (self.drift_hooks_dir / "post_render.sh").write_text("#!/bin/sh\necho 'POST_RENDER' > post_render_out.txt\n", encoding="utf-8")
        (self.drift_hooks_dir / "pre_install.sh").write_text("#!/bin/sh\necho 'PRE_INSTALL' > pre_install_out.txt\n", encoding="utf-8")
        (self.drift_hooks_dir / "post_install.sh").write_text("#!/bin/sh\necho 'POST_INSTALL' > post_install_out.txt\n", encoding="utf-8")
        (self.drift_hooks_dir / "pre_update.sh").write_text("#!/bin/sh\necho 'PRE_UPDATE' > pre_update_out.txt\n", encoding="utf-8")
        (self.drift_hooks_dir / "post_update.sh").write_text("#!/bin/sh\necho 'POST_UPDATE' > post_update_out.txt\n", encoding="utf-8")
        (self.drift_hooks_dir / "pre_uninstall.sh").write_text("#!/bin/sh\necho 'PRE_UNINSTALL' > pre_uninstall_out.txt\n", encoding="utf-8")
        (self.drift_hooks_dir / "post_uninstall.sh").write_text("#!/bin/sh\necho 'POST_UNINSTALL' > post_uninstall_out.txt\n", encoding="utf-8")
        (self.drift_hooks_dir / "health.sh").write_text("#!/bin/sh\necho 'HEALTH' > health_out.txt\n", encoding="utf-8")

        for s in self.drift_hooks_dir.glob("*.sh"):
            s.chmod(0o755)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_invalid_hook_name_raises_config_error(self) -> None:
        """Verifies that an unconfigured hook name raises ConfigError."""
        with self.assertRaises(ConfigError) as cm:
            run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "invalid_hook", from_tier=PackageTier.SOURCE)
        self.assertIn("No 'invalid_hook' hook configured for package 'pkg_hook'", str(cm.exception))

    def test_trigger_prepare_source_hook(self) -> None:
        """Verifies that prepare_source hook is executed from render sandbox."""
        res = run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "prepare_source")
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(res.package, "pkg_hook")
        self.assertEqual(res.hook_name, "prepare_source")
        self.assertTrue((self.drift_root / "render" / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks" / "prepare_source_out.txt").is_file())

    def test_trigger_post_render_hook_missing_render_dir(self) -> None:
        """Verifies that post_render defaults to RENDER tier and raises FileNotFoundError if not rendered."""
        with self.assertRaises(FileNotFoundError) as cm:
            run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "post_render")
        self.assertIn("is not rendered in the render sandbox", str(cm.exception))
        self.assertIn("drift render pkg_hook", str(cm.exception))

        # An empty render/pkg_hook directory without .drift/drift_package.toml also raises FileNotFoundError
        empty_render_dir = self.drift_root / "render" / "pkg_hook"
        empty_render_dir.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(FileNotFoundError) as cm_empty:
            run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "post_render")
        self.assertIn("is not rendered in the render sandbox", str(cm_empty.exception))
        shutil.rmtree(empty_render_dir)

        # Explicit --from-tier source remains supported
        res_from_src = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_hook",
            "post_render",
            from_tier=PackageTier.SOURCE,
        )
        self.assertEqual(res_from_src.status, "SUCCESS")
        self.assertEqual(res_from_src.tier, PackageTier.SOURCE)

    def test_trigger_post_render_hook_success(self) -> None:
        """Verifies that post_render hook defaults to and executes from render/ directory."""
        render_pkg_dir = self.drift_root / "render" / "pkg_hook"
        render_pkg_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.src_pkg_dir, render_pkg_dir, dirs_exist_ok=True)
        (render_pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            self.src_pkg_dir / PACKAGE_CONFIG_FILE_NAME,
            render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME,
        )
        # Mirror drift_hooks into .drift/hooks/ in render
        render_hooks_dir = render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / "hooks"
        render_hooks_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.drift_hooks_dir, render_hooks_dir, dirs_exist_ok=True)

        res = run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "post_render")
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(res.tier, PackageTier.RENDER)
        self.assertTrue((render_hooks_dir / "post_render_out.txt").is_file())

    def test_trigger_install_hooks_missing_install_dir(self) -> None:
        """Verifies that install hooks raise FileNotFoundError if package is not installed."""
        for hook_name in ("pre_install", "post_install", "pre_update", "post_update", "pre_uninstall", "post_uninstall", "health"):
            with self.assertRaises(FileNotFoundError) as cm:
                run_primitive_trigger_hook(self.workspace_config, "pkg_hook", hook_name)
            self.assertIn("is not installed in the state database", str(cm.exception))

    def test_trigger_install_hooks_success(self) -> None:
        """Verifies execution of install-stage hooks and verifies appropriate working directories."""
        install_pkg_dir = self.drift_root / "install" / "pkg_hook"
        install_pkg_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.src_pkg_dir, install_pkg_dir, dirs_exist_ok=True)
        (install_pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.src_pkg_dir / PACKAGE_CONFIG_FILE_NAME, install_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME)
        install_hooks_dir = install_pkg_dir / DRIFT_INTERNAL_DIR_NAME / "hooks"
        install_hooks_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.drift_hooks_dir, install_hooks_dir, dirs_exist_ok=True)

        # pre_install: CWD is install_pkg_dir / .drift / hooks
        res = run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "pre_install")
        self.assertEqual(res.status, "SUCCESS")
        self.assertTrue((install_hooks_dir / "pre_install_out.txt").is_file())

        # post_install: CWD is install_pkg_dir / .drift / hooks
        res = run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "post_install")
        self.assertEqual(res.status, "SUCCESS")
        self.assertTrue((install_hooks_dir / "post_install_out.txt").is_file())

        # pre_update: CWD is install_pkg_dir / .drift / hooks
        res = run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "pre_update")
        self.assertEqual(res.status, "SUCCESS")
        self.assertTrue((install_hooks_dir / "pre_update_out.txt").is_file())

        # post_update: CWD is install_pkg_dir / .drift / hooks
        res = run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "post_update")
        self.assertEqual(res.status, "SUCCESS")
        self.assertTrue((install_hooks_dir / "post_update_out.txt").is_file())

        # pre_uninstall: CWD is install_pkg_dir / .drift / hooks
        res = run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "pre_uninstall")
        self.assertEqual(res.status, "SUCCESS")
        self.assertTrue((install_hooks_dir / "pre_uninstall_out.txt").is_file())

        # post_uninstall: CWD is install_pkg_dir / .drift / hooks
        res = run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "post_uninstall")
        self.assertEqual(res.status, "SUCCESS")
        self.assertTrue((install_hooks_dir / "post_uninstall_out.txt").is_file())

        # health: CWD is install_pkg_dir / .drift / hooks
        res = run_primitive_trigger_hook(self.workspace_config, "pkg_hook", "health")
        self.assertEqual(res.status, "SUCCESS")
        self.assertTrue((install_hooks_dir / "health_out.txt").is_file())

    def test_trigger_unconfigured_hook_raises_config_error(self) -> None:
        """Verifies that triggering a hook that is not configured in drift_package.toml raises ConfigError."""
        # Create empty config without hooks
        pkg_b_dir = self.drift_root / "src" / "pkg_b"
        pkg_b_dir.mkdir(parents=True, exist_ok=True)
        (pkg_b_dir / PACKAGE_CONFIG_FILE_NAME).write_text('[package]\nname = "pkg_b"\n', encoding="utf-8")

        with self.assertRaises(ConfigError) as cm:
            run_primitive_trigger_hook(self.workspace_config, "pkg_b", "prepare_source")
        self.assertIn("No 'prepare_source' hook configured", str(cm.exception))

    def test_cli_hook_command_typer_and_argparse(self) -> None:
        """Verifies CLI hook command in both Typer and Argparse backends (and assert_workspace_healthy enforcement)."""
        from drift.primitives.workspace_repair import repair_drift_workspace

        # 0. Broken / uninitialized workspace is rejected by assert_workspace_healthy before hook execution
        for runner in (main, run_argparse_cli):
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                with self.assertRaises(SystemExit) as cm_broken:
                    runner(["-C", self.drift_root.as_posix(), "hook", "pkg_hook", "prepare_source"])
                self.assertEqual(cm_broken.exception.code, 2)

        # Setup healthy git workspace config
        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "drift_workspace.toml").write_text('[workspace]\nsource_directory = "src"\n[packages.enable]\npkg_hook = true\n', encoding="utf-8")
        repair_drift_workspace(self.drift_root)

        # 1. Typer CLI
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root.as_posix(), "hook", "pkg_hook", "prepare_source"])
        self.assertIn("Successfully executed hook 'prepare_source' for package 'pkg_hook'", stdout.getvalue())

        # 2. Typer CLI with --json
        stdout_json = StringIO()
        with patch("sys.stdout", stdout_json):
            main(["-C", self.drift_root.as_posix(), "hook", "pkg_hook", "prepare_source", "--json"])
        self.assertIn('"command": "hook"', stdout_json.getvalue())
        self.assertIn('"status": "SUCCESS"', stdout_json.getvalue())

        # 3. Argparse CLI
        stdout_argparse = StringIO()
        with patch("sys.stdout", stdout_argparse):
            run_argparse_cli(["-C", self.drift_root.as_posix(), "hook", "pkg_hook", "prepare_source"])
        self.assertIn("Successfully executed hook 'prepare_source' for package 'pkg_hook'", stdout_argparse.getvalue())

        # 4. Argparse CLI with --json
        stdout_argparse_json = StringIO()
        with patch("sys.stdout", stdout_argparse_json):
            run_argparse_cli(["-C", self.drift_root.as_posix(), "hook", "pkg_hook", "prepare_source", "--json"])
        self.assertIn('"command": "hook"', stdout_argparse_json.getvalue())
        self.assertIn('"status": "SUCCESS"', stdout_argparse_json.getvalue())

    def test_execute_hook_skipped_exits_with_hook_skipped_code(self) -> None:
        """Verifies that execute_hook exits with ExitCode.HOOK_SKIPPED (7) when the hook is SKIPPED."""
        from drift.cli.actions import execute_hook
        from drift.core.constants import ExitCode, PackageTier
        from unittest.mock import patch
        from io import StringIO
        from drift.models import HookResult

        stdout_buf = StringIO()
        with (
            patch("sys.stdout", stdout_buf),
            patch("drift.cli.actions.assert_workspace_healthy"),
            patch("drift.cli.actions.load_workspace_config_default", return_value=self.workspace_config),
        ):
            # 1. Skipped hook
            with patch("drift.hooks.trigger_hook.run_primitive_trigger_hook") as mock_trigger:
                mock_trigger.return_value = HookResult.skipped(
                    package="pkg_a",
                    hook_name="prepare_source",
                    tier=PackageTier.SOURCE,
                    package_tier_dir=self.src_pkg_dir,
                )
                with self.assertRaises(SystemExit) as cm:
                    execute_hook(self.drift_root, "pkg_a", "prepare_source")
                self.assertEqual(cm.exception.code, ExitCode.HOOK_SKIPPED)

            # 2. Failed hook
            with patch("drift.hooks.trigger_hook.run_primitive_trigger_hook") as mock_trigger:
                mock_trigger.return_value = HookResult(
                    package="pkg_a",
                    hook_name="prepare_source",
                    tier=PackageTier.SOURCE,
                    package_tier_dir=self.src_pkg_dir,
                    status="FAILED",
                    error_message="Fail",
                )
                with self.assertRaises(SystemExit) as cm:
                    execute_hook(self.drift_root, "pkg_a", "prepare_source")
                self.assertEqual(cm.exception.code, ExitCode.GENERAL_ERROR)

    def test_trigger_prepare_source_hook_return_types(self) -> None:
        """Verifies that PackageHooks.trigger_prepare_source and execute_hook_spec return HookResult."""
        from drift.hooks.lifecycle_hooks import (
            execute_hook_spec,
            HookExecFlags,
        )

        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)

        # 1. Successful execution -> status == "SUCCESS", duration_ms >= 0
        res = pkg_config.hooks.trigger_prepare_source()
        self.assertEqual(res.status, "SUCCESS")
        self.assertTrue(bool(res))
        self.assertGreaterEqual(res.duration_ms, 0.0)
        self.assertIn("prepare_source", res.hook_name)

        # 2. no_hooks=True -> status == "SKIPPED", bool(res) == False
        res_no_hooks = pkg_config.hooks.trigger_prepare_source(
            flags=HookExecFlags(no_hooks=True)
        )
        self.assertEqual(res_no_hooks.status, "SKIPPED")
        self.assertFalse(bool(res_no_hooks))
        self.assertEqual(res_no_hooks.duration_ms, 0.0)

        # 3. Missing package source dir -> raises FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            run_primitive_trigger_hook(self.workspace_config, "nonexistent_pkg", "prepare_source")

        # 3c. Package with no prepare_source hook configured -> status == "SKIPPED"
        pkg_no_hook_dir = self.drift_root / "src" / "pkg_no_hook"
        pkg_no_hook_dir.mkdir(parents=True, exist_ok=True)
        (pkg_no_hook_dir / "drift_package.toml").write_text("[package]\nname = 'pkg_no_hook'\n", encoding="utf-8")
        pkg_no_hook = PackageConfig.from_source_dir(pkg_no_hook_dir, self.workspace_config)
        res_unconfigured = pkg_no_hook.hooks.trigger_prepare_source()
        self.assertEqual(res_unconfigured.status, "SKIPPED")
        self.assertFalse(bool(res_unconfigured))

        # 3d. Package with missing declared hook script -> raises FileNotFoundError
        pkg_missing_script_dir = self.drift_root / "src" / "pkg_missing_script"
        pkg_missing_script_dir.mkdir(parents=True, exist_ok=True)
        (pkg_missing_script_dir / "drift_package.toml").write_text(
            "[package]\nname = 'pkg_missing_script'\n[hooks]\nprepare_source = 'drift_hooks/non_existent.sh'\n",
            encoding="utf-8"
        )
        pkg_missing_script = PackageConfig.from_source_dir(pkg_missing_script_dir, self.workspace_config)
        with self.assertRaises(FileNotFoundError):
            pkg_missing_script.hooks.trigger_prepare_source()

        # 4. Direct execute_hook_spec -> returns HookResult with duration_ms
        exec_res = execute_hook_spec(
            pkg_config.hooks.specs["prepare_source"].with_overrides(cwd=self.src_pkg_dir),
        )
        self.assertEqual(exec_res.status, "SUCCESS")
        self.assertEqual(exec_res.exit_code, 0)
        self.assertGreaterEqual(exec_res.duration_ms, 0.0)
        self.assertTrue(bool(exec_res))

        # 5. PackageHooks.trigger_prepare_source and trigger("prepare_source")
        res_rendered = pkg_config.hooks.trigger_prepare_source()
        self.assertEqual(res_rendered.status, "SUCCESS")

        res_direct = pkg_config.hooks.trigger("prepare_source", cwd=self.src_pkg_dir)
        self.assertEqual(res_direct.status, "SUCCESS")

        # 6. PackageHooks no_hooks=True -> status == "SKIPPED"
        res_pkg_no_hooks = pkg_config.hooks.trigger_prepare_source(
            flags=HookExecFlags(no_hooks=True)
        )
        self.assertEqual(res_pkg_no_hooks.status, "SKIPPED")

        res_pkg_direct_no_hooks = pkg_config.hooks.trigger(
            "prepare_source",
            cwd=self.src_pkg_dir,
            flags=HookExecFlags(no_hooks=True)
        )
        self.assertEqual(res_pkg_direct_no_hooks.status, "SKIPPED")

    def test_render_package_ensures_hooks_executable(self) -> None:
        from drift.render.render_package import render_package, RenderOptions
        if sys.platform == "win32":
            return

        post_render_file = self.drift_hooks_dir / "post_render.sh"
        post_render_file.write_text("#!/bin/bash\necho post_render\n", encoding="utf-8")
        post_render_file.chmod(0o644)  # Explicitly non-executable

        render_package(
            self.workspace_config, self.src_pkg_dir, options=RenderOptions(flags=HookExecFlags(streaming=False))
        )

        # Verify src copy became 0755 (default ensure_hooks_executable_in_src = True)
        self.assertTrue(bool(post_render_file.stat().st_mode & 0o111))

        # Verify render copy is 0755
        render_hook_file = self.workspace_config.render_path / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks" / "post_render.sh"
        self.assertTrue(render_hook_file.exists())
        self.assertTrue(bool(render_hook_file.stat().st_mode & 0o111))

    def test_render_package_ensures_hooks_executable_opt_out(self) -> None:
        """Verifies ensure_hooks_executable_in_src=False preserves 0644 on src/ hooks while rendering 0755."""
        from drift.render.render_package import render_package, RenderOptions
        if sys.platform == "win32":
            return

        from dataclasses import replace
        self.workspace_config.settings = replace(
            self.workspace_config.settings,
            ensure_hooks_executable_in_src=False,
        )

        post_render_file = self.drift_hooks_dir / "post_render.sh"
        post_render_file.write_text("#!/bin/bash\necho post_render\n", encoding="utf-8")
        post_render_file.chmod(0o644)

        render_package(
            self.workspace_config, self.src_pkg_dir, options=RenderOptions(flags=HookExecFlags(streaming=False))
        )

        # Verify src copy remained 0644
        self.assertFalse(bool(post_render_file.stat().st_mode & 0o111))

        # Verify render copy is still 0755
        render_hook_file = self.workspace_config.render_path / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks" / "post_render.sh"
        self.assertTrue(render_hook_file.exists())
        self.assertTrue(bool(render_hook_file.stat().st_mode & 0o111))

    def test_build_hook_execution_command_fallback_and_no_disk_mutation(self) -> None:
        from drift.hooks.lifecycle_hooks import resolve_execution_command, execute_hook_spec
        from drift.config.package_config import PackageConfig
        from drift.config.package_hooks import HookCommand, HookSpec, PackageContext
        from drift.core.constants import PackageTier
        if sys.platform == "win32":
            return

        test_script = self.drift_root / "test_non_exec.sh"
        test_script.write_text("#!/bin/bash\necho non_exec\n", encoding="utf-8")
        test_script.chmod(0o644)

        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)
        ctx = pkg_config.hooks.ctx
        assert ctx is not None
        hook_cmd = HookCommand.from_tokens(
            raw_cmd=test_script.as_posix(),
            tokens=(test_script.as_posix(),),
            hook_name="test",
            tier=PackageTier.SOURCE,
            ctx=ctx,
        )

        # 1. resolve_execution_command returns (executable_path, exec_cmd) with interpreter wrapper
        executable_path, exec_cmd = resolve_execution_command(hook_cmd, hook_name="test")
        self.assertEqual(executable_path, test_script.resolve())
        self.assertEqual(exec_cmd, ["/bin/bash", test_script.resolve().as_posix()])

        # 2. execute_hook_spec executes without mutating test_script mode on disk
        spec = HookSpec(
            hook_name="test",
            commands=(hook_cmd.with_overrides(cwd=self.drift_root),),
            tier=PackageTier.SOURCE,
            timeout=60.0,
            is_fatal=False,
            preflight_check=True,
            ctx=ctx,
        )
        res = execute_hook_spec(
            spec,
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(len(res.steps), 1)
        self.assertEqual(res.steps[0].executable_path, test_script.resolve())
        self.assertEqual(res.steps[0].command, ("/bin/bash", test_script.resolve().as_posix()))
        step_dict = res.steps[0].to_dict()
        self.assertEqual(step_dict["executable_path"], test_script.resolve().as_posix())
        self.assertEqual(step_dict["command"], ["/bin/bash", test_script.resolve().as_posix()])
        self.assertNotIn("error", step_dict)
        self.assertIsNone(step_dict["error_message"])
        self.assertIsNone(step_dict["error_type"])
        from drift.models.workspace_models import CommandStepResult
        err_step = CommandStepResult(
            executable_path=test_script.resolve(),
            command=("/bin/bash", test_script.resolve().as_posix()),
            cwd=test_script.parent.resolve(),
            exit_code=1,
            error=RuntimeError("boom"),
        )
        err_step_dict = err_step.to_dict()
        self.assertNotIn("error", err_step_dict)
        self.assertEqual(err_step_dict["error_message"], "boom")
        self.assertEqual(err_step_dict["error_type"], "RuntimeError")
        bare_err_step = CommandStepResult(
            executable_path=test_script.resolve(),
            command=("/bin/bash", test_script.resolve().as_posix()),
            cwd=test_script.parent.resolve(),
            exit_code=1,
            error=RuntimeError(),
        ).to_dict()
        self.assertEqual(bare_err_step["error_message"], "RuntimeError")
        self.assertEqual(bare_err_step["error_type"], "RuntimeError")
        res_dict = res.to_dict()
        self.assertEqual(res_dict["package_tier_dir"], spec.pkg_tier_dir.as_posix())
        # Ensure disk mode remained 0644 (not mutated during execution)
        self.assertFalse(bool(test_script.stat().st_mode & 0o111))


    def test_render_package_ensures_templated_hooks_and_executable_templates_are_executable(self) -> None:
        from drift.render.render_package import render_package
        from drift.config.render_engine_config import RenderEngineConfig
        if sys.platform == "win32":
            return

        input_file = self.drift_root / "config" / "env.sh"
        input_file.parent.mkdir(parents=True, exist_ok=True)
        input_file.write_text("export FOO=bar\n", encoding="utf-8")

        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry

        self.workspace_config.render_engine_configs = RenderEngineRegistry([
            RenderEngineConfig(
                name="envsubst",
                suffix="envst",
                input_file=input_file,
                render_command=("bash", "-c", "source %i && envsubst < %s"),
            )
        ])

        # 1. Templated hook file (post_install configured as drift_hooks/post_install.sh, source is drift_hooks/post_install.envst.sh)
        (self.drift_hooks_dir / "post_install.sh").unlink(missing_ok=True)
        tmpl_hook = self.drift_hooks_dir / "post_install.envst.sh"
        tmpl_hook.write_text("#!/bin/bash\necho ${DRIFT_SAMPLE_ENV_EDITOR}\n", encoding="utf-8")
        tmpl_hook.chmod(0o644)

        # 2. General executable template (not in hooks, but had chmod +x in src)
        tmpl_tool = self.src_pkg_dir / "tool.envst.sh"
        tmpl_tool.write_text("#!/bin/bash\necho tool\n", encoding="utf-8")
        tmpl_tool.chmod(0o755)

        render_package(self.workspace_config, self.src_pkg_dir)

        # Output rendered hook file in render/.drift/hooks/ got chmod 0755
        rendered_hook = self.workspace_config.render_path / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks" / "post_install.sh"
        self.assertTrue(rendered_hook.exists())
        self.assertTrue(bool(rendered_hook.stat().st_mode & 0o111))

        # Source template file also got chmod 0755 (default ensure_hooks_executable_in_src = True)
        self.assertTrue(bool(tmpl_hook.stat().st_mode & 0o111))

        # Output rendered tool file in render/ preserved chmod 0755 from source template
        rendered_tool = self.workspace_config.render_path / "pkg_hook" / "tool.sh"
        self.assertTrue(rendered_tool.exists())
        self.assertTrue(bool(rendered_tool.stat().st_mode & 0o111))

    def test_trigger_prepare_source_hook_with_rendering(self) -> None:
        """Verifies that prepare_source hook specified as a template file is rendered to render/ before execution."""
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry

        self.workspace_config.render_engine_configs = RenderEngineRegistry([
            RenderEngineConfig(
                name="envst",
                suffix="envst",
                render_command=("internal",),
            )
        ])

        # Create package with templated prepare_source hook
        pkg_b_dir = self.drift_root / "src" / "pkg_templated_prepare_source"
        pkg_b_dir.mkdir(parents=True)
        drift_hooks_b = pkg_b_dir / "drift_hooks"
        drift_hooks_b.mkdir(parents=True)

        prepare_source_tmpl = drift_hooks_b / "gen.sh.envst"
        prepare_source_tmpl.write_text("""#!/bin/sh
echo "VALUE=$DYNAMIC_VAL"
""", encoding="utf-8")
        prepare_source_tmpl.chmod(0o755)

        (pkg_b_dir / "drift_package.toml").write_text("""
        [package]
        install_method = "symlink"

        [env.override]
        DYNAMIC_VAL = "rendered_at_runtime"

        [hooks]
        prepare_source = "drift_hooks/gen.sh"
        """, encoding="utf-8")

        # Trigger prepare_source hook
        res = run_primitive_trigger_hook(
            workspace_config=self.workspace_config,
            package_name="pkg_templated_prepare_source",
            hook_name="prepare_source",
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res.status, "SUCCESS")

        # Verify gen.sh was rendered into render/pkg_templated_prepare_source/.drift/hooks/gen.sh
        rendered_script = self.workspace_config.render_path / "pkg_templated_prepare_source" / DRIFT_INTERNAL_DIR_NAME / "hooks" / "gen.sh"
        self.assertTrue(rendered_script.exists())
        self.assertIn('VALUE=rendered_at_runtime', rendered_script.read_text(encoding="utf-8"))

    def test_trigger_hook_with_from_stage(self) -> None:
        """Verifies choosing from 'source' vs 'install' tier explicitly."""
        from drift.core.constants import PackageTier

        # 1. from_tier=SOURCE triggers directly from src even without install/ directory for prepare_source
        res_source = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_hook",
            "prepare_source",
            from_tier=PackageTier.SOURCE
        )
        self.assertEqual(res_source.status, "SUCCESS")
        self.assertTrue((self.drift_root / "render" / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks" / "prepare_source_out.txt").is_file())

        # 2. from_tier=INSTALL raises FileNotFoundError when install directory does not exist
        with self.assertRaises(FileNotFoundError):
            run_primitive_trigger_hook(
                self.workspace_config,
                "pkg_hook",
                "pre_install",
                from_tier=PackageTier.INSTALL
            )

        # 3. Create install dir and run from_tier=INSTALL
        install_pkg_dir = self.drift_root / "install" / "pkg_hook"
        install_pkg_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.src_pkg_dir, install_pkg_dir, dirs_exist_ok=True)
        (install_pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.src_pkg_dir / PACKAGE_CONFIG_FILE_NAME, install_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME)
        install_hooks_dir = install_pkg_dir / DRIFT_INTERNAL_DIR_NAME / "hooks"
        install_hooks_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.drift_hooks_dir, install_hooks_dir, dirs_exist_ok=True)

        res_install = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_hook",
            "pre_install",
            from_tier=PackageTier.INSTALL
        )
        self.assertEqual(res_install.status, "SUCCESS")
        self.assertTrue((install_hooks_dir / "pre_install_out.txt").is_file())

    def test_cli_hook_with_from_stage_flag(self) -> None:
        """Verifies drift hook CLI with --from source and --from install."""
        from drift.primitives.workspace_repair import repair_drift_workspace

        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "drift_workspace.toml").write_text('[workspace]\nsource_directory = "src"\n[packages.enable]\npkg_hook = true\n', encoding="utf-8")
        repair_drift_workspace(self.drift_root)

        # 1. CLI with --from source for prepare_source hook
        stdout = StringIO()
        with patch("sys.stdout", stdout):
            run_argparse_cli(["-C", self.drift_root.as_posix(), "hook", "pkg_hook", "prepare_source", "--from", "source"])
        self.assertIn("Successfully executed hook 'prepare_source' for package 'pkg_hook'", stdout.getvalue())

    def test_hook_execution_streaming(self) -> None:
        """Verifies hook streaming executes successfully and returns empty string for stdout/stderr."""
        from drift.hooks.lifecycle_hooks import HookExecFlags
        (self.drift_hooks_dir / "prepare_source.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        res = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_hook",
            "prepare_source",
            flags=HookExecFlags(streaming=True)
        )
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(res.stdout, "")
        self.assertEqual(res.stderr, "")

    def test_package_hooks_streaming_forwarding(self) -> None:
        """Verifies that PackageHooks trigger methods accept and forward the streaming parameter and flags."""
        from drift.config.package_config import PackageConfig
        from drift.config.package_hooks import PackageHooks
        from drift.core.constants import PackageTier
        from drift.hooks.lifecycle_hooks import HookExecFlags
        hooks = make_package_hooks(
            {
                "probe": "drift_hooks/probe.sh",
                "prepare_source": "drift_hooks/prepare_source.sh",
                "post_render": "drift_hooks/post_render.sh",
                "pre_install": "drift_hooks/pre_install.sh",
                "post_install": "drift_hooks/post_install.sh",
                "pre_update": "drift_hooks/pre_update.sh",
                "post_update": "drift_hooks/post_update.sh",
                "pre_uninstall": "drift_hooks/pre_uninstall.sh",
                "post_uninstall": "drift_hooks/post_uninstall.sh",
                "health": "drift_hooks/health.sh",
            },
            package_name="pkg_hook",
            tier=PackageTier.INSTALL,
            workspace_config=self.workspace_config,
        )
        pkg_config = PackageConfig(PackageSectionConfig(name="pkg_hook"), ctx=hooks.ctx, hooks=hooks, tier=PackageTier.INSTALL)

        with patch("drift.hooks.lifecycle_hooks.execute_hook_spec") as mock_exec:
            mock_exec.return_value = MagicMock()
            hooks.trigger("pre_install", cwd=self.drift_root, flags=HookExecFlags(streaming=False))
            called_spec = mock_exec.call_args[0][0]
            self.assertEqual(called_spec.hook_name, "pre_install")
            self.assertEqual(called_spec.commands[0].cwd, self.drift_root)
            self.assertEqual(mock_exec.call_args[1]["flags"], HookExecFlags(streaming=False))

        with patch("drift.hooks.lifecycle_hooks.execute_source_hook_spec") as mock_probe:
            mock_probe.return_value = MagicMock()
            hooks.trigger_probe(render_cache=self.workspace_config.render_cache, flags=HookExecFlags(streaming=False))
            self.assertEqual(mock_probe.call_args[1]["render_cache"], self.workspace_config.render_cache)
            self.assertEqual(mock_probe.call_args[1]["hooks"], hooks)
            self.assertEqual(mock_probe.call_args[1]["flags"], HookExecFlags(streaming=False, raise_on_error=False))

    def test_hook_non_interactive_envs_injected(self) -> None:
        """Verifies hook execution injects anti-pager and non-interactive envs, then cleans up."""
        (self.drift_hooks_dir / "prepare_source.sh").write_text(
            "#!/bin/sh\n"
            "echo \"PAGER=$PAGER\"\n"
            "echo \"GIT_PAGER=$GIT_PAGER\"\n"
            "echo \"CI=$CI\"\n"
            "echo \"drift_hook=$drift_hook\"\n"
            "echo \"drift_non_interactive=$drift_non_interactive\"\n",
            encoding="utf-8"
        )
        res = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_hook",
            "prepare_source",
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res.status, "SUCCESS")
        stdout = res.stdout or ""
        self.assertIn("PAGER=cat", stdout)
        self.assertIn("GIT_PAGER=cat", stdout)
        self.assertIn("CI=true", stdout)
        self.assertIn("drift_hook=1", stdout)
        self.assertIn("drift_non_interactive=1", stdout)

        # Ensure parent environment is not contaminated
        self.assertNotIn("drift_hook", os.environ)
        self.assertNotIn("drift_non_interactive", os.environ)

    def test_hook_exec_flags_dataclass_and_resolve(self) -> None:
        """Verifies HookExecFlags dataclass creation, defaults, and resolve classmethod."""
        from drift.hooks.lifecycle_hooks import HookExecFlags

        # 1. Defaults
        flags = HookExecFlags()
        self.assertFalse(flags.no_hooks)
        self.assertTrue(flags.streaming)
        self.assertTrue(flags.inject_non_interactive_envs)
        self.assertTrue(flags.raise_on_error)
        self.assertTrue(flags.load_envs)

        # 2. Resolve without flags
        resolved_default = HookExecFlags.resolve()
        self.assertEqual(
            resolved_default,
            HookExecFlags(
                no_hooks=False,
                streaming=True,
                inject_non_interactive_envs=True,
                raise_on_error=True,
                load_envs=True
            )
        )

        # 3. Resolve with flags instance
        base_flags = HookExecFlags(
            no_hooks=True,
            streaming=False,
            inject_non_interactive_envs=False,
            raise_on_error=False,
            load_envs=False
        )
        resolved_from_instance = HookExecFlags.resolve(flags=base_flags)
        self.assertEqual(resolved_from_instance, base_flags)

    def test_hook_load_envs_flag(self) -> None:
        """Verifies load_envs flag in HookExecFlags controls explicit subprocess package env injection."""
        from drift.hooks.lifecycle_hooks import (
            HookExecFlags,
        )

        # Package with custom env override
        pkg_env_dir = self.drift_root / "src" / "pkg_env_test"
        pkg_env_dir.mkdir(parents=True, exist_ok=True)
        drift_hooks_dir = pkg_env_dir / "drift_hooks"
        drift_hooks_dir.mkdir(parents=True, exist_ok=True)

        (pkg_env_dir / "drift_package.toml").write_text("""
        [package]
        name = "pkg_env_test"

        [env.override]
        CUSTOM_PKG_VAR = "loaded_by_drift"

        [hooks]
        prepare_source = "drift_hooks/check_env.sh"
        """, encoding="utf-8")

        (drift_hooks_dir / "check_env.sh").write_text("""#!/bin/sh
echo "CUSTOM_PKG_VAR=$CUSTOM_PKG_VAR"
""", encoding="utf-8")
        (drift_hooks_dir / "check_env.sh").chmod(0o755)

        # 1. load_envs=True (default) -> CUSTOM_PKG_VAR is loaded
        res_loaded = run_primitive_trigger_hook(
            workspace_config=self.workspace_config,
            package_name="pkg_env_test",
            hook_name="prepare_source",
            flags=HookExecFlags(load_envs=True, streaming=False)
        )
        self.assertEqual(res_loaded.status, "SUCCESS")
        self.assertIn("CUSTOM_PKG_VAR=loaded_by_drift", res_loaded.stdout or "")

        # 2. load_envs=False -> CUSTOM_PKG_VAR is not loaded
        res_unloaded = run_primitive_trigger_hook(
            workspace_config=self.workspace_config,
            package_name="pkg_env_test",
            hook_name="prepare_source",
            flags=HookExecFlags(load_envs=False, streaming=False)
        )
        self.assertEqual(res_unloaded.status, "SUCCESS")
        self.assertNotIn("CUSTOM_PKG_VAR=loaded_by_drift", res_unloaded.stdout or "")

    def test_hook_non_interactive_envs_flag_disabled(self) -> None:
        """Verifies that setting inject_non_interactive_envs=False suppresses external non-interactive envs while preserving common Drift hook envs."""
        from drift.hooks.lifecycle_hooks import HookExecFlags, execute_hook_spec
        from drift.config.package_config import PackageConfig

        (self.drift_hooks_dir / "prepare_source.sh").write_text(
            "#!/bin/sh\n"
            "echo \"PAGER=$PAGER\"\n"
            "echo \"drift_hook=$drift_hook\"\n"
            "echo \"drift_non_interactive=$drift_non_interactive\"\n",
            encoding="utf-8"
        )
        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)
        spec = pkg_config.hooks.specs["prepare_source"]

        with patch.dict(os.environ, {"PAGER": "custom_more_pager"}, clear=False):
            # 1. inject_non_interactive_envs=True (default) -> PAGER overwritten to cat, drift_hook=1 and drift_non_interactive=1 injected
            res_default = execute_hook_spec(
                spec,
                flags=HookExecFlags(inject_non_interactive_envs=True, streaming=False)
            )
            self.assertIn("PAGER=cat", res_default.stdout or "")
            self.assertIn("drift_hook=1", res_default.stdout or "")
            self.assertIn("drift_non_interactive=1", res_default.stdout or "")

            # 2. inject_non_interactive_envs=False -> PAGER preserved as custom_more_pager, drift_hook=1 and drift_non_interactive=1 still injected
            res_disabled = execute_hook_spec(
                spec,
                flags=HookExecFlags(inject_non_interactive_envs=False, streaming=False)
            )
            self.assertIn("PAGER=custom_more_pager", res_disabled.stdout or "")
            self.assertIn("drift_hook=1", res_disabled.stdout or "")
            self.assertIn("drift_non_interactive=1", res_disabled.stdout or "")

    def test_hook_exec_flags_resolve_with_settings(self) -> None:
        """Verifies that HookExecFlags.resolve correctly merges partial flags, SettingsConfig defaults, call-site defaults, and overrides."""
        from drift.hooks.lifecycle_hooks import HookExecFlags
        from drift.config.workspace_config import SettingsConfig, WorkspaceConfig

        # 1. No flags, no settings -> defaults to True
        f1 = HookExecFlags.resolve()
        self.assertTrue(f1.inject_non_interactive_envs)

        # 2. No flags, settings with hook_inject_non_interactive_envs=False -> False
        s_disabled = SettingsConfig(
            hook_inject_non_interactive_envs=False,
            hook_output_encoding="gbk",
        )
        f2 = HookExecFlags.resolve(settings=s_disabled)
        self.assertFalse(f2.inject_non_interactive_envs)
        self.assertEqual(f2.output_encoding, "gbk")

        # 3. Partial flags (only streaming=False passed) inherit unset fields from settings
        f_partial = HookExecFlags(streaming=False)
        self.assertEqual(f_partial._explicit_fields, frozenset({"streaming"}))
        f_partial_resolved = HookExecFlags.resolve(
            flags=f_partial,
            settings=s_disabled,
            fallback=HookExecFlags(streaming=True),
            override=HookExecFlags(raise_on_error=False),
        )
        self.assertFalse(f_partial_resolved.streaming)
        self.assertFalse(f_partial_resolved.inject_non_interactive_envs)
        self.assertEqual(f_partial_resolved.output_encoding, "gbk")
        self.assertFalse(f_partial_resolved.raise_on_error)

        # 4. Fallback layer applies when not explicitly set on flags
        f_defaults = HookExecFlags.resolve(
            flags=HookExecFlags(),
            fallback=HookExecFlags(streaming=False, no_hooks=True),
        )
        self.assertFalse(f_defaults.streaming)
        self.assertTrue(f_defaults.no_hooks)

        # 5. Explicit flags override settings and fallback, while override layer wins
        f_explicit = HookExecFlags(
            inject_non_interactive_envs=True,
            output_encoding="ascii",
            streaming=True,
            no_hooks=False,
            raise_on_error=True,
        )
        f3 = HookExecFlags.resolve(
            flags=f_explicit,
            settings=s_disabled,
            fallback=HookExecFlags(streaming=False, no_hooks=True),
            override=HookExecFlags(raise_on_error=False),
        )
        self.assertTrue(f3.inject_non_interactive_envs)
        self.assertEqual(f3.output_encoding, "ascii")
        self.assertTrue(f3.streaming)
        self.assertFalse(f3.no_hooks)
        self.assertFalse(f3.raise_on_error)

        # 6. WorkspaceConfig integration via run_primitive_trigger_hook with partial HookExecFlags(streaming=False)
        ws_config = WorkspaceConfig(
            drift_root=self.drift_root,
            settings=SettingsConfig(hook_inject_non_interactive_envs=False)
        )
        (self.drift_hooks_dir / "prepare_source.sh").write_text(
            "#!/bin/sh\n"
            "echo \"PAGER=$PAGER\"\n"
            "echo \"drift_hook=$drift_hook\"\n",
            encoding="utf-8"
        )
        with patch.dict(os.environ, {"PAGER": "custom_more_pager"}, clear=False):
            res = run_primitive_trigger_hook(
                workspace_config=ws_config,
                package_name="pkg_hook",
                hook_name="prepare_source",
                flags=HookExecFlags(streaming=False),
            )
            self.assertIn("PAGER=custom_more_pager", res.stdout or "")
            self.assertIn("drift_hook=1", res.stdout or "")

    def test_package_hooks_methods_signatures_and_cwd(self) -> None:
        """Verifies lifecycle hook trigger methods default to hook_path.parent as CWD (or cwd_override)."""
        from drift.core.constants import PackageTier

        install_dir = self.drift_root / "install" / "pkg_hook"
        install_dir.mkdir(parents=True, exist_ok=True)
        hooks_dir = install_dir / DRIFT_INTERNAL_DIR_NAME / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hooks = make_package_hooks(
            {
                "pre_install": "drift_hooks/pre_install.sh",
                "pre_update": "drift_hooks/pre_update.sh",
                "post_install": "drift_hooks/post_install.sh",
                "post_update": "drift_hooks/post_update.sh",
                "pre_uninstall": "drift_hooks/pre_uninstall.sh",
                "post_uninstall": "drift_hooks/post_uninstall.sh",
                "health": "drift_hooks/health.sh",
            },
            package_name="pkg_hook",
            tier=PackageTier.INSTALL,
            workspace_config=self.workspace_config,
        )
        pkg_config = PackageConfig(PackageSectionConfig(name="pkg_hook"), ctx=hooks.ctx, hooks=hooks, tier=PackageTier.INSTALL)

        with patch("drift.hooks.lifecycle_hooks.execute_hook_spec") as mock_exec:
            mock_exec.return_value = MagicMock()

            # 1. trigger_pre_install without explicit cwd defaults to pre_install.parent
            hooks.trigger_pre_install()
            called_spec = mock_exec.call_args[0][0]
            self.assertEqual(called_spec.hook_name, "pre_install")
            self.assertEqual(called_spec.commands[0].cwd, hooks_dir)

            # 2. trigger_pre_update with explicit cwd
            hooks.trigger_pre_update(cwd=install_dir)
            called_spec = mock_exec.call_args[0][0]
            self.assertEqual(called_spec.hook_name, "pre_update")
            self.assertEqual(called_spec.commands[0].cwd, install_dir)

            # 3. trigger_post_uninstall with explicit cwd
            hooks.trigger_post_uninstall(cwd=install_dir)
            called_spec = mock_exec.call_args[0][0]
            self.assertEqual(called_spec.hook_name, "post_uninstall")
            self.assertEqual(called_spec.commands[0].cwd, install_dir)

            # 4. Internal scripts default to script directory (parent of executed hook path)
            hooks.trigger_post_install()
            called_spec = mock_exec.call_args[0][0]
            self.assertEqual(called_spec.hook_name, "post_install")
            self.assertEqual(called_spec.commands[0].cwd, hooks_dir)

            hooks.trigger_post_update()
            called_spec = mock_exec.call_args[0][0]
            self.assertEqual(called_spec.hook_name, "post_update")
            self.assertEqual(called_spec.commands[0].cwd, hooks_dir)

            hooks.trigger_pre_uninstall()
            called_spec = mock_exec.call_args[0][0]
            self.assertEqual(called_spec.hook_name, "pre_uninstall")
            self.assertEqual(called_spec.commands[0].cwd, hooks_dir)

            hooks.trigger("health")
            called_spec = mock_exec.call_args[0][0]
            self.assertEqual(called_spec.hook_name, "health")
            self.assertEqual(called_spec.commands[0].cwd, hooks_dir)

            # 5. Explicit cwd overrides default script-parent directory
            target_dir = self.drift_root / "target"
            hooks.trigger_post_install(cwd=target_dir)
            called_spec = mock_exec.call_args[0][0]
            self.assertEqual(called_spec.hook_name, "post_install")
            self.assertEqual(called_spec.commands[0].cwd, target_dir)

    def test_hook_raise_on_error_flag(self) -> None:
        """Verifies raise_on_error in HookExecFlags controls exception raising vs returning FAILED HookResult."""
        from drift.hooks.lifecycle_hooks import (
            HookExecFlags,
            execute_hook_spec,
        )
        from drift.config.package_config import PackageConfig

        failing_script = self.drift_hooks_dir / "fail.sh"
        failing_script.write_text("#!/bin/sh\necho 'error details' >&2\nexit 42\n", encoding="utf-8")
        failing_script.chmod(0o755)

        (self.src_pkg_dir / "drift_package.toml").write_text(
            '[package]\nname = "pkg_hook"\n[hooks]\nprobe = "drift_hooks/fail.sh"\n',
            encoding="utf-8"
        )
        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)
        fail_spec = pkg_config.hooks.specs["probe"].with_overrides(cwd=self.src_pkg_dir)

        # 1. Default (raise_on_error=True) raises RuntimeError (HookExecutionError)
        with self.assertRaises(RuntimeError) as ctx:
            execute_hook_spec(
                fail_spec,
                flags=HookExecFlags(streaming=False),
            )
        self.assertIn("failed with exit code 42", str(ctx.exception))

        # 2. raise_on_error=False returns HookResult(status='FAILED')
        res_no_raise = execute_hook_spec(
            fail_spec,
            flags=HookExecFlags(raise_on_error=False, streaming=False),
        )
        self.assertEqual(res_no_raise.status, "FAILED")
        self.assertEqual(res_no_raise.exit_code, 42)
        self.assertIn("error details", res_no_raise.stderr or "")

        # 3. trigger_probe defaults to raise_on_error=False
        probe_res = pkg_config.hooks.trigger_probe(
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(probe_res.status, "FAILED")
        self.assertEqual(probe_res.exit_code, 42)

    def test_package_hooks_failure_is_fatal_parsing_and_validation(self) -> None:
        """Verifies parsing and validation for failure_is_fatal in PackageHooks."""
        from drift.config.package_hooks import PackageHooks
        from drift.core.exceptions import ConfigError

        hook_defs = {
            "pre_install": "drift_hooks/pre_install.sh",
            "post_install": "drift_hooks/post_install.sh",
            "post_update": "drift_hooks/post_update.sh",
            "probe": "drift_hooks/probe.sh",
            "post_render": "drift_hooks/post_render.sh",
            "health": "drift_hooks/health.sh",
        }

        # 1. Default is True for installation hooks, False for non-installation hooks
        h_default = make_package_hooks(hook_defs, package_name="pkg_hook", workspace_config=self.workspace_config)
        self.assertTrue(h_default.post_update.is_fatal)
        self.assertTrue(h_default.pre_install.is_fatal)
        self.assertFalse(h_default.probe.is_fatal)
        self.assertFalse(h_default.post_render.is_fatal)
        self.assertFalse(h_default.health.is_fatal)

        # 2. Boolean False
        h_false = make_package_hooks(
            {**hook_defs, "failure_is_fatal": False},
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        self.assertFalse(h_false.post_update.is_fatal)
        self.assertFalse(h_false.pre_install.is_fatal)

        # 3. Per-hook sub-table override on installation hooks over top-level default
        h_subtable = make_package_hooks(
            {
                **hook_defs,
                "failure_is_fatal": False,
                "pre_install": {"command": "drift_hooks/pre_install.sh", "failure_is_fatal": True},
                "post_install": {"command": "drift_hooks/post_install.sh", "failure_is_fatal": "yes"},
            },
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        self.assertTrue(h_subtable.pre_install.is_fatal)
        self.assertTrue(h_subtable.post_install.is_fatal)
        self.assertFalse(h_subtable.post_update.is_fatal)

        # 4. Legacy list of hook names is rejected with ConfigError
        with self.assertRaises(ConfigError):
            make_package_hooks(
                {"failure_is_fatal": ["pre_install", "post_install"]},
                package_name="pkg_hook",
                workspace_config=self.workspace_config,
            )

        # 5. Non-installation lifecycle hooks and custom hooks forbid failure_is_fatal in sub-tables
        for non_install_hook in ("probe", "prepare_source", "post_render", "pre_uninstall", "post_uninstall", "health"):
            with self.assertRaises(ConfigError) as cm_non_inst:
                make_package_hooks(
                    {
                        non_install_hook: {
                            "command": "drift_hooks/noop.sh",
                            "failure_is_fatal": True,
                        },
                    },
                    package_name="pkg_hook",
                    workspace_config=self.workspace_config,
                )
            self.assertIn("failure_is_fatal", str(cm_non_inst.exception))

        with self.assertRaises(ConfigError) as cm_custom_fatal:
            make_package_hooks(
                {
                    "custom": {
                        "my_task": {
                            "command": "drift_hooks/noop.sh",
                            "failure_is_fatal": False,
                        }
                    }
                },
                package_name="pkg_hook",
                workspace_config=self.workspace_config,
            )
        self.assertIn("failure_is_fatal", str(cm_custom_fatal.exception))

        # 6. Invalid type raises ConfigError
        with self.assertRaises(ConfigError):
            make_package_hooks({"failure_is_fatal": 123}, package_name="pkg_hook", workspace_config=self.workspace_config)

        # 7. Obsolete key rollback_on_failure is rejected
        with self.assertRaises(ConfigError):
            make_package_hooks({"rollback_on_failure": False}, package_name="pkg_hook", workspace_config=self.workspace_config)

    def test_execute_hook_script_raises_hook_execution_error_with_is_fatal_flag(self) -> None:
        """Verifies execute_hook_spec raises HookExecutionError with is_fatal matching config."""
        from drift.hooks.lifecycle_hooks import HookExecFlags, execute_hook_spec
        from drift.config.package_config import PackageConfig
        from drift.config.package_hooks import PackageHooks
        from drift.core.exceptions import HookExecutionError

        failing_script = self.drift_hooks_dir / "fail.sh"
        failing_script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        failing_script.chmod(0o755)

        # 1. Package with failure_is_fatal = False
        pkg_no_rb = PackageConfig.from_dict(
            {
                "package": {"name": "pkg_hook"},
                "hooks": {"post_update": failing_script.as_posix(), "failure_is_fatal": False},
            },
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        with self.assertRaises(HookExecutionError) as ctx:
            execute_hook_spec(
                pkg_no_rb.hooks.specs["post_update"].with_overrides(cwd=self.src_pkg_dir),
                flags=HookExecFlags(streaming=False),
            )
        self.assertFalse(ctx.exception.is_fatal)
        self.assertEqual(ctx.exception.hook_name, "post_update")
        self.assertEqual(ctx.exception.package, "pkg_hook")

        # 2. Package with failure_is_fatal = True (default)
        pkg_rb = PackageConfig.from_dict(
            {
                "package": {"name": "pkg_hook"},
                "hooks": {"post_update": failing_script.as_posix(), "failure_is_fatal": True},
            },
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        with self.assertRaises(HookExecutionError) as ctx:
            execute_hook_spec(
                pkg_rb.hooks.specs["post_update"].with_overrides(cwd=self.src_pkg_dir),
                flags=HookExecFlags(streaming=False),
            )
        self.assertTrue(ctx.exception.is_fatal)

    def test_package_hooks_from_dict_requires_context(self) -> None:
        """Verifies PackageHooks.from_dict requires ctx and PackageConfig.from_dict requires workspace_config."""
        from drift.config.package_config import PackageConfig
        from drift.config.package_hooks import PackageHooks
        from drift.core.exceptions import ConfigError

        # 1. Empty hooks dict with workspace_config
        hooks_empty = make_package_hooks({}, workspace_config=self.workspace_config)
        self.assertIsNone(hooks_empty.pre_install)
        self.assertEqual(hooks_empty.specs, {})

        # 2. Hook with options (timeout, failure_is_fatal)
        hooks_opts = make_package_hooks(
            {"pre_install": "drift_hooks/pre_install.sh", "timeout": 45, "failure_is_fatal": False},
            workspace_config=self.workspace_config,
        )
        assert hooks_opts.pre_install is not None
        self.assertEqual(hooks_opts.pre_install.timeout, 45)
        self.assertFalse(hooks_opts.pre_install.is_fatal)

        # 3. Absolute hook path
        abs_path = (Path("/opt/scripts/pre_install.sh")).resolve()
        hooks_abs = make_package_hooks({"pre_install": abs_path.as_posix()}, package_name="pkg_hook", workspace_config=self.workspace_config)
        self.assertEqual(hooks_abs.pre_install.commands[0].script_path, abs_path)

        # 4. PackageHooks.from_dict requires an explicit PackageContext (no workspace_config fallback)
        with self.assertRaises(TypeError):
            PackageHooks.from_dict({"pre_install": "drift_hooks/pre_install.sh"})  # type: ignore[call-arg]
        with self.assertRaises(TypeError):
            PackageHooks.from_dict(  # type: ignore[call-arg]
                {"pre_install": "drift_hooks/pre_install.sh"},
                workspace_config=self.workspace_config,
                package_name="test_pkg",
            )

        # 5. PackageConfig requires workspace_config
        with self.assertRaises(ConfigError) as ctx:
            PackageConfig.from_dict({"package": {"name": "test_pkg"}}, package_name="test_pkg", workspace_config=None)  # type: ignore
        self.assertIn("workspace_config must be provided", str(ctx.exception))

        # 6. PackageConfig with workspace_config resolves relative hooks
        pkg_cfg = PackageConfig.from_dict(
            {
                "package": {"name": "test_pkg"},
                "hooks": {"pre_install": "drift_hooks/pre_install.sh"}
            },
            package_name="test_pkg",
            workspace_config=self.workspace_config,
        )
        self.assertEqual(pkg_cfg.name, "test_pkg")
        assert pkg_cfg.hooks.pre_install is not None
        self.assertIsNone(pkg_cfg.hooks.pre_install.timeout)
        self.assertEqual(pkg_cfg.hooks.pre_install.commands[0].install_path, (self.drift_root / "install" / "test_pkg" / ".drift/hooks/pre_install.sh").resolve())

    def test_external_shared_hook_trigger_with_render(self) -> None:
        """Verifies that an external hook outside the package directory is executed directly without rendering."""
        from drift.hooks.trigger_hook import run_primitive_trigger_hook

        # Create a shared script outside package directory
        common_dir = self.drift_root / "common_scripts"
        common_dir.mkdir(parents=True, exist_ok=True)
        shared_hook = common_dir / "shared_hook.sh"
        shared_out = common_dir / "shared_hook.out"
        shared_hook.write_text(f"#!/bin/sh\necho 'SHARED_HOOK_RAN' > '{shared_out.as_posix()}'\nexit 0\n", encoding="utf-8")
        shared_hook.chmod(0o755)

        # Configure package with absolute path to external shared hook
        (self.src_pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "pkg_hook"
        install_method = "copy"
        target_directory = "{self.target_dir.as_posix()}"

        [hooks]
        prepare_source = "{shared_hook.as_posix()}"
        """, encoding="utf-8")

        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)
        res = pkg_config.hooks.trigger_prepare_source()
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.hook_path, shared_hook.as_posix())
        self.assertTrue(shared_out.is_file())
        self.assertEqual(shared_out.read_text(encoding="utf-8").strip(), "SHARED_HOOK_RAN")

        # Trigger via run_primitive_trigger_hook with from_tier=PackageTier.SOURCE
        shared_out.unlink()
        res_primitive = run_primitive_trigger_hook(
            workspace_config=self.workspace_config,
            package_name="pkg_hook",
            hook_name="prepare_source",
            from_tier=PackageTier.SOURCE,
        )
        self.assertEqual(res_primitive.status, "SUCCESS")
        self.assertEqual(res_primitive.hook_path, shared_hook.as_posix())
        self.assertTrue(shared_out.is_file())


    def test_package_hooks_dual_view_relative_and_absolute(self) -> None:
        """Verifies PackageHooks dual-view architecture: canonical execution paths and auxiliary relative paths."""
        src_base = self.drift_root / "src" / "pkg_hook"
        install_base = self.drift_root / "install" / "pkg_hook"
        render_base = self.drift_root / "render" / "pkg_hook"

        # 1. Relative hook paths
        hooks_rel = make_package_hooks(
            {
                "prepare_source": "drift_hooks/prepare_source.sh",
                "post_render": "drift_hooks/post_render.sh",
                "pre_install": "drift_hooks/pre_install.sh",
                "post_install": "drift_hooks/post_install.sh",
            },
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        self.assertEqual(hooks_rel.prepare_source.commands[0].render_path, (render_base / DRIFT_INTERNAL_DIR_NAME / "hooks" / "prepare_source.sh").resolve())
        self.assertEqual(hooks_rel.post_render.commands[0].render_path, (render_base / DRIFT_INTERNAL_DIR_NAME / "hooks" / "post_render.sh").resolve())
        self.assertEqual(hooks_rel.pre_install.commands[0].install_path, (install_base / DRIFT_INTERNAL_DIR_NAME / "hooks" / "pre_install.sh").resolve())
        self.assertEqual(hooks_rel.post_install.commands[0].install_path, (install_base / DRIFT_INTERNAL_DIR_NAME / "hooks" / "post_install.sh").resolve())

        self.assertEqual(hooks_rel.prepare_source.commands[0].internal_script_relpath, Path("prepare_source.sh"))
        self.assertEqual(hooks_rel.post_render.commands[0].internal_script_relpath, Path("post_render.sh"))
        self.assertEqual(hooks_rel.pre_install.commands[0].internal_script_relpath, Path("pre_install.sh"))
        self.assertEqual(hooks_rel.post_install.commands[0].internal_script_relpath, Path("post_install.sh"))
        self.assertIsNone(hooks_rel.pre_update)

        self.assertEqual(
            {cmd.internal_script_relpath for cmd in hooks_rel.internal_commands},
            {
                Path("prepare_source.sh"),
                Path("post_render.sh"),
                Path("pre_install.sh"),
                Path("post_install.sh"),
            }
        )

        # 2. Inside-source absolute hook paths
        abs_in_src = (src_base / "drift_hooks" / "pre_install.sh").resolve()
        hooks_in_src = make_package_hooks(
            {
                "pre_install": abs_in_src.as_posix(),
            },
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        # Canonical install path should bind to install_base
        self.assertEqual(hooks_in_src.pre_install.commands[0].install_path, (install_base / DRIFT_INTERNAL_DIR_NAME / "hooks" / "pre_install.sh").resolve())
        self.assertEqual(hooks_in_src.pre_install.commands[0].internal_script_relpath, Path("pre_install.sh"))
        self.assertEqual({cmd.internal_script_relpath for cmd in hooks_in_src.internal_commands}, {Path("pre_install.sh")})

        # 3. External absolute hook paths
        external_abs = Path("/usr/local/bin/global_hook.sh").resolve()
        hooks_ext = make_package_hooks(
            {
                "pre_install": external_abs.as_posix(),
            },
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        self.assertEqual(hooks_ext.pre_install.commands[0].script_path, external_abs)
        self.assertIsNone(hooks_ext.pre_install.commands[0].internal_script_relpath)
        self.assertEqual(hooks_ext.internal_commands, ())

    def test_package_hooks_inside_source_absolute_path_trigger(self) -> None:
        """Verifies that an absolute hook path inside source dir is normalized, rendered, and executed properly."""
        abs_hook = (self.src_pkg_dir / "drift_hooks" / "prepare_source.sh").resolve()
        (self.src_pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "pkg_hook"
        install_method = "copy"
        target_directory = "{self.target_dir.as_posix()}"

        [hooks]
        prepare_source = "{abs_hook.as_posix()}"
        """, encoding="utf-8")

        res = run_primitive_trigger_hook(
            workspace_config=self.workspace_config,
            package_name="pkg_hook",
            hook_name="prepare_source",
        )
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(res.exit_code, 0)
        self.assertTrue((self.drift_root / "render" / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks" / "prepare_source_out.txt").is_file())

    def test_hook_environment_constants(self) -> None:
        """Verifies definition and separation of hook environment constants."""
        from drift.core.constants import (
            DEFAULT_HOOK_COMMON_ENVS,
            DEFAULT_HOOK_NON_INTERACTIVE_EXTERNAL_ENVS,
        )

        self.assertEqual(DEFAULT_HOOK_COMMON_ENVS.get("drift_hook"), "1")
        self.assertEqual(DEFAULT_HOOK_COMMON_ENVS.get("drift_non_interactive"), "1")
        self.assertEqual(DEFAULT_HOOK_NON_INTERACTIVE_EXTERNAL_ENVS.get("PAGER"), "cat")
        self.assertEqual(DEFAULT_HOOK_NON_INTERACTIVE_EXTERNAL_ENVS.get("DEBIAN_FRONTEND"), "noninteractive")
        self.assertEqual(DEFAULT_HOOK_NON_INTERACTIVE_EXTERNAL_ENVS.get("CI"), "true")


    def test_handle_hook_execution_failure_timeout(self) -> None:
        """Verifies _execute_single_hook_command and _handle_hook_spec_failure properly format and handle TimeoutExpired."""
        import subprocess
        from drift.hooks.lifecycle_hooks import (
            HookExecFlags,
            execute_hook_spec,
        )
        from drift.core.exceptions import HookExecutionError, is_logged

        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)
        spec = pkg_config.hooks.specs["post_install"].with_timeout(45.0)

        exc = subprocess.TimeoutExpired(
            cmd=["/bin/dummy"],
            timeout=45,
            output="partial stdout content",
            stderr="partial stderr content",
        )

        with patch("drift.hooks.lifecycle_hooks.run_command", side_effect=exc):
            # Test handle with raise_on_error=True
            with self.assertRaises(HookExecutionError) as ctx:
                execute_hook_spec(
                    spec,
                    flags=HookExecFlags(raise_on_error=True, streaming=False),
                )
            self.assertTrue(is_logged(ctx.exception))
            self.assertEqual(ctx.exception.hook_exit_code, 124)
            self.assertEqual(ctx.exception.package, "pkg_hook")
            self.assertEqual(ctx.exception.hook_name, "post_install")
            self.assertIs(ctx.exception.__cause__, exc)
            self.assertIn("timed out after 45 seconds", ctx.exception.message)
            self.assertIn("partial stdout content", ctx.exception.message)
            self.assertIn("partial stderr content", ctx.exception.message)

            # Test handle with raise_on_error=False
            res = execute_hook_spec(
                spec,
                flags=HookExecFlags(raise_on_error=False, streaming=False),
            )
            self.assertEqual(res.status, "FAILED")
            self.assertEqual(res.exit_code, 124)
            self.assertTrue(res.timed_out)
            self.assertEqual(res.stdout, "partial stdout content")
            self.assertEqual(res.stderr, "partial stderr content")
            self.assertIn("timed out after 45 seconds", res.error_message or "")

    def test_handle_hook_execution_failure_called_process_error_with_bytes(self) -> None:
        """Verifies _execute_single_hook_command handles CalledProcessError and normalizes bytes output."""
        import subprocess
        from drift.hooks.lifecycle_hooks import (
            HookExecFlags,
            execute_hook_spec,
        )

        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)
        spec = pkg_config.hooks.specs["pre_install"]

        exc = subprocess.CalledProcessError(
            returncode=17,
            cmd=["/bin/error_cmd"],
            output=b"raw bytes stdout",
            stderr=b"raw bytes stderr",
        )

        with patch("drift.hooks.lifecycle_hooks.run_command", side_effect=exc):
            res = execute_hook_spec(
                spec,
                flags=HookExecFlags(raise_on_error=False, streaming=False),
            )
            self.assertEqual(res.status, "FAILED")
            self.assertEqual(res.exit_code, 17)
            self.assertEqual(res.stdout, "raw bytes stdout")
            self.assertEqual(res.stderr, "raw bytes stderr")
            self.assertIn("failed with exit code 17", res.error_message or "")
            self.assertIn("raw bytes stderr", res.error_message or "")


    def test_resolve_hook_source_path_static_and_external(self) -> None:
        """Verifies HookCommand.resolve_source_match and check_missing_hooks resolve static package hooks and external hooks."""
        from drift.config.package_config import PackageConfig
        from drift.config.package_hooks import PackageHooks
        from drift.core.exceptions import HookMissingError

        # 1. Static script inside package drift_hooks
        static_script = self.drift_hooks_dir / "static_hook.sh"
        static_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        static_script.chmod(0o755)

        pkg_config = PackageConfig.from_dict(
            {"package": {"name": "pkg_hook"}, "hooks": {"prepare_source": "drift_hooks/static_hook.sh"}},
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        resolved = pkg_config.hooks.specs["prepare_source"].commands[0].resolve_source_match()
        assert resolved is not None
        self.assertEqual(resolved.path, static_script.resolve())

        # 2. External absolute hook
        ext_script = self.drift_root / "ext_hook.sh"
        ext_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        pkg_ext_config = PackageConfig.from_dict(
            {"package": {"name": "pkg_hook"}, "hooks": {"prepare_source": ext_script.as_posix()}},
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        self.assertEqual(pkg_ext_config.hooks.specs["prepare_source"].commands[0].script_path, ext_script)
        self.assertEqual(pkg_ext_config.hooks.check_missing_hooks(hook_names=["prepare_source"]), [])

        # 3. Missing hook file is reported by check_missing_hooks
        pkg_missing_config = PackageConfig.from_dict(
            {"package": {"name": "pkg_hook"}, "hooks": {"prepare_source": "drift_hooks/non_existent.sh"}},
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        missing_entries = pkg_missing_config.hooks.check_missing_hooks(hook_names=["prepare_source"])
        self.assertEqual(len(missing_entries), 1)
        self.assertIn("does not exist", missing_entries[0][2])

    def test_prepare_source_dynamically_generates_subsequent_hook_template(self) -> None:
        """Verifies resolve_source_match returns None before prepare_source generates a hook template, and resolves it once generated."""
        from drift.render.render_hooks import render_hooks

        # Configure prepare_source to generate drift_hooks/dynamic_post.envst.sh on the fly
        gen_script = self.drift_hooks_dir / "gen_dynamic_hook.sh"
        dynamic_template = self.drift_hooks_dir / "dynamic_post.envst.sh"
        if dynamic_template.exists():
            dynamic_template.unlink()

        gen_script.write_text(
            "#!/bin/sh\n"
            f"cat << 'EOF' > \"{dynamic_template.as_posix()}\"\n"
            "#!/bin/sh\n"
            "echo \"generated_${DYNAMIC_GREETING}\" > dynamic_ran.txt\n"
            "EOF\n"
            f"chmod 755 \"{dynamic_template.as_posix()}\"\n",
            encoding="utf-8",
        )
        gen_script.chmod(0o755)

        pkg_config = PackageConfig.from_dict(
            {
                "package": {"name": "pkg_hook"},
                "env": {"override": {"DYNAMIC_GREETING": "hello_from_prepare_source"}},
                "render": {
                    "envsubst": {
                        "suffix": "envst",
                        "render_command": "internal",
                    }
                },
                "hooks": {
                    "prepare_source": "drift_hooks/gen_dynamic_hook.sh",
                    "post_install": "drift_hooks/dynamic_post.sh",
                },
            },
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        post_cmd_src = pkg_config.hooks.post_install.commands[0]

        # 1. Before prepare_source runs: dynamic_post.envst.sh does not exist yet
        #    -> resolve_source_match() returns None, and source_path falls back to nominal path
        self.assertIsNone(post_cmd_src.resolve_source_match())
        self.assertEqual(post_cmd_src.source_path, self.drift_hooks_dir / "dynamic_post.sh")

        # 2. Trigger prepare_source -> generates drift_hooks/dynamic_post.envst.sh on disk
        res_pre = pkg_config.hooks.trigger_prepare_source(render_cache=self.workspace_config.render_cache)
        self.assertEqual(res_pre.status, "SUCCESS")
        self.assertTrue(dynamic_template.is_file())

        # 3. After prepare_source runs: resolve_source_match() dynamically discovers dynamic_post.envst.sh!
        match_after = post_cmd_src.resolve_source_match()
        self.assertIsNotNone(match_after)
        assert match_after is not None
        self.assertEqual(match_after.path, dynamic_template.resolve())
        self.assertTrue(match_after.is_templated)
        self.assertEqual(post_cmd_src.source_path, dynamic_template.resolve())
        self.assertEqual(pkg_config.hooks.check_missing_hooks(hook_names=["post_install"]), [])

        # 4. Phase 2 render_hooks compiles dynamic_post.envst.sh into render/pkg_hook/.drift/hooks/dynamic_post.sh
        render_hooks(
            pkg_config.hooks,
            render_cache=self.workspace_config.render_cache,
            settings=self.workspace_config.settings,
        )
        rendered_hook = self.drift_root / "render" / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks" / "dynamic_post.sh"
        self.assertTrue(rendered_hook.is_file())
        self.assertIn("generated_hello_from_prepare_source", rendered_hook.read_text(encoding="utf-8"))

    def test_resolve_hook_exec_path_external_and_rendered(self) -> None:
        """Verifies compile_source_hook_spec returns external path directly or renders package-internal hooks into sandbox."""
        from drift.hooks.lifecycle_hooks import compile_source_hook_spec
        from drift.config.package_config import PackageConfig

        # 1. External hook returns source path unchanged without touching render/
        ext_script = self.drift_root / "ext_exec.sh"
        ext_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        pkg_ext = PackageConfig.from_dict(
            {"package": {"name": "pkg_hook"}, "hooks": {"prepare_source": ext_script.as_posix()}},
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        res_ext = compile_source_hook_spec(
            hooks=pkg_ext.hooks,
            spec=pkg_ext.hooks.specs["prepare_source"],
        )
        self.assertIs(res_ext, pkg_ext.hooks.specs["prepare_source"])
        self.assertEqual(res_ext.commands[0].script_path, ext_script)
        self.assertFalse((self.drift_root / "render" / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks").exists())

        # 2. Package-internal hook renders into render sandbox
        static_script = self.drift_hooks_dir / "internal.sh"
        static_script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        static_script.chmod(0o755)

        pkg_internal = PackageConfig.from_dict(
            {"package": {"name": "pkg_hook"}, "hooks": {"prepare_source": "drift_hooks/internal.sh"}},
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        res_rendered = compile_source_hook_spec(
            hooks=pkg_internal.hooks,
            spec=pkg_internal.hooks.specs["prepare_source"],
        )
        expected_sandbox = self.drift_root / "render" / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks" / "internal.sh"
        self.assertEqual(res_rendered.commands[0].script_path, expected_sandbox)

        # 3. Spec initially bound to INSTALL tier is rebound to SOURCE and compiled cleanly
        install_bound_spec = pkg_internal.hooks.specs["prepare_source"].with_overrides(tier=PackageTier.INSTALL)
        self.assertEqual(install_bound_spec.tier, PackageTier.INSTALL)
        res_from_install_spec = compile_source_hook_spec(
            hooks=pkg_internal.hooks,
            spec=install_bound_spec,
        )
        self.assertEqual(res_from_install_spec.tier, PackageTier.SOURCE)
        self.assertEqual(res_from_install_spec.commands[0].script_path, expected_sandbox)

        # 4. Nested relative directory inside drift_hooks
        nested_script = self.drift_hooks_dir / "nested" / "custom.sh"
        nested_script.parent.mkdir(parents=True, exist_ok=True)
        nested_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        nested_script.chmod(0o755)

        pkg_nested = PackageConfig.from_dict(
            {"package": {"name": "pkg_hook"}, "hooks": {"prepare_source": "drift_hooks/nested/custom.sh"}},
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        res_nested = compile_source_hook_spec(
            hooks=pkg_nested.hooks,
            spec=pkg_nested.hooks.specs["prepare_source"],
        )
        expected_nested = self.drift_root / "render" / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks" / "nested" / "custom.sh"
        self.assertEqual(res_nested.commands[0].script_path, expected_nested)

    def test_assert_valid_hook_file(self) -> None:
        """Verifies assert_valid_hook_file raises logged HookMissingError (subclass of FileNotFoundError) and resolve_execution_command raises logged HookBinaryMissingError."""
        from drift.hooks.lifecycle_hooks import assert_valid_hook_file, resolve_execution_command
        from drift.core.exceptions import HookBinaryMissingError, HookMissingError, is_logged
        from drift.config.package_hooks import HookCommand
        from types import MappingProxyType
        from drift.config.package_context import PackageContext

        valid_file = self.drift_hooks_dir / "valid.sh"
        valid_file.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        # Valid returns path
        res = assert_valid_hook_file(valid_file, "pkg_test", "probe")
        self.assertEqual(res, valid_file)

        # None path
        with self.assertRaises(HookMissingError) as ctx_none:
            assert_valid_hook_file(None, "pkg_test", "probe")
        self.assertEqual(ctx_none.exception.packages, ["pkg_test"])
        self.assertEqual(ctx_none.exception.hook_name, "probe")
        self.assertIsInstance(ctx_none.exception, FileNotFoundError)
        self.assertTrue(is_logged(ctx_none.exception))

        # Non-existent
        with self.assertRaises(HookMissingError) as ctx_missing:
            assert_valid_hook_file(self.drift_hooks_dir / "missing.sh", "pkg_test", "probe")
        self.assertEqual(ctx_missing.exception.packages, ["pkg_test"])
        self.assertEqual(ctx_missing.exception.hook_name, "probe")
        self.assertIsInstance(ctx_missing.exception, FileNotFoundError)
        self.assertTrue(is_logged(ctx_missing.exception))

        # Directory
        with self.assertRaises(HookMissingError) as ctx_dir:
            assert_valid_hook_file(self.drift_hooks_dir, "pkg_test", "probe")
        self.assertEqual(ctx_dir.exception.packages, ["pkg_test"])
        self.assertEqual(ctx_dir.exception.hook_name, "probe")
        self.assertIsInstance(ctx_dir.exception, FileNotFoundError)
        self.assertTrue(is_logged(ctx_dir.exception))

        # Missing SYSTEM_BINARY raises HookBinaryMissingError (subclass of HookMissingError) and marks logged
        from tests.test_utils import make_test_package_context
        missing_bin_cmd = HookCommand.from_tokens(
            raw_cmd="drift_definitely_missing_binary_xyz123 --check",
            tokens=("drift_definitely_missing_binary_xyz123", "--check"),
            hook_name="health",
            tier=PackageTier.INSTALL,
            ctx=make_test_package_context(package_name="pkg_bin_test", drift_root=self.drift_root),
        )
        with self.assertRaises(HookBinaryMissingError) as ctx_bin:
            resolve_execution_command(missing_bin_cmd, hook_name="health")
        self.assertIsInstance(ctx_bin.exception, HookMissingError)
        self.assertEqual(ctx_bin.exception.binary_name, "drift_definitely_missing_binary_xyz123")
        self.assertEqual(ctx_bin.exception.packages, ["pkg_bin_test"])
        self.assertEqual(ctx_bin.exception.hook_name, "health")
        self.assertTrue(is_logged(ctx_bin.exception))

    def test_parse_shebang_args(self) -> None:
        """Verifies _parse_shebang_args parses shebang arguments correctly."""
        from drift.hooks.lifecycle_hooks import _parse_shebang_args

        script_with_shebang = self.drift_hooks_dir / "shebang.sh"
        script_with_shebang.write_text("#!/usr/bin/env python3 -u\nprint('hi')\n", encoding="utf-8")
        self.assertEqual(_parse_shebang_args(script_with_shebang), ["/usr/bin/env", "python3", "-u"])

        script_no_shebang = self.drift_hooks_dir / "no_shebang.sh"
        script_no_shebang.write_text("echo 'hello'\n", encoding="utf-8")
        self.assertIsNone(_parse_shebang_args(script_no_shebang))

        self.assertIsNone(_parse_shebang_args(self.drift_hooks_dir / "non_existent.sh"))

    def test_execute_hook_script_non_absolute_cwd_raises_value_error(self) -> None:
        """Verifies HookSpec.with_overrides raises ValueError when cwd is not absolute."""
        from drift.config.package_config import PackageConfig

        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)

        with self.assertRaises(ValueError) as ctx:
            pkg_config.hooks.specs["prepare_source"].with_overrides(cwd=Path("relative/cwd"))
        self.assertIn("must be absolute", str(ctx.exception))

    def test_execute_hook_script_dry_run_skips_non_dry_run_hooks(self) -> None:
        """Verifies execute_hook_spec returns SKIPPED for hooks not in DRY_RUN_ENABLED_HOOKS when dry_run=True."""
        from drift.hooks.lifecycle_hooks import execute_hook_spec
        from drift.config.package_config import PackageConfig
        from drift.core.constants import PackageTier

        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)
        spec = pkg_config.hooks.specs["post_render"].with_overrides(tier=PackageTier.SOURCE, cwd=self.drift_hooks_dir)

        res = execute_hook_spec(
            spec,
            flags=HookExecFlags(dry_run=True, no_hooks=False),
        )
        self.assertEqual(res.status, "SKIPPED")
        self.assertEqual(res.exit_code, 0)
        self.assertFalse((self.drift_hooks_dir / "post_render_out.txt").exists())

    def test_execute_hook_script_dry_run_runs_probe_and_prepare_source(self) -> None:
        """Verifies execute_hook_spec executes probe and prepare_source when dry_run=True and no_hooks=False."""
        from drift.hooks.lifecycle_hooks import execute_hook_spec
        from drift.config.package_config import PackageConfig

        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)
        spec = pkg_config.hooks.specs["prepare_source"].with_overrides(cwd=self.drift_hooks_dir)

        res = execute_hook_spec(
            spec,
            flags=HookExecFlags(dry_run=True, no_hooks=False),
        )
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(res.exit_code, 0)
        self.assertTrue((self.drift_hooks_dir / "prepare_source_out.txt").is_file())

    def test_trigger_hook_with_render_dry_run_no_hooks_skips(self) -> None:
        """Verifies execute_source_hook_spec immediately returns SKIPPED when no_hooks is True in dry-run."""
        res = run_primitive_trigger_hook(
            workspace_config=self.workspace_config,
            package_name="pkg_hook",
            hook_name="prepare_source",
            flags=HookExecFlags(dry_run=True, no_hooks=True),
        )
        self.assertEqual(res.status, "SKIPPED")
        render_hooks_dir = self.drift_root / "render" / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks"
        self.assertFalse(render_hooks_dir.exists())

    def test_trigger_hook_with_render_templated_hook_dry_run_isolation(self) -> None:
        """Verifies templated hook under dry_run + no_hooks=False renders to dry_run_dir and leaves render/ clean."""
        from drift.config.render_engine_config import RenderEngineRegistry, RenderEngineConfig

        self.workspace_config.render_engine_configs = RenderEngineRegistry([
            RenderEngineConfig(name="envst", suffix="envst", render_command=("internal",)),
        ])
        tmpl_hook = self.drift_hooks_dir / "prepare_source.sh.envst"
        tmpl_hook.write_text("#!/bin/sh\necho 'TEMPLATED_HOOK' > templated_out.txt\n", encoding="utf-8")
        tmpl_hook.chmod(0o755)
        (self.drift_hooks_dir / "prepare_source.sh").unlink(missing_ok=True)

        (self.src_pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "pkg_hook"
        target_directory = "{self.target_dir.as_posix()}"

        [hooks]
        prepare_source = "drift_hooks/prepare_source.sh"
        """, encoding="utf-8")

        res = run_primitive_trigger_hook(
            workspace_config=self.workspace_config,
            package_name="pkg_hook",
            hook_name="prepare_source",
            flags=HookExecFlags(dry_run=True, no_hooks=False),
        )
        self.assertEqual(res.status, "SUCCESS")
        render_hooks_dir = self.drift_root / "render" / "pkg_hook" / DRIFT_INTERNAL_DIR_NAME / "hooks"
        self.assertFalse(render_hooks_dir.exists())

    def test_hook_output_encoding_custom_codec(self) -> None:
        """Verifies hook_output_encoding under [settings] properly decodes non-UTF-8 hook output (e.g. GBK)."""
        from drift.config.workspace_config import SettingsConfig

        # Create a Python hook that writes raw GBK bytes to stdout
        gbk_hook = self.drift_hooks_dir / "gbk_probe.py"
        gbk_hook.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.stdout.buffer.write('中文测试输出\\n'.encode('gbk'))\n"
            "sys.stdout.buffer.flush()\n",
            encoding="utf-8",
        )
        gbk_hook.chmod(0o755)

        (self.src_pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "pkg_hook"
        target_directory = "{self.target_dir.as_posix()}"

        [hooks]
        prepare_source = "drift_hooks/gbk_probe.py"
        """, encoding="utf-8")

        self.workspace_config.settings = SettingsConfig.from_dict({"hook_output_encoding": "gbk"})
        res = run_primitive_trigger_hook(
            workspace_config=self.workspace_config,
            package_name="pkg_hook",
            hook_name="prepare_source",
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res.status, "SUCCESS")
        self.assertIn("中文测试输出", res.stdout or "")

    def test_custom_hooks_multi_step_result_and_runtime_facts(self) -> None:
        """Verifies [hooks.custom], CommandStepResult aggregation in HookResult, drift_hook_name/drift_hook_tier, and override_env_keys."""
        from drift.core.constants import PackageTier

        step1_script = self.drift_hooks_dir / "custom_step1.sh"
        step1_script.write_text(
            "#!/bin/sh\n"
            'echo "STEP1:$1:$drift_hook_name:$drift_hook_tier:$PAGER"\n',
            encoding="utf-8",
        )
        step1_script.chmod(0o755)

        step2_script = self.drift_hooks_dir / "custom_step2.sh"
        step2_script.write_text(
            "#!/bin/sh\n"
            'echo "STEP2:$1:$drift_hook_name:$drift_hook_tier"\n',
            encoding="utf-8",
        )
        step2_script.chmod(0o755)

        (self.src_pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "pkg_hook"
        target_directory = "{self.target_dir.as_posix()}"

        [env.override]
        PAGER = "user_custom_pager"

        [hooks.custom]
        reload_all = [
            "drift_hooks/custom_step1.sh alpha",
            "drift_hooks/custom_step2.sh beta",
        ]
        """, encoding="utf-8")

        res = run_primitive_trigger_hook(
            workspace_config=self.workspace_config,
            package_name="pkg_hook",
            hook_name="reload_all",
            from_tier=PackageTier.SOURCE,
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(res.package, "pkg_hook")
        self.assertEqual(res.hook_name, "reload_all")
        self.assertEqual(res.tier, PackageTier.SOURCE)
        self.assertEqual(len(res.steps), 2)
        self.assertTrue(res.steps[0].is_success)
        self.assertTrue(res.steps[1].is_success)
        self.assertIn("STEP1:alpha:reload_all:source:user_custom_pager", res.stdout)
        self.assertIn("STEP2:beta:reload_all:source", res.stdout)
        result_dict = res.to_dict()
        self.assertEqual(result_dict["tier"], "source")
        self.assertEqual(len(result_dict["steps"]), 2)
        self.assertIn("Successfully executed hook 'reload_all'", res.format_text())

    def test_with_overrides_identity_short_circuit_and_cwd_preservation(self) -> None:
        """Verifies HookCommand.with_overrides and HookSpec.with_overrides/with_timeout/with_commands identity, cwd preservation, and validation."""
        from drift.config.package_config import PackageConfig

        pkg_config = PackageConfig.from_source_dir(self.src_pkg_dir, self.workspace_config)
        spec = pkg_config.hooks.specs["prepare_source"]
        cmd = spec.commands[0]

        # 1. Identity short-circuit on HookCommand when effective fields match self
        self.assertIs(cmd.with_overrides(), cmd)
        self.assertIs(cmd.with_overrides(tier=cmd.tier), cmd)
        self.assertIs(cmd.with_overrides(cwd=cmd.cwd), cmd)
        self.assertIs(cmd.with_overrides(tier=cmd.tier, cwd=cmd.cwd), cmd)

        # 2. Identity short-circuit on HookSpec split transformers when effective fields match self
        self.assertIs(spec.with_overrides(), spec)
        self.assertIs(spec.with_overrides(tier=spec.tier), spec)
        self.assertIs(spec.with_overrides(cwd=cmd.cwd), spec)
        self.assertIs(spec.with_overrides(tier=spec.tier, cwd=cmd.cwd), spec)
        self.assertIs(spec.with_timeout(spec.timeout), spec)
        self.assertIs(spec.with_commands(list(spec.commands)), spec)

        # 3. Changing tier without cwd recomputes default_cwd(target_tier)
        render_cmd_default = cmd.with_overrides(tier=PackageTier.RENDER)
        self.assertIsNot(render_cmd_default, cmd)
        self.assertEqual(render_cmd_default.tier, PackageTier.RENDER)
        self.assertEqual(render_cmd_default.cwd, cmd.default_cwd(PackageTier.RENDER))
        self.assertNotEqual(render_cmd_default.cwd, cmd.cwd)

        # 4. Changing tier WITH explicit cwd=cmd.cwd MUST preserve cmd.cwd (not reset to default_cwd(RENDER))
        render_cmd_explicit_cwd = cmd.with_overrides(tier=PackageTier.RENDER, cwd=cmd.cwd)
        self.assertEqual(render_cmd_explicit_cwd.tier, PackageTier.RENDER)
        self.assertEqual(render_cmd_explicit_cwd.cwd, cmd.cwd)

        render_spec_explicit_cwd = spec.with_overrides(tier=PackageTier.RENDER, cwd=cmd.cwd)
        self.assertEqual(render_spec_explicit_cwd.tier, PackageTier.RENDER)
        self.assertEqual(render_spec_explicit_cwd.commands[0].cwd, cmd.cwd)

        # 5. Validation guards on HookCommand.with_overrides and strict Optional[float] HookSpec.with_timeout
        with self.assertRaises(ValueError):
            cmd.with_overrides(cwd=Path("relative/dir"))

        for bad_timeout in (0, 0.0, -5.0, -2, -0.5, 45, float("nan"), float("inf"), True, False, "off"):
            with self.assertRaises(ConfigError) as cm_bad_to:
                spec.with_timeout(bad_timeout)  # type: ignore[arg-type]
            self.assertIn("must be a positive finite float or None", str(cm_bad_to.exception))

        disabled_spec = spec.with_timeout(None)
        self.assertIsNone(disabled_spec.timeout)
        self.assertIs(disabled_spec.with_timeout(None), disabled_spec)
        updated_spec = disabled_spec.with_timeout(30.5)
        self.assertEqual(updated_spec.timeout, 30.5)
        self.assertIs(updated_spec.with_timeout(30.5), updated_spec)

        # 6. HookSpec.with_commands replaces commands and validates non-empty/ctx invariants
        from drift.config.package_hooks import HookCommand

        alt_cmd = HookCommand.from_tokens(
            raw_cmd="echo replaced",
            tokens=("echo", "replaced"),
            hook_name="prepare_source",
            tier=spec.tier,
            ctx=spec.ctx,
        )
        replaced_spec = spec.with_commands([alt_cmd])
        self.assertEqual(replaced_spec.commands, (alt_cmd,))
        with self.assertRaises(ConfigError):
            spec.with_commands([])

    def test_assert_package_tier_has_config_and_trigger_tier_diagnostics(self) -> None:
        """Verifies assert_package_tier_has_config uniformly validates SOURCE, RENDER, and INSTALL tiers without legacy root fallback."""
        from drift.config import (
            assert_package_tier_has_config,
            check_has_compiled_package_config,
            check_has_source_package_config,
            find_source_package_config_files,
        )

        # 1. SOURCE tier: missing source directory vs existing source directory missing config vs .local.toml
        with self.assertRaises(FileNotFoundError) as cm_src_missing:
            run_primitive_trigger_hook(self.workspace_config, "ghost_pkg", "prepare_source")
        self.assertIn("Package 'ghost_pkg' source directory not found", str(cm_src_missing.exception))

        empty_src_pkg = self.drift_root / "src" / "empty_src_pkg"
        empty_src_pkg.mkdir(parents=True, exist_ok=True)
        self.assertEqual(find_source_package_config_files(empty_src_pkg, self.workspace_config.render_engine_configs), ())
        self.assertFalse(check_has_source_package_config(self.workspace_config, empty_src_pkg))
        with self.assertRaises(FileNotFoundError) as cm_src_assert:
            assert_package_tier_has_config(self.workspace_config, "empty_src_pkg", PackageTier.SOURCE)
        self.assertIn("Package configuration file not found", str(cm_src_assert.exception))
        with self.assertRaises(FileNotFoundError) as cm_src_no_cfg:
            run_primitive_trigger_hook(self.workspace_config, "empty_src_pkg", "prepare_source")
        self.assertIn("Package configuration file not found", str(cm_src_no_cfg.exception))
        self.assertNotIn("source directory not found", str(cm_src_no_cfg.exception))

        local_cfg = empty_src_pkg / "drift_package.local.toml"
        local_cfg.write_text('[package]\nname = "empty_src_pkg"\n', encoding="utf-8")
        self.assertEqual(
            find_source_package_config_files(empty_src_pkg, self.workspace_config.render_engine_configs),
            (local_cfg,),
        )
        self.assertTrue(check_has_source_package_config(self.workspace_config, empty_src_pkg))
        assert_package_tier_has_config(self.workspace_config, "empty_src_pkg", PackageTier.SOURCE)

        # 2. RENDER tier: empty .drift AND legacy root drift_package.toml rejected; canonical .drift/drift_package.toml accepted
        render_pkg = self.drift_root / "render" / "legacy_render_pkg"
        (render_pkg / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        with self.assertRaises(FileNotFoundError) as cm_render_empty:
            assert_package_tier_has_config(self.workspace_config, "legacy_render_pkg", PackageTier.RENDER)
        self.assertIn("is not rendered in the render sandbox", str(cm_render_empty.exception))

        (render_pkg / PACKAGE_CONFIG_FILE_NAME).write_text('[package]\nname = "legacy_render_pkg"\n', encoding="utf-8")
        self.assertFalse(check_has_compiled_package_config(render_pkg))
        with self.assertRaises(FileNotFoundError):
            assert_package_tier_has_config(self.workspace_config, "legacy_render_pkg", PackageTier.RENDER)

        (render_pkg / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "legacy_render_pkg"\n', encoding="utf-8"
        )
        self.assertTrue(check_has_compiled_package_config(render_pkg))
        assert_package_tier_has_config(self.workspace_config, "legacy_render_pkg", PackageTier.RENDER)

        # 3. INSTALL tier: empty .drift AND legacy root drift_package.toml rejected; canonical .drift/drift_package.toml accepted
        install_pkg = self.drift_root / "install" / "empty_install_pkg"
        (install_pkg / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        with self.assertRaises(FileNotFoundError) as cm_install_empty:
            run_primitive_trigger_hook(self.workspace_config, "empty_install_pkg", "post_install")
        self.assertIn("is not installed in the state database", str(cm_install_empty.exception))

        (install_pkg / PACKAGE_CONFIG_FILE_NAME).write_text('[package]\nname = "empty_install_pkg"\n', encoding="utf-8")
        self.assertFalse(check_has_compiled_package_config(install_pkg))
        with self.assertRaises(FileNotFoundError):
            assert_package_tier_has_config(self.workspace_config, "empty_install_pkg", PackageTier.INSTALL)

        (install_pkg / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "empty_install_pkg"\n', encoding="utf-8"
        )
        self.assertTrue(check_has_compiled_package_config(install_pkg))
        assert_package_tier_has_config(self.workspace_config, "empty_install_pkg", PackageTier.INSTALL)

    def test_package_hooks_validate_collects_all_structural_errors(self) -> None:
        """Verifies HookCommand, HookSpec, and PackageHooks validate() pipelines each aggregate all independent errors."""
        from types import MappingProxyType
        from drift.config.package_hooks import (
            HookCommand,
            HookCommandKind,
            HookSpec,
            PackageHooks,
        )

        from tests.test_utils import make_test_package_context
        ctx = make_test_package_context(package_name="pkg_multi_err", drift_root=self.drift_root)
        other_ctx = make_test_package_context(package_name="other_pkg", drift_root=self.drift_root)

        # 1. Non-MappingProxyType / non-dict specs rejected immediately
        with self.assertRaises(ConfigError) as cm_non_dict:
            PackageHooks.create(ctx=ctx, specs=["not_a_dict"])  # type: ignore[arg-type]
        self.assertEqual(
            str(cm_non_dict.exception),
            "specs must be a dictionary for package 'pkg_multi_err'.",
        )

        # 2. HookCommand.__post_init__ aggregates invalid target + relative cwd in one pass across all 3 kinds
        with self.assertRaises(ConfigError) as cm_cmd_int:
            HookCommand(
                raw="drift_hooks/missing_rel.sh",
                args=(),
                kind=HookCommandKind.INTERNAL_SCRIPT,
                tier=PackageTier.SOURCE,
                ctx=ctx,
                cwd=Path("relative_internal_cwd"),
                internal_script_relpath=None,
            )
        self.assertEqual(
            str(cm_cmd_int.exception).splitlines(),
            [
                "HookCommand internal_script_relpath must be a relative Path inside 'drift_hooks/' and script_path must be absolute for package 'pkg_multi_err'.",
                "HookCommand cwd must be an absolute Path for package 'pkg_multi_err'.",
            ],
        )

        with self.assertRaises(ConfigError) as cm_cmd_ext:
            HookCommand(
                raw="rel_ext.sh",
                args=(),
                kind=HookCommandKind.EXTERNAL_SCRIPT,
                tier=PackageTier.SOURCE,
                ctx=ctx,
                cwd=Path("relative_ext_cwd"),
                external_path=Path("rel_ext.sh"),
            )
        self.assertEqual(
            str(cm_cmd_ext.exception).splitlines(),
            [
                "HookCommand external_path must be an absolute Path for package 'pkg_multi_err'.",
                "HookCommand cwd must be an absolute Path for package 'pkg_multi_err'.",
            ],
        )

        with self.assertRaises(ConfigError) as cm_cmd_bin:
            HookCommand(
                raw="sub/bin",
                args=(),
                kind=HookCommandKind.SYSTEM_BINARY,
                tier=PackageTier.SOURCE,
                ctx=ctx,
                cwd=Path("relative_bin_cwd"),
                binary_name="sub/bin",
            )
        self.assertEqual(
            str(cm_cmd_bin.exception).splitlines(),
            [
                "HookCommand binary_name must be a non-empty bare command name without path separators for package 'pkg_multi_err', got 'sub/bin'.",
                "HookCommand cwd must be an absolute Path for package 'pkg_multi_err'.",
            ],
        )

        # 3. HookSpec.__post_init__ aggregates empty/invalid commands + invalid timeout + bad default_tier + cmd.ctx mismatch
        with self.assertRaises(ConfigError) as cm_spec_empty:
            HookSpec.create(
                hook_name="probe",
                commands=(),
                tier=PackageTier.SOURCE,
                timeout=0.0,
                is_fatal=True,
                preflight_check=True,
                ctx=ctx,
            )
        self.assertEqual(
            str(cm_spec_empty.exception).splitlines(),
            [
                "Hook 'probe' must contain at least one command for package 'pkg_multi_err'.",
                "timeout for hook 'probe' must be a positive finite float or None for package 'pkg_multi_err'.",
            ],
        )

        foreign_cmd = HookCommand.from_tokens("echo hi", ("echo", "hi"), "post_install", PackageTier.SOURCE, other_ctx)
        with self.assertRaises(ConfigError) as cm_spec_multi:
            HookSpec(
                hook_name="probe",
                commands=("not_a_cmd", foreign_cmd),  # type: ignore[arg-type]
                tier=PackageTier.SOURCE,
                timeout=True,  # type: ignore[arg-type]
                is_fatal=False,
                preflight_check=True,
                ctx=ctx,
            )
        self.assertEqual(
            str(cm_spec_multi.exception).splitlines(),
            [
                "Lifecycle hook 'probe' default_tier must be 'source' for package 'pkg_multi_err', got 'install'.",
                "timeout for hook 'probe' must be a positive finite float or None for package 'pkg_multi_err'.",
                "Hook 'probe' command must be a HookCommand for package 'pkg_multi_err'.",
                "Hook 'probe' command ctx must match HookSpec.ctx for package 'pkg_multi_err'.",
            ],
        )

        # 4. PackageHooks.__post_init__ aggregates registry-level key, type, ctx, and tier alignment errors
        valid_probe = PackageHooks.from_dict({"probe": "echo ok"}, ctx=ctx, tier=PackageTier.SOURCE).specs["probe"]
        foreign_install_spec = PackageHooks.from_dict(
            {"post_install": "echo ok"}, ctx=other_ctx, tier=PackageTier.INSTALL
        ).specs["post_install"]

        with self.assertRaises(ConfigError) as cm_all:
            PackageHooks(
                ctx=ctx,
                tier=PackageTier.SOURCE,
                specs=MappingProxyType(
                    {
                        "prepare_source": "not_a_hook_spec",  # type: ignore[dict-item]
                        "wrong_key": valid_probe,
                        "post_install": foreign_install_spec,
                    }
                ),
            )
        self.assertEqual(
            str(cm_all.exception).splitlines(),
            [
                "Hook 'prepare_source' must be a HookSpec for package 'pkg_multi_err'.",
                "HookSpec hook_name 'probe' does not match registry key 'wrong_key' for package 'pkg_multi_err'.",
                "Hook 'post_install' ctx must match PackageHooks.ctx for package 'pkg_multi_err'.",
                "Hook 'post_install' tier 'install' must match PackageHooks.tier 'source' for package 'pkg_multi_err'.",
                "Hook 'post_install' command tier 'install' must match PackageHooks.tier 'source' for package 'pkg_multi_err'.",
            ],
        )

    @unittest.skipIf(sys.platform == "win32", "POSIX executable permission & shebang fallback semantics")
    def test_unresolvable_posix_hook_honors_raise_on_error_and_is_fatal_in_live_and_dry_run(self) -> None:
        """Verifies non-executable extensionless hook without shebang respects raise_on_error and is_fatal."""
        from types import MappingProxyType
        from drift.config.package_context import PackageContext
        from drift.config.package_hooks import HookSpec
        from drift.core.exceptions import HookExecutionError
        from drift.hooks.lifecycle_hooks import HookExecFlags, execute_hook_spec

        pkg = "pkg_unresolvable"
        pkg_install_dir = self.drift_root / "install" / pkg
        hooks_dir = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)

        bad_hook = hooks_dir / "plain_no_shebang"
        bad_hook.write_text("echo 'missing shebang and +x'\n", encoding="utf-8")
        bad_hook.chmod(0o644)

        ctx = PackageContext(
            package_name=pkg,
            source_dir=self.drift_root / "src" / pkg,
            render_dir=self.drift_root / "render" / pkg,
            install_dir=pkg_install_dir,
            target_dir=self.target_dir,
            drift_root=self.drift_root,
        )
        spec_non_fatal = PackageHooks.from_dict(
            {"post_install": {"command": "drift_hooks/plain_no_shebang", "failure_is_fatal": False}},
            ctx=ctx,
            tier=PackageTier.INSTALL,
        ).specs["post_install"]

        # 1. raise_on_error=False (live & dry_run) -> returns FAILED HookResult (exit_code=126) instead of raising
        res_live = execute_hook_spec(
            spec_non_fatal,
            flags=HookExecFlags(raise_on_error=False, streaming=False, dry_run=False),
        )
        self.assertEqual(res_live.status, "FAILED")
        self.assertEqual(res_live.exit_code, 126)
        self.assertIn("has no '#!' shebang", res_live.stderr)

        res_dry = execute_hook_spec(
            spec_non_fatal,
            flags=HookExecFlags(raise_on_error=False, streaming=False, dry_run=True),
        )
        self.assertEqual(res_dry.status, "FAILED")
        self.assertEqual(res_dry.exit_code, 126)

        # 2. raise_on_error=True (live & dry_run) -> raises HookExecutionError with spec.is_fatal=False preserved
        for is_dry in (False, True):
            with self.assertRaises(HookExecutionError) as cm_err:
                execute_hook_spec(
                    spec_non_fatal,
                    flags=HookExecFlags(raise_on_error=True, streaming=False, dry_run=is_dry),
                )
            self.assertFalse(cm_err.exception.is_fatal)
            self.assertEqual(cm_err.exception.hook_exit_code, 126)

    def test_load_envs_flag_and_strict_from_tier_validation_in_hooks(self) -> None:
        """Verifies HookExecFlags(load_envs=False) skips package env injection and string from_tier raises ConfigError."""
        from drift.config.package_config import PackageConfig
        from drift.hooks.lifecycle_hooks import HookExecFlags

        pkg = "pkg_env_gate"
        pkg_install_dir = self.drift_root / "install" / pkg
        hooks_dir = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        out_file = pkg_install_dir / "env_probe_out.txt"

        hook_script = hooks_dir / "post.py"
        hook_script.write_text(
            f"import os, pathlib\n"
            f"pathlib.Path({out_file.as_posix()!r}).write_text("
            f"os.environ.get('GATED_PKG_VAR', 'ABSENT'), encoding='utf-8')\n",
            encoding="utf-8",
        )
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg}"\n\n'
            f'[env.override]\nGATED_PKG_VAR = "INJECTED_VAL"\n\n'
            f'[hooks]\npost_install = "drift_hooks/post.py"\n',
            encoding="utf-8",
        )

        # 1. String from_tier rejected by run_primitive_trigger_hook
        with self.assertRaises(ConfigError) as cm_bad_tier:
            run_primitive_trigger_hook(
                self.workspace_config,
                pkg,
                "post_install",
                from_tier="install",  # type: ignore[arg-type]
            )
        self.assertIn("from_tier must be a PackageTier instance", str(cm_bad_tier.exception))

        # 2. load_envs=True injects GATED_PKG_VAR; load_envs=False leaves it ABSENT (both via trigger_hook & PackageHooks.trigger)
        res_with_env = run_primitive_trigger_hook(
            self.workspace_config,
            pkg,
            "post_install",
            from_tier=PackageTier.INSTALL,
            flags=HookExecFlags(load_envs=True, streaming=False),
        )
        self.assertEqual(res_with_env.status, "SUCCESS")
        self.assertEqual(out_file.read_text(encoding="utf-8"), "INJECTED_VAL")

        res_no_env = run_primitive_trigger_hook(
            self.workspace_config,
            pkg,
            "post_install",
            from_tier=PackageTier.INSTALL,
            flags=HookExecFlags(load_envs=False, streaming=False),
        )
        self.assertEqual(res_no_env.status, "SUCCESS")
        self.assertEqual(out_file.read_text(encoding="utf-8"), "ABSENT")
        self.assertNotIn("GATED_PKG_VAR", os.environ)

        pkg_cfg = PackageConfig.from_install_dir(pkg_install_dir, self.workspace_config)
        pkg_cfg.hooks.trigger(
            "post_install",
            flags=HookExecFlags(load_envs=False, streaming=False),
        )
        self.assertEqual(out_file.read_text(encoding="utf-8"), "ABSENT")

    def test_package_hooks_traversal_validation_and_identity_short_circuit(self) -> None:
        """Verifies internal_script_relpath traversal checks, custom flag preservation, and with_context identity."""
        from types import MappingProxyType
        from drift.config.package_context import PackageContext
        from drift.config.package_hooks import (
            HookCommand,
            HookCommandKind,
            HookSpec,
            PackageHooks,
        )

        ctx = PackageContext(
            package_name="pkg_guard",
            source_dir=self.drift_root / "src" / "pkg_guard",
            render_dir=self.drift_root / "render" / "pkg_guard",
            install_dir=self.drift_root / "install" / "pkg_guard",
            target_dir=self.target_dir,
            drift_root=self.drift_root,
        )
        parsed_hooks = PackageHooks.from_dict(
            {
                "post_install": "drift_hooks/post.sh",
                "custom": {"my_task": "drift_hooks/task.sh"},
            },
            ctx=ctx,
            tier=PackageTier.SOURCE,
        )
        spec_custom = parsed_hooks.specs["my_task"]
        self.assertTrue(spec_custom.is_custom)
        self.assertFalse(spec_custom.is_fatal)

        # Installation hooks default is_fatal=True on PackageHooks.from_dict when omitted
        spec_post = parsed_hooks.specs["post_install"]
        self.assertTrue(spec_post.is_fatal)

        # PackageHooks.create aligns valid specs to (ctx, tier); direct PackageHooks(...) enforces (ctx, tier) alignment
        aligned_install = PackageHooks.create(ctx=ctx, specs={"my_task": spec_custom}, tier=PackageTier.INSTALL)
        self.assertEqual(aligned_install.get("my_task").tier, PackageTier.INSTALL)  # type: ignore[union-attr]
        with self.assertRaises(ConfigError) as cm_desync:
            PackageHooks(
                ctx=ctx,
                specs=MappingProxyType({"my_task": spec_custom}),
                tier=PackageTier.INSTALL,
            )
        self.assertIn("tier 'source' must match PackageHooks.tier 'install'", str(cm_desync.exception))
        self.assertIn("command tier 'source' must match PackageHooks.tier 'install'", str(cm_desync.exception))

        hooks = PackageHooks.create(ctx=ctx, specs={"my_task": spec_custom}, tier=PackageTier.SOURCE)

        # 1. Identity short-circuit when context and tier are unchanged
        self.assertIs(hooks.with_context(ctx), hooks)
        self.assertIs(hooks.with_context(ctx, tier=PackageTier.SOURCE), hooks)
        self.assertIs(spec_custom.with_context(ctx, tier=PackageTier.SOURCE), spec_custom)
        self.assertIs(spec_custom.with_overrides(), spec_custom)
        self.assertIs(spec_custom.commands[0].with_overrides(), spec_custom.commands[0])

        # 2. Rejects '.' and '..' path traversal in internal_script_relpath immediately on HookCommand
        for bad_rel in (Path("."), Path("../outside.sh"), Path("sub/../../escape.sh")):
            with self.assertRaises(ConfigError):
                HookCommand(
                    raw="drift_hooks/bad.sh",
                    args=(),
                    kind=HookCommandKind.INTERNAL_SCRIPT,
                    tier=PackageTier.SOURCE,
                    ctx=ctx,
                    cwd=ctx.source_dir,
                    internal_script_relpath=bad_rel,
                )

        # 3. Rejects mismatched HookSpec.hook_name vs dict key and non-string dict key
        with self.assertRaises(ConfigError) as cm_mismatch:
            PackageHooks.create(specs={"wrong_key": spec_custom}, ctx=ctx)
        self.assertIn("does not match registry key 'wrong_key'", str(cm_mismatch.exception))

        with self.assertRaises(ConfigError) as cm_bad_key:
            PackageHooks.create(specs={123: spec_custom}, ctx=ctx)  # type: ignore[dict-item]
        self.assertIn("Hook key 123 must be a non-empty string", str(cm_bad_key.exception))

    def test_fish_and_nu_script_resolution_posix_and_win32(self) -> None:
        """Verifies shebang-less .fish/.nu/.zsh script resolution across POSIX and Windows."""
        from drift.config.package_config import PackageConfig
        from drift.hooks.lifecycle_hooks import (
            build_hook_execution_command_win32,
            resolve_execution_command,
        )

        fish_script = self.drift_hooks_dir / "setup.fish"
        fish_script.write_text("echo fish\n", encoding="utf-8")
        fish_script.chmod(0o644)

        nu_script = self.drift_hooks_dir / "setup.nu"
        nu_script.write_text("print nu\n", encoding="utf-8")
        nu_script.chmod(0o644)

        pkg = PackageConfig.from_dict(
            {
                "package": {"name": "pkg_hook"},
                "hooks": {
                    "custom": {
                        "run_fish": {"command": "drift_hooks/setup.fish", "tier": "source"},
                        "run_nu": {"command": "drift_hooks/setup.nu", "tier": "source"},
                    }
                },
            },
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )

        with patch("sys.platform", "linux"):
            fish_target, fish_argv = resolve_execution_command(
                pkg.hooks.specs["run_fish"].commands[0],
                hook_name="run_fish",
            )
            self.assertEqual(fish_target, fish_script.resolve())
            self.assertEqual(fish_argv, ["/usr/bin/env", "fish", fish_script.resolve().as_posix()])

            nu_target, nu_argv = resolve_execution_command(
                pkg.hooks.specs["run_nu"].commands[0],
                hook_name="run_nu",
            )
            self.assertEqual(nu_target, nu_script.resolve())
            self.assertEqual(nu_argv, ["/usr/bin/env", "nu", nu_script.resolve().as_posix()])

        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\hooks\setup.zsh")),
            ["zsh.exe", "C:/hooks/setup.zsh"],
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\hooks\setup.fish")),
            ["fish.exe", "C:/hooks/setup.fish"],
        )
        self.assertEqual(
            build_hook_execution_command_win32(Path(r"C:\hooks\setup.nu")),
            ["nu.exe", r"C:\hooks\setup.nu"],
        )

    def test_dry_run_preflight_collects_all_failing_steps_and_formats_multi_step_errors(self) -> None:
        """Verifies dry-run pre-flight checks evaluate every command and format all failed steps."""
        from drift.config.package_config import PackageConfig
        from drift.core.exceptions import HookExecutionError
        from drift.hooks.lifecycle_hooks import HookExecFlags, execute_hook_spec

        bad_first = self.drift_hooks_dir / "bad_first.rb"
        bad_first.write_text("puts 'no shebang'\n", encoding="utf-8")
        bad_first.chmod(0o644)

        present_script = self.drift_hooks_dir / "ok_step.sh"
        present_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        present_script.chmod(0o755)

        bad_third = self.drift_hooks_dir / "bad_third.pl"
        bad_third.write_text("print 'no shebang';\n", encoding="utf-8")
        bad_third.chmod(0o644)

        if sys.platform == "win32":
            return

        pkg = PackageConfig.from_dict(
            {
                "package": {"name": "pkg_hook"},
                "hooks": {
                    "post_install": {
                        "command": [
                            bad_first.as_posix(),
                            "drift_hooks/ok_step.sh",
                            bad_third.as_posix(),
                        ],
                        "preflight_check": True,
                        "failure_is_fatal": True,
                    }
                },
            },
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        spec = pkg.hooks.specs["post_install"].with_overrides(cwd=self.src_pkg_dir)

        # 1. raise_on_error=False returns FAILED HookResult containing both failed preflight steps
        res = execute_hook_spec(
            spec,
            flags=HookExecFlags(dry_run=True, raise_on_error=False, streaming=False),
        )
        self.assertEqual(res.status, "FAILED")
        self.assertEqual(len(res.steps), 2)
        self.assertIn("bad_first.rb", res.error_message or "")
        self.assertIn("bad_third.pl", res.error_message or "")

        # 2. raise_on_error=True raises HookExecutionError whose message includes all failed steps
        with self.assertRaises(HookExecutionError) as cm_err:
            execute_hook_spec(
                spec,
                flags=HookExecFlags(dry_run=True, raise_on_error=True, streaming=False),
            )
        self.assertTrue(cm_err.exception.is_fatal)
        self.assertIn("bad_first.rb", cm_err.exception.message)
        self.assertIn("bad_third.pl", cm_err.exception.message)

    def test_custom_hook_default_tier_dispatch_and_cli_from_override(self) -> None:
        """Verifies custom hook `tier` controls default `drift hook` dispatch with 2-pass idempotency and `--from` override."""
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry
        from drift.core.constants import PackageTier
        from drift.hooks.lifecycle_hooks import HookExecFlags
        from drift.primitives.render_repo import render_package
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install

        self.workspace_config.render_engine_configs = RenderEngineRegistry([
            RenderEngineConfig(name="envst", suffix="envst", render_command=("internal",)),
        ])

        pkg_dir = self.drift_root / "src" / "pkg_custom_tiers"
        hooks_dir = pkg_dir / "drift_hooks"
        hooks_dir.mkdir(parents=True)

        # Templated custom hook for SOURCE tier (2-pass cold/warm verification)
        src_tmpl = hooks_dir / "gen_src.sh.envst"
        src_tmpl.write_text(
            "#!/bin/sh\necho \"TIER=\\${drift_hook_tier}:${CUSTOM_MSG}\" > custom_tier_trace.txt\n",
            encoding="utf-8",
        )
        src_tmpl.chmod(0o755)

        stage_hook = hooks_dir / "inspect_stage.sh"
        stage_hook.write_text(
            "#!/bin/sh\necho \"TIER=${drift_hook_tier}\" > stage_trace.txt\n",
            encoding="utf-8",
        )
        stage_hook.chmod(0o755)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            f"""
[package]
name = "pkg_custom_tiers"
target_directory = "{self.target_dir.as_posix()}"

[env.override]
CUSTOM_MSG = "hello_custom"

[hooks.custom.src_task]
tier = "source"
command = "drift_hooks/gen_src.sh"

[hooks.custom.render_task]
tier = "render"
command = "drift_hooks/inspect_stage.sh"

[hooks.custom.install_task]
command = "drift_hooks/inspect_stage.sh"
""",
            encoding="utf-8",
        )

        # 1. Before staging into install/, custom hooks without --from require the INSTALL tier (Option 2A: zero fallback)
        for hook_name in ("src_task", "render_task", "install_task"):
            with self.assertRaises(FileNotFoundError) as cm_not_installed:
                run_primitive_trigger_hook(self.workspace_config, "pkg_custom_tiers", hook_name)
            self.assertIn("is not installed in the state database", str(cm_not_installed.exception))

        # 2. Explicit --from source runs src_task without render/ or install/ pre-existing (Pass 1 cold + Pass 2 warm)
        res_src_pass1 = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_custom_tiers",
            "src_task",
            from_tier=PackageTier.SOURCE,
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res_src_pass1.status, "SUCCESS")
        self.assertEqual(res_src_pass1.tier, PackageTier.SOURCE)
        compiled_pkg_cfg = self.workspace_config.render_path / "pkg_custom_tiers" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME
        self.assertTrue(compiled_pkg_cfg.is_file())
        render_hooks_dir = self.workspace_config.render_path / "pkg_custom_tiers" / DRIFT_INTERNAL_DIR_NAME / "hooks"
        compiled_src_hook = render_hooks_dir / "gen_src.sh"
        self.assertTrue(compiled_src_hook.is_file())
        mtime_pass1 = compiled_src_hook.stat().st_mtime_ns
        trace_file = render_hooks_dir / "custom_tier_trace.txt"
        self.assertEqual(trace_file.read_text(encoding="utf-8").strip(), "TIER=source:hello_custom")

        res_src_pass2 = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_custom_tiers",
            "src_task",
            from_tier=PackageTier.SOURCE,
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res_src_pass2.status, "SUCCESS")
        self.assertEqual(compiled_src_hook.stat().st_mtime_ns, mtime_pass1)

        # 3. Render full package; explicit --from render runs render_task while omitted --from still requires INSTALL
        render_package(self.workspace_config, pkg_dir)
        with self.assertRaises(FileNotFoundError):
            run_primitive_trigger_hook(self.workspace_config, "pkg_custom_tiers", "render_task")

        res_render_explicit = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_custom_tiers",
            "render_task",
            from_tier=PackageTier.RENDER,
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res_render_explicit.status, "SUCCESS")
        self.assertEqual(res_render_explicit.tier, PackageTier.RENDER)
        self.assertEqual(
            (render_hooks_dir / "stage_trace.txt").read_text(encoding="utf-8").strip(),
            "TIER=render",
        )

        # 4. CLI --from source overrides custom hook tier before staging
        from drift.primitives.workspace_repair import repair_drift_workspace

        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "drift_workspace.toml").write_text(
            '[workspace]\nsource_directory = "src"\n[packages.enable]\npkg_custom_tiers = true\n'
            '[render.envst]\nsuffix = "envst"\nrender_command = ["internal"]\n',
            encoding="utf-8",
        )
        repair_drift_workspace(self.drift_root)

        stdout_override = StringIO()
        with patch("sys.stdout", stdout_override), patch("sys.stderr", StringIO()):
            main(["-C", self.drift_root.as_posix(), "hook", "pkg_custom_tiers", "install_task", "--from", "source"])
        self.assertIn("Successfully executed hook 'install_task' for package 'pkg_custom_tiers'", stdout_override.getvalue())
        self.assertEqual((render_hooks_dir / "stage_trace.txt").read_text(encoding="utf-8").strip(), "TIER=source")

        # 5. Once staged into install/, omitted --from loads config from INSTALL and dispatches each custom hook's default_tier
        run_primitive_4_stage_render_to_install(self.workspace_config, ["pkg_custom_tiers"])
        install_hooks_dir = self.workspace_config.install_path / "pkg_custom_tiers" / DRIFT_INTERNAL_DIR_NAME / "hooks"
        stdout_default = StringIO()
        with patch("sys.stdout", stdout_default), patch("sys.stderr", StringIO()):
            run_argparse_cli(["-C", self.drift_root.as_posix(), "hook", "pkg_custom_tiers", "install_task"])
        self.assertIn("Successfully executed hook 'install_task' for package 'pkg_custom_tiers'", stdout_default.getvalue())
        self.assertEqual((install_hooks_dir / "stage_trace.txt").read_text(encoding="utf-8").strip(), "TIER=install")

        res_src_from_install_cfg = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_custom_tiers",
            "src_task",
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res_src_from_install_cfg.status, "SUCCESS")
        self.assertEqual(res_src_from_install_cfg.tier, PackageTier.SOURCE)

        res_render_from_install_cfg = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_custom_tiers",
            "render_task",
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res_render_from_install_cfg.status, "SUCCESS")
        self.assertEqual(res_render_from_install_cfg.tier, PackageTier.RENDER)

        # 6. Zero cross-tier fallback: un-staged custom hook in src/ fails without --from source,
        #    and removed custom hook in src/ still runs from install/ while failing under --from source
        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "pkg_custom_tiers"\ntarget_directory = "{self.target_dir.as_posix()}"\n'
            '[env.override]\nCUSTOM_MSG = "hello_custom"\n\n[hooks.custom.src_only_new]\ntier = "source"\ncommand = "drift_hooks/inspect_stage.sh"\n',
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError) as cm_unrendered:
            run_primitive_trigger_hook(self.workspace_config, "pkg_custom_tiers", "src_only_new")
        self.assertIn("No 'src_only_new' hook configured", str(cm_unrendered.exception))
        res_src_only_explicit = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_custom_tiers",
            "src_only_new",
            from_tier=PackageTier.SOURCE,
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res_src_only_explicit.tier, PackageTier.SOURCE)

        res_installed_preserved = run_primitive_trigger_hook(
            self.workspace_config,
            "pkg_custom_tiers",
            "install_task",
            flags=HookExecFlags(streaming=False),
        )
        self.assertEqual(res_installed_preserved.status, "SUCCESS")
        self.assertEqual(res_installed_preserved.tier, PackageTier.INSTALL)
        with self.assertRaises(ConfigError) as cm_removed_src:
            run_primitive_trigger_hook(
                self.workspace_config,
                "pkg_custom_tiers",
                "install_task",
                from_tier=PackageTier.SOURCE,
            )
        self.assertIn("No 'install_task' hook configured", str(cm_removed_src.exception))

    def test_render_package_compiles_hook_dynamically_generated_by_prepare_source(self) -> None:
        """Verifies render_package refreshes .drift/hooks/ after prepare_source generates a post_render hook."""
        from drift.render.render_package import render_package

        pkg_dir = self.drift_root / "src" / "pkg_dyn_render"
        hooks_dir = pkg_dir / "drift_hooks"
        hooks_dir.mkdir(parents=True)
        marker = self.drift_root / "dyn_post_render_ran.txt"

        gen_script = hooks_dir / "gen_post.sh"
        gen_script.write_text(
            f'#!/bin/sh\ncat << \'EOF\' > "{(hooks_dir / "dyn_post.sh").as_posix()}"\n'
            f'#!/bin/sh\necho "DYN_POST_OK" > "{marker.as_posix()}"\nEOF\n'
            f'chmod +x "{(hooks_dir / "dyn_post.sh").as_posix()}"\n',
            encoding="utf-8",
        )
        gen_script.chmod(0o755)

        (pkg_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            f"""
[package]
name = "pkg_dyn_render"
target_directory = "{self.target_dir.as_posix()}"

[hooks]
prepare_source = "drift_hooks/gen_post.sh"
post_render = "drift_hooks/dyn_post.sh"
""",
            encoding="utf-8",
        )
        (pkg_dir / "payload.txt").write_text("hello\n", encoding="utf-8")

        res = render_package(self.workspace_config, pkg_dir)
        self.assertEqual(res.status, "SUCCESS")
        self.assertTrue(marker.is_file())
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "DYN_POST_OK")

    def test_execute_hook_spec_with_disabled_timeout(self) -> None:
        """Verifies hooks configured with timeout = false / -1 / 'none' / 'disable' execute with timeout=None."""
        from drift.config.package_context import PackageContext
        from drift.config.package_hooks import HookSpec
        from drift.hooks.lifecycle_hooks import execute_hook_spec

        pkg_install = self.drift_root / "install" / "pkg_no_timeout"
        hooks_dir = pkg_install / DRIFT_INTERNAL_DIR_NAME / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        out_file = pkg_install / "done.txt"
        script = hooks_dir / "task.py"
        script.write_text(
            f"import pathlib\npathlib.Path({out_file.as_posix()!r}).write_text('OK', encoding='utf-8')\n",
            encoding="utf-8",
        )

        ctx = PackageContext(
            package_name="pkg_no_timeout",
            source_dir=self.drift_root / "src" / "pkg_no_timeout",
            render_dir=self.drift_root / "render" / "pkg_no_timeout",
            install_dir=pkg_install,
            target_dir=self.target_dir,
            drift_root=self.drift_root,
        )
        spec = PackageHooks.from_dict(
            {"post_install": {"command": "drift_hooks/task.py", "timeout": -1}},
            ctx=ctx,
            tier=PackageTier.INSTALL,
        ).specs["post_install"]
        self.assertIsNone(spec.timeout)

        with patch("drift.hooks.lifecycle_hooks.run_command", wraps=__import__("drift.utils.process_utils", fromlist=["run_command"]).run_command) as spy_run:
            res = execute_hook_spec(spec, flags=HookExecFlags(streaming=False))
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(out_file.read_text(encoding="utf-8"), "OK")
        self.assertIsNone(spy_run.call_args.kwargs.get("timeout"))

    def test_package_hooks_trigger_source_tier_compiles_templates_automatically(self) -> None:
        """Verifies PackageHooks.trigger(..., tier=PackageTier.SOURCE) compiles templated source hooks on the fly."""
        from drift.config.package_config import PackageConfig
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry

        self.workspace_config.render_engine_configs = RenderEngineRegistry([
            RenderEngineConfig(name="envst", suffix="envst", render_command=("internal",)),
        ])
        pkg = "pkg_src_trigger_tmpl"
        pkg_src = self.drift_root / "src" / pkg
        hooks_src = pkg_src / "drift_hooks"
        hooks_src.mkdir(parents=True, exist_ok=True)
        out_marker = self.drift_root / "src_trigger_marker.txt"

        tmpl_hook = hooks_src / "gen.envst.py"
        tmpl_hook.write_text(
            f"import pathlib\npathlib.Path({out_marker.as_posix()!r}).write_text('${{GREETING}}', encoding='utf-8')\n",
            encoding="utf-8",
        )
        (pkg_src / "drift_package.toml").write_text(
            '[package]\nname = "pkg_src_trigger_tmpl"\n'
            '[env.default]\nGREETING = "COMPILED_BY_TRIGGER"\n'
            '[hooks.custom.gen]\ntier = "source"\ncommand = "drift_hooks/gen.py"\n',
            encoding="utf-8",
        )

        pkg_cfg = PackageConfig.from_source_dir(pkg_src, self.workspace_config)
        res = pkg_cfg.hooks.trigger("gen", flags=HookExecFlags(streaming=False))
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(out_marker.read_text(encoding="utf-8"), "COMPILED_BY_TRIGGER")

    @unittest.skipIf(sys.platform == "win32", "POSIX executable permission bits")
    def test_in_dag_source_hook_permission_normalization_and_cache_hit(self) -> None:
        """Verifies IndependentFileNode.digest updates source hook permissions before Merkle hashing and recovers +x without re-rendering."""
        from drift.config.package_config import PackageConfig
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry
        from drift.config.workspace_config import SettingsConfig
        from drift.core.file_action import FileActionType
        from drift.render.render_hooks import render_hooks

        self.workspace_config.render_engine_configs = RenderEngineRegistry([
            RenderEngineConfig(name="envst", suffix="envst", render_command=("internal",)),
        ])
        pkg = "pkg_in_dag_chmod"
        pkg_src = self.drift_root / "src" / pkg
        hooks_src = pkg_src / "drift_hooks"
        hooks_src.mkdir(parents=True, exist_ok=True)

        tmpl_hook = hooks_src / "run.envst.sh"
        tmpl_hook.write_text("#!/bin/sh\necho '${VAL}'\n", encoding="utf-8")
        tmpl_hook.chmod(0o644)
        helper_file = hooks_src / "helper.txt"
        helper_file.write_text("static helper\n", encoding="utf-8")
        helper_file.chmod(0o644)

        (pkg_src / "drift_package.toml").write_text(
            '[package]\nname = "pkg_in_dag_chmod"\n'
            '[env.default]\nVAL = "OK"\n'
            '[hooks]\npost_install = "drift_hooks/run.sh"\n',
            encoding="utf-8",
        )
        pkg_cfg = PackageConfig.from_source_dir(pkg_src, self.workspace_config)
        settings_exec = SettingsConfig(ensure_hooks_executable_in_src=True)

        # Dry-run never mutates source or render permissions
        res_dry = render_hooks(
            pkg_cfg.hooks,
            self.workspace_config.render_cache,
            settings=settings_exec,
            dry_run=True,
            silent=True,
        )
        self.assertEqual([a.action_type for a in res_dry.actions], [FileActionType.CREATE_COPY, FileActionType.RENDER_ITEM])
        self.assertFalse(bool(tmpl_hook.stat().st_mode & 0o111))

        # Pass 1 (Cold): normalizes configured source template to 0o755 before hashing, leaves helper at 0o644
        res_cold = render_hooks(
            pkg_cfg.hooks,
            self.workspace_config.render_cache,
            settings=settings_exec,
            silent=True,
        )
        self.assertTrue(bool(tmpl_hook.stat().st_mode & 0o111))
        self.assertFalse(bool(helper_file.stat().st_mode & 0o111))
        self.assertEqual(res_cold.rendered_count, 2)

        # Pass 2 (Warm): 100% cache hit (SKIP_IDENTICAL)
        res_warm = render_hooks(
            pkg_cfg.hooks,
            self.workspace_config.render_cache,
            settings=settings_exec,
            silent=True,
        )
        self.assertEqual([a.action_type for a in res_warm.actions], [FileActionType.SKIP_IDENTICAL, FileActionType.SKIP_IDENTICAL])

        # Stripping +x on source template: IndependentFileNode.digest restores 0o755 before hashing -> lockfile SKIP_IDENTICAL without re-rendering!
        tmpl_hook.chmod(0o644)
        res_recover = render_hooks(
            pkg_cfg.hooks,
            self.workspace_config.render_cache,
            settings=settings_exec,
            silent=True,
        )
        self.assertTrue(bool(tmpl_hook.stat().st_mode & 0o111))
        self.assertEqual([a.action_type for a in res_recover.actions], [FileActionType.SKIP_IDENTICAL, FileActionType.SKIP_IDENTICAL])

    def test_execute_hook_spec_scopes_package_envs_directly(self) -> None:
        """Verifies execute_hook_spec injects explicit subprocess package envs when load_envs=True and skips when load_envs=False."""
        from drift.hooks.lifecycle_hooks import execute_hook_spec

        pkg_src = self.drift_root / "src" / "pkg_direct_exec_envs"
        hooks_dir = pkg_src / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        probe_py = hooks_dir / "probe.py"
        probe_py.write_text(
            "import os\nprint(os.environ.get('DIRECT_EXEC_ENV_KEY', 'MISSING'))\n",
            encoding="utf-8",
        )
        (pkg_src / "drift_package.toml").write_text(
            '[package]\nname = "pkg_direct_exec_envs"\n'
            '[env.override]\nDIRECT_EXEC_ENV_KEY = "SCOPED_OK"\n'
            '[hooks]\nprobe = "drift_hooks/probe.py"\n',
            encoding="utf-8",
        )
        pkg_cfg = PackageConfig.from_source_dir(pkg_src, self.workspace_config)
        spec = pkg_cfg.hooks.specs["probe"]
        self.assertNotIn("DIRECT_EXEC_ENV_KEY", os.environ)

        # 1. Direct execute_hook_spec with load_envs=True injects [env.override] and restores os.environ afterward
        res_loaded = execute_hook_spec(spec, flags=HookExecFlags(load_envs=True, streaming=False))
        self.assertEqual(res_loaded.status, "SUCCESS")
        self.assertEqual(res_loaded.stdout.strip(), "SCOPED_OK")
        self.assertNotIn("DIRECT_EXEC_ENV_KEY", os.environ)

        # 2. Direct execute_hook_spec with load_envs=False leaves [env.override] unloaded
        res_skipped = execute_hook_spec(spec, flags=HookExecFlags(load_envs=False, streaming=False))
        self.assertEqual(res_skipped.status, "SUCCESS")
        self.assertEqual(res_skipped.stdout.strip(), "MISSING")
        self.assertNotIn("DIRECT_EXEC_ENV_KEY", os.environ)

    def test_custom_hook_default_source_tier_desync_raises_config_error(self) -> None:
        """Verifies trigger_hook raises ConfigError when install/ declares a custom hook with tier='source' that was deleted from src/."""
        from drift.hooks.trigger_hook import run_primitive_trigger_hook

        pkg = "pkg_custom_desync"
        pkg_src = self.drift_root / "src" / pkg
        pkg_inst = self.drift_root / "install" / pkg
        (pkg_src / "drift_hooks").mkdir(parents=True, exist_ok=True)
        (pkg_inst / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        # install/ still has [hooks.custom.dev_sync] tier = "source", while src/ removed it!
        (pkg_inst / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg}"\n[hooks.custom.dev_sync]\ntier = "source"\ncommand = "drift_hooks/sync.py"\n',
            encoding="utf-8",
        )
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg}"\n',
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError) as cm:
            run_primitive_trigger_hook(self.workspace_config, pkg, "dev_sync", from_tier=None)
        self.assertIn("dev_sync", str(cm.exception))

    def test_missing_system_binary_hint_and_dry_run_source_templated_custom_hook(self) -> None:
        """Regression tests (P0-5 & P0-6):
        - Missing system binary preflight hint uses canonical singular `binary = [...]`.
        - Dry-run on a non-DRY_RUN_ENABLED_HOOKS SOURCE-tier templated custom hook (`sync.sh.envst`, 0o644) skips cleanly.
        """
        from drift.hooks.lifecycle_hooks import execute_source_hook_spec

        # P0-5: Missing binary preflight error hint uses singular `binary = [...]`
        hooks_bin = make_package_hooks(
            {"post_install": {"command": "definitely_missing_drift_bin_xyz --flag", "preflight_check": True}},
            package_name="pkg_hook",
            workspace_config=self.workspace_config,
        )
        missing = hooks_bin.check_missing_hooks()
        self.assertEqual(len(missing), 1)
        self.assertIn('binary = ["definitely_missing_drift_bin_xyz"]', missing[0][2])
        self.assertNotIn("binaries =", missing[0][2])

        # P0-6: Dry-run SOURCE-tier templated custom hook (0o644, no shebang) skips instead of raising exit-126 error
        from drift.config.render_engine_config import RenderEngineConfig, RenderEngineRegistry

        ws_with_envst = WorkspaceConfig(
            drift_root=self.drift_root,
            workspace=WorkspaceSectionConfig(default_target_directory=self.target_dir),
            render_engine_configs=RenderEngineRegistry(
                (RenderEngineConfig(name="envsubst", suffix="envst", render_command=("internal",)),)
            ),
            packages_enable={"pkg_src_tmpl_dryrun": True},
            packages_enable_default=False,
        )
        pkg_src = self.drift_root / "src" / "pkg_src_tmpl_dryrun"
        hooks_dir = pkg_src / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        tmpl_hook = hooks_dir / "sync.sh.envst"
        tmpl_hook.write_text("echo ${GREETING}\n", encoding="utf-8")
        if sys.platform != "win32":
            tmpl_hook.chmod(0o644)
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_src_tmpl_dryrun"\n'
            '[env.default]\nGREETING = "hi"\n'
            '[hooks.custom.sync]\ntier = "source"\ncommand = "drift_hooks/sync.sh"\n',
            encoding="utf-8",
        )
        pkg_cfg = PackageConfig.from_source_dir(pkg_src, ws_with_envst)
        sync_spec = pkg_cfg.hooks.specs["sync"]
        res_dry = execute_source_hook_spec(
            hooks=pkg_cfg.hooks,
            spec=sync_spec,
            render_cache=ws_with_envst.render_cache,
            flags=HookExecFlags(dry_run=True, streaming=False),
        )
        self.assertEqual(res_dry.status, "SKIPPED")

        # Real execution compiles sync.sh.envst -> .drift/hooks/sync.sh (0o755) and succeeds
        res_live = execute_source_hook_spec(
            hooks=pkg_cfg.hooks,
            spec=sync_spec,
            render_cache=ws_with_envst.render_cache,
            flags=HookExecFlags(dry_run=False, streaming=False),
        )
        self.assertEqual(res_live.status, "SUCCESS")
        self.assertEqual(res_live.stdout.strip(), "hi")

    def test_hook_result_hook_path_uses_executable_path_across_interpreter_wrappers(self) -> None:
        """Verifies HookResult.hook_path returns executable_path POSIX path(s) even when wrapped by an interpreter."""
        from drift.core.constants import PackageTier
        from drift.models.workspace_models import CommandStepResult, HookResult

        tier_dir = (self.drift_root / "install" / "pkg_hook").resolve()
        script_a = tier_dir / ".drift" / "hooks" / "health.sh"
        script_b = tier_dir / ".drift" / "hooks" / "cleanup.ps1"

        # 0 steps -> None
        empty_res = HookResult.skipped("pkg_hook", "health", PackageTier.INSTALL, tier_dir)
        self.assertIsNone(empty_res.hook_path)

        # Single step wrapped in Windows bash.exe interpreter -> still returns script_a.as_posix()
        wrapped_res = HookResult(
            package="pkg_hook",
            hook_name="health",
            tier=PackageTier.INSTALL,
            package_tier_dir=tier_dir,
            steps=[
                CommandStepResult(
                    executable_path=script_a,
                    command=("bash.exe", script_a.as_posix()),
                    cwd=script_a.parent,
                )
            ],
        )
        self.assertEqual(wrapped_res.hook_path, script_a.as_posix())
        self.assertEqual(wrapped_res.steps[0].display_command, f"bash.exe {script_a.as_posix()}")

        # Multi-step wrapped hooks -> semicolon-joined executable POSIX paths
        multi_res = HookResult(
            package="pkg_hook",
            hook_name="post_install",
            tier=PackageTier.INSTALL,
            package_tier_dir=tier_dir,
            steps=[
                CommandStepResult(
                    executable_path=script_a,
                    command=("bash.exe", script_a.as_posix(), "--flag"),
                    cwd=script_a.parent,
                ),
                CommandStepResult(
                    executable_path=script_b,
                    command=("powershell.exe", "-NoProfile", "-File", script_b.as_posix()),
                    cwd=script_b.parent,
                ),
            ],
        )
        self.assertEqual(multi_res.hook_path, f"{script_a.as_posix()}; {script_b.as_posix()}")

    def test_lifecycle_hook_zero_os_environ_mutation_path_lookup_and_masked_debug_log(self) -> None:
        """Verifies hooks resolve custom PATH binaries, never mutate parent os.environ, and emit one masked Env diff debug log."""
        from io import StringIO
        from unittest.mock import patch
        from drift.core.constants import set_test_mode
        from drift.hooks.lifecycle_hooks import execute_hook_spec, execute_source_hook_spec

        custom_bin_dir = self.drift_root / "custom_hook_bin"
        custom_bin_dir.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            bin_name = "drift_custom_hook_tool.cmd"
            bin_path = custom_bin_dir / bin_name
            bin_path.write_text(
                "@echo off\n"
                "if \"%HOOK_API_TOKEN%\"==\"hook_secret_xyz_789\" (\n"
                "  echo TOOL_RAN=%CUSTOM_HOOK_VAR%^|SECRET_MATCH^|%drift_hook_name%\n"
                ") else (\n"
                "  echo TOOL_RAN=%CUSTOM_HOOK_VAR%^|SECRET_MISMATCH^|%drift_hook_name%\n"
                ")\n",
                encoding="utf-8",
            )
        else:
            bin_name = "drift_custom_hook_tool"
            bin_path = custom_bin_dir / bin_name
            bin_path.write_text(
                "#!/bin/sh\n"
                "if [ \"${HOOK_API_TOKEN}\" = \"hook_secret_xyz_789\" ]; then\n"
                "  echo \"TOOL_RAN=${CUSTOM_HOOK_VAR}|SECRET_MATCH|${drift_hook_name}\"\n"
                "else\n"
                "  echo \"TOOL_RAN=${CUSTOM_HOOK_VAR}|SECRET_MISMATCH|${drift_hook_name}\"\n"
                "fi\n",
                encoding="utf-8",
            )
            bin_path.chmod(0o755)

        from drift.utils.toml_utils import escape_toml_string

        pkg_src = self.drift_root / "src" / "pkg_zero_env_mut"
        pkg_src.mkdir(parents=True, exist_ok=True)
        augmented_path = f"{custom_bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        (pkg_src / "drift_package.toml").write_text(
            '[package]\nname = "pkg_zero_env_mut"\n'
            '[env.override]\n'
            'CUSTOM_HOOK_VAR = "from_override"\n'
            f'PATH = "{escape_toml_string(augmented_path)}"\n'
            '[env.secrets]\n'
            'HOOK_API_TOKEN = "hook_secret_xyz_789"\n'
            '[hooks]\n'
            f'post_install = "{bin_name}"\n'
            f'prepare_source = "{bin_name}"\n',
            encoding="utf-8",
        )

        pkg_cfg = PackageConfig.from_source_dir(pkg_src, self.workspace_config)
        spec_install = pkg_cfg.hooks.specs["post_install"]
        spec_src = pkg_cfg.hooks.specs["prepare_source"]
        orig_path = os.environ.get("PATH")

        # 1. Dry-run preflight resolves SYSTEM_BINARY from package PATH without mutating parent os.environ
        dry_res = execute_hook_spec(spec_install, flags=HookExecFlags(dry_run=True, streaming=False))
        self.assertEqual(dry_res.status, "SKIPPED")
        self.assertEqual(os.environ.get("PATH"), orig_path)
        self.assertNotIn("CUSTOM_HOOK_VAR", os.environ)
        self.assertNotIn("HOOK_API_TOKEN", os.environ)

        # 2. Live execution via execute_source_hook_spec passes explicit env= with zero parent os.environ mutation
        parent_env_snapshot_during_run = {}
        real_run_command = __import__("drift.utils.process_utils", fromlist=["run_command"]).run_command

        def _spy_run_command(cmd, *args, **kwargs):
            parent_env_snapshot_during_run["CUSTOM_HOOK_VAR"] = os.environ.get("CUSTOM_HOOK_VAR")
            parent_env_snapshot_during_run["HOOK_API_TOKEN"] = os.environ.get("HOOK_API_TOKEN")
            parent_env_snapshot_during_run["drift_hook"] = os.environ.get("drift_hook")
            parent_env_snapshot_during_run["PATH"] = os.environ.get("PATH")
            return real_run_command(cmd, *args, **kwargs)

        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()), \
                 patch("drift.hooks.lifecycle_hooks.run_command", side_effect=_spy_run_command):
                with self.assertLogs("drift", level="DEBUG") as cm_logs:
                    live_res = execute_source_hook_spec(
                        pkg_cfg.hooks,
                        spec_src,
                        flags=HookExecFlags(streaming=False),
                    )
            self.assertEqual(live_res.status, "SUCCESS")
            self.assertIn("TOOL_RAN=from_override|SECRET_MATCH|prepare_source", live_res.stdout)

            # Parent os.environ stayed 100% untouched even while hook subprocess was being launched
            self.assertIsNone(parent_env_snapshot_during_run["CUSTOM_HOOK_VAR"])
            self.assertIsNone(parent_env_snapshot_during_run["HOOK_API_TOKEN"])
            self.assertIsNone(parent_env_snapshot_during_run["drift_hook"])
            self.assertEqual(parent_env_snapshot_during_run["PATH"], orig_path)

            # Consolidated masked debug log emitted once, zero raw secret leak, zero per-var load/unload spam
            log_text = "\n".join(cm_logs.output)
            diff_lines = [l for l in cm_logs.output if "[External] Env diff" in l]
            self.assertEqual(len(diff_lines), 1)
            self.assertIn("'HOOK_API_TOKEN': '****'", diff_lines[0])
            self.assertIn("'CUSTOM_HOOK_VAR': 'from_override'", diff_lines[0])
            self.assertIn("'drift_hook': '1'", diff_lines[0])
            self.assertNotIn("hook_secret_xyz_789", log_text)
            self.assertNotIn("Environment variable loaded:", log_text)
            self.assertNotIn("Environment variable unloaded:", log_text)
        finally:
            set_test_mode(True, enable_logging=False)

    def test_hook_secret_override_overlap_pager_collision_and_empty_env_path(self) -> None:
        """Verifies secret+override & PAGER Tier 2.5 collision masking across reload, load_envs=False, and explicit env={} PATH lookup."""
        from io import StringIO
        from unittest.mock import patch
        from drift.config.package_hooks import HookCommand
        from drift.config.workspace_config import WorkspaceConfig
        from drift.core.constants import set_test_mode
        from drift.core.exceptions import HookBinaryMissingError
        from drift.hooks.lifecycle_hooks import execute_hook_spec, resolve_execution_command
        from drift.render.render_package import render_package

        # 1. Configure workspace secrets.env and package with secret+override + Tier 2.5 PAGER/GIT_PAGER collisions
        cfg_dir = self.drift_root / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "secrets.env").write_text(
            "WS_HOOK_SEC=ws_hook_raw_111\n",
            encoding="utf-8",
        )
        (cfg_dir / "drift_workspace.toml").write_text(
            '[workspace]\n'
            '[packages.enable]\n'
            'pkg_hook_overlap = true\n'
            '[secrets]\n'
            'secrets_file = "secrets.env"\n',
            encoding="utf-8",
        )
        ws_cfg = WorkspaceConfig.from_workspace_dir(self.drift_root)

        pkg_src = self.drift_root / "src" / "pkg_hook_overlap"
        hooks_dir = pkg_src / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        py_exe = Path(sys.executable).as_posix()
        check_script = hooks_dir / "check_env.py"
        check_script.write_text(
            "import os\n"
            "print(\n"
            "    'WS=' + ('OK' if os.environ.get('WS_HOOK_SEC') == 'ws_override_val' else os.environ.get('WS_HOOK_SEC', 'UNSET'))\n"
            "    + '|PKG=' + ('OK' if os.environ.get('PKG_HOOK_SEC') == 'pkg_override_val' else os.environ.get('PKG_HOOK_SEC', 'UNSET'))\n"
            "    + '|PAGER=' + ('OK' if os.environ.get('PAGER') == 'override_pager_val' else os.environ.get('PAGER', 'UNSET'))\n"
            "    + '|GIT_PAGER=' + os.environ.get('GIT_PAGER', 'UNSET')\n"
            ")\n",
            encoding="utf-8",
        )
        (pkg_src / "drift_package.toml").write_text(
            '[package]\nname = "pkg_hook_overlap"\n'
            '[env.secrets]\n'
            'PKG_HOOK_SEC = "pkg_hook_raw_222"\n'
            'PAGER = "secret_pager_raw_333"\n'
            'GIT_PAGER = "secret_git_pager_444"\n'
            '[env.override]\n'
            'WS_HOOK_SEC = "ws_override_val"\n'
            'PKG_HOOK_SEC = "pkg_override_val"\n'
            'PAGER = "override_pager_val"\n'
            '[hooks]\n'
            f'post_install = "{py_exe} {check_script.as_posix()}"\n',
            encoding="utf-8",
        )

        # Render package and reload compiled .drift/drift_package.toml (mirroring staged install/ reload)
        render_res = render_package(ws_cfg, pkg_src)
        self.assertEqual(render_res.status, "SUCCESS")
        reloaded_cfg = PackageConfig.from_render_dir(ws_cfg.render_path / "pkg_hook_overlap", ws_cfg)
        reloaded_spec = reloaded_cfg.hooks.specs["post_install"]

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"WS_HOOK_SEC", "PKG_HOOK_SEC", "GIT_PAGER"}
        }
        clean_env["PAGER"] = "host_pager_raw"

        set_test_mode(True, enable_logging=True)
        try:
            with patch.dict(os.environ, clean_env, clear=True), \
                 patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                with self.assertLogs("drift", level="DEBUG") as cm_logs:
                    live_res = execute_hook_spec(reloaded_spec, flags=HookExecFlags(streaming=False))
            self.assertEqual(live_res.status, "SUCCESS")
            # Runtime: Tier 1 override wins for WS_HOOK_SEC, PKG_HOOK_SEC, and PAGER (not clobbered to 'cat'),
            # while Tier 2.5 GIT_PAGER='cat' beats Tier 4 [env.secrets].
            self.assertIn("WS=OK|PKG=OK|PAGER=OK|GIT_PAGER=cat", live_res.stdout)

            log_text = "\n".join(cm_logs.output)
            diff_lines = [l for l in cm_logs.output if "[External] Env diff" in l]
            self.assertEqual(len(diff_lines), 1, diff_lines)
            for masked_key in ("WS_HOOK_SEC", "PKG_HOOK_SEC", "PAGER", "GIT_PAGER"):
                self.assertIn(f"'{masked_key}': '****'", diff_lines[0])
            for forbidden in (
                "ws_hook_raw_111",
                "ws_override_val",
                "pkg_hook_raw_222",
                "pkg_override_val",
                "host_pager_raw",
                "secret_pager_raw_333",
                "override_pager_val",
                "secret_git_pager_444",
            ):
                self.assertNotIn(forbidden, log_text)
        finally:
            set_test_mode(True, enable_logging=False)

        # 2. load_envs=False leaves package overrides & secrets unset in child while keeping host os.environ clean
        no_env_res = execute_hook_spec(
            reloaded_spec,
            flags=HookExecFlags(streaming=False, load_envs=False),
        )
        self.assertEqual(no_env_res.status, "SUCCESS")
        self.assertIn("WS=UNSET|PKG=UNSET|", no_env_res.stdout)
        self.assertNotIn("WS_HOOK_SEC", os.environ)
        self.assertNotIn("PKG_HOOK_SEC", os.environ)

        # 3. resolve_execution_command with explicit env={} must NOT fall back to host os.environ["PATH"]
        probe_bin_dir = self.drift_root / "probe_empty_env_bin"
        probe_bin_dir.mkdir(parents=True, exist_ok=True)
        probe_bin_name = "drift_probe_path_tool.cmd" if sys.platform == "win32" else "drift_probe_path_tool"
        probe_bin_path = probe_bin_dir / probe_bin_name
        probe_bin_path.write_text("@echo off\necho ok\n" if sys.platform == "win32" else "#!/bin/sh\necho ok\n", encoding="utf-8")
        if sys.platform != "win32":
            probe_bin_path.chmod(0o755)

        bin_cmd = HookCommand.from_tokens(
            raw_cmd=probe_bin_name,
            tokens=(probe_bin_name,),
            hook_name="post_install",
            tier=PackageTier.RENDER,
            ctx=reloaded_cfg.ctx,
        )
        with patch.dict(os.environ, {"PATH": f"{probe_bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}, clear=False):
            resolved_none, _ = resolve_execution_command(bin_cmd, hook_name="post_install", env=None)
            self.assertEqual(resolved_none.resolve(), probe_bin_path.resolve())
            with self.assertRaises(HookBinaryMissingError):
                resolve_execution_command(bin_cmd, hook_name="post_install", env={})
            resolved_explicit, _ = resolve_execution_command(
                bin_cmd,
                hook_name="post_install",
                env={"PATH": str(probe_bin_dir)},
            )
            self.assertEqual(resolved_explicit.resolve(), probe_bin_path.resolve())

    def test_windows_hook_override_case_insensitive_pager_and_context_get_env(self) -> None:
        """Verifies Windows case-insensitive Tier 2.5 PAGER filtering, exec_env merge, and hook context get_env()."""
        from unittest.mock import patch
        from drift.hooks.lifecycle_hooks import _build_base_hook_env, _build_hook_runtime_envs
        from drift.hooks.package_config_hook import PackageHookContext
        from drift.hooks.workspace_config_hook import WorkspaceHookContext
        from drift.utils.env_utils import get_env_value, merge_env_dicts

        pkg_src = self.drift_root / "src" / "pkg_win_pager"
        pkg_src.mkdir(parents=True, exist_ok=True)
        (pkg_src / "drift_package.toml").write_text(
            '[package]\nname = "pkg_win_pager"\n'
            '[env.override]\npager = "custom_win_pager"\n'
            '[hooks]\npost_install = "echo ok"\n',
            encoding="utf-8",
        )
        with patch.object(sys, "platform", "win32"):
            pkg_cfg = PackageConfig.from_source_dir(pkg_src, self.workspace_config)
            spec = pkg_cfg.hooks.specs["post_install"]
            flags = HookExecFlags(load_envs=True, inject_non_interactive_envs=True)
            base_env, _ = _build_base_hook_env(spec, flags)
            runtime_envs = _build_hook_runtime_envs(spec, flags)
            self.assertNotIn("PAGER", runtime_envs)
            exec_env = merge_env_dicts(base_env, runtime_envs)
            self.assertEqual(exec_env["pager"], "custom_win_pager")
            self.assertNotIn("PAGER", exec_env)
            self.assertEqual(get_env_value(exec_env, "PAGER"), "custom_win_pager")

            ws_ctx = WorkspaceHookContext(
                config={},
                drift_root=self.drift_root,
                env={"APP_THEME": "dark", "drift_os": "windows"},
            )
            pkg_ctx = PackageHookContext(
                config={},
                package_name="pkg_win_pager",
                package_dir=pkg_src,
                env={"APP_THEME": "dark", "drift_os": "windows"},
            )
            self.assertEqual(ws_ctx.get_env("app_theme"), "dark")
            self.assertEqual(ws_ctx.get_env("DRIFT_OS"), "windows")
            self.assertEqual(pkg_ctx.get_env("app_theme"), "dark")
            self.assertEqual(pkg_ctx.get_env("missing", "fb"), "fb")

        with patch.object(sys, "platform", "linux"):
            ws_ctx_unix = WorkspaceHookContext(
                config={},
                drift_root=self.drift_root,
                env={"APP_THEME": "dark"},
            )
            self.assertIsNone(ws_ctx_unix.get_env("app_theme"))
            self.assertEqual(ws_ctx_unix.get_env("APP_THEME"), "dark")


if __name__ == "__main__":
    unittest.main()




