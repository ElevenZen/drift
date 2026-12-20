"""Targeted regression tests for Wave 1 (Delivery & Recovery Primitives) fixes."""

import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from drift.config.package_config import PackageConfig
from drift.config.workspace_config import WorkspaceConfig
from drift.core.constants import InstallMethod, STATE_REGISTRY_FILE_NAME, set_test_mode
from drift.core.exceptions import DriftDetectedError, HookExecutionError, MidwayCrashError
from drift.core.file_action import backup_item
from drift.core.state_registry import (
    PackageState,
    StateRegistry,
    load_state_registry,
    save_state_registry,
)
from drift.hooks.lifecycle_hooks import HookExecFlags
from drift.models.deploy_models import DeployOptions
from drift.models.install_models import InstallOptions, PackageInstallContext, PackageInstallPlan
from drift.models.reverse_sync_models import PackageReverseSyncPlan, PackageReverseSyncResult, ReverseSyncResult
from drift.primitives.deploy_repo import check_and_prevent_system_drifts, execute_staging_step
from drift.primitives.install_repo import execute_package_install_impl
from drift.primitives.plan_repo import assemble_package_deploy_preview, preview_deploy
from drift.primitives.rollback_repo import _resolve_package_sudo
from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
from drift.utils.git_utils import commit_repo_changes
from drift.utils.process_utils import run_command


def _init_workspace(root: Path, packages: dict) -> WorkspaceConfig:
    """Scaffolds an isolated Drift workspace with a committed install/ git repository."""
    ws_root = root / "ws"
    (ws_root / "config").mkdir(parents=True)
    (ws_root / "src").mkdir()
    (ws_root / "render").mkdir()
    (ws_root / "install").mkdir()
    (ws_root / "backup").mkdir()

    enable_lines = "\n".join(f"{name} = true" for name in packages)
    (ws_root / "config" / "drift_workspace.toml").write_text(
        f"[workspace]\n\n[packages.enable]\n{enable_lines}\n",
        encoding="utf-8",
    )

    for pkg_name, pkg_info in packages.items():
        pkg_src = ws_root / "src" / pkg_name
        pkg_src.mkdir(parents=True)
        target_dir: Path = pkg_info["target_dir"]
        target_dir.mkdir(parents=True, exist_ok=True)
        sudo_str = "true" if pkg_info.get("sudo", False) else "false"
        method_str = pkg_info.get("install_method", "copy")
        extra_toml = pkg_info.get("extra_toml", "")
        (pkg_src / "drift_package.toml").write_text(
            f'[package]\nname = "{pkg_name}"\n'
            f'target_directory = "{target_dir.as_posix()}"\n'
            f'install_method = "{method_str}"\n'
            f"sudo = {sudo_str}\n"
            f"{extra_toml}\n",
            encoding="utf-8",
        )
        for rel_path, content in pkg_info.get("files", {}).items():
            f = pkg_src / rel_path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(content, encoding="utf-8")

    run_command(["git", "-C", (ws_root / "install").as_posix(), "init"])
    run_command(["git", "-C", (ws_root / "install").as_posix(), "config", "user.name", "test_user"])
    run_command(["git", "-C", (ws_root / "install").as_posix(), "config", "user.email", "test@example.com"])
    save_state_registry(StateRegistry(state_file=ws_root / "install" / STATE_REGISTRY_FILE_NAME))
    commit_repo_changes(ws_root / "install", "init state")
    return WorkspaceConfig.from_workspace_dir(ws_root)


