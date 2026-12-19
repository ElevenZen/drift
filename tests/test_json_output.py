import os
import sys
import json
import tempfile
import unittest
import subprocess
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from drift.cli import main
from drift.core.file_action import NormalFileAction, FileActionType
from drift.models import (
    SerializableModel,
    NextActionType,
    PackageInstallPlan,
    PackageInstallResult,
    InstallResult,
    StatusResult,
    DeployResult,
    DeployFailure,
    UninstallResult,
    PackageUninstallResult,
    PackageUninstallPlan,
    PackageReverseSyncPlan,
    PackageReverseSyncResult,
    GcResult,
    AdoptResult,
    NewPackageResult,
    AddResourcePlan,
    AddResourceResult,
    RollbackResult,
    RepairResult,
)
from drift.core.constants import InstallMethod
from tests.test_utils import TestCaseUtilityMixin


class TestResultModels(unittest.TestCase):
    """Unit tests for result models and serialization."""

    def test_serialization_primitives(self) -> None:
        ws_root = Path("/workspace").resolve()
        host_home = Path("/home/user").resolve()
        plan = PackageInstallPlan(
            package="zsh",
            drift_root=ws_root,
            target_directory=host_home.as_posix(),
            install_method=InstallMethod.SYMLINK,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.CREATE_SYMLINK,
                    src_path=ws_root / "install/zsh/dot-zshrc",
                    dst_path=host_home / ".zshrc",
                )
            ],
            hooks_to_trigger=["pre_install", "post_install"],
        )
        pkg_res = PackageInstallResult(
            plan=plan,
            is_first_time=True
        )
        data = pkg_res.to_dict()
        self.assertEqual(data["package"], "zsh")
        self.assertEqual(len(data["plan"]["actions"]), 1)
        self.assertEqual(data["plan"]["actions"][0]["action_type"], "CREATE_SYMLINK")
        self.assertEqual(data["plan"]["actions"][0]["src_path"], f"{ws_root.as_posix()}/install/zsh/dot-zshrc")
        self.assertEqual(data["plan"]["actions"][0]["dst_path"], f"{host_home.as_posix()}/.zshrc")

        json_str = pkg_res.to_json()
        parsed = json.loads(json_str)
        self.assertEqual(parsed["package"], "zsh")
        self.assertEqual(parsed["is_first_time"], True)
        self.assertEqual(parsed["plan"]["actions"][0]["action_type"], "CREATE_SYMLINK")

    def test_install_plan_format_text(self) -> None:
        ws_root = Path("/workspace").resolve()
        host_home = Path("/home/user").resolve()
        plan = PackageInstallPlan(
            package="zsh",
            drift_root=ws_root,
            target_directory=host_home.as_posix(),
            install_method=InstallMethod.SYMLINK,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.ENSURE_DIR,
                    dst_path=host_home / ".config",
                ),
                NormalFileAction(
                    action_type=FileActionType.CREATE_SYMLINK,
                    src_path=ws_root / "install/zsh/dot-zshrc",
                    dst_path=host_home / ".zshrc",
                ),
                NormalFileAction(
                    action_type=FileActionType.BACKUP_OVERWRITE,
                    src_path=host_home / ".zshrc",
                    dst_path=ws_root / "backup/zsh/overwritten/dot-zshrc",
                    reason="Pre-existing file collision",
                ),
            ],
            hooks_to_trigger=["pre_install", "post_install"],
        )
        plan_text = plan.format_text()
        self.assertIn("Package 'zsh':", plan_text)
        self.assertIn(f"Target: {host_home.as_posix()}", plan_text)
        self.assertIn("Method: symlink", plan_text)
        self.assertIn("[ENSURE_DIR]", plan_text)
        self.assertIn("[CREATE_SYMLINK]", plan_text)
        self.assertIn("[BACKUP_OVERWRITE]", plan_text)
        self.assertIn("pre_install, post_install", plan_text)
        self.assertIn("1 to create", plan_text)
        self.assertIn("1 to backup", plan_text)

        result = InstallResult(
            status="SUCCESS",
            packages=[
                PackageInstallResult(
                    plan=plan,
                )
            ],
            dry_run=True,
        )
        dry_run_text = result.format_text()
        self.assertIn("[DRY-RUN] Package Install Simulation Plan", dry_run_text)
        self.assertIn("zero host mutations performed", dry_run_text)

    def test_deploy_failure_model(self) -> None:
        failure = DeployFailure(
            step_index=0,
            step_name="sentinel_drift_check",
            package="nvim",
            error_message="System drift detected in package 'nvim'",
            error_type="RuntimeError",
            requires_rollback=False,
            next_action_type=NextActionType.ADOPT_OR_FORCE,
            recommended_command="drift adopt nvim",
            drifted_files=["M nvim/init.lua"]
        )
        deploy_res = DeployResult(
            status="ABORTED_DRIFT",
            target_packages=["nvim"],
            failure=failure
        )
        parsed = json.loads(deploy_res.to_json())
        self.assertEqual(parsed["status"], "ABORTED_DRIFT")
        self.assertEqual(parsed["failure"]["next_action_type"], "adopt_or_force")
        self.assertEqual(parsed["failure"]["requires_rollback"], False)
        self.assertEqual(parsed["failure"]["recommended_command"], "drift adopt nvim")

    def test_uninstall_result_iteration(self) -> None:
        ws_root = Path("/workspace").resolve()
        host_test = Path("/home/test").resolve()
        un = UninstallResult(
            packages=[
                PackageUninstallResult(
                    plan=PackageUninstallPlan(
                        package="pkg_a",
                        drift_root=ws_root,
                        install_method=InstallMethod.SYMLINK,
                        target_directory=host_test.as_posix(),
                    )
                ),
                PackageUninstallResult(
                    plan=PackageUninstallPlan(
                        package="pkg_b",
                        drift_root=ws_root,
                        install_method=InstallMethod.COPY,
                        target_directory=host_test.as_posix(),
                    ),
                    status="FAILED",
                ),
            ]
        )
        # Verify backward compatibility iteration
        uninstalled = list(un)
        self.assertEqual(uninstalled, ["pkg_a"])
        self.assertEqual(len(un), 1)

        # Verify error_message serialization and formatting across UninstallResult, InstallResult, ReverseSync, and NextActionType
        failed_un = UninstallResult(
            status="FAILED",
            packages=[
                PackageUninstallResult(
                    plan=PackageUninstallPlan(
                        package="pkg_b",
                        drift_root=ws_root,
                        install_method=InstallMethod.COPY,
                        target_directory=host_test.as_posix(),
                    ),
                    status="FAILED",
                    error_message="uninstall failed",
                ),
            ],
            error_message="uninstall failed",
        )
        self.assertIn("Error: uninstall failed", failed_un.format_text())
        un_pkg_dict = failed_un.to_dict()["packages"][0]
        self.assertEqual(un_pkg_dict["error_message"], "uninstall failed")
        self.assertNotIn("error", un_pkg_dict)

        failed_inst = InstallResult(status="FAILED", error_message="batch apply failed")
        self.assertIn("Error: batch apply failed", failed_inst.format_text())
        self.assertEqual(failed_inst.to_dict()["error_message"], "batch apply failed")

        rs_plan = PackageReverseSyncPlan(
            package="pkg_rs",
            drift_root=ws_root,
            target_directory=host_test.as_posix(),
            status="FAILED",
            error_message="reverse sync boom",
        )
        self.assertIn("Error: reverse sync boom", rs_plan.format_text())
        rs_plan_dict = rs_plan.to_dict()
        self.assertEqual(rs_plan_dict["error_message"], "reverse sync boom")
        self.assertNotIn("error", rs_plan_dict)

        rs_pkg_dict = PackageReverseSyncResult(
            package="pkg_rs",
            target_directory=host_test.as_posix(),
            status="FAILED",
            error_message="reverse sync boom",
        ).to_dict()
        self.assertEqual(rs_pkg_dict["error_message"], "reverse sync boom")
        self.assertNotIn("error", rs_pkg_dict)

        self.assertEqual(NextActionType.MANUAL_INSPECTION.value, "manual_inspection")

    def test_add_resource_result_serialization(self) -> None:
        ws_root = Path("/workspace").resolve()
        host_home = Path("/home/user").resolve()
        zshrc_posix = f"{host_home.as_posix()}/.zshrc"
        plan = AddResourcePlan(
            package="zsh",
            drift_root=ws_root,
            source_directory=ws_root / "src/zsh",
            target_directory=host_home,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.CREATE_COPY,
                    src_path=host_home / ".zshrc",
                    dst_path=ws_root / "src/zsh/dot-zshrc",
                )
            ],
            dry_run=True,
        )
        res = AddResourceResult(
            package="zsh",
            imported_files=[zshrc_posix],
            dry_run=True,
            plan=plan,
        )
        data = res.to_dict()
        self.assertEqual(data["command"], "add")
        self.assertEqual(data["package"], "zsh")
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["imported_files"], [zshrc_posix])
        self.assertEqual(data["plan"]["package"], "zsh")
        self.assertEqual(data["plan"]["source_directory"], (ws_root / "src/zsh").as_posix())
        self.assertEqual(data["plan"]["target_directory"], host_home.as_posix())
        self.assertNotIn("src_dir_to_render", data["plan"])
        self.assertNotIn("target_base", data["plan"])
        self.assertEqual(len(data["plan"]["actions"]), 1)
        self.assertEqual(data["plan"]["actions"][0]["src_path"], zshrc_posix)
        self.assertEqual(data["plan"]["actions"][0]["dst_path"], f"{ws_root.as_posix()}/src/zsh/dot-zshrc")
        parsed = json.loads(res.to_json())
        self.assertEqual(parsed["plan"]["actions"][0]["action_type"], "CREATE_COPY")


