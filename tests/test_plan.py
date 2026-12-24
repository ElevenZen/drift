"""Unit and Integration Tests for Drift Deployment Planning and Preview (drift plan / deploy --dry-run)."""

import os
import io
import json
import shutil
import tempfile
import subprocess
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import patch

from drift.cli import main, run_argparse_cli
from drift.core.constants import ExitCode, set_test_mode
from drift.core.file_action import FileActionType
from drift.config import load_workspace_config
from drift.primitives.plan_repo import preview_deploy, DeployOptions
from tests.test_utils import TestCaseUtilityMixin


class TestPlan(TestCaseUtilityMixin, unittest.TestCase):


    """Test suite verifying full-cycle deployment planning, host drift auditing, and CLI IO."""

    def setUp(self) -> None:
        set_test_mode(True, enable_logging=False)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_dir = Path(self.temp_dir.name).resolve()

        self.drift_root = self.test_dir / "drift_workspace"
        self.drift_root.mkdir(parents=True, exist_ok=True)
        self.src_dir = self.drift_root / "src"
        self.src_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir = self.drift_root / "config"
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.host_target = self.test_dir / "host_home"
        self.host_target.mkdir(parents=True, exist_ok=True)

        # Write workspace configuration
        (self.config_dir / "drift_workspace.toml").write_text("""
        [workspace]
        name = "test_plan_ws"
        enable_render = true
        enable_install = true

        [render.j2]
        suffix = "j2"
        render_command = "internal"
        """, encoding="utf-8")

        # Initialize workspace repositories
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "init", "--force"])
            render_dir = self.drift_root / "render"
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=render_dir, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=render_dir, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=render_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "Initial render commit"], cwd=render_dir, check=True, capture_output=True)

            install_dir = self.drift_root / "install"
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=install_dir, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=install_dir, check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=install_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "Initial install commit"], cwd=install_dir, check=True, capture_output=True)

        # Configure deterministic built-in template engine for testing
        (self.config_dir / "drift_workspace.local.toml").write_text("""
        [render.tmpl]
        suffix = "tmpl"
        render_command = "internal"
        """, encoding="utf-8")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _setup_package(
        self,
        pkg_name: str,
        files: dict,
        deps: Optional[list] = None,
        install_method: str = "copy",
        enabled: bool = True,
    ) -> Path:
        """Helper to create a source package with drift_package.toml and content files."""
        pkg_dir = self.src_dir / pkg_name
        pkg_dir.mkdir(parents=True, exist_ok=True)
        target_dir = self.host_target / pkg_name
        target_dir.mkdir(parents=True, exist_ok=True)

        dep_str = ", ".join(f'"{d}"' for d in (deps or []))
        config_text = f"""
        [package]
        name = "{pkg_name}"
        enable_render = true
        enable_install = true
        install_method = "{install_method}"
        target_directory = "{target_dir.as_posix()}"
        dependencies = [{dep_str}]
        """
        (pkg_dir / "drift_package.toml").write_text(config_text, encoding="utf-8")

        for rel_path, content in files.items():
            fpath = pkg_dir / rel_path
            fpath.parent.mkdir(parents=True, exist_ok=True)
            fpath.write_text(content, encoding="utf-8")

        if enabled:
            with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                main(["-C", self.drift_root.as_posix(), "enable", pkg_name])

        return pkg_dir

    def _deploy_package_clean(self, pkg_name: str) -> None:
        """Deploys a package to host and commits all intermediate stages."""
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "render", pkg_name])
            main(["-C", self.drift_root.as_posix(), "render-commit", "-m", f"Render {pkg_name}", pkg_name])
            main(["-C", self.drift_root.as_posix(), "stage", pkg_name])
            main(["-C", self.drift_root.as_posix(), "install-commit", "-m", f"Stage {pkg_name}", pkg_name])
            main(["-C", self.drift_root.as_posix(), "apply", pkg_name])
            main(["-C", self.drift_root.as_posix(), "install-commit", "-m", f"Apply {pkg_name}"])

    def test_plan_clean_workspace_no_changes_no_drift(self) -> None:
        """Verifies planning on fully synchronized workspace reports success with zero changes or drift."""
        self._setup_package("pkg_clean", {"app.conf": "key=val\n"})
        self._deploy_package_clean("pkg_clean")

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, ["pkg_clean"])

        self.assertEqual(preview.status, "SUCCESS")
        self.assertFalse(preview.has_changes)
        self.assertFalse(preview.has_drift)
        self.assertEqual(preview.packages_install_order, ["pkg_clean"])
        self.assertEqual(preview.packages_unchanged, ["pkg_clean"])
        self.assertEqual(preview.packages_with_changes, [])
        self.assertEqual(preview.packages_with_drift, [])

        # Invariant: install/ repository working tree MUST remain 100% clean
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=self.drift_root / "install",
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.stdout.strip(), "")

    def test_plan_templated_engine_input_cache_hit_idempotency(self) -> None:
        """Verifies that drift plan achieves 100% cache hits and zero unplanned renders
        on packages with templated configurations and payload files depending on engine inputs.
        """
        if not shutil.which("envsubst"):
            self.skipTest("envsubst command is not available on this system")

        # 1. Override envsubst engine with input_file in drift_workspace.local.toml
        (self.config_dir / "env.sh").write_text("export APP_ENV=production\n", encoding="utf-8")
        local_toml = (self.config_dir / "drift_workspace.local.toml").read_text(encoding="utf-8")
        local_toml += f"""
        [render.envsubst]
        suffix = "envst"
        input_file = "{(self.config_dir / 'env.sh').as_posix()}"
        render_command = "bash -c 'source %i && envsubst < %s'"
        """
        (self.config_dir / "drift_workspace.local.toml").write_text(local_toml, encoding="utf-8")

        pkg_name = "pkg_tmpl_eng"
        pkg_dir = self.src_dir / pkg_name
        pkg_dir.mkdir(parents=True, exist_ok=True)
        target_dir = self.host_target / pkg_name
        target_dir.mkdir(parents=True, exist_ok=True)

        # 2. Setup templated drift_package.envst.toml and templated payload
        (pkg_dir / "drift_package.envst.toml").write_text(f"""
        [package]
        name = "{pkg_name}"
        enable_render = true
        enable_install = true
        install_method = "copy"
        target_directory = "{target_dir.as_posix()}"
        """, encoding="utf-8")
        (pkg_dir / "app.envst.conf").write_text("env=${APP_ENV}\n", encoding="utf-8")

        # 3. Enable and clean full deploy (Cold mutation pass)
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "enable", pkg_name])
        self._deploy_package_clean(pkg_name)

        # 4. Plan on deployed package (Warm idempotent pass)
        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, [pkg_name])

        self.assertEqual(preview.status, "SUCCESS")
        self.assertFalse(preview.has_changes)
        self.assertFalse(preview.has_drift)
        self.assertEqual(preview.packages_unchanged, [pkg_name])
        self.assertEqual(preview.packages_with_changes, [])

        pkg_preview = preview.package_previews.get(pkg_name)
        self.assertIsNotNone(pkg_preview)
        assert pkg_preview is not None
        self.assertIsNotNone(pkg_preview.render_plan)
        assert pkg_preview.render_plan is not None
        self.assertEqual(pkg_preview.render_plan.status, "UP_TO_DATE")

        for action in pkg_preview.render_plan.actions:
            self.assertEqual(
                action.action_type,
                FileActionType.SKIP_IDENTICAL,
                f"Expected SKIP_IDENTICAL in plan render actions, got {action.action_type} for {action.dst_path}",
            )

        # 5. Dual CLI Backend tests (Typer and Argparse)
        stdout_typer = io.StringIO()
        with patch("sys.stdout", stdout_typer), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "plan", "-v", pkg_name])
        typer_out = stdout_typer.getvalue()
        self.assertIn("0 with changes", typer_out)
        self.assertIn("1 unchanged", typer_out)
        self.assertIn("SKIP_IDENTICAL", typer_out)

        stdout_argparse = io.StringIO()
        with patch("sys.stdout", stdout_argparse), patch("sys.stderr", io.StringIO()):
            run_argparse_cli(["-C", self.drift_root.as_posix(), "plan", "-v", pkg_name])
        argparse_out = stdout_argparse.getvalue()
        self.assertIn("0 with changes", argparse_out)
        self.assertIn("1 unchanged", argparse_out)
        self.assertIn("SKIP_IDENTICAL", argparse_out)

    def test_plan_detects_host_drift_without_altering_install_repo(self) -> None:
        """Verifies that Phase 0 host drift inspection detects divergence without modifying install/ repo."""
        self._setup_package("pkg_drift", {"config.ini": "port=8080\n", "unchanged.txt": "same\n"})
        self._deploy_package_clean("pkg_drift")

        # Mutate the deployed file live on the host
        host_file = self.host_target / "pkg_drift" / "config.ini"
        host_file.write_text("port=9090\n", encoding="utf-8")

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, ["pkg_drift"])

        self.assertEqual(preview.status, "DRIFT_DETECTED")
        self.assertTrue(preview.has_drift)
        self.assertIn("pkg_drift", preview.drift_warnings)
        self.assertIn("Host drift detected in 'pkg_drift'", preview.drift_warnings["pkg_drift"])

        pkg_preview = preview.package_previews["pkg_drift"]
        self.assertTrue(pkg_preview.has_drift)
        self.assertIsNotNone(pkg_preview.reverse_sync_plan)
        assert pkg_preview.reverse_sync_plan is not None
        self.assertTrue(pkg_preview.reverse_sync_plan.has_changes)

        # Mutating action must be UPDATE_COPY
        mutations = [
            a for a in pkg_preview.reverse_sync_plan.actions
            if a.action_type not in (FileActionType.SKIP_IDENTICAL, FileActionType.INFO_MESSAGE)
        ]
        self.assertEqual(len(mutations), 1)
        self.assertEqual(mutations[0].action_type, FileActionType.UPDATE_COPY)

        # Verify formatting excludes SKIP_IDENTICAL when not verbose
        text = pkg_preview.format_text(verbose=False)
        self.assertIn("Reverse Sync Plan", text)
        self.assertIn("UPDATE_COPY", text)
        self.assertNotIn("SKIP_IDENTICAL", text)

        # Verify formatting includes SKIP_IDENTICAL when verbose
        text_v = pkg_preview.format_text(verbose=True)
        self.assertIn("Reverse Sync Plan", text_v)
        self.assertIn("UPDATE_COPY", text_v)
        self.assertIn("SKIP_IDENTICAL", text_v)

        # Invariant: install/ git working tree MUST remain 100% clean (zero uncommitted mutations)
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=self.drift_root / "install",
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.stdout.strip(), "")

    def test_plan_force_bypasses_drift_status(self) -> None:
        """Verifies that DeployOptions.force sets status to SUCCESS even when host drift exists."""
        self._setup_package("pkg_force", {"settings.json": '{"debug": false}\n'})
        self._deploy_package_clean("pkg_force")

        # Mutate on host
        (self.host_target / "pkg_force" / "settings.json").write_text('{"debug": true}\n', encoding="utf-8")

        workspace_config = load_workspace_config(self.drift_root)
        options = DeployOptions(force=True)
        preview = preview_deploy(workspace_config, ["pkg_force"], options=options)

        self.assertEqual(preview.status, "SUCCESS")
        self.assertTrue(preview.has_drift)
        self.assertIn("pkg_force", preview.drift_warnings)

    def test_plan_cli_exit_codes_and_json_mode(self) -> None:
        """Verifies CLI exit codes across Typer and Argparse backends on clean vs drifted workspace."""
        self._setup_package("pkg_cli", {"test.txt": "hello\n"})
        self._deploy_package_clean("pkg_cli")

        # 1. Clean workspace -> exit code 0 across both backends
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root.as_posix(), "plan", "pkg_cli"])
        self.assertIn("pkg_cli", stdout.getvalue())

        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            run_argparse_cli(["-C", self.drift_root.as_posix(), "plan", "pkg_cli"])
        self.assertIn("pkg_cli", stdout.getvalue())

        # 2. Introduce host drift
        (self.host_target / "pkg_cli" / "test.txt").write_text("modified on host\n", encoding="utf-8")

        # Text mode (Typer) -> exits with ExitCode.DRIFT_DETECTED (3)
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root.as_posix(), "plan", "pkg_cli"])
            self.assertEqual(cm.exception.code, ExitCode.DRIFT_DETECTED)
        self.assertIn("DRIFT_DETECTED", stdout.getvalue())

        # Text mode (Argparse) -> exits with ExitCode.DRIFT_DETECTED (3)
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            with self.assertRaises(SystemExit) as cm:
                run_argparse_cli(["-C", self.drift_root.as_posix(), "plan", "pkg_cli"])
            self.assertEqual(cm.exception.code, ExitCode.DRIFT_DETECTED)
        self.assertIn("DRIFT_DETECTED", stdout.getvalue())

        # JSON mode (Typer) -> exits with ExitCode.DRIFT_DETECTED (3) and valid JSON output
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root.as_posix(), "plan", "--json", "pkg_cli"])
            self.assertEqual(cm.exception.code, ExitCode.DRIFT_DETECTED)
        data = json.loads(stdout.getvalue())
        self.assertEqual(data["status"], "DRIFT_DETECTED")
        self.assertIn("pkg_cli", data["drift_warnings"])

        # Force mode (Typer) -> exits with 0
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root.as_posix(), "plan", "--force", "pkg_cli"])
        self.assertIn("pkg_cli", stdout.getvalue())

    def test_deploy_dry_run_flag_alias(self) -> None:
        """Verifies that 'drift deploy --dry-run' functions as an exact planning alias."""
        self._setup_package("pkg_deploy_dry", {"file.conf": "123\n"})
        self._deploy_package_clean("pkg_deploy_dry")

        # Typer deploy --dry-run
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root.as_posix(), "deploy", "--dry-run", "pkg_deploy_dry"])
        self.assertIn("=== Workspace Deployment Preview: deploy", stdout.getvalue())

        # Argparse deploy -n
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            run_argparse_cli(["-C", self.drift_root.as_posix(), "deploy", "-n", "pkg_deploy_dry"])
        self.assertIn("=== Workspace Deployment Preview: deploy", stdout.getvalue())

    def test_plan_dependency_topological_ordering(self) -> None:
        """Verifies that plan orders packages according to DAG dependencies."""
        self._setup_package("pkg_base", {"base.txt": "base"})
        self._setup_package("pkg_mid", {"mid.txt": "mid"}, deps=["pkg_base"])
        self._setup_package("pkg_top", {"top.txt": "top"}, deps=["pkg_mid"])

        workspace_config = load_workspace_config(self.drift_root)
        # Pass in reverse order to verify topological sort
        preview = preview_deploy(workspace_config, ["pkg_top", "pkg_mid", "pkg_base"])

        self.assertEqual(preview.packages_install_order, ["pkg_base", "pkg_mid", "pkg_top"])

    def test_plan_refreshes_render_without_committing_or_mutating_install_or_host(self) -> None:
        """Verifies plan compiles into transient render/ without committing render/.git or mutating install/ or host."""
        pkg_name = "pkg_unrendered"
        self._setup_package(pkg_name, {"file.txt": "hello\n"})

        render_pkg_dir = self.drift_root / "render" / pkg_name
        install_pkg_dir = self.drift_root / "install" / pkg_name
        host_pkg_dir = self.host_target / pkg_name
        self.assertFalse(render_pkg_dir.exists())

        head_before = subprocess.run(
            ["git", "-C", (self.drift_root / "render").as_posix(), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        workspace_config = load_workspace_config(self.drift_root)
        # Pass 1: Cold plan compiles into render/<pkg>, leaves render/.git HEAD, install/, and host untouched
        preview = preview_deploy(workspace_config, [pkg_name])
        self.assertEqual(preview.status, "SUCCESS")
        self.assertIn(pkg_name, preview.packages_install_order)
        self.assertIn(pkg_name, preview.package_previews)
        self.assertTrue((render_pkg_dir / "file.txt").is_file())
        self.assertFalse(install_pkg_dir.exists())
        self.assertFalse((host_pkg_dir / "file.txt").exists())

        # Pass 2: Warm CLI plan hits render cache (UP_TO_DATE) while still reporting full Stage + Install preview
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root.as_posix(), "plan", pkg_name])
        preview2 = preview_deploy(workspace_config, [pkg_name])
        pkg_prev2 = preview2.package_previews[pkg_name]
        assert pkg_prev2.render_plan is not None and pkg_prev2.stage_plan is not None and pkg_prev2.install_plan is not None
        self.assertEqual(pkg_prev2.render_plan.status, "UP_TO_DATE")
        self.assertTrue(pkg_prev2.stage_plan.has_changes)
        self.assertTrue(pkg_prev2.install_plan.has_changes)

        # Verify render/.git HEAD did not advance and install/.git remains pristine clean
        head_after = subprocess.run(
            ["git", "-C", (self.drift_root / "render").as_posix(), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(head_before, head_after)
        res_install = subprocess.run(
            ["git", "-C", (self.drift_root / "install").as_posix(), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res_install.stdout.strip(), "")

    def test_plan_renders_templates_directly_to_render_with_canonical_paths(self) -> None:
        """Verifies template compilation in drift plan writes directly to canonical render/ without mutating install/ or host."""
        pkg_name = "pkg_tmpl"
        self._setup_package(
            pkg_name,
            {
                "file.txt.tmpl": "greeting = ${USER}\n",
                "static.txt": "static_content\n",
            },
        )

        render_pkg_dir = self.drift_root / "render" / pkg_name
        self.assertFalse(render_pkg_dir.exists())

        head_before = subprocess.run(
            ["git", "-C", (self.drift_root / "render").as_posix(), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, [pkg_name])

        self.assertEqual(preview.status, "SUCCESS")
        self.assertIn(pkg_name, preview.package_previews)
        pkg_preview = preview.package_previews[pkg_name]
        self.assertIsNone(pkg_preview.error)
        self.assertIsNotNone(pkg_preview.render_plan)
        render_plan = pkg_preview.render_plan
        assert render_plan is not None
        self.assertEqual(render_plan.status, "SUCCESS")

        # Find RENDER_ITEM and CREATE_COPY actions pointing directly at canonical render/
        render_action = next((a for a in render_plan.actions if a.action_type == FileActionType.RENDER_ITEM), None)
        self.assertIsNotNone(render_action)
        assert render_action is not None
        self.assertEqual(render_action.dst_path, self.drift_root / "render" / pkg_name / "file.txt")

        static_action = next((a for a in render_plan.actions if a.action_type == FileActionType.CREATE_COPY and a.dst_path is not None and a.dst_path.name == "static.txt"), None)
        self.assertIsNotNone(static_action)
        assert static_action is not None
        self.assertEqual(static_action.dst_path, self.drift_root / "render" / pkg_name / "static.txt")

        # Compiled artifacts exist in canonical render/ (warming cache for deploy), while render/.git HEAD & install/ stay untouched
        self.assertTrue((render_pkg_dir / "file.txt").is_file())
        self.assertTrue((render_pkg_dir / "static.txt").is_file())
        head_after = subprocess.run(
            ["git", "-C", (self.drift_root / "render").as_posix(), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(head_before, head_after)
        res_install = subprocess.run(
            ["git", "-C", (self.drift_root / "install").as_posix(), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(res_install.stdout.strip(), "")

    def test_plan_template_rendering_cache_hit_when_prerendered(self) -> None:
        """Verifies that pre-rendered packages with templates hit lockfile cache (SKIP_IDENTICAL) in drift plan."""
        pkg_name = "pkg_tmpl_cache"
        self._setup_package(
            pkg_name,
            {
                "config.conf.tmpl": "pkg_name={{ drift_package_name }}\nrender_dir={{ drift_package_render_dir }}\n",
            },
        )
        self._deploy_package_clean(pkg_name)

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, [pkg_name])

        self.assertEqual(preview.status, "SUCCESS")
        pkg_preview = preview.package_previews[pkg_name]
        self.assertIsNotNone(pkg_preview.render_plan)
        assert pkg_preview.render_plan is not None
        actions = pkg_preview.render_plan.actions
        non_skip = [a for a in actions if a.action_type not in (FileActionType.SKIP_IDENTICAL, FileActionType.INFO_MESSAGE)]
        self.assertEqual(non_skip, [], f"Expected only SKIP_IDENTICAL actions, got: {non_skip}")

    def test_plan_render_cache_hit_and_no_cache_flag(self) -> None:
        """Verifies UP_TO_DATE cache hits on unchanged packages and forced re-rendering with --no-cache."""
        pkg_name = "pkg_cache"
        self._setup_package(pkg_name, {"app.conf": "port = 8080\n"})
        self._deploy_package_clean(pkg_name)

        workspace_config = load_workspace_config(self.drift_root)

        # 1. Normal plan: cache hit -> UP_TO_DATE
        preview = preview_deploy(workspace_config, [pkg_name])
        self.assertEqual(preview.status, "SUCCESS")
        render_plan = preview.package_previews[pkg_name].render_plan
        self.assertIsNotNone(render_plan)
        assert render_plan is not None
        self.assertEqual(render_plan.status, "UP_TO_DATE")
        self.assertTrue(all(a.action_type == FileActionType.SKIP_IDENTICAL for a in render_plan.actions))

        # 2. Plan with --no-cache: forces re-render plan -> SUCCESS
        preview_nc = preview_deploy(workspace_config, [pkg_name], options=DeployOptions(no_cache=True))
        self.assertEqual(preview_nc.status, "SUCCESS")
        render_plan_nc = preview_nc.package_previews[pkg_name].render_plan
        self.assertIsNotNone(render_plan_nc)
        assert render_plan_nc is not None
        self.assertEqual(render_plan_nc.status, "SUCCESS")
        self.assertTrue(any(a.action_type != FileActionType.SKIP_IDENTICAL for a in render_plan_nc.actions))

    def test_plan_render_error_isolation_and_dependency_blocking(self) -> None:
        """Verifies template compilation error captures, prerequisite failure blocking, and independent isolation."""
        # 1. pkg_fail with a broken custom render command that exits with non-zero status
        pkg_fail_dir = self.src_dir / "pkg_fail"
        pkg_fail_dir.mkdir(parents=True, exist_ok=True)
        (pkg_fail_dir / "drift_package.toml").write_text(f"""
        [package]
        name = "pkg_fail"
        enable_render = true
        enable_install = true
        target_directory = "{(self.host_target / 'pkg_fail').as_posix()}"

        [render.broken]
        suffix = "fail"
        input_file = "fail.json"
        render_command = "sh -c 'exit 1' %s %i"
        """, encoding="utf-8")
        (pkg_fail_dir / "fail.json").write_text("{}", encoding="utf-8")
        (pkg_fail_dir / "broken.txt.fail").write_text("broken", encoding="utf-8")
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "enable", "pkg_fail"])

        # 2. pkg_dep depends on pkg_fail
        self._setup_package("pkg_dep", {"child.txt": "child\n"}, deps=["pkg_fail"])

        # 3. pkg_indep independent package
        self._setup_package("pkg_indep", {"good.txt": "good\n"})

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, ["pkg_fail", "pkg_dep", "pkg_indep"])

        # Overall preview must report failure
        self.assertEqual(preview.status, "FAILED")

        # pkg_fail must capture render failure
        preview_fail = preview.package_previews["pkg_fail"]
        self.assertIsNotNone(preview_fail.error)

        # pkg_dep must be blocked due to failed prerequisite
        preview_dep = preview.package_previews["pkg_dep"]
        self.assertIsNotNone(preview_dep.error)
        self.assertIn("Prerequisite package 'pkg_fail' failed to render.", str(preview_dep.error))

        # pkg_indep must succeed despite neighboring failures
        preview_indep = preview.package_previews["pkg_indep"]
        self.assertIsNone(preview_indep.error)
        self.assertIsNotNone(preview_indep.render_plan)
        assert preview_indep.render_plan is not None
        self.assertEqual(preview_indep.render_plan.status, "SUCCESS")

    def test_plan_with_hooks_flag(self) -> None:
        """Verifies that prepare_source lifecycle hooks are bypassed by default in plan but execute with --with-hooks."""
        pkg_name = "pkg_hook_plan"
        marker_file = self.test_dir / "hook_marker.txt"
        if marker_file.exists():
            marker_file.unlink()

        pkg_dir = self.src_dir / pkg_name
        pkg_dir.mkdir(parents=True, exist_ok=True)
        target_dir = self.host_target / pkg_name
        target_dir.mkdir(parents=True, exist_ok=True)

        config_text = f"""
        [package]
        name = "{pkg_name}"
        enable_render = true
        enable_install = true
        target_directory = "{target_dir.as_posix()}"

        [hooks]
        prepare_source = "drift_hooks/prepare_source.sh"
        """
        (pkg_dir / "drift_package.toml").write_text(config_text, encoding="utf-8")
        hooks_dir = pkg_dir / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        hook_script = hooks_dir / "prepare_source.sh"
        hook_script.write_text(f"""#!/bin/sh\necho "hook_ran" > "{marker_file.as_posix()}"\n""", encoding="utf-8")
        hook_script.chmod(0o755)
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "enable", pkg_name])

        workspace_config = load_workspace_config(self.drift_root)

        # 1. Default plan (with_hooks=False): hook is bypassed
        preview_no_hook = preview_deploy(workspace_config, [pkg_name])
        self.assertEqual(preview_no_hook.status, "SUCCESS")
        self.assertFalse(marker_file.exists())

        # 2. Plan with with_hooks=True: hook executes
        preview_with_hook = preview_deploy(workspace_config, [pkg_name], options=DeployOptions(with_hooks=True))
        self.assertEqual(preview_with_hook.status, "SUCCESS")
        self.assertTrue(marker_file.exists())
        self.assertEqual(marker_file.read_text(encoding="utf-8").strip(), "hook_ran")

    def test_load_source_package_metadata_uses_silent_mode(self) -> None:
        """Verifies load_source_package_metadata passes silent=True and dry_run=True when loading PackageConfig."""
        from drift.primitives.plan_repo import load_source_package_metadata
        from drift.config.package_config import PackageConfig

        pkg_name = "pkg_silent_cfg"
        self._setup_package(pkg_name, {"readme.txt": "hello\n"})
        workspace_config = load_workspace_config(self.drift_root)

        with patch.object(PackageConfig, "from_source_dir", wraps=PackageConfig.from_source_dir) as mock_load:
            metadata = load_source_package_metadata(workspace_config, [pkg_name])
            self.assertIn(pkg_name, metadata)
            mock_load.assert_called_once_with(
                workspace_config.source_path / pkg_name,
                workspace_config=workspace_config,
                dry_run=True,
                silent=True,
            )

    def test_plan_staging_diff_against_canonical_install(self) -> None:
        """Verifies Phase 2 staging diffing against real install/ with actions rebased to canonical render/."""
        pkg_name = "pkg_stage_diff"
        self._setup_package(pkg_name, {"service.conf": "port=8080\n"})
        self._deploy_package_clean(pkg_name)

        # Modify source template in src/
        (self.src_dir / pkg_name / "service.conf").write_text("port=9090\n", encoding="utf-8")

        head_r_before = subprocess.run(
            ["git", "-C", (self.drift_root / "render").as_posix(), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, [pkg_name])

        self.assertEqual(preview.status, "SUCCESS")
        pkg_preview = preview.package_previews[pkg_name]
        self.assertIsNotNone(pkg_preview.stage_plan)
        stage_plan = pkg_preview.stage_plan
        assert stage_plan is not None
        self.assertTrue(stage_plan.has_changes)

        # Must have UPDATE_COPY with src pointing to canonical render/ and dst to canonical install/
        update_action = next((a for a in stage_plan.actions if a.action_type == FileActionType.UPDATE_COPY and a.dst_path is not None and a.dst_path.name == "service.conf"), None)
        self.assertIsNotNone(update_action)
        assert update_action is not None
        self.assertEqual(update_action.src_path, self.drift_root / "render" / pkg_name / "service.conf")
        self.assertEqual(update_action.dst_path, self.drift_root / "install" / pkg_name / "service.conf")

        # render/ working tree is refreshed (no commit), while install/ remains 100% clean
        self.assertEqual((self.drift_root / "render" / pkg_name / "service.conf").read_text(encoding="utf-8"), "port=9090\n")
        head_r_after = subprocess.run(
            ["git", "-C", (self.drift_root / "render").as_posix(), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(head_r_before, head_r_after)
        res_i = subprocess.run(["git", "-C", (self.drift_root / "install").as_posix(), "status", "--porcelain"], capture_output=True, text=True, check=True)
        self.assertEqual(res_i.stdout.strip(), "")

    def test_plan_install_symlink_identity_and_skip_identical(self) -> None:
        """Verifies Phase 3 detects existing host symlinks pointing to canonical install/ as SKIP_IDENTICAL."""
        pkg_name = "pkg_sym_id"
        self._setup_package(pkg_name, {"tool.sh": "#!/bin/sh\nexit 0\n"}, install_method="symlink")
        self._deploy_package_clean(pkg_name)

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, [pkg_name])

        self.assertEqual(preview.status, "SUCCESS")
        pkg_preview = preview.package_previews[pkg_name]
        self.assertIsNotNone(pkg_preview.install_plan)
        install_plan = pkg_preview.install_plan
        assert install_plan is not None
        self.assertFalse(install_plan.has_changes)

        skip_action = next((a for a in install_plan.actions if a.action_type == FileActionType.SKIP_IDENTICAL and a.dst_path is not None and a.dst_path.name == "tool.sh"), None)
        self.assertIsNotNone(skip_action)
        assert skip_action is not None
        self.assertEqual(skip_action.src_path, self.drift_root / "install" / pkg_name / "tool.sh")
        self.assertEqual(skip_action.dst_path, self.host_target / pkg_name / "tool.sh")

    def test_plan_install_copy_method_content_diff(self) -> None:
        """Verifies Phase 3 detects content changes on host with copy install method and plans UPDATE_COPY."""
        pkg_name = "pkg_copy_diff"
        self._setup_package(pkg_name, {"data.json": '{"v": 1}\n'}, install_method="copy")
        self._deploy_package_clean(pkg_name)

        # Update in src/
        (self.src_dir / pkg_name / "data.json").write_text('{"v": 2}\n', encoding="utf-8")

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, [pkg_name])

        self.assertEqual(preview.status, "SUCCESS")
        pkg_preview = preview.package_previews[pkg_name]
        self.assertIsNotNone(pkg_preview.install_plan)
        install_plan = pkg_preview.install_plan
        assert install_plan is not None
        self.assertTrue(install_plan.has_changes)

        update_action = next((a for a in install_plan.actions if a.action_type == FileActionType.UPDATE_COPY and a.dst_path is not None and a.dst_path.name == "data.json"), None)
        self.assertIsNotNone(update_action)
        assert update_action is not None
        self.assertEqual(update_action.src_path, self.drift_root / "install" / pkg_name / "data.json")
        self.assertEqual(update_action.dst_path, self.host_target / pkg_name / "data.json")

    def test_plan_pruning_and_orphan_reconciliation(self) -> None:
        """Verifies Phase 2 plans DELETE_ITEM in install/ and Phase 3 plans host pruning for deleted files."""
        pkg_name = "pkg_prune"
        self._setup_package(
            pkg_name,
            {"stay.txt": "keep\n", "remove.txt": "delete_me\n"},
            install_method="copy",
        )
        self._deploy_package_clean(pkg_name)

        # Remove file from src/
        (self.src_dir / pkg_name / "remove.txt").unlink()

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, [pkg_name])

        self.assertEqual(preview.status, "SUCCESS")
        pkg_preview = preview.package_previews[pkg_name]

        # Stage plan must delete from install/
        self.assertIsNotNone(pkg_preview.stage_plan)
        assert pkg_preview.stage_plan is not None
        del_stage = next((a for a in pkg_preview.stage_plan.actions if a.action_type == FileActionType.DELETE_ITEM and a.dst_path is not None and a.dst_path.name == "remove.txt"), None)
        self.assertIsNotNone(del_stage)
        assert del_stage is not None
        self.assertEqual(del_stage.dst_path, self.drift_root / "install" / pkg_name / "remove.txt")

        # Install plan must prune from host target
        self.assertIsNotNone(pkg_preview.install_plan)
        assert pkg_preview.install_plan is not None
        del_install = next((a for a in pkg_preview.install_plan.actions if a.action_type in (FileActionType.DELETE_ITEM, FileActionType.BACKUP_PRUNE) and ((a.src_path is not None and a.src_path.name == "remove.txt") or (a.dst_path is not None and a.dst_path.name == "remove.txt"))), None)
        self.assertIsNotNone(del_install)
        assert del_install is not None
        host_target_file = del_install.src_path if del_install.action_type == FileActionType.BACKUP_PRUNE else del_install.dst_path
        self.assertEqual(host_target_file, self.host_target / pkg_name / "remove.txt")

    def test_plan_global_assertion_failure_trapped(self) -> None:
        """Verifies that cross-package collisions are trapped into preview.global_errors setting status FAILED."""
        shared_target = self.host_target / "shared_dest"
        shared_target.mkdir(parents=True, exist_ok=True)

        # Setup two packages that deploy to identical host target
        self._setup_package("pkg_col1", {"collision.txt": "from 1\n"})
        self._setup_package("pkg_col2", {"collision.txt": "from 2\n"})

        # Override target directory in both packages to collide
        for p in ("pkg_col1", "pkg_col2"):
            cfg = (self.src_dir / p / "drift_package.toml").read_text(encoding="utf-8")
            cfg = cfg.replace(f'target_directory = "{(self.host_target / p).as_posix()}"', f'target_directory = "{shared_target.as_posix()}"')
            (self.src_dir / p / "drift_package.toml").write_text(cfg, encoding="utf-8")

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, ["pkg_col1", "pkg_col2"])

        self.assertEqual(preview.status, "FAILED")
        self.assertTrue(len(preview.global_errors) > 0)
        from drift.core.exceptions import CrossPackageCollisionError
        self.assertTrue(any(isinstance(err, CrossPackageCollisionError) for err in preview.global_errors))

    def test_plan_terminal_formatting_and_show_all(self) -> None:
        """Verifies summary banner formatting, unchanged package collapsing, --show-all expansion, and drift guidance."""
        self._setup_package("pkg_clean", {"clean.txt": "clean\n"})
        self._setup_package("pkg_modified", {"mod.txt": "v1\n"})
        self._deploy_package_clean("pkg_clean")
        self._deploy_package_clean("pkg_modified")

        # 1. Modify pkg_modified in src/ -> 1 package changed, 1 unchanged
        (self.src_dir / "pkg_modified" / "mod.txt").write_text("v2\n", encoding="utf-8")

        # Test default plan output (show_all=False): pkg_clean collapsed, summary banner present
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root.as_posix(), "plan", "pkg_clean", "pkg_modified"])
        out_str = stdout.getvalue()
        self.assertIn("📊 Summary: 2 package(s) planned | 1 with changes | 1 unchanged | 0 drifted", out_str)
        self.assertIn("✨ 1 package(s) unchanged: pkg_clean", out_str)
        self.assertIn("📦 Package: pkg_modified", out_str)
        # pkg_clean should NOT have detailed section
        self.assertNotIn("📦 Package: pkg_clean", out_str)

        # Test show_all=True via -a flag (Typer backend)
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            main(["-C", self.drift_root.as_posix(), "plan", "-a", "pkg_clean", "pkg_modified"])
        out_a = stdout.getvalue()
        self.assertIn("📦 Package: pkg_clean", out_a)
        self.assertIn("📦 Package: pkg_modified", out_a)
        self.assertNotIn("✨ 1 package(s) unchanged", out_a)

        # Test show_all=True via --all flag (Argparse backend)
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            run_argparse_cli(["-C", self.drift_root.as_posix(), "plan", "--all", "pkg_clean", "pkg_modified"])
        out_arg = stdout.getvalue()
        self.assertIn("📦 Package: pkg_clean", out_arg)
        self.assertIn("📦 Package: pkg_modified", out_arg)
        self.assertNotIn("✨ 1 package(s) unchanged", out_arg)

        # 2. Introduce host drift on pkg_modified -> verify actionable guidance banner
        (self.host_target / "pkg_modified" / "mod.txt").write_text("v_drift\n", encoding="utf-8")
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root.as_posix(), "plan", "pkg_clean", "pkg_modified"])
            self.assertEqual(cm.exception.code, ExitCode.DRIFT_DETECTED)
        out_drift = stdout.getvalue()
        self.assertIn("⚠️  Drift Warnings:", out_drift)
        self.assertIn("Host drift detected in 'pkg_modified'", out_drift)
        self.assertIn("💡 Host changes detected. Run 'drift adopt' to absorb changes into src/ or pass '--force' to overwrite.", out_drift)
        self.assertIn("📊 Summary: 2 package(s) planned | 1 with changes | 1 unchanged | 1 drifted", out_drift)

    def test_plan_json_serialization_metrics(self) -> None:
        """Verifies that to_dict(), to_json(), and CLI --json export comprehensive computed metrics."""
        self._setup_package("pkg_clean_j", {"data.txt": "same\n"})
        self._setup_package("pkg_mod_j", {"data.txt": "v1\n"})
        self._deploy_package_clean("pkg_clean_j")
        self._deploy_package_clean("pkg_mod_j")

        # Mutate pkg_mod_j in src
        (self.src_dir / "pkg_mod_j" / "data.txt").write_text("v2\n", encoding="utf-8")
        # Mutate on host to create drift
        (self.host_target / "pkg_mod_j" / "data.txt").write_text("v_host\n", encoding="utf-8")

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, ["pkg_clean_j", "pkg_mod_j"])

        # Inspect preview.to_dict() metrics
        d = preview.to_dict()
        self.assertTrue(d["has_changes"])
        self.assertTrue(d["has_drift"])
        self.assertIn("pkg_mod_j", d["packages_with_changes"])
        self.assertNotIn("pkg_clean_j", d["packages_with_changes"])
        self.assertIn("pkg_clean_j", d["packages_unchanged"])
        self.assertNotIn("pkg_mod_j", d["packages_unchanged"])
        self.assertIn("pkg_mod_j", d["packages_with_drift"])
        self.assertEqual(d["packages_with_errors"], [])

        # Inspect preview.to_json() string
        json_data = json.loads(preview.to_json())
        self.assertEqual(json_data["has_changes"], True)
        self.assertEqual(json_data["has_drift"], True)
        self.assertEqual(json_data["packages_with_changes"], ["pkg_mod_j"])
        self.assertEqual(json_data["packages_unchanged"], ["pkg_clean_j"])
        self.assertEqual(json_data["packages_with_drift"], ["pkg_mod_j"])
        self.assertIn("pkg_clean_j", json_data["package_previews"])
        self.assertIn("pkg_mod_j", json_data["package_previews"])

        # Inspect CLI --json across both backends
        for cli_call in [main, run_argparse_cli]:
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                with self.assertRaises(SystemExit) as cm:
                    cli_call(["-C", self.drift_root.as_posix(), "plan", "--json", "pkg_clean_j", "pkg_mod_j"])
                self.assertEqual(cm.exception.code, ExitCode.DRIFT_DETECTED)
            cli_data = json.loads(stdout.getvalue())
            self.assertEqual(cli_data["status"], "DRIFT_DETECTED")
            self.assertTrue(cli_data["has_changes"])
            self.assertTrue(cli_data["has_drift"])
            self.assertEqual(cli_data["packages_with_changes"], ["pkg_mod_j"])
            self.assertEqual(cli_data["packages_unchanged"], ["pkg_clean_j"])

        # Inspect deploy --dry-run --json alias
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root.as_posix(), "deploy", "--dry-run", "--json", "pkg_clean_j", "pkg_mod_j"])
            self.assertEqual(cm.exception.code, ExitCode.DRIFT_DETECTED)
        deploy_json_data = json.loads(stdout.getvalue())
        self.assertEqual(deploy_json_data["status"], "DRIFT_DETECTED")
        self.assertTrue(deploy_json_data["has_drift"])

    def test_plan_cli_flag_propagation_dual_backend(self) -> None:
        """Verifies handler routing and flag propagation across Typer and Argparse backends."""
        test_flags = [
            (["-a"], "show_all", True),
            (["--all"], "show_all", True),
            (["--show-all"], "show_all", True),
            (["-r"], "reinstall", True),
            (["--reinstall"], "reinstall", True),
            (["-c"], "no_cache", True),
            (["--clean"], "no_cache", True),
            (["--no-cache"], "no_cache", True),
            (["-f"], "force", True),
            (["--force"], "force", True),
            (["--adhoc"], "adhoc", True),
            (["--ad-hoc"], "adhoc", True),
            (["--no-deps"], "no_deps", True),
            (["--with-hooks"], "with_hooks", True),
            (["--no-hooks"], "no_hooks", True),
            (["--no-hook"], "no_hooks", True),
        ]

        for flag_list, attr_name, expected_val in test_flags:
            flag = flag_list[0]
            # Typer
            with patch("drift.cli.cli_handlers.execute_plan") as mock_action:
                with patch("sys.stdout", io.StringIO()):
                    main(["-C", self.drift_root.as_posix(), "plan", flag, "pkg_a"])
                self.assertTrue(mock_action.called, f"Typer plan with {flag} was not called")
                _, kwargs = mock_action.call_args
                opts = kwargs.get("options")
                self.assertIsNotNone(opts, f"Typer plan with {flag} missing options kwarg")
                self.assertEqual(getattr(opts, attr_name), expected_val, f"Typer flag {flag} did not set {attr_name}")

            # Argparse
            with patch("drift.cli.cli_handlers.execute_plan") as mock_action:
                with patch("sys.stdout", io.StringIO()):
                    run_argparse_cli(["-C", self.drift_root.as_posix(), "plan", flag, "pkg_a"])
                self.assertTrue(mock_action.called, f"Argparse plan with {flag} was not called")
                _, kwargs = mock_action.call_args
                opts = kwargs.get("options")
                self.assertIsNotNone(opts, f"Argparse plan with {flag} missing options kwarg")
                self.assertEqual(getattr(opts, attr_name), expected_val, f"Argparse flag {flag} did not set {attr_name}")

        # Mutex check for --no-hooks and --with-hooks together
        for cli_call in [main, run_argparse_cli]:
            with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    cli_call(["-C", self.drift_root.as_posix(), "plan", "--no-hooks", "--with-hooks", "pkg_a"])
                self.assertNotEqual(cm.exception.code, 0)

        # Deploy --dry-run flag propagation
        for flag in ["--dry-run", "-n"]:
            for cli_call in [main, run_argparse_cli]:
                with patch("drift.cli.cli_handlers.execute_plan") as mock_action:
                    with patch("sys.stdout", io.StringIO()):
                        cli_call(["-C", self.drift_root.as_posix(), "deploy", flag, "-f", "-r", "-c", "--no-deps", "--no-hooks", "pkg_a"])
                    self.assertTrue(mock_action.called)
                    _, kwargs = mock_action.call_args
                    self.assertEqual(kwargs.get("command_name"), "deploy")
                    opts = kwargs.get("options")
                    self.assertTrue(opts.dry_run)
                    self.assertTrue(opts.force)
                    self.assertTrue(opts.reinstall)
                    self.assertTrue(opts.no_cache)
                    self.assertTrue(opts.no_deps)
                    self.assertTrue(opts.no_hooks)

    def test_plan_stage_error_isolation_and_downstream_blocking(self) -> None:
        """Verifies stage planning exceptions are trapped in stage_errors, block install, and isolate failures."""
        self._setup_package("pkg_s_fail", {"file.txt": "v1\n"})
        self._setup_package("pkg_s_ok", {"file.txt": "v2\n"})

        workspace_config = load_workspace_config(self.drift_root)

        orig_plan_stage = __import__("drift.primitives.plan_repo", fromlist=["plan_package_stage"]).plan_package_stage

        def mock_plan_stage(pkg, install_base, render_base, drift_root):
            if pkg == "pkg_s_fail":
                raise RuntimeError("Simulated stage failure on pkg_s_fail")
            return orig_plan_stage(pkg, install_base, render_base, drift_root)

        with patch("drift.primitives.plan_repo.plan_package_stage", side_effect=mock_plan_stage):
            preview = preview_deploy(workspace_config, ["pkg_s_fail", "pkg_s_ok"])

        self.assertEqual(preview.status, "FAILED")

        # pkg_s_fail has stage error and install phase was blocked
        p_fail = preview.package_previews["pkg_s_fail"]
        self.assertIsNotNone(p_fail.error)
        self.assertIn("Simulated stage failure on pkg_s_fail", str(p_fail.error))
        self.assertIsNone(p_fail.install_plan)

        # pkg_s_ok succeeded completely
        p_ok = preview.package_previews["pkg_s_ok"]
        self.assertIsNone(p_ok.error)
        self.assertIsNotNone(p_ok.stage_plan)
        self.assertIsNotNone(p_ok.install_plan)

    def test_plan_install_error_isolation(self) -> None:
        """Verifies package-level install planning errors are isolated to the offending package."""
        self._setup_package("pkg_bad_target", {"file.txt": "bad\n"})
        self._setup_package("pkg_good_target", {"file.txt": "good\n"})

        # Override target directory of pkg_bad_target to resolve inside drift_root (InstallCollisionError)
        bad_cfg = (self.src_dir / "pkg_bad_target" / "drift_package.toml").read_text(encoding="utf-8")
        bad_cfg = bad_cfg.replace(f'target_directory = "{(self.host_target / "pkg_bad_target").as_posix()}"', f'target_directory = "{(self.drift_root / "invalid").as_posix()}"')
        (self.src_dir / "pkg_bad_target" / "drift_package.toml").write_text(bad_cfg, encoding="utf-8")

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, ["pkg_bad_target", "pkg_good_target"])

        self.assertEqual(preview.status, "FAILED")

        # pkg_bad_target reports error
        p_bad = preview.package_previews["pkg_bad_target"]
        self.assertIsNotNone(p_bad.error)
        self.assertIn("drift workspace root", str(p_bad.error))

        # pkg_good_target is completely healthy and has valid install plan
        p_good = preview.package_previews["pkg_good_target"]
        self.assertIsNone(p_good.error)
        self.assertIsNotNone(p_good.install_plan)

    def test_plan_global_error_pipeline_failure_banner(self) -> None:
        """Verifies prominent failure warnings in format_text and global_errors serialization in to_dict."""
        shared_target = self.host_target / "shared_collision"
        shared_target.mkdir(parents=True, exist_ok=True)

        self._setup_package("pkg_c1", {"col.txt": "1\n"})
        self._setup_package("pkg_c2", {"col.txt": "2\n"})

        for p in ("pkg_c1", "pkg_c2"):
            cfg = (self.src_dir / p / "drift_package.toml").read_text(encoding="utf-8")
            cfg = cfg.replace(f'target_directory = "{(self.host_target / p).as_posix()}"', f'target_directory = "{shared_target.as_posix()}"')
            (self.src_dir / p / "drift_package.toml").write_text(cfg, encoding="utf-8")

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, ["pkg_c1", "pkg_c2"])

        self.assertEqual(preview.status, "FAILED")
        self.assertTrue(len(preview.global_errors) > 0)

        # 1. Verify format_text prominent failure indicators
        text = preview.format_text()
        self.assertIn("🚨 Global Pre-Flight Errors (Real deploy pipeline will fail):", text)
        self.assertIn("💥 Real deployment pipeline will fail due to detected errors.", text)

        # 2. Verify to_dict serializes global_errors as list of strings
        d = preview.to_dict()
        self.assertIn("global_errors", d)
        self.assertTrue(len(d["global_errors"]) > 0)
        self.assertTrue(isinstance(d["global_errors"][0], str))
        self.assertIn("Cross-package destination conflicts", d["global_errors"][0])

        # 3. Verify CLI execution terminates with ExitCode.GENERAL_ERROR and prints failure banner
        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root.as_posix(), "plan", "pkg_c1", "pkg_c2"])
            self.assertEqual(cm.exception.code, ExitCode.GENERAL_ERROR)
        cli_out = stdout.getvalue()
        self.assertIn("Real deploy pipeline will fail", cli_out)

    def test_plan_disabled_package_blocked_by_default_and_allowed_by_adhoc_or_force(self) -> None:
        """Verifies planning a disabled package is blocked by default and allowed when --adhoc or --force is passed."""
        from drift.core.exceptions import PackageDisabledError, SafeguardError

        self._setup_package("pkg_disabled_plan", {"conf.txt": "val=1\n"}, enabled=False)

        workspace_config = load_workspace_config(self.drift_root)
        self.assertFalse(workspace_config.is_package_enabled("pkg_disabled_plan"))

        # 1. Default preview_deploy on disabled package -> FAILED with PackageDisabledError (SafeguardError) in global_errors
        preview_blocked = preview_deploy(workspace_config, ["pkg_disabled_plan"])
        self.assertEqual(preview_blocked.status, "FAILED")
        self.assertEqual(len(preview_blocked.global_errors), 1)
        self.assertIsInstance(preview_blocked.global_errors[0], PackageDisabledError)
        self.assertIsInstance(preview_blocked.global_errors[0], SafeguardError)
        self.assertEqual(preview_blocked.global_errors[0].packages, ["pkg_disabled_plan"])
        self.assertIn("Cannot plan disabled package(s): pkg_disabled_plan", str(preview_blocked.global_errors[0]))
        self.assertIn("--adhoc", str(preview_blocked.global_errors[0]))

        # 2. preview_deploy with adhoc=True -> SUCCESS
        preview_adhoc = preview_deploy(
            workspace_config,
            ["pkg_disabled_plan"],
            options=DeployOptions(adhoc=True),
        )
        self.assertEqual(preview_adhoc.status, "SUCCESS")
        self.assertIn("pkg_disabled_plan", preview_adhoc.package_previews)

        # 3. preview_deploy with force=True -> SUCCESS
        preview_force = preview_deploy(
            workspace_config,
            ["pkg_disabled_plan"],
            options=DeployOptions(force=True),
        )
        self.assertEqual(preview_force.status, "SUCCESS")
        self.assertIn("pkg_disabled_plan", preview_force.package_previews)

        # 4. Dual CLI Backend verification (plan and deploy -n)
        for runner in (main, run_argparse_cli):
            with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    runner(["-C", self.drift_root.as_posix(), "plan", "pkg_disabled_plan"])
                self.assertEqual(cm.exception.code, ExitCode.GENERAL_ERROR)

            with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    runner(["-C", self.drift_root.as_posix(), "deploy", "-n", "pkg_disabled_plan"])
                self.assertEqual(cm.exception.code, ExitCode.GENERAL_ERROR)

            for flag in ("--adhoc", "--ad-hoc", "--force"):
                stdout = io.StringIO()
                with patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
                    runner(["-C", self.drift_root.as_posix(), "plan", flag, "pkg_disabled_plan"])
                self.assertIn("pkg_disabled_plan", stdout.getvalue())

                stdout_dep = io.StringIO()
                with patch("sys.stdout", stdout_dep), patch("sys.stderr", io.StringIO()):
                    runner(["-C", self.drift_root.as_posix(), "deploy", "-n", flag, "pkg_disabled_plan"])
                self.assertIn("pkg_disabled_plan", stdout_dep.getvalue())

    def test_plan_missing_compiled_package_config_marks_render_failure_and_blocks_dependents(self) -> None:
        """Verifies missing compiled .drift/drift_package.toml after render marks render failure and skips install planning."""
        from drift.models import PackageRenderResult
        from drift.render.render_package import render_package as real_render_package

        self._setup_package("pkg_missing_cfg", {"data.txt": "hello\n"})
        self._setup_package("pkg_child_dep", {"child.txt": "world\n"}, deps=["pkg_missing_cfg"])
        workspace_config = load_workspace_config(self.drift_root)

        def fake_render(ws_cfg, pkg_dir, *args, **kwargs):
            if pkg_dir.name == "pkg_missing_cfg":
                (ws_cfg.render_path / "pkg_missing_cfg").mkdir(parents=True, exist_ok=True)
                return PackageRenderResult(
                    package="pkg_missing_cfg",
                    drift_root=ws_cfg.drift_root,
                    status="SUCCESS",
                )
            return real_render_package(ws_cfg, pkg_dir, *args, **kwargs)

        with patch("drift.primitives.plan_repo.render_package", side_effect=fake_render):
            preview = preview_deploy(workspace_config, ["pkg_missing_cfg", "pkg_child_dep"])

        self.assertEqual(preview.status, "FAILED")
        broken_prev = preview.package_previews["pkg_missing_cfg"]
        self.assertIsNotNone(broken_prev.error)
        self.assertIn("drift_package.toml", str(broken_prev.error))
        self.assertIsNone(broken_prev.stage_plan)
        self.assertIsNone(broken_prev.install_plan)

        child_prev = preview.package_previews["pkg_child_dep"]
        self.assertIsNotNone(child_prev.error)
        self.assertIn("Prerequisite package 'pkg_missing_cfg' failed to render.", str(child_prev.error))
        self.assertIsNone(child_prev.install_plan)

    def test_plan_loads_from_install_dir_with_masked_canonical_paths(self) -> None:
        """Verifies sandbox install planning loads PackageConfig.from_install_dir and preserves canonical masked tier paths."""
        from drift.config.package_config import PackageConfig
        from drift.utils.toml_utils import parse_toml

        pkg_name = "pkg_masked_paths"
        pkg_dir = self.src_dir / pkg_name
        pkg_dir.mkdir(parents=True, exist_ok=True)
        target_dir = self.host_target / pkg_name
        target_dir.mkdir(parents=True, exist_ok=True)

        (pkg_dir / "drift_package.tmpl.toml").write_text(
            f"""
[package]
name = "{pkg_name}"
enable_render = true
enable_install = true
install_method = "copy"
target_directory = "{target_dir.as_posix()}"

[env.override]
RECORDED_RENDER_DIR = "${{drift_package_render_dir}}"
RECORDED_INSTALL_DIR = "${{drift_package_install_dir}}"
""",
            encoding="utf-8",
        )
        (pkg_dir / "paths.tmpl.txt").write_text(
            "render=${RECORDED_RENDER_DIR}\ninstall=${RECORDED_INSTALL_DIR}\n",
            encoding="utf-8",
        )
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "enable", pkg_name])

        workspace_config = load_workspace_config(self.drift_root)
        captured_configs = []
        orig_from_install = PackageConfig.from_install_dir

        def spy_from_install(cls_or_pkg, *args, **kwargs):
            cfg = orig_from_install(cls_or_pkg, *args, **kwargs)
            captured_configs.append((cfg, parse_toml((cfg.pkg_tier_dir / ".drift" / "drift_package.toml").read_text(encoding="utf-8"))))
            return cfg

        with patch.object(PackageConfig, "from_install_dir", side_effect=spy_from_install):
            preview = preview_deploy(workspace_config, [pkg_name])

        self.assertEqual(preview.status, "SUCCESS")
        self.assertEqual(len(captured_configs), 1)
        loaded_cfg, compiled_dict = captured_configs[0]
        canonical_render = (workspace_config.render_path / pkg_name).as_posix()
        canonical_install = (workspace_config.install_path / pkg_name).as_posix()
        self.assertEqual(compiled_dict["env"]["override"]["RECORDED_RENDER_DIR"], canonical_render)
        self.assertEqual(compiled_dict["env"]["override"]["RECORDED_INSTALL_DIR"], canonical_install)
        self.assertEqual(loaded_cfg.ctx.env_resolve.effective.override["RECORDED_RENDER_DIR"], canonical_render)
        self.assertEqual(loaded_cfg.ctx.env_resolve.effective.override["RECORDED_INSTALL_DIR"], canonical_install)

    def test_plan_symlink_content_update_reports_in_place_via_existing_symlinks(self) -> None:
        """Verifies modifying a symlinked package file shows '(in-place via existing symlinks)' and no unconfigured hooks."""
        from drift.utils.file_inspect import check_can_symlink
        if not check_can_symlink():
            self.skipTest("Symlinks not supported on this host")

        (self.drift_root / "config" / "drift_workspace.local.toml").write_text(
            "[settings]\nenable_symlink_on_windows = true\n",
            encoding="utf-8",
        )

        pkg_name = "pkg_sym_update"
        pkg_dir = self._setup_package(
            pkg_name,
            {"dot-config/app.conf": "v = 1\n"},
            install_method="symlink",
        )
        self._deploy_package_clean(pkg_name)

        # Modify source file content while host symlink already points to install/pkg_sym_update/dot-config/app.conf
        (pkg_dir / "dot-config/app.conf").write_text("v = 2\n", encoding="utf-8")

        workspace_config = load_workspace_config(self.drift_root)
        preview = preview_deploy(workspace_config, [pkg_name])
        self.assertEqual(preview.status, "SUCCESS")

        pkg_prev = preview.package_previews[pkg_name]
        self.assertTrue(pkg_prev.has_changes)
        assert pkg_prev.install_plan is not None
        self.assertEqual(pkg_prev.install_plan.hooks_to_trigger, [])
        self.assertEqual(len(pkg_prev.install_plan.skipped), 1)

        text = preview.format_text()
        self.assertIn("🚀 Install Actions: (in-place via existing symlinks)", text)
        self.assertIn("(already linked)", text)
        self.assertNotIn("🚀 Install Actions: (0 actions)", text)

    def test_plan_catches_missing_hook_by_default_and_handles_skipped_requirements(self) -> None:
        """Verifies default `drift plan` catches missing hook scripts and treats unmet `[package.requirements]` as SKIPPED."""
        # 1. Missing hook script is caught on default `drift plan` (and bypassed with no_hooks=True)
        pkg_bad_hook = self._setup_package("pkg_missing_hook", {"a.txt": "1\n"})
        cfg_path = pkg_bad_hook / "drift_package.toml"
        cfg_path.write_text(
            cfg_path.read_text(encoding="utf-8") + '\n[hooks]\npost_install = "drift_hooks/does_not_exist.sh"\n',
            encoding="utf-8",
        )
        ws = load_workspace_config(self.drift_root)
        prev_fail = preview_deploy(ws, ["pkg_missing_hook"])
        self.assertEqual(prev_fail.status, "FAILED")
        self.assertIn("does_not_exist.sh", str(prev_fail.package_previews["pkg_missing_hook"].error))

        prev_bypass = preview_deploy(ws, ["pkg_missing_hook"], options=DeployOptions(no_hooks=True))
        self.assertEqual(prev_bypass.status, "SUCCESS")

        # 2. Package skipped due to unmet [package.requirements] succeeds with SKIPPED status instead of FAILED
        pkg_skip = self._setup_package("pkg_unmet_os", {"b.txt": "2\n"})
        skip_cfg = pkg_skip / "drift_package.toml"
        skip_cfg.write_text(
            skip_cfg.read_text(encoding="utf-8") + '\n[package.requirements]\nos = ["__nonexistent_os__"]\n',
            encoding="utf-8",
        )
        ws2 = load_workspace_config(self.drift_root)
        prev_skip = preview_deploy(ws2, ["pkg_unmet_os"])
        self.assertEqual(prev_skip.status, "SUCCESS")
        skip_pkg_prev = prev_skip.package_previews["pkg_unmet_os"]
        self.assertIsNone(skip_pkg_prev.error)
        self.assertIsNone(skip_pkg_prev.stage_plan)
        self.assertIsNone(skip_pkg_prev.install_plan)
        self.assertIn("[SKIPPED]", skip_pkg_prev.format_text())

    def test_plan_formats_paths_inside_drift_root_as_relative_posix_paths(self) -> None:
        """Verifies `drift plan` and `drift deploy -n` display paths inside drift_root as relative POSIX paths while keeping external host paths absolute."""
        pkg_name = "pkg_relpath"
        pkg_dir = self._setup_package(pkg_name, {"existing.conf": "v = 1\n"}, install_method="copy")
        self._deploy_package_clean(pkg_name)

        # Trigger host drift (Reverse Sync Plan) AND new source payload (Render + Stage + Install Actions)
        host_existing = self.host_target / pkg_name / "existing.conf"
        host_added = self.host_target / pkg_name / "added.conf"
        host_existing.write_text("v = 99\n", encoding="utf-8")
        (pkg_dir / "added.conf").write_text("added = true\n", encoding="utf-8")

        ws = load_workspace_config(self.drift_root)
        preview = preview_deploy(ws, [pkg_name])
        text = preview.format_text()

        self.assertNotIn(self.drift_root.as_posix(), text)
        self.assertIn(f"{host_existing.as_posix()} -> install/{pkg_name}/existing.conf", text)
        self.assertIn(f"src/{pkg_name}/added.conf -> render/{pkg_name}/added.conf", text)
        self.assertIn(f"render/{pkg_name}/added.conf -> install/{pkg_name}/added.conf", text)
        self.assertIn(f"install/{pkg_name}/added.conf -> {host_added.as_posix()}", text)

        # Verify both Typer (`main`) and Argparse (`run_argparse_cli`) CLI outputs (with --clean to re-emit Render Actions)
        for runner, cmd_args in (
            (main, ["-C", self.drift_root.as_posix(), "plan", "--clean", pkg_name]),
            (run_argparse_cli, ["-C", self.drift_root.as_posix(), "deploy", "-n", "--clean", pkg_name]),
        ):
            out_buf = io.StringIO()
            with patch("sys.stdout", out_buf), patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    runner(cmd_args)
            self.assertEqual(cm.exception.code, ExitCode.DRIFT_DETECTED)
            cli_out = out_buf.getvalue()
            self.assertIn_stripped(f"src/{pkg_name}/added.conf -> render/{pkg_name}/added.conf", cli_out)
            self.assertIn_stripped(f"render/{pkg_name}/added.conf -> install/{pkg_name}/added.conf", cli_out)
            self.assertIn_stripped(f"install/{pkg_name}/added.conf -> {host_added.as_posix()}", cli_out)
            self.assertIn_stripped(f"{host_existing.as_posix()} -> install/{pkg_name}/existing.conf", cli_out)
            self.assertNotIn(self.drift_root.as_posix(), cli_out)

        # Verify `--json` mode keeps canonical absolute paths and does not leak internal `drift_root` field
        json_buf = io.StringIO()
        with patch("sys.stdout", json_buf), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "plan", "--force", "--json", pkg_name])
        payload = json.loads(json_buf.getvalue())
        self.assertNotIn("drift_root", payload)
        self.assertNotIn("drift_root", payload["package_previews"][pkg_name])
        stage_actions = payload["package_previews"][pkg_name]["stage_plan"]["actions"]
        added_stage = [a for a in stage_actions if str(a.get("dst_path", "")).endswith("added.conf")]
        self.assertEqual(len(added_stage), 1)
        self.assertEqual(
            added_stage[0]["dst_path"],
            (self.drift_root / "install" / pkg_name / "added.conf").as_posix(),
        )

    def test_plan_render_actions_match_stage_actions_for_config_hooks_and_driftignore(self) -> None:
        """Verifies `drift plan` and `drift render -n` surface 1:1 Render Actions matching Stage Actions for config, hooks, .drift_ignore, and WRITE_CACHE."""
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.models import RenderOptions

        pkg_name = "pkg_ctrl_1to1"
        pkg_dir = self._setup_package(pkg_name, {"app.conf": "hello = 1\n"}, install_method="copy")
        hooks_dir = pkg_dir / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "h1.sh").write_text("#!/bin/sh\necho v1\n", encoding="utf-8")
        (hooks_dir / "old.sh").write_text("#!/bin/sh\necho old\n", encoding="utf-8")
        self._deploy_package_clean(pkg_name)

        # 1. Static drift_package.toml update -> 3 Render Actions (intermediate copy, WRITE_CONFIG, WRITE_CACHE),
        #    and 1 Stage Action (.drift/drift_package.toml only; render-only cache/intermediate artifacts excluded)
        cfg_file = pkg_dir / "drift_package.toml"
        cfg_file.write_text(cfg_file.read_text(encoding="utf-8") + '\n[env.default]\nFOO = "2"\n', encoding="utf-8")
        ws1 = load_workspace_config(self.drift_root)
        render_dry1 = run_primitive_2_render_packages(ws1, [pkg_name], RenderOptions(dry_run=True, silent=True))
        prev1 = preview_deploy(ws1, [pkg_name])
        p1 = prev1.package_previews[pkg_name]
        assert p1.render_plan is not None and p1.stage_plan is not None
        r1_mut = [a for a in p1.render_plan.actions if a.action_type != FileActionType.SKIP_IDENTICAL]
        s1_mut = [a for a in p1.stage_plan.actions if a.action_type != FileActionType.SKIP_IDENTICAL]
        self.assertEqual(len(r1_mut), 3)
        self.assertEqual(len(s1_mut), 1)
        self.assertEqual(
            s1_mut[0].dst_path,
            self.drift_root / "install" / pkg_name / ".drift" / "drift_package.toml",
        )
        self.assertEqual(
            {a.action_type for a in r1_mut},
            {FileActionType.UPDATE_COPY, FileActionType.WRITE_CONFIG, FileActionType.WRITE_CACHE},
        )
        self.assertEqual(
            [(a.action_type, a.dst_path) for a in render_dry1.packages[0].actions],
            [(a.action_type, a.dst_path) for a in p1.render_plan.actions],
        )
        text1 = prev1.format_text()
        self.assertIn("🎨 Render Actions: (3 actions)", text1)
        self.assertIn("⚙️ [WRITE_CONFIG]    render/pkg_ctrl_1to1/.drift/drift_package.toml", text1)
        self.assertIn("💾 [WRITE_CACHE]     render/pkg_ctrl_1to1/.drift/render_lock.json", text1)
        self.assertIn("📁 Stage Actions: (1 action)", text1)

        # Deploy clean baseline before Case 2
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "deploy", pkg_name])

        # 2. drift_hooks/* add + modify + delete -> 4 Render Actions (3 hooks + WRITE_CACHE), 3 Stage Actions (3 hooks)
        (hooks_dir / "h1.sh").write_text("#!/bin/sh\necho v2\n", encoding="utf-8")
        (hooks_dir / "new_hook.tmpl.sh").write_text("#!/bin/sh\necho ${FOO}\n", encoding="utf-8")
        (hooks_dir / "old.sh").unlink()
        ws2 = load_workspace_config(self.drift_root)
        render_dry2 = run_primitive_2_render_packages(ws2, [pkg_name], RenderOptions(dry_run=True, silent=True))
        prev2 = preview_deploy(ws2, [pkg_name])
        p2 = prev2.package_previews[pkg_name]
        assert p2.render_plan is not None and p2.stage_plan is not None
        r2_mut = [a for a in p2.render_plan.actions if a.action_type != FileActionType.SKIP_IDENTICAL]
        s2_mut = [a for a in p2.stage_plan.actions if a.action_type != FileActionType.SKIP_IDENTICAL]
        self.assertEqual(len(r2_mut), 4)
        self.assertEqual(len(s2_mut), 3)
        self.assertEqual(
            {a.action_type for a in r2_mut},
            {
                FileActionType.UPDATE_COPY,
                FileActionType.RENDER_ITEM,
                FileActionType.DELETE_ITEM,
                FileActionType.WRITE_CACHE,
            },
        )
        self.assertEqual(
            [(a.action_type, a.dst_path) for a in render_dry2.packages[0].actions],
            [(a.action_type, a.dst_path) for a in p2.render_plan.actions],
        )

        # Deploy clean baseline before Case 3
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "deploy", pkg_name])

        # 3. .drift_ignore creation -> 1 Render Action == 1 Stage Action (lockfile untouched)
        (pkg_dir / ".drift_ignore").write_text("^.*\\.bak$\n", encoding="utf-8")
        ws3 = load_workspace_config(self.drift_root)
        prev3 = preview_deploy(ws3, [pkg_name])
        p3 = prev3.package_previews[pkg_name]
        assert p3.render_plan is not None and p3.stage_plan is not None
        r3_mut = [a for a in p3.render_plan.actions if a.action_type != FileActionType.SKIP_IDENTICAL]
        s3_mut = [a for a in p3.stage_plan.actions if a.action_type != FileActionType.SKIP_IDENTICAL]
        self.assertEqual(len(r3_mut), 1)
        self.assertEqual(len(s3_mut), 1)
        self.assertEqual(r3_mut[0].action_type, FileActionType.CREATE_COPY)
        self.assertEqual(
            r3_mut[0].dst_path,
            self.drift_root / "render" / pkg_name / ".drift" / ".drift_ignore",
        )

    def test_plan_staged_state_and_hook_only_stage_delta_align_with_deploy(self) -> None:
        """Verifies 'staged' state is not treated as a midway error in plan, and can_skip matches live deploy."""
        from drift.core.constants import STATE_REGISTRY_FILE_NAME
        from drift.core.state_registry import load_state_registry

        pkg_name = "pkg_plan_staged"
        pkg_dir = self.drift_root / "src" / pkg_name
        hooks_dir = pkg_dir / "drift_hooks"
        hooks_dir.mkdir(parents=True)
        hook_file = hooks_dir / "upd.py"
        hook_file.write_text("#!/usr/bin/env python3\nprint('v1')\n", encoding="utf-8")
        hook_file.chmod(0o755)
        target_dir = self.host_target / pkg_name
        target_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "drift_package.toml").write_text(
            f'[package]\nname = "{pkg_name}"\ntarget_directory = "{target_dir.as_posix()}"\n'
            f'install_method = "copy"\n\n[hooks]\npost_update = "drift_hooks/upd.py"\n',
            encoding="utf-8",
        )
        (pkg_dir / "app.conf").write_text("k=1\n", encoding="utf-8")
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "enable", pkg_name])
            main(["-C", self.drift_root.as_posix(), "deploy", pkg_name])

        # 1. Hook-only source edit on an 'installed' package -> stage_plan.has_changes=True => install_plan.can_skip=False
        hook_file.write_text("#!/usr/bin/env python3\nprint('v2')\n", encoding="utf-8")
        ws1 = load_workspace_config(self.drift_root)
        prev1 = preview_deploy(ws1, [pkg_name])
        self.assertEqual(prev1.status, "SUCCESS")
        p1 = prev1.package_previews[pkg_name]
        assert p1.install_plan is not None
        self.assertFalse(p1.install_plan.can_skip)
        self.assertIn("Hooks: post_update", prev1.format_text())

        # 2. Manual `render` + `stage` puts state.toml into 'staged' (0 remaining stage diff) -> plan still succeeds & shows hook
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            main(["-C", self.drift_root.as_posix(), "render", pkg_name])
            main(["-C", self.drift_root.as_posix(), "stage", pkg_name])

        state_file = self.drift_root / "install" / STATE_REGISTRY_FILE_NAME
        reg = load_state_registry(state_file)
        self.assertEqual(reg.get_package_state(pkg_name), "staged")

        ws2 = load_workspace_config(self.drift_root)
        prev2 = preview_deploy(ws2, [pkg_name])
        self.assertEqual(prev2.status, "SUCCESS", msg=str(prev2.global_errors))
        p2 = prev2.package_previews[pkg_name]
        self.assertIsNone(p2.error)
        assert p2.install_plan is not None
        self.assertFalse(p2.install_plan.can_skip)
        text2 = prev2.format_text()
        self.assertIn("Install Actions: (no host file changes)", text2)
        self.assertIn("Hooks: post_update", text2)

        # 3. Genuine midway state ('installing') MUST still be flagged as FAILED
        reg.set_package_state(pkg_name, "installing")
        reg.save()
        prev_midway = preview_deploy(ws2, [pkg_name])
        self.assertEqual(prev_midway.status, "FAILED")
        self.assertIn("midway transaction state 'installing'", str(prev_midway.package_previews[pkg_name].error))

    def test_preview_deploy_preserves_explicit_hook_exec_flags_no_hooks_false(self) -> None:
        """Verifies Q8a: DeployOptions(flags=HookExecFlags(no_hooks=False)) executes prepare_source in sandbox without requiring with_hooks=True."""
        from drift.hooks.lifecycle_hooks import HookExecFlags

        pkg_name = "pkg_explicit_flags"
        pkg_dir = self._setup_package(pkg_name, {"static.txt": "ok\n"}, install_method="copy")
        hooks_dir = pkg_dir / "drift_hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        marker = self.drift_root / "explicit_flags_ran.txt"
        (hooks_dir / "prep.py").write_text(
            f"import pathlib\npathlib.Path({marker.as_posix()!r}).write_text('RAN', encoding='utf-8')\n",
            encoding="utf-8",
        )
        cfg = pkg_dir / "drift_package.toml"
        cfg.write_text(cfg.read_text(encoding="utf-8") + '\n[hooks]\nprepare_source = "drift_hooks/prep.py"\n', encoding="utf-8")

        ws = load_workspace_config(self.drift_root)
        prev = preview_deploy(ws, [pkg_name], options=DeployOptions(flags=HookExecFlags(no_hooks=False, streaming=False)))
        self.assertEqual(prev.status, "SUCCESS")
        self.assertTrue(marker.is_file())

    def test_preview_deploy_logs_batch_header_without_phase1_info_noise(self) -> None:
        """Verifies plan_repo logs a counted task header and does not leak Phase 1 SKIP_IDENTICAL/Rendering INFO noise."""
        from drift.core.constants import set_test_mode

        pkg_name = "pkg_plan_log"
        self._setup_package(pkg_name, {"app.conf": "v=1\n"}, install_method="copy")
        ws = load_workspace_config(self.drift_root)

        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
                with self.assertLogs("drift", level="INFO") as cm:
                    prev = preview_deploy(ws, [pkg_name])
                self.assertEqual(prev.status, "SUCCESS")
                self.assertTrue(any("📋 Planning deployment for 1 package: pkg_plan_log" in m for m in cm.output))
                self.assertFalse(any("SKIP_IDENTICAL" in m for m in cm.output))
                self.assertFalse(any("📦 Rendering package" in m for m in cm.output))
        finally:
            set_test_mode(True, enable_logging=False)

    def test_plan_gc_previews_orphans_hints_and_handles_modified_drift_and_dep_updates(self) -> None:
        """BUG-087: drift plan --gc previews orphan uninstalls/purges, detects modified orphan drift, and uses Phase 1 deps."""
        # 1. Deploy pkg_lib and pkg_app (pkg_app requires pkg_lib)
        self._setup_package("pkg_lib", {"lib.conf": "lib=1\n"}, install_method="copy")
        pkg_app_dir = self._setup_package("pkg_app", {"app.conf": "app=1\n"}, deps=["pkg_lib"], install_method="copy")
        ws = load_workspace_config(self.drift_root)
        from drift.primitives.deploy_repo import run_primitive_deploy_pipeline

        res_deploy = run_primitive_deploy_pipeline(ws)
        self.assertEqual(res_deploy.status, "SUCCESS", msg=str(res_deploy.failure))

        # 2. Disable pkg_lib AND edit src/pkg_app/drift_package.toml to drop its dependency on pkg_lib
        ws_toml = self.drift_root / "config" / "drift_workspace.toml"
        ws_toml.write_text(
            ws_toml.read_text(encoding="utf-8").replace("pkg_lib = true", "pkg_lib = false"),
            encoding="utf-8",
        )
        pkg_app_toml = pkg_app_dir / "drift_package.toml"
        pkg_app_toml.write_text(
            pkg_app_toml.read_text(encoding="utf-8").replace('dependencies = ["pkg_lib"]', "dependencies = []"),
            encoding="utf-8",
        )

        ws2 = load_workspace_config(self.drift_root)
        # 2a. Without --gc: shows disabled_installed_packages hint, gc_preview is None
        prev_no_gc = preview_deploy(ws2)
        self.assertEqual(prev_no_gc.status, "SUCCESS")
        self.assertIsNone(prev_no_gc.gc_preview)
        self.assertEqual(prev_no_gc.disabled_installed_packages, ["pkg_lib"])
        self.assertIn("drift deploy --gc", prev_no_gc.format_text())

        # 2b. With --gc: uses Phase 1 updated pkg_app metadata (no false MissingDependencyError) and previews pkg_lib uninstall
        prev_gc = preview_deploy(ws2, options=DeployOptions(gc=True))
        self.assertEqual(prev_gc.status, "SUCCESS", msg=str(prev_gc.global_errors))
        self.assertIsNotNone(prev_gc.gc_preview)
        assert prev_gc.gc_preview is not None
        self.assertEqual(prev_gc.gc_preview.uninstalled_orphans, ["pkg_lib"])
        self.assertTrue(prev_gc.has_changes)
        gc_text = prev_gc.format_text(verbose=True)
        self.assertIn("Garbage Collection Preview (--gc):", gc_text)
        self.assertIn("Orphan package to uninstall (1): pkg_lib", gc_text)
        # Host file and install/state.toml remain untouched by plan --gc
        lib_host_file = self.host_target / "pkg_lib" / "lib.conf"
        self.assertTrue(lib_host_file.is_file())

        # 3. Locally modify pkg_lib's host file -> plan --gc surfaces DRIFT_DETECTED (with consistent count and no adopt hint)
        lib_host_file.write_text("local_orphan_edit\n", encoding="utf-8")
        prev_drift = preview_deploy(ws2, options=DeployOptions(gc=True))
        self.assertEqual(prev_drift.status, "DRIFT_DETECTED")
        self.assertEqual(prev_drift.packages_with_drift, ["pkg_lib"])
        self.assertIn("pkg_lib", prev_drift.drift_warnings)
        self.assertIn("drift gc --keep-modified", prev_drift.drift_warnings["pkg_lib"])
        drift_text = prev_drift.format_text()
        self.assertIn("1 drifted", drift_text)
        self.assertNotIn("Run 'drift adopt'", drift_text)

        prev_force = preview_deploy(ws2, options=DeployOptions(gc=True, force=True))
        self.assertEqual(prev_force.status, "SUCCESS", msg=str(prev_force.global_errors))
        assert prev_force.gc_preview is not None
        self.assertEqual(prev_force.gc_preview.uninstalled_orphans, ["pkg_lib"])

        # 4. New enabled package requiring disabled orphan pkg_lib is caught by plan --gc as FAILED
        self._setup_package("pkg_new_dep", {"new.conf": "n=1\n"}, deps=["pkg_lib"], install_method="copy")
        ws_new_dep = load_workspace_config(self.drift_root)
        prev_new_dep = preview_deploy(ws_new_dep, options=DeployOptions(gc=True))
        self.assertEqual(prev_new_dep.status, "FAILED")
        self.assertTrue(any("pkg_new_dep" in str(e) for e in prev_new_dep.global_errors))
        # Disable pkg_new_dep so step 5 tests clean all-disabled state
        ws_toml.write_text(
            ws_toml.read_text(encoding="utf-8").replace("pkg_new_dep = true", "pkg_new_dep = false"),
            encoding="utf-8",
        )

        # 5. Missing orphan pre_uninstall hook is caught by plan --gc unless --no-hooks is passed
        lib_install_cfg = self.drift_root / "install" / "pkg_lib" / ".drift" / "drift_package.toml"
        orig_lib_install_cfg = lib_install_cfg.read_text(encoding="utf-8")
        lib_install_cfg.write_text(
            orig_lib_install_cfg + '\n[hooks]\npre_uninstall = "drift_hooks/missing_uninst.sh"\n',
            encoding="utf-8",
        )
        try:
            prev_missing_hook = preview_deploy(ws2, options=DeployOptions(gc=True, force=True))
            self.assertEqual(prev_missing_hook.status, "FAILED")
            self.assertTrue(any("missing_uninst.sh" in str(e) for e in prev_missing_hook.global_errors))

            prev_no_hooks = preview_deploy(ws2, options=DeployOptions(gc=True, force=True, no_hooks=True))
            self.assertEqual(prev_no_hooks.status, "SUCCESS", msg=str(prev_no_hooks.global_errors))
        finally:
            lib_install_cfg.write_text(orig_lib_install_cfg, encoding="utf-8")

        # 6. When ALL packages are disabled (0 active packages), plan --gc still runs GC preview
        ws_toml.write_text(
            ws_toml.read_text(encoding="utf-8").replace("pkg_app = true", "pkg_app = false"),
            encoding="utf-8",
        )
        ws3 = load_workspace_config(self.drift_root)
        prev_empty_gc = preview_deploy(ws3, options=DeployOptions(gc=True, force=True))
        self.assertEqual(prev_empty_gc.status, "SUCCESS", msg=str(prev_empty_gc.global_errors))
        assert prev_empty_gc.gc_preview is not None
        self.assertCountEqual(prev_empty_gc.gc_preview.uninstalled_orphans, ["pkg_app", "pkg_lib"])
        self.assertTrue(prev_empty_gc.has_changes)


if __name__ == "__main__":
    unittest.main()


