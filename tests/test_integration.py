import unittest
import os
import shutil
import tempfile
import subprocess
from unittest.mock import patch
from pathlib import Path
from drift.config.workspace_config import WorkspaceConfig
from drift.core.state_registry import load_state_registry
from drift.core.constants import PACKAGE_CONFIG_FILE_NAME, CONFIG_DIR_NAME, WORKSPACE_CONFIG_FILE_NAME
from drift.utils.file_inspect import check_can_symlink

CAN_SYMLINK = check_can_symlink()


class TestIntegration(unittest.TestCase):
    def setUp(self):
        self.original_environ = dict(os.environ)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name).resolve()
        
        self.drift_root = self.base_path / "drift_workspace"
        self.system_target_dir = self.base_path / "system_home"
        self.system_target_dir.mkdir(parents=True, exist_ok=True)
        
        # Override HOME and USERPROFILE environment variables for the duration of the test
        os.environ["HOME"] = str(self.system_target_dir)
        os.environ["USERPROFILE"] = str(self.system_target_dir)
        
        # 1. Initialize drift workspace via CLI logic
        from drift.primitives.workspace_init import init_drift_workspace
        init_drift_workspace(self.drift_root)
        
        # Configure git identity for commits in tests
        for repo in ["render", "install"]:
            repo_path = self.drift_root / repo
            subprocess.run(["git", "-C", repo_path.as_posix(), "config", "user.email", "test@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_path.as_posix(), "config", "user.name", "Test User"], check=True, capture_output=True)
        
        # 2. Load workspace config
        from dataclasses import replace
        self.workspace_config = WorkspaceConfig.from_workspace_dir(self.drift_root)
        self.workspace_config.workspace = replace(
            self.workspace_config.workspace,
            default_target_directory=self.system_target_dir,
        )
        
        self.source_dir = self.workspace_config.source_path
        self.install_dir = self.workspace_config.install_path
        self.render_dir = self.workspace_config.render_path

    def tearDown(self):
        self.temp_dir.cleanup()
        os.environ.clear()
        os.environ.update(self.original_environ)

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_lifecycle_symlink_basic(self):
        """Scenario: Basic symlink deployment, drift detection, and uninstallation."""
        from drift.primitives.new_package import run_primitive_10_create_new_package
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install
        from drift.primitives.uninstall_repo import run_primitive_7_uninstall_packages, UninstallOptions
        
        from dataclasses import replace
        self.workspace_config.settings = replace(self.workspace_config.settings, enable_symlink_on_windows=True)
        pkg = "pkg_symlink"
        # Manually enable the package in the loaded config object
        self.workspace_config.packages_enable[pkg] = True
        
        # 1. Create & Setup
        run_primitive_10_create_new_package(self.workspace_config, pkg)
        (self.source_dir / pkg / "bashrc").write_text("alias ll='ls -l'")
        
        # 2. Render & Stage & Apply
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        
        # Verify deployment
        target_file = self.system_target_dir / "bashrc"
        self.assertTrue(target_file.is_symlink())
        self.assertEqual(target_file.read_text(encoding="utf-8"), "alias ll='ls -l'")
        
        # 3. Simulate Drift
        target_file.unlink()
        target_file.write_text("drifted content", encoding="utf-8") # Replace symlink with physical drifted file
        
        # 4. Reverse Sync
        from drift.primitives.reverse_sync import run_primitive_1_reverse_sync
        run_primitive_1_reverse_sync(self.workspace_config, package_names=[pkg])
        
        # Verify install/ state updated
        install_file = self.install_dir / pkg / "bashrc"
        self.assertEqual(install_file.read_text(encoding="utf-8"), "drifted content")
        
        # 5. Uninstall
        run_primitive_7_uninstall_packages(self.workspace_config, [pkg], options=UninstallOptions(force=True))
        self.assertFalse(target_file.exists())
        self.assertFalse((self.install_dir / pkg).exists())

    def test_lifecycle_copy_with_backup_restore(self):
        """Scenario: Copy deployment overwriting existing system file, then restoring it."""
        from drift.primitives.new_package import run_primitive_10_create_new_package
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install
        from drift.primitives.uninstall_repo import run_primitive_7_uninstall_packages, UninstallOptions
        
        pkg = "pkg_copy"
        self.workspace_config.packages_enable[pkg] = True
        
        # 1. Pre-existing system file
        target_file = self.system_target_dir / "config.ini"
        target_file.write_text("original config", encoding="utf-8")
        
        # 2. Setup package with copy method
        run_primitive_10_create_new_package(self.workspace_config, pkg, install_method="copy")
        (self.source_dir / pkg / "config.ini").write_text("drift managed config", encoding="utf-8")
        
        # 3. Full Deployment
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        
        # Verify overwritten and backed up
        backup_file = self.workspace_config.backup_path / pkg / "overwritten" / "config.ini"
        self.assertEqual(target_file.read_text(encoding="utf-8"), "drift managed config")
        self.assertTrue(backup_file.exists())
        self.assertEqual(backup_file.read_text(encoding="utf-8"), "original config")
        
        # 4. Uninstall
        run_primitive_7_uninstall_packages(self.workspace_config, [pkg], options=UninstallOptions(force=True))
        
        # Verify restoration
        self.assertTrue(target_file.exists())
        self.assertFalse(target_file.is_symlink())
        self.assertEqual(target_file.read_text(encoding="utf-8"), "original config")

    def test_lifecycle_symlink_demoted_to_copy_on_windows_by_default(self):
        """Scenario: Symlink install_method is safely demoted to physical copy on Windows when enable_symlink_on_windows is False."""
        from unittest.mock import patch
        from drift.primitives.new_package import run_primitive_10_create_new_package
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install

        from dataclasses import replace
        pkg = "pkg_win_demote"
        self.workspace_config.packages_enable[pkg] = True
        self.workspace_config.settings = replace(self.workspace_config.settings, enable_symlink_on_windows=False)

        run_primitive_10_create_new_package(self.workspace_config, pkg)
        (self.source_dir / pkg / "app.txt").write_text("hello windows")

        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_4_stage_render_to_install(self.workspace_config)

        with patch("sys.platform", "win32"):
            run_primitive_5_install(self.workspace_config)

        target_file = self.system_target_dir / "app.txt"
        self.assertTrue(target_file.is_file())
        self.assertFalse(target_file.is_symlink())
        self.assertEqual(target_file.read_text(encoding="utf-8"), "hello windows")

    def test_orphan_garbage_collection(self):
        """Scenario: Deploying a package, then disabling it and running gc to trigger cleanup."""
        from drift.primitives.new_package import run_primitive_10_create_new_package
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install
        from drift.primitives.workspace_gc import run_primitive_9_purge_workspace_garbage
        
        pkg = "pkg_to_be_orphan"
        self.workspace_config.packages_enable[pkg] = True
        
        # 1. Deploy
        run_primitive_10_create_new_package(self.workspace_config, pkg)
        (self.source_dir / pkg / "orphaned_file.txt").write_text("I will be gone")
        
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        
        target_file = self.system_target_dir / "orphaned_file.txt"
        self.assertTrue(target_file.exists())
        
        # 2. Disable in config
        self.workspace_config.packages_enable[pkg] = False
        
        # 3. Setup a "zombie" folder in render/ and install/ (folder without drift_package.toml)
        zombie_render = self.render_dir / "zombie_pkg_r"
        zombie_render.mkdir(parents=True, exist_ok=True)
        (zombie_render / "trash.txt").write_text("garbage")
        
        zombie_install = self.install_dir / "zombie_pkg_i"
        zombie_install.mkdir(parents=True, exist_ok=True)
        (zombie_install / "trash.txt").write_text("garbage")
        
        # 4. Run GC (explicit primitive call)
        run_primitive_9_purge_workspace_garbage(self.workspace_config)
        
        # 5. Verify uninstalled
        self.assertFalse(target_file.exists())
        registry = load_state_registry(self.install_dir / "state.toml")
        self.assertNotIn(pkg, registry.packages)
        
        # 6. Verify zombies purged
        self.assertFalse(zombie_render.exists())
        self.assertFalse(zombie_install.exists())
        # 7. Verify rendered folder of disabled package was purged
        self.assertFalse((self.render_dir / pkg).exists())

    def test_workspace_gc_scopes_commits(self):
        """Scenario: Running GC should only commit purged folders, leaving other modified packages unstaged/uncommitted."""
        from drift.primitives.new_package import run_primitive_10_create_new_package
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.workspace_gc import run_primitive_9_purge_workspace_garbage
        from drift.utils.git_utils import commit_repo_changes

        pkg_a = "pkg_a"
        self.workspace_config.packages_enable[pkg_a] = True

        # 1. Create and render pkg_a
        run_primitive_10_create_new_package(self.workspace_config, pkg_a)
        (self.source_dir / pkg_a / "file.txt").write_text("pkg_a original", encoding="utf-8")
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_4_stage_render_to_install(self.workspace_config)

        # Commit initial state of pkg_a in both repos
        commit_repo_changes(self.render_dir, "Commit pkg_a render", target_pkgs=[pkg_a])
        commit_repo_changes(self.install_dir, "Commit pkg_a install", target_pkgs=[pkg_a])

        # Verify repos are clean initially for pkg_a (ignoring untracked files like config/)
        status_render = subprocess.run(["git", "-C", self.render_dir.as_posix(), "status", "--porcelain", "-uno"], capture_output=True, text=True, check=True)
        status_install = subprocess.run(["git", "-C", self.install_dir.as_posix(), "status", "--porcelain", "-uno"], capture_output=True, text=True, check=True)
        self.assertEqual(status_render.stdout.strip(), "")
        self.assertEqual(status_install.stdout.strip(), "")

        # 2. Setup a tracked zombie folder in render/ and install/
        zombie_pkg = "zombie_pkg"
        zombie_render = self.render_dir / zombie_pkg
        zombie_render.mkdir(parents=True, exist_ok=True)
        (zombie_render / "trash.txt").write_text("garbage", encoding="utf-8")

        zombie_install = self.install_dir / zombie_pkg
        zombie_install.mkdir(parents=True, exist_ok=True)
        (zombie_install / "trash.txt").write_text("garbage", encoding="utf-8")

        # Track and commit zombie_pkg
        commit_repo_changes(self.render_dir, "Commit zombie render", target_pkgs=[zombie_pkg])
        commit_repo_changes(self.install_dir, "Commit zombie install", target_pkgs=[zombie_pkg])

        # Verify repos are clean after zombie addition (ignoring untracked files like config/)
        status_render = subprocess.run(["git", "-C", self.render_dir.as_posix(), "status", "--porcelain", "-uno"], capture_output=True, text=True, check=True)
        status_install = subprocess.run(["git", "-C", self.install_dir.as_posix(), "status", "--porcelain", "-uno"], capture_output=True, text=True, check=True)
        self.assertEqual(status_render.stdout.strip(), "")
        self.assertEqual(status_install.stdout.strip(), "")

        # 3. Modify pkg_a files in render/ and install/ to simulate unrelated changes / system drifts
        (self.render_dir / pkg_a / "file.txt").write_text("uncommitted render change", encoding="utf-8")
        (self.install_dir / pkg_a / "file.txt").write_text("uncommitted install change", encoding="utf-8")

        # Verify that we have uncommitted modifications in pkg_a
        status_render_before = subprocess.run(["git", "-C", self.render_dir.as_posix(), "status", "--porcelain", "-uno"], capture_output=True, text=True, check=True).stdout
        status_install_before = subprocess.run(["git", "-C", self.install_dir.as_posix(), "status", "--porcelain", "-uno"], capture_output=True, text=True, check=True).stdout
        self.assertIn(f"pkg_a/file.txt", status_render_before)
        self.assertIn(f"pkg_a/file.txt", status_install_before)

        # 4. Run GC (which will purge zombie_pkg because it has no package config)
        run_primitive_9_purge_workspace_garbage(self.workspace_config)

        # 5. Verify zombie_pkg was removed
        self.assertFalse(zombie_render.exists())
        self.assertFalse(zombie_install.exists())

        # 6. Verify that modifications in pkg_a remain unstaged/uncommitted!
        status_render_after = subprocess.run(["git", "-C", self.render_dir.as_posix(), "status", "--porcelain", "-uno"], capture_output=True, text=True, check=True).stdout
        status_install_after = subprocess.run(["git", "-C", self.install_dir.as_posix(), "status", "--porcelain", "-uno"], capture_output=True, text=True, check=True).stdout
        
        # They MUST still be shown as modified/unstaged
        self.assertIn(f"M pkg_a/file.txt", status_render_after)
        self.assertIn(f"M pkg_a/file.txt", status_install_after)

        # The zombie_pkg deletion should be fully committed and NOT present in status
        self.assertNotIn(zombie_pkg, status_render_after)
        self.assertNotIn(zombie_pkg, status_install_after)

    def test_template_engine_dependency_chain(self):
        """Scenario: mustache template depends on envsubst-rendered JSON input."""
        import sys
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install
        
        pkg = "pkg_templating"
        self.workspace_config.packages_enable[pkg] = True
        
        # Override the mustache engine's render_command to use python so it doesn't depend on an external 'mustache' binary
        from drift.config.render_engine_config import RenderEngineOverride
        py_bin = Path(sys.executable).as_posix()
        self.workspace_config.render_engine_configs = self.workspace_config.render_engine_configs.overlay(
            [
                RenderEngineOverride(
                    name="mustache",
                    render_command=(
                        py_bin,
                        "-c",
                        "import json, sys, pathlib; data=json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')); tmpl=pathlib.Path(sys.argv[2]).read_text(encoding='utf-8'); print(tmpl.replace('{{user}}', data.get('user', '')), end='')",
                        "%i",
                        "%s",
                    ),
                )
            ]
        )

        # 1. Setup envsubst template for mustache input
        # Note: drift_root/config/ contains the source templates for engine inputs
        envsubst_input_src = self.drift_root / "config" / "mustache.envst.json"
        # mustache requires valid JSON.
        envsubst_input_src.write_text('{"user": "$USER"}', encoding="utf-8")
        
        # 2. Setup mustache template that uses this input
        pkg_src = self.source_dir / pkg
        pkg_src.mkdir(parents=True, exist_ok=True)
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(f'[package]\nname="{pkg}"\n', encoding="utf-8")
        (pkg_src / "greet.mustache.txt").write_text("Hello {{user}}!", encoding="utf-8")
        
        # 3. Set environment variable and deploy
        with patch.dict(os.environ, {"USER": "drift_tester"}):
            run_primitive_2_render_packages(self.workspace_config)
            run_primitive_4_stage_render_to_install(self.workspace_config)
            run_primitive_5_install(self.workspace_config)
        
        # 4. Verify result
        target_file = self.system_target_dir / "greet.txt"
        self.assertTrue(target_file.exists())
        self.assertEqual(target_file.read_text(encoding="utf-8"), "Hello drift_tester!")

if __name__ == "__main__":
    unittest.main()