class TestWave1Regressions(unittest.TestCase):
    """Regression suite for W1-H1..H5 and W1-M6..M10."""

    def setUp(self) -> None:
        set_test_mode(True, enable_logging=False)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()

    def tearDown(self) -> None:
        set_test_mode(True, enable_logging=False)
        self.tmp.cleanup()

    def test_w1_h1_resolve_package_sudo_consults_state_after_head_reset(self) -> None:
        """_resolve_package_sudo returns True when state.toml has sudo=true even if install config says sudo=false."""
        ws = _init_workspace(self.root, {"pkg_a": {"target_dir": self.root / "tgt_a", "sudo": False}})
        install_pkg = ws.install_path / "pkg_a"
        (install_pkg / ".drift").mkdir(parents=True)
        (install_pkg / ".drift" / "drift_package.toml").write_text(
            f'[package]\nname = "pkg_a"\ntarget_directory = "{(self.root / "tgt_a").as_posix()}"\nsudo = false\n',
            encoding="utf-8",
        )
        reg = load_state_registry(ws.install_path / STATE_REGISTRY_FILE_NAME)
        reg.packages["pkg_a"] = PackageState(
            state="installing",
            target_directory=self.root / "tgt_a",
            sudo=True,
        )
        save_state_registry(reg)
        self.assertTrue(_resolve_package_sudo(ws, "pkg_a"))

    def test_w1_h2_backup_item_preserves_ownership_with_chown_false(self) -> None:
        """backup_item passes chown=False to move_tree so elevated backups keep root ownership."""
        src = self.root / "host" / "etc.conf"
        src.parent.mkdir(parents=True)
        src.write_text("root data", encoding="utf-8")
        backup_pkg = self.root / "backup" / "pkg"
        backup_dest = backup_pkg / "overwritten" / "etc.conf"

        with patch("drift.core.file_action.move_tree") as mock_move:
            backup_item(src, backup_dest, backup_package_dir=backup_pkg, sudo=True, resolve_symlinks=True)
            mock_move.assert_called_once_with(src, backup_dest, True, chown=False, resolve_symlinks=True)

        with patch("drift.core.file_action.move_tree") as mock_move:
            backup_item(src, backup_dest, backup_package_dir=backup_pkg, sudo=True, resolve_symlinks=False)
            mock_move.assert_called_once_with(src, backup_dest, True, chown=False, resolve_symlinks=False)

    def test_w1_h3_plan_batch_migration_no_false_positive_conflict(self) -> None:
        """Batch migration moving pkg_a off /shared and installing pkg_b onto /shared does not false-collide in plan."""
        shared = self.root / "shared"
        new_a = self.root / "new_a"
        ws = _init_workspace(
            self.root,
            {
                "pkg_a": {"target_dir": new_a, "files": {"foo.txt": "from_a"}},
                "pkg_b": {"target_dir": shared, "files": {"foo.txt": "from_b"}},
            },
        )
        # Seed state.toml so pkg_a currently owns shared/foo.txt
        (shared / "foo.txt").write_text("old_a", encoding="utf-8")
        reg = load_state_registry(ws.install_path / STATE_REGISTRY_FILE_NAME)
        reg.set_package_state("pkg_a", "installed", last_deployed="2026-01-01T00:00:00Z")
        reg.sync_deployed_files("pkg_a", shared, InstallMethod.COPY, [Path("foo.txt")])
        save_state_registry(reg)
        commit_repo_changes(ws.install_path, "seed pkg_a installed at shared")

        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            preview = preview_deploy(ws, target_pkgs=("pkg_a", "pkg_b"), options=DeployOptions(no_hooks=True))

        self.assertEqual(preview.status, "SUCCESS")
        self.assertEqual(preview.global_errors, [])
        self.assertIsNone(preview.package_previews["pkg_b"].error)

    def test_w1_h4_non_fatal_pre_hook_failure_restores_staged_state(self) -> None:
        """Non-fatal pre_update failure restores 'staged' state instead of marking 'installed'."""
        tgt = self.root / "tgt"
        ws = _init_workspace(self.root, {"pkg_a": {"target_dir": tgt, "files": {"a.txt": "v2"}}})
        install_pkg = ws.install_path / "pkg_a"
        (install_pkg / ".drift").mkdir(parents=True)
        (install_pkg / ".drift" / "drift_package.toml").write_text(
            f'[package]\nname = "pkg_a"\ntarget_directory = "{tgt.as_posix()}"\ninstall_method = "copy"\n',
            encoding="utf-8",
        )
        (install_pkg / "a.txt").write_text("v2", encoding="utf-8")

        reg = load_state_registry(ws.install_path / STATE_REGISTRY_FILE_NAME)
        reg.set_package_state("pkg_a", "staged", last_deployed="2026-01-01T00:00:00Z")
        reg.sync_deployed_files("pkg_a", tgt, InstallMethod.COPY, [Path("a.txt")])
        save_state_registry(reg)

        meta = PackageConfig.from_install_dir(install_pkg, ws)
        ctx = PackageInstallContext.from_package(ws, reg, meta)
        self.assertFalse(ctx.is_first_time)

        plan = PackageInstallPlan(
            package="pkg_a",
            drift_root=ws.drift_root,
            target_directory=tgt,
            install_method=InstallMethod.COPY,
        )
        with patch.object(
            type(ctx.hooks),
            "trigger_pre_update",
            side_effect=HookExecutionError("pkg_a", "pre_update", "non-fatal pre_update", is_fatal=False),
        ):
            with self.assertRaises(HookExecutionError) as cm:
                execute_package_install_impl(
                    context=ctx,
                    plan=plan,
                    state_registry=reg,
                    hook_flags=HookExecFlags(),
                    options=InstallOptions(),
                )
            self.assertFalse(cm.exception.is_fatal)

        reloaded = load_state_registry(ws.install_path / STATE_REGISTRY_FILE_NAME)
        self.assertEqual(reloaded.packages["pkg_a"].state, "staged")
        self.assertEqual(reloaded.packages["pkg_a"].last_deployed, "2026-01-01T00:00:00Z")

    def test_w1_h5_save_state_registry_uses_atomic_write_file(self) -> None:
        """save_state_registry writes via file_ops.write_file atomically."""
        state_file = self.root / "state.toml"
        reg = StateRegistry(state_file=state_file)
        with patch("drift.core.state_registry.write_file") as mock_write:
            save_state_registry(reg)
            mock_write.assert_called_once()
            self.assertEqual(mock_write.call_args.args[0], state_file)

    def test_w1_m6_reverse_sync_failed_surfaced_in_deploy_and_plan(self) -> None:
        """Reverse-sync status='FAILED' raises DriftDetectedError in deploy and sets error in plan preview."""
        ws = _init_workspace(self.root, {"pkg_a": {"target_dir": self.root / "tgt_a"}})
        failed_sync = ReverseSyncResult(
            status="FAILED",
            packages=[
                PackageReverseSyncResult(
                    package="pkg_a",
                    target_directory=self.root / "tgt_a",
                    status="FAILED",
                    error_message="corrupt toml",
                )
            ],
        )
        with patch("drift.primitives.deploy_repo.run_primitive_1_reverse_sync", return_value=failed_sync):
            with self.assertRaises(DriftDetectedError) as cm:
                check_and_prevent_system_drifts(ws, ["pkg_a"], force=False)
            self.assertEqual(cm.exception.packages, ["pkg_a"])

        failed_plan = PackageReverseSyncPlan(
            package="pkg_a",
            drift_root=ws.drift_root,
            status="FAILED",
            error_message="bad install config",
        )
        preview = assemble_package_deploy_preview(
            pkg="pkg_a",
            drift_root=ws.drift_root,
            midway_error=None,
            reverse_sync_plan=failed_plan,
            render_plan=None,
            render_error=None,
            stage_plan=None,
            stage_error=None,
            install_plan=None,
            install_error=None,
        )
        self.assertIsNotNone(preview.error)
        self.assertIn("bad install config", str(preview.error))

    def test_w1_m8_staging_crash_card_lists_only_staged_order(self) -> None:
        """execute_staging_step reports stage_plan.packages_stage_order, not untouched target_pkgs."""
        ws = _init_workspace(
            self.root,
            {
                "pkg_a": {"target_dir": self.root / "tgt_a"},
                "pkg_b": {"target_dir": self.root / "tgt_b"},
            },
        )
        stage_plan = MagicMock()
        stage_plan.packages_stage_order = ["pkg_a"]
        with patch(
            "drift.primitives.deploy_repo.execute_stage_packages", side_effect=RuntimeError("disk full")
        ), patch("drift.primitives.deploy_repo.print_emergency_recovery_card") as mock_card:
            with self.assertRaises(MidwayCrashError) as cm:
                execute_staging_step(ws, stage_plan=stage_plan, target_pkgs=("pkg_a", "pkg_b"))
            self.assertEqual(cm.exception.packages, ["pkg_a"])
            self.assertEqual(mock_card.call_args.args[2], ["pkg_a"])

    def test_w1_m9_ownership_map_includes_staged_deployed_packages(self) -> None:
        """build_destination_ownership_map includes non-'installed' packages that still own deployed_files."""
        tgt = self.root / "tgt"
        reg = StateRegistry(state_file=self.root / "state.toml")
        reg.packages["pkg_staged"] = PackageState(
            state="staged",
            target_directory=tgt,
            deployed_files=(Path("dot-bashrc"),),
        )
        ownership = reg.build_destination_ownership_map()
        self.assertEqual(ownership.get(tgt / ".bashrc"), "pkg_staged")

    def test_w1_m10_deploy_options_rejects_no_hooks_and_with_hooks(self) -> None:
        """DeployOptions raises ValueError when both no_hooks=True and with_hooks=True are passed."""
        with self.assertRaises(ValueError):
            DeployOptions(no_hooks=True, with_hooks=True)

    def test_w1_l13_stage_does_not_require_sudo_escalation(self) -> None:
        """Staging a sudo=true package does not invoke assert_can_escalate."""
        ws = _init_workspace(self.root, {"pkg_s": {"target_dir": self.root / "tgt_s", "sudo": True}})
        render_pkg = ws.render_path / "pkg_s"
        (render_pkg / ".drift").mkdir(parents=True)
        (render_pkg / ".drift" / "drift_package.toml").write_text(
            f'[package]\nname = "pkg_s"\ntarget_directory = "{(self.root / "tgt_s").as_posix()}"\nsudo = true\n',
            encoding="utf-8",
        )
        (render_pkg / "hello.txt").write_text("hi", encoding="utf-8")

        with patch("drift.utils.process_utils.assert_can_escalate", side_effect=AssertionError("must not escalate")), patch(
            "sys.stdout", StringIO()
        ), patch("sys.stderr", StringIO()):
            res = run_primitive_4_stage_render_to_install(ws, target_pkgs=("pkg_s",))
            self.assertEqual(res.status, "SUCCESS")


if __name__ == "__main__":
    unittest.main()
