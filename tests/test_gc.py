"""Tests for Primitive 9: Workspace Garbage Collection (drift gc)."""

import os
import shutil
import tempfile
import unittest
import subprocess
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from drift.config.workspace_config import WorkspaceConfig, WorkspaceSectionConfig
from drift.primitives.workspace_gc import (
    run_primitive_9_purge_workspace_garbage,
    purge_render_folders,
    purge_install_folders,
    purge_redundant_wal_folders,
    check_has_package_wal_dir,
)
from drift.core.constants import (
    PACKAGE_CONFIG_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    CONFIG_DIR_NAME,
    BackupSubfolder,
    WAL_ACTIONS_FILE_NAME,
    set_test_mode,
)
from drift.cli.actions import execute_gc


class TestWorkspaceGc(unittest.TestCase):
    def setUp(self) -> None:
        set_test_mode(True, enable_logging=False)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name).resolve()

        self.drift_root = self.base_path / "drift_workspace"
        self.system_target_dir = self.base_path / "system_home"

        self.source_dir = self.drift_root / "src"
        self.render_dir = self.drift_root / "render"
        self.install_dir = self.drift_root / "install"
        self.backup_dir = self.drift_root / "backup"

        for d in [self.source_dir, self.render_dir, self.install_dir, self.backup_dir, self.system_target_dir]:
            d.mkdir(parents=True, exist_ok=True)

        # Initialize Git repos in render/ and install/
        for repo_dir in [self.render_dir, self.install_dir]:
            subprocess.run(["git", "init"], cwd=repo_dir, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, capture_output=True, check=True)

        self.workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            workspace=WorkspaceSectionConfig(
                default_target_directory=self.system_target_dir,
            ),
            packages_enable={}
        )

    def tearDown(self) -> None:
        set_test_mode(True, enable_logging=False)
        self.temp_dir.cleanup()

    def test_gc_purges_disabled_package_from_render(self) -> None:
        """Verifies that packages disabled in workspace configuration are purged from render/."""
        pkg = "pkg_disabled"
        (self.source_dir / pkg).mkdir(parents=True, exist_ok=True)
        (self.source_dir / pkg / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")

        (self.render_dir / pkg / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.render_dir / pkg / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")
        (self.render_dir / pkg / "rendered_file.txt").write_text("rendered", encoding="utf-8")

        # Create a stray config/ directory in render/ — a forbidden-name dir that should be purged.
        (self.render_dir / CONFIG_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.render_dir / CONFIG_DIR_NAME / "drift_workspace.toml").write_text("# config", encoding="utf-8")

        self.workspace_config.packages_enable[pkg] = False

        result = run_primitive_9_purge_workspace_garbage(self.workspace_config)

        self.assertEqual(result.status, "SUCCESS")
        self.assertIn(pkg, result.purged_render_zombies)
        self.assertFalse((self.render_dir / pkg).exists())
        # Stray forbidden-name dirs in render/ are now purged.
        self.assertIn(CONFIG_DIR_NAME, result.purged_render_zombies)
        self.assertFalse((self.render_dir / CONFIG_DIR_NAME).exists())

    def test_gc_purges_missing_source_package_from_render(self) -> None:
        """Verifies that packages in render/ whose source directory is deleted from src/ are purged."""
        pkg = "pkg_deleted_from_src"
        (self.render_dir / pkg / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.render_dir / pkg / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")

        self.workspace_config.packages_enable_default = True

        result = run_primitive_9_purge_workspace_garbage(self.workspace_config)

        self.assertEqual(result.status, "SUCCESS")
        self.assertIn(pkg, result.purged_render_zombies)
        self.assertFalse((self.render_dir / pkg).exists())

    def test_gc_preserves_enabled_packages_in_render(self) -> None:
        """Verifies that active and enabled packages in render/ are not touched."""
        pkg = "pkg_active"
        (self.source_dir / pkg).mkdir(parents=True, exist_ok=True)
        (self.source_dir / pkg / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")

        (self.render_dir / pkg / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.render_dir / pkg / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")
        (self.render_dir / pkg / "file.txt").write_text("content", encoding="utf-8")

        self.workspace_config.packages_enable[pkg] = True

        result = run_primitive_9_purge_workspace_garbage(self.workspace_config)

        self.assertEqual(result.status, "SUCCESS")
        self.assertNotIn(pkg, result.purged_render_zombies)
        self.assertTrue((self.render_dir / pkg).exists())
        self.assertTrue((self.render_dir / pkg / "file.txt").exists())

    def test_gc_purges_zombies_in_render_and_install(self) -> None:
        """Verifies that folders without drift_package.toml (zombies) are purged."""
        zombie_r = self.render_dir / "zombie_render"
        zombie_r.mkdir(parents=True, exist_ok=True)
        (zombie_r / "dummy.txt").write_text("garbage", encoding="utf-8")

        zombie_i = self.install_dir / "zombie_install"
        zombie_i.mkdir(parents=True, exist_ok=True)
        (zombie_i / "dummy.txt").write_text("garbage", encoding="utf-8")

        result = run_primitive_9_purge_workspace_garbage(self.workspace_config)

        self.assertIn("zombie_render", result.purged_render_zombies)
        self.assertIn("zombie_install", result.purged_install_zombies)
        self.assertFalse(zombie_r.exists())
        self.assertFalse(zombie_i.exists())

    def test_gc_dry_run(self) -> None:
        """Verifies that dry_run=True reports what would be purged without deleting."""
        pkg = "pkg_dry"
        (self.render_dir / pkg / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.render_dir / pkg / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")

        self.workspace_config.packages_enable[pkg] = False

        result = run_primitive_9_purge_workspace_garbage(self.workspace_config, dry_run=True)

        self.assertTrue(result.dry_run)
        self.assertIn(pkg, result.purged_render_zombies)
        self.assertTrue((self.render_dir / pkg).exists())

    def test_execute_gc_cli(self) -> None:
        """Verifies execute_gc CLI action works smoothly."""
        # Create config file for load_workspace_config
        config_dir = self.drift_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "drift_workspace.toml").write_text("[workspace]\n[packages.enable]\n", encoding="utf-8")

        from drift.primitives.workspace_repair import repair_drift_workspace
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            repair_drift_workspace(self.drift_root)
            execute_gc(self.drift_root, dry_run=False, json_mode=False, no_hooks=True)

    def test_gc_preserves_legacy_root_package_config_with_warning(self) -> None:
        """Verifies that packages with legacy root drift_package.toml are not purged as zombies."""
        from drift.core.constants import set_test_mode
        pkg = "pkg_legacy"
        (self.source_dir / pkg).mkdir(parents=True, exist_ok=True)
        (self.source_dir / pkg / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")

        (self.render_dir / pkg).mkdir(parents=True, exist_ok=True)
        (self.render_dir / pkg / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")
        (self.render_dir / pkg / "file.txt").write_text("content", encoding="utf-8")

        self.workspace_config.packages_enable[pkg] = True

        set_test_mode(True, enable_logging=True)
        try:
            with self.assertLogs(level="INFO") as cm:
                result = run_primitive_9_purge_workspace_garbage(self.workspace_config)
                self.assertEqual(result.status, "SUCCESS")
                self.assertNotIn(pkg, result.purged_render_zombies)
                self.assertTrue((self.render_dir / pkg).exists())
                self.assertTrue(any("DEPRECATION" in msg for msg in cm.output))
        finally:
            set_test_mode(True, enable_logging=False)

    def test_gc_purges_ghost_packages_from_state_registry(self) -> None:
        """Verifies that ghost packages (in state.toml but missing directory in install/) are purged from state."""
        from drift.core.state_registry import StateRegistry, PackageState, load_state_registry

        # Setup active package with valid directory
        normal_pkg = "pkg_normal"
        (self.source_dir / normal_pkg).mkdir(parents=True, exist_ok=True)
        (self.source_dir / normal_pkg / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")
        (self.render_dir / normal_pkg / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.render_dir / normal_pkg / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")
        (self.install_dir / normal_pkg / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / normal_pkg / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")
        self.workspace_config.packages_enable[normal_pkg] = True

        # Ghost package: registered in state.toml, but has NO directory in install/
        ghost_pkg = "pkg_ghost"
        self.workspace_config.packages_enable[ghost_pkg] = True

        state_file = self.install_dir / "state.toml"
        registry = StateRegistry(
            packages={
                normal_pkg: PackageState(state="installed"),
                ghost_pkg: PackageState(state="installed"),
            },
            state_file=state_file,
        )
        registry.save()

        result = run_primitive_9_purge_workspace_garbage(self.workspace_config)
        self.assertEqual(result.status, "SUCCESS")

        reloaded = load_state_registry(state_file)
        self.assertIn(normal_pkg, reloaded.packages)
        self.assertNotIn(ghost_pkg, reloaded.packages)

    def test_gc_dry_run_preserves_ghost_packages_in_state_registry(self) -> None:
        """Verifies that dry-run mode does not purge ghost packages from state.toml."""
        from drift.core.state_registry import StateRegistry, PackageState, load_state_registry

        ghost_pkg = "pkg_ghost_dry"
        self.workspace_config.packages_enable[ghost_pkg] = True

        state_file = self.install_dir / "state.toml"
        registry = StateRegistry(
            packages={
                ghost_pkg: PackageState(state="installed"),
            },
            state_file=state_file,
        )
        registry.save()

        result = run_primitive_9_purge_workspace_garbage(self.workspace_config, dry_run=True)
        self.assertEqual(result.status, "SUCCESS")

        reloaded = load_state_registry(state_file)
        self.assertIn(ghost_pkg, reloaded.packages)

    def _setup_valid_pkg_dirs(self, pkg: str) -> None:
        """Helper to create valid package directories across src/, render/, and install/."""
        (self.source_dir / pkg).mkdir(parents=True, exist_ok=True)
        (self.source_dir / pkg / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")
        for base in (self.render_dir, self.install_dir):
            internal = base / pkg / DRIFT_INTERNAL_DIR_NAME
            internal.mkdir(parents=True, exist_ok=True)
            (internal / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")
        self.workspace_config.packages_enable[pkg] = True

    def _create_pkg_wal(self, pkg: str, with_overwritten_backup: bool = False) -> Path:
        """Helper to create backup/<pkg>/wal/actions.json and optional overwritten backup file."""
        pkg_backup = self.backup_dir / pkg
        wal_dir = pkg_backup / BackupSubfolder.WAL
        wal_dir.mkdir(parents=True, exist_ok=True)
        (wal_dir / WAL_ACTIONS_FILE_NAME).write_text("[]", encoding="utf-8")
        if with_overwritten_backup:
            overwritten_dir = pkg_backup / BackupSubfolder.OVERWRITTEN
            overwritten_dir.mkdir(parents=True, exist_ok=True)
            (overwritten_dir / "saved.conf").write_text("saved", encoding="utf-8")
        return wal_dir

    def test_gc_purges_redundant_wal_folders_and_preserves_rollback_eligible(self) -> None:
        """Verifies GC purges redundant WALs (committed installed, unregistered, ghost) while keeping rollback-eligible WALs (including uncommitted installed)."""
        from drift.core.state_registry import StateRegistry, PackageState
        from drift.utils.git_utils import commit_repo_changes

        # 1. Committed installed package with redundant WAL + real overwritten backup
        pkg_installed = "pkg_installed"
        self._setup_valid_pkg_dirs(pkg_installed)
        wal_installed = self._create_pkg_wal(pkg_installed, with_overwritten_backup=True)

        state_file = self.install_dir / "state.toml"
        StateRegistry(
            packages={pkg_installed: PackageState(state="installed")},
            state_file=state_file,
        ).save()
        commit_repo_changes(self.install_dir, "Commit pkg_installed", target_pkgs=[pkg_installed])

        # 2. Unregistered package with redundant WAL only (should prune backup/<pkg> completely)
        pkg_unregistered = "pkg_unregistered"
        wal_unregistered = self._create_pkg_wal(pkg_unregistered, with_overwritten_backup=False)

        # 3. Ghost package in 'installing' state (missing install/<pkg> dir -> ghost -> WAL is redundant)
        pkg_ghost_installing = "pkg_ghost_installing"
        self.workspace_config.packages_enable[pkg_ghost_installing] = True
        wal_ghost = self._create_pkg_wal(pkg_ghost_installing, with_overwritten_backup=False)

        # 4. Rollback-eligible packages ('staging', 'staged', 'installing', and uncommitted 'installed') -> WAL must be preserved
        rollback_pkgs = {
            "pkg_staging": "staging",
            "pkg_staged": "staged",
            "pkg_installing": "installing",
            "pkg_installed_uncommitted": "installed",
        }
        for r_pkg in rollback_pkgs:
            self._setup_valid_pkg_dirs(r_pkg)
            self._create_pkg_wal(r_pkg, with_overwritten_backup=False)

        registry = StateRegistry(
            packages={
                pkg_installed: PackageState(state="installed"),
                pkg_ghost_installing: PackageState(state="installing"),
                **{k: PackageState(state=v) for k, v in rollback_pkgs.items()},
            },
            state_file=state_file,
        )
        registry.save()

        # Pass 1 (Cold / Mutation Pass)
        result = run_primitive_9_purge_workspace_garbage(self.workspace_config)
        self.assertEqual(result.status, "SUCCESS")
        self.assertCountEqual(
            result.purged_wal_packages,
            [pkg_installed, pkg_unregistered, pkg_ghost_installing],
        )

        # Installed package: WAL removed, overwritten backup preserved
        self.assertFalse(wal_installed.exists())
        self.assertTrue((self.backup_dir / pkg_installed / BackupSubfolder.OVERWRITTEN / "saved.conf").is_file())

        # Unregistered & Ghost packages: WAL removed and empty backup/<pkg> pruned
        self.assertFalse(wal_unregistered.exists())
        self.assertFalse((self.backup_dir / pkg_unregistered).exists())
        self.assertFalse(wal_ghost.exists())
        self.assertFalse((self.backup_dir / pkg_ghost_installing).exists())

        # Rollback-eligible packages: WAL preserved intact
        for r_pkg in rollback_pkgs:
            self.assertTrue(check_has_package_wal_dir(self.backup_dir / r_pkg))
            self.assertTrue((self.backup_dir / r_pkg / BackupSubfolder.WAL / WAL_ACTIONS_FILE_NAME).is_file())

        # Pass 2 (Warm / Idempotent Pass)
        result_warm = run_primitive_9_purge_workspace_garbage(self.workspace_config)
        self.assertEqual(result_warm.status, "SUCCESS")
        self.assertEqual(result_warm.purged_wal_packages, [])
        for r_pkg in rollback_pkgs:
            self.assertTrue(check_has_package_wal_dir(self.backup_dir / r_pkg))

    def test_gc_dry_run_reports_redundant_wal_without_deleting(self) -> None:
        """Verifies dry_run=True reports redundant WAL packages without removing WAL files on disk."""
        from drift.core.state_registry import StateRegistry, PackageState
        from drift.utils.git_utils import commit_repo_changes

        pkg_installed = "pkg_installed_dry"
        self._setup_valid_pkg_dirs(pkg_installed)
        wal_installed = self._create_pkg_wal(pkg_installed)

        state_file = self.install_dir / "state.toml"
        StateRegistry(
            packages={pkg_installed: PackageState(state="installed")},
            state_file=state_file,
        ).save()
        commit_repo_changes(self.install_dir, "Commit pkg_installed_dry", target_pkgs=[pkg_installed])

        pkg_installing = "pkg_installing_dry"
        self._setup_valid_pkg_dirs(pkg_installing)
        wal_installing = self._create_pkg_wal(pkg_installing)

        registry = StateRegistry(
            packages={
                pkg_installed: PackageState(state="installed"),
                pkg_installing: PackageState(state="installing"),
            },
            state_file=state_file,
        )
        registry.save()

        result = run_primitive_9_purge_workspace_garbage(self.workspace_config, dry_run=True)
        self.assertTrue(result.dry_run)
        self.assertEqual(result.purged_wal_packages, [pkg_installed])
        self.assertTrue(wal_installed.exists())
        self.assertTrue(wal_installing.exists())

    def test_purge_redundant_wal_folders_standalone_without_state_registry_arg(self) -> None:
        """Verifies purge_redundant_wal_folders loads state.toml automatically and purges committed installed, unregistered, and ghost packages."""
        from drift.core.state_registry import StateRegistry, PackageState
        from drift.utils.git_utils import commit_repo_changes

        pkg_installed = "pkg_auto_state"
        self._setup_valid_pkg_dirs(pkg_installed)
        self._create_pkg_wal(pkg_installed)

        pkg_unregistered = "pkg_not_in_state_registry"
        self._create_pkg_wal(pkg_unregistered, with_overwritten_backup=True)

        pkg_unregistered_empty_backup = "pkg_not_in_state_only_wal"
        self._create_pkg_wal(pkg_unregistered_empty_backup, with_overwritten_backup=False)

        # Ghost package: present in state.toml with 'installing' state, but install/<pkg> does not exist on disk
        pkg_ghost_installing = "pkg_ghost_in_state_only"
        self._create_pkg_wal(pkg_ghost_installing, with_overwritten_backup=False)

        state_file = self.install_dir / "state.toml"
        registry = StateRegistry(
            packages={
                pkg_installed: PackageState(state="installed"),
                pkg_ghost_installing: PackageState(state="installing"),
            },
            state_file=state_file,
        )
        registry.save()
        commit_repo_changes(self.install_dir, "Commit pkg_auto_state", target_pkgs=[pkg_installed])

        # Verify ghost package is never returned by get_rollback_eligible_packages when install_base is checked
        self.assertEqual(registry.get_rollback_eligible_packages(install_base=self.install_dir), [])

        # Pass 1 (Cold / Mutation Pass): committed 'installed', unregistered, and ghost packages are all purged
        purged = purge_redundant_wal_folders(self.workspace_config)
        self.assertCountEqual(
            purged,
            [pkg_installed, pkg_unregistered, pkg_unregistered_empty_backup, pkg_ghost_installing],
        )
        self.assertFalse(check_has_package_wal_dir(self.backup_dir / pkg_installed))
        self.assertFalse(check_has_package_wal_dir(self.backup_dir / pkg_unregistered))
        # Overwritten backup of unregistered package is preserved while its WAL is removed
        self.assertTrue((self.backup_dir / pkg_unregistered / BackupSubfolder.OVERWRITTEN / "saved.conf").is_file())
        # Unregistered & ghost packages with only WAL have their empty backup/<pkg> directory pruned
        self.assertFalse((self.backup_dir / pkg_unregistered_empty_backup).exists())
        self.assertFalse((self.backup_dir / pkg_ghost_installing).exists())

        # Pass 2 (Warm / Idempotent Pass)
        self.assertEqual(purge_redundant_wal_folders(self.workspace_config), [])

    def test_install_commit_purges_only_stable_target_package_wals(self) -> None:
        """Verifies run_primitive_6_commit_install_repo reuses purge_redundant_wal_folders and preserves midway WALs."""
        from drift.core.state_registry import StateRegistry, PackageState
        from drift.primitives.install_repo import run_primitive_6_commit_install_repo

        pkg_a = "pkg_a"
        pkg_b = "pkg_b"
        pkg_midway = "pkg_midway"
        for pkg in (pkg_a, pkg_b, pkg_midway):
            self._setup_valid_pkg_dirs(pkg)
            self._create_pkg_wal(pkg)

        state_file = self.install_dir / "state.toml"
        registry = StateRegistry(
            packages={
                pkg_a: PackageState(state="installed"),
                pkg_b: PackageState(state="installed"),
                pkg_midway: PackageState(state="installing"),
            },
            state_file=state_file,
        )
        registry.save()

        # 1. Scoped install-commit for pkg_a: only pkg_a's WAL is cleared; pkg_b and pkg_midway keep their WALs
        run_primitive_6_commit_install_repo(self.workspace_config, "Commit pkg_a", target_pkgs=[pkg_a])
        self.assertFalse(check_has_package_wal_dir(self.backup_dir / pkg_a))
        self.assertTrue(check_has_package_wal_dir(self.backup_dir / pkg_b))
        self.assertTrue(check_has_package_wal_dir(self.backup_dir / pkg_midway))

        # 2. Unscoped install-commit: pkg_b's WAL is cleared (stable 'installed' state),
        #    while pkg_midway's WAL is preserved (uncommitted 'installing' state)
        run_primitive_6_commit_install_repo(self.workspace_config, "Commit all")
        self.assertFalse(check_has_package_wal_dir(self.backup_dir / pkg_b))
        self.assertTrue(check_has_package_wal_dir(self.backup_dir / pkg_midway))

    def test_gc_uninstalls_deleted_source_and_enable_install_false_orphans_two_pass(self) -> None:
        """Verifies drift gc uninstalls installed packages deleted from src/ or with enable_install=false (Pass 1 + Pass 2 warm no-op)."""
        from drift.core.constants import InstallMethod
        from drift.core.state_registry import PackageState, StateRegistry, load_state_registry

        # 1. Package deleted from src/ (still enabled by default in workspace_config)
        pkg_deleted = "pkg_deleted_src_installed"
        (self.install_dir / pkg_deleted / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / pkg_deleted / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_deleted}"\ninstall_method = "copy"\ntarget_directory = "{self.system_target_dir.as_posix()}"\n',
            encoding="utf-8",
        )
        (self.install_dir / pkg_deleted / "del.conf").write_text("del", encoding="utf-8")
        host_del = self.system_target_dir / "del.conf"
        host_del.write_text("del", encoding="utf-8")

        # 2. Package present in src/ and enabled in workspace_config, but enable_install = false
        pkg_no_inst = "pkg_enable_install_false"
        (self.source_dir / pkg_no_inst).mkdir(parents=True, exist_ok=True)
        (self.source_dir / pkg_no_inst / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_no_inst}"\nenable_install = false\ntarget_directory = "{self.system_target_dir.as_posix()}"\n',
            encoding="utf-8",
        )
        (self.install_dir / pkg_no_inst / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / pkg_no_inst / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_no_inst}"\ninstall_method = "copy"\ntarget_directory = "{self.system_target_dir.as_posix()}"\n',
            encoding="utf-8",
        )
        (self.install_dir / pkg_no_inst / "noinst.conf").write_text("noinst", encoding="utf-8")
        host_no_inst = self.system_target_dir / "noinst.conf"
        host_no_inst.write_text("noinst", encoding="utf-8")

        self.workspace_config.packages_enable[pkg_deleted] = True
        self.workspace_config.packages_enable[pkg_no_inst] = True

        state_file = self.install_dir / "state.toml"
        StateRegistry(
            packages={
                pkg_deleted: PackageState(
                    state="installed",
                    target_directory=self.system_target_dir,
                    install_method=InstallMethod.COPY,
                    deployed_files=[Path("del.conf")],
                ),
                pkg_no_inst: PackageState(
                    state="installed",
                    target_directory=self.system_target_dir,
                    install_method=InstallMethod.COPY,
                    deployed_files=[Path("noinst.conf")],
                ),
            },
            state_file=state_file,
        ).save()
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial installed"], cwd=self.install_dir, check=True, capture_output=True)

        # Pass 1 (Cold mutation)
        res1 = run_primitive_9_purge_workspace_garbage(self.workspace_config)
        self.assertEqual(res1.status, "SUCCESS")
        self.assertCountEqual(res1.uninstalled_orphans, [pkg_deleted, pkg_no_inst])
        self.assertFalse(host_del.exists())
        self.assertFalse(host_no_inst.exists())
        self.assertFalse((self.install_dir / pkg_deleted).exists())
        self.assertFalse((self.install_dir / pkg_no_inst).exists())
        self.assertEqual(load_state_registry(state_file).packages, {})

        # Pass 2 (Warm idempotent no-op)
        res2 = run_primitive_9_purge_workspace_garbage(self.workspace_config)
        self.assertEqual(res2.status, "SUCCESS")
        self.assertEqual(res2.uninstalled_orphans, [])

    def _setup_installed_copy_pkg(self, pkg: str, files: dict, dependencies: list = None, enabled: bool = True) -> None:
        """Helper to install and commit a copy-mode package in install/ and system_target_dir."""
        from drift.core.constants import InstallMethod
        from drift.core.state_registry import PackageState, load_state_registry

        deps_line = f"dependencies = {dependencies!r}\n" if dependencies else ""
        pkg_toml = (
            f'[package]\nname = "{pkg}"\ninstall_method = "copy"\n'
            f'target_directory = "{self.system_target_dir.as_posix()}"\n{deps_line}'
        )
        (self.source_dir / pkg).mkdir(parents=True, exist_ok=True)
        (self.source_dir / pkg / PACKAGE_CONFIG_FILE_NAME).write_text(pkg_toml, encoding="utf-8")
        (self.install_dir / pkg / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / pkg / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(pkg_toml, encoding="utf-8")
        for rel_name, content in files.items():
            (self.install_dir / pkg / rel_name).write_text(content, encoding="utf-8")
            (self.system_target_dir / rel_name).write_text(content, encoding="utf-8")

        self.workspace_config.packages_enable[pkg] = enabled
        state_file = self.install_dir / "state.toml"
        reg = load_state_registry(state_file)
        reg.packages[pkg] = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployed_files=[Path(k) for k in files],
        )
        reg.save()
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"Install {pkg}"], cwd=self.install_dir, check=True, capture_output=True)

    def test_gc_aborts_on_modified_orphan_host_file_and_supports_keep_or_remove_modified(self) -> None:
        """BUG-086: drift gc enforces host-drift protection by default, and honors keep_modified / remove_modified / force."""
        from drift.core.exceptions import ConfigError, DriftDetectedError
        from drift.models import GcOptions

        with self.assertRaises(ConfigError):
            GcOptions(keep_modified=True, remove_modified=True)

        pkg = "pkg_mod_orphan"
        self._setup_installed_copy_pkg(pkg, {"clean.conf": "clean\n", "edited.conf": "orig\n"}, enabled=False)
        edited_host = self.system_target_dir / "edited.conf"
        clean_host = self.system_target_dir / "clean.conf"
        edited_host.write_text("user_modified\n", encoding="utf-8")

        # 1. Default GC (and dry-run GC) must abort with DriftDetectedError and suggest drift gc flags
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                with self.assertRaises(DriftDetectedError) as ctx:
                    run_primitive_9_purge_workspace_garbage(self.workspace_config, dry_run=dry_run)
                self.assertIn("drift gc --keep-modified", str(ctx.exception))
                self.assertIn("drift gc --remove-modified", str(ctx.exception))
                self.assertTrue(edited_host.is_file())
                self.assertTrue(clean_host.is_file())

        # 2. keep_modified=True keeps modified host file, removes clean sibling, and purges package from state
        res_keep = run_primitive_9_purge_workspace_garbage(
            self.workspace_config,
            options=GcOptions(keep_modified=True),
        )
        self.assertEqual(res_keep.status, "SUCCESS")
        self.assertEqual(res_keep.uninstalled_orphans, [pkg])
        self.assertFalse(clean_host.exists())
        self.assertEqual(edited_host.read_text(encoding="utf-8"), "user_modified\n")

        # 3. remove_modified=True backs up modified host file to backup/<pkg>/deleted/ and removes it
        pkg2 = "pkg_rm_orphan"
        self._setup_installed_copy_pkg(pkg2, {"edited2.conf": "orig2\n"}, enabled=False)
        edited2 = self.system_target_dir / "edited2.conf"
        edited2.write_text("user_modified_2\n", encoding="utf-8")
        res_rm = run_primitive_9_purge_workspace_garbage(
            self.workspace_config,
            options=GcOptions(remove_modified=True),
        )
        self.assertEqual(res_rm.status, "SUCCESS")
        self.assertEqual(res_rm.uninstalled_orphans, [pkg2])
        self.assertFalse(edited2.exists())
        self.assertEqual(
            (self.backup_dir / pkg2 / BackupSubfolder.DELETED / "edited2.conf").read_text(encoding="utf-8"),
            "user_modified_2\n",
        )

    def test_gc_enforces_remaining_dependency_check_unless_no_deps_or_force(self) -> None:
        """BUG-086: drift gc refuses to uninstall an orphan required by a remaining installed package unless no_deps/force."""
        from drift.core.exceptions import MissingDependencyError
        from drift.models import GcOptions

        self._setup_installed_copy_pkg("pkg_lib", {"lib.conf": "lib\n"}, enabled=False)
        self._setup_installed_copy_pkg("pkg_app", {"app.conf": "app\n"}, dependencies=["pkg_lib"], enabled=True)

        with self.assertRaises(MissingDependencyError):
            run_primitive_9_purge_workspace_garbage(self.workspace_config)
        self.assertTrue((self.system_target_dir / "lib.conf").is_file())

        res_no_deps = run_primitive_9_purge_workspace_garbage(
            self.workspace_config,
            options=GcOptions(no_deps=True),
        )
        self.assertEqual(res_no_deps.status, "SUCCESS")
        self.assertEqual(res_no_deps.uninstalled_orphans, ["pkg_lib"])
        self.assertFalse((self.system_target_dir / "lib.conf").exists())

    def test_gc_result_tracks_ghost_packages_and_formats_dry_run_text(self) -> None:
        """GcResult populates purged_ghost_packages, uninstall_result, has_changes, and format_text()."""
        from drift.core.state_registry import PackageState, StateRegistry

        self._setup_installed_copy_pkg("pkg_orphan_txt", {"a.conf": "a\n"}, enabled=False)
        self.workspace_config.packages_enable["pkg_ghost_txt"] = True
        self.workspace_config.packages_enable["pkg_disabled_ghost"] = False
        self._create_pkg_wal("pkg_orphan_txt")
        state_file = self.install_dir / "state.toml"
        reg = StateRegistry(
            packages={
                "pkg_orphan_txt": PackageState(
                    state="installed",
                    target_directory=self.system_target_dir,
                    deployed_files=[Path("a.conf")],
                ),
                "pkg_ghost_txt": PackageState(state="installed"),
                "pkg_disabled_ghost": PackageState(state="installed"),
            },
            state_file=state_file,
        )
        reg.save()

        res = run_primitive_9_purge_workspace_garbage(self.workspace_config, dry_run=True)
        self.assertTrue(res.has_changes)
        # Disabled ghost is handled by Part 1 uninstall and NOT double-counted in purged_ghost_packages;
        # orphan's WAL is cleared by Part 1 uninstall and NOT double-counted in purged_wal_packages.
        self.assertCountEqual(res.uninstalled_orphans, ["pkg_orphan_txt", "pkg_disabled_ghost"])
        self.assertEqual(res.purged_ghost_packages, ["pkg_ghost_txt"])
        self.assertNotIn("pkg_orphan_txt", res.purged_wal_packages)
        self.assertIsNotNone(res.uninstall_result)
        text = res.format_text(verbose=True)
        self.assertIn("Orphan packages to uninstall (2):", text)
        self.assertIn("Ghost state.toml entry to purge (1): pkg_ghost_txt", text)
        self.assertIn("Package 'pkg_orphan_txt':", text)


if __name__ == "__main__":
    unittest.main()