class TestCLIJsonOutput(TestCaseUtilityMixin, unittest.TestCase):
    """Integration tests verifying CLI output with --json."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = os.path.join(self.temp_dir.name, "drift_workspace")
        os.makedirs(self.drift_root, exist_ok=True)

        subprocess.run(["git", "init"], cwd=self.drift_root, check=True, capture_output=True)

        from drift.primitives.workspace_init import init_drift_workspace
        init_drift_workspace(Path(self.drift_root), force=True)

        for d in [self.drift_root, os.path.join(self.drift_root, "render"), os.path.join(self.drift_root, "install")]:
            subprocess.run(["git", "-C", d, "config", "user.name", "Test User"], check=True, capture_output=True)
            subprocess.run(["git", "-C", d, "config", "user.email", "test@example.com"], check=True, capture_output=True)

        self.target_dir = os.path.join(self.temp_dir.name, "home")
        os.makedirs(self.target_dir, exist_ok=True)

        # Update drift_workspace.toml
        self.config_dir = os.path.join(self.drift_root, "config")
        with open(os.path.join(self.config_dir, "drift_workspace.toml"), "w", encoding="utf-8") as f:
            f.write(f"""
            [workspace]
            source_directory = "src"
            render_directory = "render"
            install_directory = "install"
            default_target_directory = "{Path(self.target_dir).as_posix()}"
            default_install_method = "copy"

            [packages.enable]
            pkg_a = true
            pkg_b = false
            """)

        self.src_dir = os.path.join(self.drift_root, "src")
        pkg_path = os.path.join(self.src_dir, "pkg_a")
        os.makedirs(pkg_path, exist_ok=True)
        with open(os.path.join(pkg_path, "drift_package.toml"), "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "pkg_a"
            install_method = "copy"
            target_directory = "{Path(self.target_dir).as_posix()}"
            """)
        with open(os.path.join(pkg_path, "test.txt"), "w", encoding="utf-8") as f:
            f.write("test content")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _run_cli_json(self, args: list) -> dict:
        stdout = StringIO()
        old_stdout = sys.stdout
        sys.stdout = stdout
        try:
            main(args)
        finally:
            sys.stdout = old_stdout
        raw = stdout.getvalue().strip()
        return json.loads(raw)

    def test_status_json(self) -> None:
        res = self._run_cli_json(["-C", self.drift_root, "status", "--json"])
        self.assertEqual(res["command"], "status")
        self.assertEqual(res["status"], "SUCCESS")
        self.assertIn("overall_status", res)
        self.assertIn("packages", res)
        self.assertTrue(any(p["package"] == "pkg_a" for p in res["packages"]))

    def test_status_list_json(self) -> None:
        self._run_cli_json(["-C", self.drift_root, "deploy", "pkg_a", "--json"])
        res = self._run_cli_json(["-C", self.drift_root, "status", "-l", "--json"])
        self.assertEqual(res["command"], "status")
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(res["overall_status"], "UNKNOWN")
        self.assertTrue(res["list_only"])
        self.assertIn("packages", res)
        self.assertTrue(any(p["package"] == "pkg_a" for p in res["packages"]))
        self.assertTrue(all("name" not in p for p in res["packages"]))

    def test_diff_json(self) -> None:
        res = self._run_cli_json(["-C", self.drift_root, "diff", "--json"])
        self.assertEqual(res["command"], "diff")
        self.assertEqual(res["status"], "SUCCESS")
        self.assertIn("packages", res)

    def test_deploy_json_success(self) -> None:
        res = self._run_cli_json(["-C", self.drift_root, "deploy", "pkg_a", "--json"])
        self.assertEqual(res["command"], "deploy")
        self.assertEqual(res["status"], "SUCCESS")
        self.assertIn("pkg_a", res["target_packages"])
        self.assertTrue(len(res["deployed_packages"]) > 0)
        self.assertTrue(len(res["completed_steps"]) > 0)
        self.assertEqual(res["completed_steps"][0]["step_name"], "template_rendering")
        self.assertTrue(all("name" not in step for step in res["completed_steps"]))

    def test_new_package_json(self) -> None:
        res = self._run_cli_json(["-C", self.drift_root, "new", "pkg_c", "--json"])
        self.assertEqual(res["command"], "new")
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(res["package"], "pkg_c")
        self.assertTrue(os.path.isdir(res["source_directory"]))
        self.assertNotIn("package_dir", res)
        self.assertTrue(os.path.exists(res["config_file"]))

    def test_gc_json(self) -> None:
        res = self._run_cli_json(["-C", self.drift_root, "gc", "--json"])
        self.assertEqual(res["command"], "gc")
        self.assertEqual(res["status"], "SUCCESS")
        self.assertIn("uninstalled_orphans", res)

    def test_repair_json(self) -> None:
        res = self._run_cli_json(["-C", self.drift_root, "repair", "--json"])
        self.assertEqual(res["command"], "repair")
        self.assertEqual(res["status"], "SUCCESS")
        self.assertEqual(res["overall_health"], "GOOD")
        self.assertIn("checks", res)
        self.assertTrue(all(c["status"] in ("GOOD", "BROKEN", "NOT_FOUND") for c in res["checks"]))

    def test_deploy_sentinel_drift_failure_json(self) -> None:
        # First deploy pkg_a
        self._run_cli_json(["-C", self.drift_root, "deploy", "pkg_a", "--json"])

        # Now drift the host file
        host_file = os.path.join(self.target_dir, "test.txt")
        with open(host_file, "w", encoding="utf-8") as f:
            f.write("drifted content on host")

        # Deploy without force should output error JSON with status ABORTED_DRIFT
        stdout = StringIO()
        old_stdout = sys.stdout
        sys.stdout = stdout
        try:
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root, "deploy", "pkg_a", "--json"])
            self.assertEqual(cm.exception.code, 3)
        finally:
            sys.stdout = old_stdout

        raw = stdout.getvalue().strip()
        res = json.loads(raw)
        self.assertEqual(res["status"], "ABORTED_DRIFT")
        self.assertIsNotNone(res["failure"])
        self.assertEqual(res["failure"]["next_action_type"], "adopt_or_force")
        self.assertEqual(res["failure"]["requires_rollback"], False)
        self.assertEqual(res["failure"]["recommended_command"], "drift adopt")

    def test_deploy_with_hook_json_does_not_pollute_stdout(self) -> None:
        """Verifies that hook stdout is NOT streamed to sys.stdout in --json mode, maintaining clean JSON output."""
        hooks_dir = os.path.join(self.src_dir, "pkg_a", "drift_hooks")
        os.makedirs(hooks_dir, exist_ok=True)
        hook_script = os.path.join(hooks_dir, "post_render.sh")
        with open(hook_script, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho 'RAW_HOOK_OUTPUT_SHOULD_NOT_POLLUTE_JSON'\n")
        os.chmod(hook_script, 0o755)

        # Update pkg_a config to enable post_render hook
        cfg_path = os.path.join(self.src_dir, "pkg_a", "drift_package.toml")
        with open(cfg_path, "a", encoding="utf-8") as f:
            f.write("\n[hooks]\npost_render = 'drift_hooks/post_render.sh'\n")

        stdout = StringIO()
        old_stdout = sys.stdout
        sys.stdout = stdout
        try:
            main(["-C", self.drift_root, "render", "pkg_a", "--json"])
        finally:
            sys.stdout = old_stdout

        raw = stdout.getvalue().strip()
        self.assertNotIn("RAW_HOOK_OUTPUT_SHOULD_NOT_POLLUTE_JSON", raw)
        parsed = json.loads(raw)
        self.assertEqual(parsed["status"], "SUCCESS")

    def test_deploy_post_update_hook_failure_json_no_rollback(self) -> None:
        """Verifies that when failure_is_fatal=False, failed hook in --json reports requires_rollback=False and recommended_command='drift deploy'."""
        # 1. First deploy
        devnull = StringIO()
        with patch("sys.stdout", devnull):
            main(["-C", self.drift_root, "deploy", "pkg_a", "--json"])

        # 2. Add failing post_update hook with failure_is_fatal = false
        hooks_dir = os.path.join(self.src_dir, "pkg_a", "drift_hooks")
        os.makedirs(hooks_dir, exist_ok=True)
        hook_script = os.path.join(hooks_dir, "post_update.sh")
        with open(hook_script, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(hook_script, 0o755)

        cfg_path = os.path.join(self.src_dir, "pkg_a", "drift_package.toml")
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(f"""[package]
name = "pkg_a"
install_method = "copy"
target_directory = "{Path(self.target_dir).as_posix()}"
[hooks]
post_update = "drift_hooks/post_update.sh"
failure_is_fatal = false
""")

        stdout = StringIO()
        old_stdout = sys.stdout
        sys.stdout = stdout
        try:
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root, "deploy", "pkg_a", "--json"])
            self.assertEqual(cm.exception.code, 1)
        finally:
            sys.stdout = old_stdout

        raw = stdout.getvalue().strip()
        parsed = json.loads(raw)
        self.assertEqual(parsed["status"], "FAILED")
        self.assertIsNotNone(parsed["failure"])
        self.assertEqual(parsed["failure"]["requires_rollback"], False)
        self.assertEqual(parsed["failure"]["recommended_command"], "drift deploy")
        self.assertIn("post_update", parsed["failure"]["error_message"])

    def test_deploy_auto_rollback_json_reports_requires_rollback_false(self) -> None:
        """Verifies that when auto-rollback succeeds during deploy --json, failure.requires_rollback is False."""
        devnull = StringIO()
        with patch("sys.stdout", devnull):
            main(["-C", self.drift_root, "deploy", "pkg_a", "--json"])

        hooks_dir = os.path.join(self.src_dir, "pkg_a", "drift_hooks")
        os.makedirs(hooks_dir, exist_ok=True)
        hook_script = os.path.join(hooks_dir, "post_update.sh")
        with open(hook_script, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(hook_script, 0o755)

        cfg_path = os.path.join(self.src_dir, "pkg_a", "drift_package.toml")
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(f"""[package]
name = "pkg_a"
install_method = "copy"
target_directory = "{Path(self.target_dir).as_posix()}"
auto_rollback = true
[hooks]
post_update = "drift_hooks/post_update.sh"
failure_is_fatal = true
""")
        with open(os.path.join(self.src_dir, "pkg_a", "file.txt"), "w", encoding="utf-8") as f:
            f.write("v2 will be auto rolled back")

        stdout = StringIO()
        with patch("sys.stdout", stdout), patch("sys.stderr", StringIO()):
            with self.assertRaises(SystemExit) as cm:
                main(["-C", self.drift_root, "deploy", "pkg_a", "--json"])
            self.assertEqual(cm.exception.code, 1)

        parsed = json.loads(stdout.getvalue().strip())
        self.assertEqual(parsed["status"], "FAILED")
        self.assertIsNotNone(parsed["failure"])
        self.assertEqual(parsed["failure"]["requires_rollback"], False)
        self.assertEqual(parsed["failure"]["recommended_command"], "drift deploy")

    def test_init_and_commit_commands_emit_valid_json_on_both_backends(self) -> None:
        """Verifies Q5A: init, render-commit, install-commit, stage, plan, enable, and disable emit valid structured JSON on both CLI backends."""
        from drift.cli.argparse_backend import run_argparse_cli

        for idx, runner in enumerate((main, run_argparse_cli)):
            with tempfile.TemporaryDirectory() as td:
                ws_dir = Path(td).resolve() / f"ws_{idx}"
                ws_dir.mkdir(parents=True, exist_ok=True)

                # 1. drift init --json
                out_init = StringIO()
                with patch("sys.stdout", out_init), patch("sys.stderr", StringIO()):
                    runner(["-C", ws_dir.as_posix(), "init", "--json"])
                init_json = json.loads(out_init.getvalue().strip())
                self.assertEqual(init_json["command"], "init")
                self.assertEqual(init_json["status"], "SUCCESS")
                self.assertEqual(init_json["drift_root"], ws_dir.as_posix())

                # Set git identity in render/ and install/ for isolated commit tests
                for sub in ("render", "install"):
                    subprocess.run(["git", "config", "user.name", "Test User"], cwd=ws_dir / sub, check=True, capture_output=True)
                    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=ws_dir / sub, check=True, capture_output=True)

                # Create & enable package with an isolated target directory
                target_dir = Path(td).resolve() / f"target_{idx}"
                target_dir.mkdir(parents=True, exist_ok=True)
                with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                    runner(["-C", ws_dir.as_posix(), "new", "pkg_j", "--target", target_dir.as_posix(), "--json"])
                (ws_dir / "src" / "pkg_j" / "a.txt").write_text("hello", encoding="utf-8")

                out_en = StringIO()
                with patch("sys.stdout", out_en), patch("sys.stderr", StringIO()):
                    runner(["-C", ws_dir.as_posix(), "enable", "pkg_j", "--json"])
                self.assertEqual(json.loads(out_en.getvalue().strip())["status"], "SUCCESS")

                # plan --json
                out_plan = StringIO()
                with patch("sys.stdout", out_plan), patch("sys.stderr", StringIO()):
                    runner(["-C", ws_dir.as_posix(), "plan", "pkg_j", "--json"])
                self.assertEqual(json.loads(out_plan.getvalue().strip())["command"], "plan")

                # render + render-commit --json
                with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                    runner(["-C", ws_dir.as_posix(), "render", "pkg_j", "--json"])
                out_rc = StringIO()
                with patch("sys.stdout", out_rc), patch("sys.stderr", StringIO()):
                    runner(["-C", ws_dir.as_posix(), "render-commit", "pkg_j", "-m", "rc msg", "--json"])
                rc_json = json.loads(out_rc.getvalue().strip())
                self.assertEqual(rc_json["command"], "render-commit")
                self.assertTrue(rc_json["committed"])
                self.assertEqual(rc_json["packages"], ["pkg_j"])

                # stage --json + install-commit --json
                out_st = StringIO()
                with patch("sys.stdout", out_st), patch("sys.stderr", StringIO()):
                    runner(["-C", ws_dir.as_posix(), "stage", "pkg_j", "--json"])
                st_json = json.loads(out_st.getvalue().strip())
                self.assertEqual(st_json["command"], "stage")
                self.assertNotIn("plans", st_json)
                self.assertEqual(st_json["packages"][0]["package"], "pkg_j")

                out_ic = StringIO()
                with patch("sys.stdout", out_ic), patch("sys.stderr", StringIO()):
                    runner(["-C", ws_dir.as_posix(), "install-commit", "pkg_j", "-m", "ic msg", "--json"])
                ic_json = json.loads(out_ic.getvalue().strip())
                self.assertEqual(ic_json["command"], "install-commit")
                self.assertTrue(ic_json["committed"])

                # disable --json
                out_dis = StringIO()
                with patch("sys.stdout", out_dis), patch("sys.stderr", StringIO()):
                    runner(["-C", ws_dir.as_posix(), "disable", "pkg_j", "--json"])
                self.assertEqual(json.loads(out_dis.getvalue().strip())["status"], "SUCCESS")


