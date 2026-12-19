import unittest
import os
import shutil
import tempfile
import subprocess
from pathlib import Path
from drift.core.exceptions import ConfigError
from drift.config.workspace_config import WorkspaceConfig, WorkspaceSectionConfig
from drift.core.state_registry import load_state_registry, save_state_registry, PackageState
from drift.primitives.uninstall_repo import (
    run_primitive_7_uninstall_packages,
    UninstallOptions,
    UninstallPlan,
    PackageUninstallContext,
    plan_package_uninstall,
    execute_package_uninstall,
    prepare_uninstall_packages,
    execute_uninstall_packages,
    uninstall_missing_package,
    assert_packages_uninstall_ready,
)
from drift.core.file_action import FileActionType
from drift.models import PackageUninstallPlan
from drift.core.constants import PACKAGE_CONFIG_FILE_NAME, DRIFT_INTERNAL_DIR_NAME, InstallMethod, BackupSubfolder
from drift.hooks.lifecycle_hooks import HookExecFlags
from drift.utils.file_inspect import check_can_symlink

CAN_SYMLINK = check_can_symlink()


class TestUninstall(unittest.TestCase):
    def setUp(self):
        self.original_environ = dict(os.environ)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.temp_dir.name).resolve()
        
        self.drift_root = self.base_path / "drift_workspace"
        self.system_target_dir = self.base_path / "system_home"
        
        # Override HOME environment variable for the duration of the test
        os.environ["HOME"] = str(self.system_target_dir)

        self.source_dir = self.drift_root / "src"
        self.render_dir = self.drift_root / "render"
        self.install_dir = self.drift_root / "install"
        self.backup_dir = self.drift_root / "backup"
        
        for d in [self.source_dir, self.render_dir, self.install_dir, self.backup_dir, self.system_target_dir]:
            d.mkdir(parents=True, exist_ok=True)
            
        self.workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            workspace=WorkspaceSectionConfig(
                default_target_directory=self.system_target_dir,
            ),
            packages_enable={"pkg_a": True}
        )

        
        # Initialize Git in install_dir for Primitive 6 commit
        subprocess.run(["git", "init"], cwd=self.install_dir, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.install_dir, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.install_dir, capture_output=True, check=True)

    def tearDown(self):
        self.temp_dir.cleanup()
        os.environ.clear()
        os.environ.update(self.original_environ)

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks not supported or permitted on this platform")
    def test_uninstall_basic_symlink(self):
        """Verifies basic uninstallation of a symlinked package."""
        pkg = "pkg_symlink"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        
        # 1. Setup install/pkg/.drift/drift_package.toml
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "symlink"
            target_directory = "{self.system_target_dir.as_posix()}"
            """)
            
        # 2. Setup system target with a symlink (simulating deployment)
        src_file = pkg_install_dir / "dot-bashrc"
        src_file.write_text("pkg content")
        
        system_target = self.system_target_dir / ".bashrc"
        os.symlink(src_file, system_target)
        
        # 3. Setup state.toml
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "installed")
        registry.sync_deployed_files(
            pkg,
            target_directory=self.system_target_dir,
            install_method=InstallMethod.SYMLINK,
            deployable_files=[Path("dot-bashrc")],
        )
        save_state_registry(registry)
        
        # Commit initial state so git tracks it
        # or it will say nothing to commit when we try to commit the uninstall changes
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial install"], cwd=self.install_dir, check=True, capture_output=True)
        
        # 4. Run uninstall
        run_primitive_7_uninstall_packages(self.workspace_config, [pkg])
        
        # 5. Verify results
        self.assertFalse(system_target.exists())
        self.assertFalse(system_target.is_symlink())
        self.assertFalse(pkg_install_dir.exists())
        
        updated_registry = load_state_registry(state_file)
        self.assertNotIn(pkg, updated_registry.packages)
        
        # Verify commit happened
        res = subprocess.run(["git", "log", "-1", "--pretty=%B"], cwd=self.install_dir, capture_output=True, text=True)
        self.assertIn(f"Uninstall: Removed package {pkg}", res.stdout)

    def test_uninstall_with_backup_restore(self):
        """Verifies that uninstallation restores overwritten files from backup."""
        pkg = "pkg_copy"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        
        # 1. Setup install/pkg/.drift/drift_package.toml
        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "copy"
            target_directory = "{self.system_target_dir.as_posix()}"
            """)
            
        # 2. Setup system target (simulating deployed file)
        system_target = self.system_target_dir / "config.txt"
        system_target.write_text("deployed content")
        
        # 3. Setup backup (simulating overwritten file)
        backup_pkg_overwritten = self.backup_dir / pkg / "overwritten"
        backup_pkg_overwritten.mkdir(parents=True, exist_ok=True)
        backup_file = backup_pkg_overwritten / "config.txt"
        backup_file.write_text("original user content")
        
        # 4. Setup state.toml
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "installed")
        registry.sync_deployed_files(
            pkg,
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployable_files=[Path("config.txt")],
        )
        save_state_registry(registry)

        # Commit initial state so git tracks it
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial install"], cwd=self.install_dir, check=True, capture_output=True)

        # 5. Run uninstall
        run_primitive_7_uninstall_packages(self.workspace_config, [pkg])
        
        # 6. Verify restoration
        self.assertTrue(system_target.exists())
        self.assertEqual(system_target.read_text(encoding="utf-8"), "original user content")
        
        # Verify cleanup
        self.assertFalse(backup_pkg_overwritten.exists())
        self.assertFalse((self.backup_dir / pkg).exists())
        self.assertFalse(pkg_install_dir.exists())

    def test_uninstall_safeguard_abort(self):
        """Verifies that uninstall aborts if package is enabled in workspace config."""
        pkg = "pkg_active"
        
        # 1. Enable package in workspace config
        self.workspace_config.packages_enable[pkg] = True
        
        # 2. Run uninstall - should raise RuntimeError
        with self.assertRaises(RuntimeError) as ctx:
            run_primitive_7_uninstall_packages(self.workspace_config, [pkg])
        self.assertIn("Safeguard abort", str(ctx.exception))
        
        # 3. Run with force=True - should NOT raise RuntimeError (it might skip if not in state, but won't abort on safeguard)
        # To make it proceed, we need it in state and the folder to exist
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / "dummy.txt").write_text("untracked file")
        
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "installed")
        save_state_registry(registry)
        
        # Commit initial state so git tracks it
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial install"], cwd=self.install_dir, check=True, capture_output=True)

        run_primitive_7_uninstall_packages(self.workspace_config, [pkg], options=UninstallOptions(force=True))
        
        # Verify it proceeded
        updated_registry = load_state_registry(state_file)
        self.assertNotIn(pkg, updated_registry.packages)

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks not supported or permitted on this platform")
    def test_uninstall_detach_symlink(self):
        """Verifies that detaching a symlinked package replaces the symlink with a copy, and keeps backup folders intact."""
        pkg = "pkg_symlink"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        
        # 1. Setup install/pkg/.drift/drift_package.toml
        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "symlink"
            target_directory = "{self.system_target_dir.as_posix()}"
            """)
            
        # 2. Setup system target with a symlink (simulating deployment)
        src_file = pkg_install_dir / "dot-bashrc"
        src_file.write_text("pkg content")
        
        system_target = self.system_target_dir / ".bashrc"
        os.symlink(src_file, system_target)
        
        # 3. Setup backup (should remain intact during detach)
        backup_pkg_overwritten = self.backup_dir / pkg / "overwritten"
        backup_pkg_overwritten.mkdir(parents=True, exist_ok=True)
        backup_file = backup_pkg_overwritten / "dot-bashrc"
        backup_file.write_text("original backup user content")
        
        # 4. Setup state.toml
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "installed")
        registry.sync_deployed_files(
            pkg,
            target_directory=self.system_target_dir,
            install_method=InstallMethod.SYMLINK,
            deployable_files=[Path("dot-bashrc")],
        )
        save_state_registry(registry)
        
        # Commit initial state so git tracks it
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial install"], cwd=self.install_dir, check=True, capture_output=True)
        
        # 5. Run uninstall with detach=True
        run_primitive_7_uninstall_packages(self.workspace_config, [pkg], options=UninstallOptions(detach=True))
        
        # 6. Verify results
        # Target file is NO LONGER a symlink, but a physical copy of "pkg content"
        self.assertTrue(system_target.exists())
        self.assertFalse(system_target.is_symlink())
        self.assertEqual(system_target.read_text(encoding="utf-8"), "pkg content")
        
        # Backup folder and backup file remain completely intact!
        self.assertTrue(backup_file.exists())
        self.assertEqual(backup_file.read_text(encoding="utf-8"), "original backup user content")
        
        # install/pkg dir is removed
        self.assertFalse(pkg_install_dir.exists())
        
        updated_registry = load_state_registry(state_file)
        self.assertNotIn(pkg, updated_registry.packages)
        
        # Verify commit happened with "Detach" message
        res = subprocess.run(["git", "log", "-1", "--pretty=%B"], cwd=self.install_dir, capture_output=True, text=True)
        self.assertIn(f"Detach: Removed package {pkg}", res.stdout)

    def test_uninstall_triggers_pre_and_post_uninstall_hooks(self):
        """Verifies that pre_uninstall and post_uninstall hooks run in the correct order with correct environments."""
        pkg = "pkg_hooks"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        scripts_dir = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / "hooks"
        scripts_dir.mkdir(parents=True, exist_ok=True)

        system_target = self.system_target_dir / "app.conf"
        system_target.write_text("deployed config", encoding="utf-8")

        pre_hook_out = self.drift_root / "pre_uninstall_out.txt"
        post_hook_out = self.drift_root / "post_uninstall_out.txt"

        pre_hook = scripts_dir / "pre_uninstall.sh"
        pre_hook.write_text(f"""#!/bin/sh
if [ -f "{system_target.as_posix()}" ]; then
    echo "PRE_UNINSTALL_${{drift_package_name}}_IN_$(pwd)" > "{pre_hook_out.as_posix()}"
fi
""", encoding="utf-8")
        pre_hook.chmod(0o755)

        post_hook = scripts_dir / "post_uninstall.sh"
        post_hook.write_text(f"""#!/bin/sh
if [ ! -f "{system_target.as_posix()}" ]; then
    echo "POST_UNINSTALL_${{drift_package_name}}_IN_$(pwd)" > "{post_hook_out.as_posix()}"
fi
""", encoding="utf-8")
        post_hook.chmod(0o755)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"

        [hooks]
        pre_uninstall = "drift_hooks/pre_uninstall.sh"
        post_uninstall = "drift_hooks/post_uninstall.sh"
        """, encoding="utf-8")

        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "installed")
        registry.sync_deployed_files(
            pkg,
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployable_files=[Path("app.conf")],
        )
        save_state_registry(registry)

        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial install"], cwd=self.install_dir, check=True, capture_output=True)

        res = run_primitive_7_uninstall_packages(self.workspace_config, [pkg], options=UninstallOptions(force=True))
        self.assertEqual(res.status, "SUCCESS")

        # 1. Target file was removed
        self.assertFalse(system_target.exists())

        # 2. pre_uninstall executed before file removal with cwd=hook_path.parent
        self.assertTrue(pre_hook_out.is_file())
        pre_content = pre_hook_out.read_text(encoding="utf-8").strip()
        self.assertTrue(pre_content.startswith(f"PRE_UNINSTALL_{pkg}_IN_"))
        self.assertTrue(pre_content.endswith(f"drift_workspace/install/{pkg}/.drift/hooks"))

        # 3. post_uninstall executed after file removal with cwd=install_dir
        self.assertTrue(post_hook_out.is_file())
        post_content = post_hook_out.read_text(encoding="utf-8").strip()
        self.assertTrue(post_content.startswith(f"POST_UNINSTALL_{pkg}_IN_"))
        self.assertTrue(post_content.endswith(f"drift_workspace/install/{pkg}/.drift/hooks"))


    def test_uninstall_fails_if_hook_file_missing_in_install(self):
        """Verifies that uninstall pre-flight checks fail if a configured hook file is missing."""
        pkg = "pkg_missing_hook"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"

        [hooks]
        pre_uninstall = "drift_hooks/non_existent.sh"
        """, encoding="utf-8")

        system_target = self.system_target_dir / "sample.txt"
        system_target.write_text("sample")

        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "installed")
        registry.sync_deployed_files(
            pkg,
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployable_files=[Path("sample.txt")],
        )
        save_state_registry(registry)

        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial install"], cwd=self.install_dir, check=True, capture_output=True)

        with self.assertRaises(FileNotFoundError) as ctx:
            run_primitive_7_uninstall_packages(self.workspace_config, [pkg], options=UninstallOptions(force=True))

        self.assertIn("pre_uninstall", str(ctx.exception))
        # System target was not touched
        self.assertTrue(system_target.exists())

    def test_uninstall_pre_hook_failure_aborts_uninstall(self):
        """Verifies that a failure in pre_uninstall aborts the uninstall process."""
        pkg = "pkg_failing_hook"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        scripts_dir = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / "hooks"
        scripts_dir.mkdir(parents=True, exist_ok=True)

        hook_script = scripts_dir / "failing.sh"
        hook_script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook_script.chmod(0o755)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"

        [hooks]
        pre_uninstall = "drift_hooks/failing.sh"
        """, encoding="utf-8")

        system_target = self.system_target_dir / "sample.txt"
        system_target.write_text("sample")

        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "installed")
        registry.sync_deployed_files(
            pkg,
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployable_files=[Path("sample.txt")],
        )
        save_state_registry(registry)

        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial install"], cwd=self.install_dir, check=True, capture_output=True)

        with self.assertRaises(RuntimeError) as ctx:
            run_primitive_7_uninstall_packages(self.workspace_config, [pkg], options=UninstallOptions(force=True))

        self.assertIn("pre_uninstall", str(ctx.exception))
        # System target was not removed
        self.assertTrue(system_target.exists())

    def test_uninstall_blocked_when_remaining_package_requires_target(self):
        """Verifies that uninstalling a package required by another remaining installed package raises ConfigError."""
        self.workspace_config.packages_enable["pkg_a"] = False
        self.workspace_config.packages_enable["pkg_b"] = False
        # Setup pkg_a and pkg_b, where pkg_b requires pkg_a
        for pkg, deps_text in [("pkg_a", ""), ("pkg_b", 'dependencies = ["pkg_a"]')]:
            pkg_dir = self.install_dir / pkg
            (pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
            [package]
            name = "{pkg}"
            {deps_text}
            """, encoding="utf-8")

        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state("pkg_a", "installed")
        registry.set_package_state("pkg_b", "installed")
        save_state_registry(registry)

        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Install pkg_a and pkg_b"], cwd=self.install_dir, check=True, capture_output=True)

        # Attempting to uninstall pkg_a while pkg_b remains installed should raise ConfigError
        with self.assertRaises(ConfigError) as ctx:
            run_primitive_7_uninstall_packages(self.workspace_config, ["pkg_a"])

        self.assertIn("Remaining package 'pkg_b' requires uninstalled package(s): ['pkg_a']", str(ctx.exception))

    def test_uninstall_dependency_blocked_bypassed_with_force_or_no_deps(self):
        """Verifies that dependency check on uninstallation is bypassed with force=True or no_deps=True."""
        self.workspace_config.packages_enable["pkg_a"] = False
        self.workspace_config.packages_enable["pkg_b"] = False
        for pkg, deps_text in [("pkg_a", ""), ("pkg_b", 'dependencies = ["pkg_a"]')]:
            pkg_dir = self.install_dir / pkg
            (pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
            [package]
            name = "{pkg}"
            {deps_text}
            """, encoding="utf-8")

        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state("pkg_a", "installed")
        registry.set_package_state("pkg_b", "installed")
        save_state_registry(registry)

        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Install pkg_a and pkg_b"], cwd=self.install_dir, check=True, capture_output=True)

        # 1. With no_deps=True (pkg_a is disabled in workspace_config, so safeguard passes)
        res = run_primitive_7_uninstall_packages(
            self.workspace_config,
            ["pkg_a"],
            options=UninstallOptions(no_deps=True),
        )
        self.assertEqual(res.status, "SUCCESS")
        updated_reg = load_state_registry(state_file)
        self.assertNotIn("pkg_a", updated_reg.packages)
        self.assertIn("pkg_b", updated_reg.packages)

        # Re-install pkg_a and enable both to test force=True bypasses active check AND dependency check
        updated_reg.set_package_state("pkg_a", "installed")
        save_state_registry(updated_reg)
        self.workspace_config.packages_enable["pkg_a"] = True
        self.workspace_config.packages_enable["pkg_b"] = True
        res_force = run_primitive_7_uninstall_packages(
            self.workspace_config,
            ["pkg_a"],
            options=UninstallOptions(force=True),
        )
        self.assertEqual(res_force.status, "SUCCESS")
        updated_reg2 = load_state_registry(state_file)
        self.assertNotIn("pkg_a", updated_reg2.packages)
        self.assertIn("pkg_b", updated_reg2.packages)

    def test_uninstall_multiple_packages_reverse_topological_order(self):
        """Verifies that multiple packages are uninstalled in reverse topological order (dependents first)."""
        # pkg_c requires pkg_b, pkg_b requires pkg_a
        for pkg, deps_text in [
            ("pkg_a", ""),
            ("pkg_b", 'dependencies = ["pkg_a"]'),
            ("pkg_c", 'dependencies = ["pkg_b"]'),
        ]:
            pkg_dir = self.install_dir / pkg
            (pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
            [package]
            name = "{pkg}"
            {deps_text}
            """, encoding="utf-8")

        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        for pkg in ["pkg_a", "pkg_b", "pkg_c"]:
            registry.set_package_state(pkg, "installed")
        save_state_registry(registry)

        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Install all 3 packages"], cwd=self.install_dir, check=True, capture_output=True)

        # Uninstall all three in random order in argument: ["pkg_a", "pkg_c", "pkg_b"]
        res = run_primitive_7_uninstall_packages(
            self.workspace_config,
            ["pkg_a", "pkg_c", "pkg_b"],
            options=UninstallOptions(force=True),
        )
        self.assertEqual(res.status, "SUCCESS")
        uninstalled_order = [p.package for p in res.packages]
        # Must be reverse dependency order: pkg_c first, then pkg_b, then pkg_a
        self.assertEqual(uninstalled_order, ["pkg_c", "pkg_b", "pkg_a"])

    def test_uninstall_graceful_missing_install_dir(self):
        """Verifies that uninstalling a registered package whose directory is missing in install/ succeeds and cleans state."""
        pkg = "ghost_pkg"
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "installed")
        save_state_registry(registry)

        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Record ghost package"], cwd=self.install_dir, check=True, capture_output=True)

        # install_dir / pkg does NOT exist on disk
        self.assertFalse((self.install_dir / pkg).exists())

        res = run_primitive_7_uninstall_packages(
            self.workspace_config,
            [pkg],
            options=UninstallOptions(force=True),
        )
        self.assertEqual(res.status, "SUCCESS")
        updated_reg = load_state_registry(state_file)
        self.assertNotIn(pkg, updated_reg.packages)

    def test_uninstall_commit_message_plural(self):
        """Verifies that uninstalling multiple packages uses 'packages' instead of 'package(s)' in commit message."""
        pkgs = ["pkg_mult1", "pkg_mult2"]
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        for p in pkgs:
            p_dir = self.install_dir / p
            p_dir.mkdir(parents=True, exist_ok=True)
            (p_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (p_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
                f"[package]\nname = '{p}'\ndefault_install_method = 'copy'\n",
                encoding="utf-8"
            )
            registry.set_package_state(p, "installed")
        save_state_registry(registry)

        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Record multiple packages"], cwd=self.install_dir, check=True, capture_output=True)

        res = run_primitive_7_uninstall_packages(
            self.workspace_config,
            pkgs,
            options=UninstallOptions(force=True),
        )
        self.assertEqual(res.status, "SUCCESS")

        log_res = subprocess.run(["git", "log", "-1", "--pretty=%B"], cwd=self.install_dir, capture_output=True, text=True)
        self.assertEqual(log_res.stdout.strip(), "Uninstall: Removed packages pkg_mult2, pkg_mult1")

    def test_prepare_and_execute_uninstall_pipeline(self):
        """Verifies that prepare_uninstall_packages and execute_uninstall_packages work as modular sub-stages."""
        # Setup pkg_a and pkg_b (pkg_b depends on pkg_a)
        for pkg, deps_text in [("pkg_a", ""), ("pkg_b", 'dependencies = ["pkg_a"]')]:
            p_dir = self.install_dir / pkg
            p_dir.mkdir(parents=True, exist_ok=True)
            (p_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (p_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
                f"[package]\nname = '{pkg}'\n{deps_text}\n", encoding="utf-8"
            )
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state("pkg_a", "installed")
        registry.set_package_state("pkg_b", "installed")
        save_state_registry(registry)

        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Install pkg_a and pkg_b"], cwd=self.install_dir, check=True, capture_output=True)

        # 1. Test prepare_uninstall_packages (read-only plan preparation)
        plan = prepare_uninstall_packages(
            self.workspace_config,
            ["pkg_a", "pkg_b"],
            options=UninstallOptions(force=True),
        )
        self.assertIsInstance(plan, UninstallPlan)
        # Reverse dependency order: pkg_b must be uninstalled before pkg_a
        self.assertEqual(plan.ordered_packages, ["pkg_b", "pkg_a"])
        self.assertIn("pkg_a", plan.pkg_config_map)
        self.assertIn("pkg_b", plan.pkg_config_map)
        # Registry and install directories must still exist unmodified
        self.assertTrue((self.install_dir / "pkg_a").is_dir())
        self.assertTrue((self.install_dir / "pkg_b").is_dir())

        # 2. Test execute_uninstall_packages (state-mutating execution)
        result = execute_uninstall_packages(self.workspace_config, plan)
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual([p.package for p in result.packages], ["pkg_b", "pkg_a"])
        self.assertFalse((self.install_dir / "pkg_a").exists())
        self.assertFalse((self.install_dir / "pkg_b").exists())

        updated_reg = load_state_registry(state_file)
        self.assertNotIn("pkg_a", updated_reg.packages)
        self.assertNotIn("pkg_b", updated_reg.packages)

    def test_prepare_uninstall_safeguard_error(self):
        """Verifies that prepare_uninstall_packages raises RuntimeError on active packages without force."""
        self.workspace_config.packages_enable["pkg_a"] = True
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state("pkg_a", "installed")
        save_state_registry(registry)

        with self.assertRaises(RuntimeError) as ctx:
            prepare_uninstall_packages(self.workspace_config, ["pkg_a"])

        self.assertIn("Safeguard abort", str(ctx.exception))

    def test_uninstall_missing_package_unit(self):
        """Verifies uninstall_missing_package helper cleans up directories and returns proper result."""
        from drift.config.package_config import PackageConfig
        from drift.core.constants import PackageTier

        pkg_state = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=InstallMethod.SYMLINK,
        )
        # Setup empty backup directory for pkg
        pkg_backup = self.backup_dir / "pkg_ghost"
        pkg_backup.mkdir(parents=True, exist_ok=True)

        ctx = PackageUninstallContext.from_package_state(
            workspace_config=self.workspace_config,
            pkg="pkg_ghost",
            pkg_state=pkg_state,
            pkg_config=PackageConfig.default("pkg_ghost", self.workspace_config, tier=PackageTier.INSTALL),
            detach=False,
        )
        self.assertIsNotNone(ctx.hooks)
        self.assertTrue(ctx.is_missing_install_dir)
        plan = plan_package_uninstall(ctx, ((), ()))
        res = uninstall_missing_package(
            context=ctx,
            plan=plan,
            dry_run=False,
        )
        self.assertEqual(res.package, "pkg_ghost")
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(res.removed_files, [])
        # Empty backup dir should have been pruned
        self.assertFalse(pkg_backup.exists())

    def test_prepare_uninstall_rejects_missing_external_hook_in_target_dir(self):
        """Verifies prepare_uninstall_packages fails fast with HookMissingError if an external uninstall hook in target_dir is missing on host."""
        from drift.core.exceptions import HookMissingError

        pkg = "pkg_missing_ext_uninst"
        self.workspace_config.packages_enable[pkg] = False
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / "bin").mkdir(parents=True, exist_ok=True)
        # Payload has bin/cleanup.sh in install/, NOT deployed on system_target_dir!
        cleanup_staged = pkg_install_dir / "bin" / "cleanup.sh"
        cleanup_staged.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        cleanup_staged.chmod(0o755)
        ext_hook_path = (self.system_target_dir / "bin" / "cleanup.sh").as_posix()
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg}"\n\n[hooks]\npre_uninstall = "{ext_hook_path}"\n',
            encoding="utf-8",
        )
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.packages[pkg] = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
        )
        save_state_registry(registry)

        with self.assertRaises(HookMissingError):
            prepare_uninstall_packages(self.workspace_config, [pkg], options=UninstallOptions(force=True))

    def test_uninstall_plan_compilation_standard(self):
        """Verifies plan_package_uninstall compiles declarative removal, message, and restoration actions."""
        pkg = "pkg_plan_test"
        install_pkg_dir = self.install_dir / pkg
        install_pkg_dir.mkdir(parents=True, exist_ok=True)
        backup_pkg_overwritten = self.backup_dir / pkg / "overwritten"
        backup_pkg_overwritten.mkdir(parents=True, exist_ok=True)

        # Setup backup file to restore
        (backup_pkg_overwritten / "nested").mkdir(parents=True, exist_ok=True)
        (backup_pkg_overwritten / "nested" / "backup.txt").write_text("restored backup", encoding="utf-8")

        # Setup deployed host files to be removed
        (self.system_target_dir / "tools").mkdir(parents=True, exist_ok=True)
        (self.system_target_dir / "app.conf").write_text("deployed content", encoding="utf-8")
        (self.system_target_dir / "tools" / "cli.sh").write_text("deployed content", encoding="utf-8")

        # Context requires hooks explicitly
        from drift.config.package_config import PackageConfig
        from drift.core.constants import PackageTier
        with self.assertRaises(TypeError):
            PackageUninstallContext(  # type: ignore[call-arg]
                pkg_name=pkg,
                target_dir=self.system_target_dir,
                install_method=InstallMethod.SYMLINK,
                deployed_files=[Path("app.conf")],
                sudo=False,
                install_pkg_dir=install_pkg_dir,
                backup_pkg_dir=self.backup_dir / pkg,
                drift_root=self.drift_root,
            )

        context = PackageUninstallContext(
            pkg_name=pkg,
            target_dir=self.system_target_dir,
            install_method=InstallMethod.SYMLINK,
            deployed_files=[Path("app.conf"), Path("tools/cli.sh")],
            sudo=False,
            install_pkg_dir=install_pkg_dir,
            backup_pkg_dir=self.backup_dir / pkg,
            drift_root=self.drift_root,
            hooks=PackageConfig.default(pkg, self.workspace_config, tier=PackageTier.INSTALL).hooks,
            detach=False,
        )

        plan = plan_package_uninstall(context, ((Path("app.conf"), Path("tools/cli.sh")), ()))
        self.assertEqual(plan.package, pkg)
        self.assertEqual(len(plan.removed), 2)
        self.assertTrue(any(a.action_type == FileActionType.DELETE_ITEM and a.dst_path == self.system_target_dir / "app.conf" for a in plan.actions))
        self.assertTrue(any(a.action_type == FileActionType.DELETE_ITEM and a.dst_path == self.system_target_dir / "tools/cli.sh" for a in plan.actions))
        self.assertTrue(any(a.action_type == FileActionType.INFO_MESSAGE for a in plan.actions))
        self.assertTrue(any(a.action_type == FileActionType.ENSURE_DIR and a.dst_path == self.system_target_dir / "nested" for a in plan.actions))
        self.assertEqual(len(plan.restored), 1)
        self.assertEqual(plan.restored[0].dst_path, self.system_target_dir / "nested/backup.txt")
        self.assertIn("to remove", plan.format_text())
        self.assertIn("to restore", plan.format_text())

    def test_uninstall_backup_restore_with_nested_ancestor_creation(self):
        """Verifies uninstallation restores nested backups even if parent directories are missing or blocked."""
        pkg = "pkg_nested_restore"
        install_pkg_dir = self.install_dir / pkg
        install_pkg_dir.mkdir(parents=True, exist_ok=True)
        backup_pkg_overwritten = self.backup_dir / pkg / "overwritten" / "deeply" / "nested"
        backup_pkg_overwritten.mkdir(parents=True, exist_ok=True)
        (backup_pkg_overwritten / "restored.conf").write_text("deeply nested config", encoding="utf-8")

        # Host has a blocking file where 'deeply' directory needs to be
        blocking_file = self.system_target_dir / "deeply"
        blocking_file.write_text("I am a file blocking the directory", encoding="utf-8")

        from drift.config.package_config import PackageConfig
        from drift.core.constants import PackageTier
        context = PackageUninstallContext(
            pkg_name=pkg,
            target_dir=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployed_files=[],
            sudo=False,
            install_pkg_dir=install_pkg_dir,
            backup_pkg_dir=self.backup_dir / pkg,
            drift_root=self.drift_root,
            hooks=PackageConfig.default(pkg, self.workspace_config, tier=PackageTier.INSTALL).hooks,
            detach=False,
        )

        plan = plan_package_uninstall(context, ((), ()))
        # Should plan BACKUP_OVERWRITE on the blocking file, ENSURE_DIR, then CREATE_COPY
        self.assertTrue(any(a.action_type == FileActionType.BACKUP_OVERWRITE and a.src_path == self.system_target_dir / "deeply" for a in plan.actions))
        self.assertTrue(any(a.action_type == FileActionType.ENSURE_DIR and a.dst_path == self.system_target_dir / "deeply" for a in plan.actions))
        self.assertTrue(any(a.action_type == FileActionType.ENSURE_DIR and a.dst_path == self.system_target_dir / "deeply/nested" for a in plan.actions))
        self.assertEqual(len(plan.restored), 1)

        # Execute uninstallation
        res = execute_package_uninstall(context, plan, hook_flags=HookExecFlags())
        self.assertEqual(res.status, "SUCCESS")
        restored_target = self.system_target_dir / "deeply" / "nested" / "restored.conf"
        self.assertTrue(restored_target.is_file())
        self.assertEqual(restored_target.read_text(encoding="utf-8"), "deeply nested config")

    def test_uninstall_backup_restore_colliding_file_backed_up_to_deleted(self):
        """Verifies uninstallation preserves pre-existing host files colliding with restored files into deleted."""
        pkg = "pkg_collision_restore"
        install_pkg_dir = self.install_dir / pkg
        install_pkg_dir.mkdir(parents=True, exist_ok=True)
        backup_pkg_overwritten = self.backup_dir / pkg / BackupSubfolder.OVERWRITTEN.value
        backup_pkg_overwritten.mkdir(parents=True, exist_ok=True)
        (backup_pkg_overwritten / "settings.json").write_text('{"restored": true}', encoding="utf-8")

        # Pre-existing host regular file that was not part of deployed_files colliding with restore target
        colliding_file = self.system_target_dir / "settings.json"
        colliding_file.write_text('{"colliding_host": true}', encoding="utf-8")

        from drift.config.package_config import PackageConfig
        from drift.core.constants import PackageTier
        context = PackageUninstallContext(
            pkg_name=pkg,
            target_dir=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployed_files=[],
            sudo=False,
            install_pkg_dir=install_pkg_dir,
            backup_pkg_dir=self.backup_dir / pkg,
            drift_root=self.drift_root,
            hooks=PackageConfig.default(pkg, self.workspace_config, tier=PackageTier.INSTALL).hooks,
            detach=False,
        )

        plan = plan_package_uninstall(context, ((), ()))
        expected_backup_dst = self.backup_dir / pkg / BackupSubfolder.DELETED.value / "settings.json"

        # Verify plan: BACKUP_OVERWRITE of colliding file into deleted, then CREATE_COPY of restored file
        backup_action = next((a for a in plan.actions if a.action_type == FileActionType.BACKUP_OVERWRITE and a.src_path == colliding_file), None)
        self.assertIsNotNone(backup_action)
        assert backup_action is not None
        self.assertEqual(backup_action.dst_path, expected_backup_dst)

        restore_action = next((a for a in plan.actions if a.action_type == FileActionType.CREATE_COPY and a.dst_path == colliding_file), None)
        self.assertIsNotNone(restore_action)
        assert restore_action is not None
        self.assertEqual(restore_action.src_path, backup_pkg_overwritten / "settings.json")

        # Execute uninstallation
        res = execute_package_uninstall(context, plan, hook_flags=HookExecFlags())
        self.assertEqual(res.status, "SUCCESS")

        # Verify host target has restored content
        self.assertEqual(colliding_file.read_text(encoding="utf-8"), '{"restored": true}')
        # Verify colliding host content was safely preserved in deleted/
        self.assertTrue(expected_backup_dst.is_file())
        self.assertEqual(expected_backup_dst.read_text(encoding="utf-8"), '{"colliding_host": true}')

    def test_uninstall_dry_run_zero_mutations(self):
        """Verifies dry-run uninstallation performs zero host, registry, or directory mutations and returns structured plan."""
        pkg = "pkg_dry_run_test"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg}"\n', encoding="utf-8"
        )
        deployed_file = self.system_target_dir / "dry_run_target.txt"
        deployed_file.write_text("important deployed file", encoding="utf-8")

        # Setup state
        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "installed")
        registry.sync_deployed_files(
            pkg,
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployable_files=[Path("dry_run_target.txt")],
        )
        save_state_registry(registry)

        # Pre-commit so git repo is clean
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.install_dir, check=True, capture_output=True)

        res = run_primitive_7_uninstall_packages(
            self.workspace_config,
            [pkg],
            options=UninstallOptions(dry_run=True),
        )

        self.assertEqual(res.status, "SUCCESS")
        # 1. Host file must NOT be removed
        self.assertTrue(deployed_file.exists())
        # 2. Package install directory must NOT be deleted
        self.assertTrue(pkg_install_dir.exists())
        # 3. State registry must STILL contain the package
        reloaded_registry = load_state_registry(state_file)
        self.assertIn(pkg, reloaded_registry.packages)
        # 4. Formatted plan text is available
        self.assertTrue(res.dry_run)
        formatted = res.format_text()
        self.assertIn("DRY-RUN", formatted)
        self.assertIn("dry_run_target.txt", formatted)

    def test_uninstall_preserves_sudo_from_state_registry(self):
        """Verifies uninstallation uses recorded sudo privilege from state registry even if package config changed."""
        pkg = "pkg_sudo_test"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_drift_dir = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME
        pkg_install_drift_dir.mkdir(parents=True, exist_ok=True)
        # In .drift/drift_package.toml on disk, sudo is False
        (pkg_install_drift_dir / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg}"\nsudo = false\n', encoding="utf-8"
        )

        # In state registry, sudo was recorded as True during deployment
        state = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployed_files=[Path("file.txt")],
            sudo=True,
        )

        from drift.config.package_config import PackageConfig
        pkg_config = PackageConfig.from_install_dir(pkg_install_dir, self.workspace_config)
        self.assertFalse(pkg_config.package.sudo)

        context = PackageUninstallContext.from_package_state(
            workspace_config=self.workspace_config,
            pkg=pkg,
            pkg_state=state,
            pkg_config=pkg_config,
            detach=False,
        )
        self.assertTrue(context.sudo)
        self.assertTrue(context.file_action_context.sudo)

        from unittest.mock import patch
        from drift.hooks.lifecycle_hooks import HookExecFlags
        from drift.primitives.uninstall_repo import assert_packages_uninstall_ready
        from drift.models import UninstallOptions

        state_registry = load_state_registry(self.install_dir / "state.toml")
        with patch("drift.primitives.uninstall_repo.assert_can_escalate") as mock_sudo:
            assert_packages_uninstall_ready(
                workspace_config=self.workspace_config,
                packages_to_uninstall={pkg: state},
                pkg_config_map={pkg: pkg_config},
                state_registry=state_registry,
                options=UninstallOptions(dry_run=False, no_deps=True, flags=HookExecFlags(no_hooks=True)),
            )
            mock_sudo.assert_called_once_with((pkg,), operation="uninstallation")

    def test_uninstall_detach_copy_package_produces_zero_host_actions(self):
        """Verifies that detaching a COPY package produces zero host mutations and unregisters cleanly."""
        pkg = "pkg_detach_copy"
        pkg_install_dir = self.install_dir / pkg
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / "copied_file.txt").write_text("content", encoding="utf-8")
        (self.system_target_dir / "copied_file.txt").write_text("content", encoding="utf-8")

        state = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployed_files=[Path("copied_file.txt")],
            sudo=False,
        )

        state_registry = load_state_registry(self.install_dir / "state.toml")
        state_registry.packages[pkg] = state
        save_state_registry(state_registry)

        # 1. Plan inspection: must have actions == []
        from drift.config.package_config import PackageConfig
        from drift.core.constants import PackageTier
        context = PackageUninstallContext(
            pkg_name=pkg,
            target_dir=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployed_files=[Path("copied_file.txt")],
            sudo=False,
            install_pkg_dir=pkg_install_dir,
            backup_pkg_dir=self.backup_dir / pkg,
            drift_root=self.drift_root,
            hooks=PackageConfig.default(pkg, self.workspace_config, tier=PackageTier.INSTALL).hooks,
            detach=True,
        )
        plan = plan_package_uninstall(context, ((), ()))
        self.assertEqual(plan.actions, [])

        # 2. Execution via Primitive 7: host file intact, package removed from state.toml
        self.workspace_config.packages_enable[pkg] = False
        res = run_primitive_7_uninstall_packages(
            self.workspace_config,
            package_names=[pkg],
            options=UninstallOptions(detach=True, force=True),
        )
        self.assertEqual(res.status, "SUCCESS")
        self.assertTrue((self.system_target_dir / "copied_file.txt").is_file())
        self.assertEqual((self.system_target_dir / "copied_file.txt").read_text(encoding="utf-8"), "content")

        reloaded_registry = load_state_registry(self.install_dir / "state.toml")
        self.assertNotIn(pkg, reloaded_registry.packages)

    def test_uninstall_shared_host_path_reference_counting(self):
        """Verifies that shared host paths are only removed when reference count reaches zero."""
        pkg_a = "pkg_share_a"
        pkg_b = "pkg_share_b"

        pkg_a_install = self.install_dir / pkg_a
        pkg_b_install = self.install_dir / pkg_b
        pkg_a_install.mkdir(parents=True, exist_ok=True)
        pkg_b_install.mkdir(parents=True, exist_ok=True)

        shared_file = Path("shared_dir/shared_item.txt")
        (self.system_target_dir / "shared_dir").mkdir(parents=True, exist_ok=True)
        (self.system_target_dir / shared_file).write_text("shared", encoding="utf-8")

        state_registry = load_state_registry(self.install_dir / "state.toml")
        state_registry.packages[pkg_a] = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployed_files=[shared_file, Path("a_only.txt")],
            sudo=False,
        )
        state_registry.packages[pkg_b] = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployed_files=[shared_file, Path("b_only.txt")],
            sudo=False,
        )
        save_state_registry(state_registry)

        (self.system_target_dir / "a_only.txt").write_text("a", encoding="utf-8")
        (self.system_target_dir / "b_only.txt").write_text("b", encoding="utf-8")

        # Prepare uninstall for both packages
        self.workspace_config.packages_enable[pkg_a] = False
        self.workspace_config.packages_enable[pkg_b] = False

        prep_plan = prepare_uninstall_packages(
            self.workspace_config,
            package_names=[pkg_a, pkg_b],
            options=UninstallOptions(force=True),
        )

        plan_first = prep_plan.package_plans[prep_plan.ordered_packages[0]]
        plan_second = prep_plan.package_plans[prep_plan.ordered_packages[1]]

        # The first package uninstalled decrements ref-count 2 -> 1, so shared_file is NOT in plan_first.actions
        first_removals = [a.dst_path for a in plan_first.removed]
        self.assertNotIn(self.system_target_dir / shared_file, first_removals)

        # The second package uninstalled decrements ref-count 1 -> 0, so shared_file IS in plan_second.actions
        second_removals = [a.dst_path for a in plan_second.removed]
        self.assertIn(self.system_target_dir / shared_file, second_removals)

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks not supported or permitted on this platform")
    def test_plan_symlink_conversions_skips_directory_items(self):
        """Verifies plan_symlink_conversions ignores directories and only converts symlinked files."""
        from drift.core.folder_delivery import plan_symlink_conversions

        pkg = "pkg_dir_symlink"
        install_pkg_dir = self.install_dir / pkg
        install_pkg_dir.mkdir(parents=True, exist_ok=True)
        
        # Create a directory in install_pkg_dir
        (install_pkg_dir / "my_dir").mkdir()
        # Create a regular file in install_pkg_dir
        (install_pkg_dir / "my_file.txt").write_text("content", encoding="utf-8")

        # In target_dir, create symlink for file and symlink/directory for my_dir
        target_file = self.system_target_dir / "my_file.txt"
        target_file.symlink_to(install_pkg_dir / "my_file.txt")
        target_dir = self.system_target_dir / "my_dir"
        target_dir.symlink_to(install_pkg_dir / "my_dir")

        actions = plan_symlink_conversions(
            deployed_files=[Path("my_dir"), Path("my_file.txt")],
            target_dir=self.system_target_dir,
            install_pkg_dir=install_pkg_dir,
        )

        # my_dir must be skipped, only my_file.txt should be converted
        converted_targets = [a.dst_path for a in actions if a.action_type == FileActionType.CREATE_COPY]
        self.assertEqual(converted_targets, [target_file])

    def test_uninstall_adhoc_allows_enabled_package_while_preserving_dependency_guard(self):
        """Verifies UninstallOptions(adhoc=True) allows uninstalling an enabled package without disabling it,
        while still enforcing reverse-dependency checks (which are only bypassed by --no-deps or --force).
        """
        from drift.core.exceptions import ConfigError

        for pkg, deps in [("pkg_base", []), ("pkg_app", ["pkg_base"])]:
            self.workspace_config.packages_enable[pkg] = True
            pkg_install_dir = self.install_dir / pkg
            pkg_install_dir.mkdir(parents=True, exist_ok=True)
            (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            deps_str = ", ".join(f'"{d}"' for d in deps)
            (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
            [package]
            name = "{pkg}"
            install_method = "copy"
            target_directory = "{self.system_target_dir.as_posix()}"
            dependencies = [{deps_str}]
            """, encoding="utf-8")
            (self.system_target_dir / f"{pkg}.txt").write_text(f"deployed {pkg}", encoding="utf-8")

        state_file = self.install_dir / "state.toml"
        registry = load_state_registry(state_file)
        for pkg in ("pkg_base", "pkg_app"):
            registry.set_package_state(pkg, "installed")
            registry.sync_deployed_files(
                pkg,
                target_directory=self.system_target_dir,
                install_method=InstallMethod.COPY,
                deployable_files=[Path(f"{pkg}.txt")],
            )
        save_state_registry(registry)
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Install base and app"], cwd=self.install_dir, check=True, capture_output=True)

        # 1. Default uninstall of enabled pkg_app -> blocked by PackageEnabledError (SafeguardError)
        from drift.core.exceptions import MissingDependencyError, PackageEnabledError, SafeguardError

        with self.assertRaises(PackageEnabledError) as cm_active:
            run_primitive_7_uninstall_packages(self.workspace_config, ["pkg_app"])
        self.assertIsInstance(cm_active.exception, SafeguardError)
        self.assertEqual(cm_active.exception.packages, ["pkg_app"])
        self.assertIn("Safeguard abort", str(cm_active.exception))
        self.assertIn("--adhoc", str(cm_active.exception))

        # 2. Uninstall of enabled pkg_base with adhoc=True -> passes active-package check,
        #    but STILL blocked by MissingDependencyError (SafeguardError & ConfigError) because pkg_app depends on pkg_base!
        with self.assertRaises(MissingDependencyError) as cm_dep:
            run_primitive_7_uninstall_packages(
                self.workspace_config,
                ["pkg_base"],
                options=UninstallOptions(adhoc=True),
            )
        self.assertIsInstance(cm_dep.exception, SafeguardError)
        self.assertIsInstance(cm_dep.exception, ConfigError)
        self.assertEqual(cm_dep.exception.packages, ["pkg_app"])
        self.assertEqual(cm_dep.exception.missing_dependencies, {"pkg_app": ["pkg_base"]})
        self.assertIn("pkg_app", str(cm_dep.exception))

        # 3. Uninstall of enabled pkg_app (no dependents) with adhoc=True -> succeeds!
        res_app = run_primitive_7_uninstall_packages(
            self.workspace_config,
            ["pkg_app"],
            options=UninstallOptions(adhoc=True),
        )
        self.assertEqual(res_app.status, "SUCCESS")
        self.assertFalse((self.system_target_dir / "pkg_app.txt").exists())
        self.assertNotIn("pkg_app", load_state_registry(state_file).packages)

        # 4. Re-register pkg_app as installed, then uninstall pkg_base with force=True ->
        #    bypasses BOTH active-package safeguard AND reverse-dependency check!
        reg2 = load_state_registry(state_file)
        reg2.set_package_state("pkg_app", "installed")
        save_state_registry(reg2)
        (self.install_dir / "pkg_app" / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (self.install_dir / "pkg_app" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "pkg_app"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        dependencies = ["pkg_base"]
        """, encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Re-add pkg_app"], cwd=self.install_dir, check=True, capture_output=True)

        res_force = run_primitive_7_uninstall_packages(
            self.workspace_config,
            ["pkg_base"],
            options=UninstallOptions(force=True),
        )
        self.assertEqual(res_force.status, "SUCCESS")
        self.assertNotIn("pkg_base", load_state_registry(state_file).packages)

    def test_uninstall_dry_run_checks_hooks_no_hooks_bypasses_and_post_uninstall_rejects_own_payload(self):
        """Verifies Q8b: dry-run checks uninstall hooks, --no-hooks bypasses missing hooks, and post_uninstall rejects self-deleted payload scripts."""
        from drift.core.exceptions import HookMissingError

        # 1. Missing uninstall hook is caught even during dry_run=True, and bypassed when no_hooks=True
        pkg_miss = "pkg_dry_miss_hook"
        self.workspace_config.packages_enable[pkg_miss] = False
        pkg_miss_dir = self.install_dir / pkg_miss
        (pkg_miss_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        missing_ext_hook = self.system_target_dir / "nonexistent" / "uninstall_hook.sh"
        (pkg_miss_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_miss}"\ntarget_directory = "{self.system_target_dir.as_posix()}"\n'
            f'[hooks]\npre_uninstall = "{missing_ext_hook.as_posix()}"\n',
            encoding="utf-8",
        )
        host_miss_file = self.system_target_dir / "miss.txt"
        host_miss_file.write_text("deployed", encoding="utf-8")

        state_file = self.install_dir / "state.toml"
        reg = load_state_registry(state_file)
        reg.packages[pkg_miss] = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployed_files=[Path("miss.txt")],
        )
        save_state_registry(reg)
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Add pkg_dry_miss_hook"], cwd=self.install_dir, check=True, capture_output=True)

        with self.assertRaises(HookMissingError):
            prepare_uninstall_packages(self.workspace_config, [pkg_miss], options=UninstallOptions(dry_run=True))

        # Bypassed with no_hooks=True -> uninstalls cleanly
        res_no_hooks = run_primitive_7_uninstall_packages(
            self.workspace_config,
            [pkg_miss],
            options=UninstallOptions(flags=HookExecFlags(no_hooks=True)),
        )
        self.assertEqual(res_no_hooks.status, "SUCCESS")
        self.assertFalse(host_miss_file.exists())

        # 2. post_uninstall referencing a script inside the package's own payload is rejected even when present on target_dir!
        pkg_self_del = "pkg_self_deleted_post_uninst"
        self.workspace_config.packages_enable[pkg_self_del] = False
        pkg_self_dir = self.install_dir / pkg_self_del
        (pkg_self_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_self_dir / "bin").mkdir(parents=True, exist_ok=True)
        (pkg_self_dir / "bin" / "self_del.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        host_self_script = self.system_target_dir / "bin" / "self_del.sh"
        host_self_script.parent.mkdir(parents=True, exist_ok=True)
        host_self_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (pkg_self_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_self_del}"\ntarget_directory = "{self.system_target_dir.as_posix()}"\n'
            f'[hooks]\npost_uninstall = "{host_self_script.as_posix()}"\n',
            encoding="utf-8",
        )
        reg2 = load_state_registry(state_file)
        reg2.packages[pkg_self_del] = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=InstallMethod.COPY,
            deployed_files=[Path("bin/self_del.sh")],
        )
        save_state_registry(reg2)

        with self.assertRaises(HookMissingError) as cm_self:
            prepare_uninstall_packages(self.workspace_config, [pkg_self_del])
        self.assertIn("deleted before 'post_uninstall' runs", str(cm_self.exception))

    def test_uninstall_context_install_method_fallback_windows_and_live_config(self) -> None:
        """Verifies PackageUninstallContext falls back cleanly when state.toml omits install_method, including Windows demotion."""
        from unittest.mock import patch
        from drift.config.package_config import PackageConfig
        from drift.config.workspace_config import SettingsConfig, WorkspaceConfig, WorkspaceSectionConfig
        from drift.core.constants import PackageTier

        ws_win_no_sym = WorkspaceConfig(
            drift_root=self.drift_root,
            workspace=WorkspaceSectionConfig(default_install_method=InstallMethod.SYMLINK),
            settings=SettingsConfig(enable_symlink_on_windows=False),
        )
        ws_win_sym = WorkspaceConfig(
            drift_root=self.drift_root,
            workspace=WorkspaceSectionConfig(default_install_method=InstallMethod.SYMLINK),
            settings=SettingsConfig(enable_symlink_on_windows=True),
        )
        omitted_state = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=None,
        )

        # 1. Missing install dir + omitted install_method -> falls back to workspace_config.get_default_install_method(check_symlink=False)
        with patch("sys.platform", "win32"):
            ghost_cfg = PackageConfig.default("ghost_win", ws_win_no_sym, tier=PackageTier.INSTALL)
            ctx_ghost_demoted = PackageUninstallContext.from_package_state(
                workspace_config=ws_win_no_sym,
                pkg="ghost_win",
                pkg_state=omitted_state,
                pkg_config=ghost_cfg,
            )
            self.assertEqual(ctx_ghost_demoted.install_method, InstallMethod.COPY)

            # With enable_symlink_on_windows=True, check_symlink=False does not fail without privileges
            ghost_cfg_sym = PackageConfig.default("ghost_win_sym", ws_win_sym, tier=PackageTier.INSTALL)
            with patch("drift.config.workspace_config.check_can_symlink", return_value=False):
                ctx_ghost_sym = PackageUninstallContext.from_package_state(
                    workspace_config=ws_win_sym,
                    pkg="ghost_win_sym",
                    pkg_state=omitted_state,
                    pkg_config=ghost_cfg_sym,
                )
            self.assertEqual(ctx_ghost_sym.install_method, InstallMethod.SYMLINK)

        # 2. Live install dir + omitted install_method -> falls back to pkg_config.get_install_method(check_symlink=False)
        live_pkg = "live_copy_pkg"
        (self.install_dir / live_pkg).mkdir(parents=True, exist_ok=True)
        live_cfg = PackageConfig.from_dict(
            {"package": {"name": live_pkg, "install_method": "copy"}},
            package_name=live_pkg,
            workspace_config=ws_win_sym,
            tier=PackageTier.INSTALL,
        )
        with patch("sys.platform", "linux"):
            ctx_live = PackageUninstallContext.from_package_state(
                workspace_config=ws_win_sym,
                pkg=live_pkg,
                pkg_state=omitted_state,
                pkg_config=live_cfg,
            )
        self.assertEqual(ctx_live.install_method, InstallMethod.COPY)

        # 3. Recorded state.toml install_method always takes precedence over config fallback
        recorded_state = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=InstallMethod.SYMLINK,
        )
        with patch("sys.platform", "win32"):
            ctx_recorded = PackageUninstallContext.from_package_state(
                workspace_config=ws_win_no_sym,
                pkg=live_pkg,
                pkg_state=recorded_state,
                pkg_config=live_cfg,
            )
        self.assertEqual(ctx_recorded.install_method, InstallMethod.SYMLINK)

    def test_uninstall_and_detach_batch_headers_singular_and_plural(self) -> None:
        """Verifies uninstall_repo logs counted batch headers with proper singular/plural for uninstall and detach (dry-run & live)."""
        from io import StringIO
        from unittest.mock import patch
        from drift.core.constants import set_test_mode

        state_file = self.install_dir / "state.toml"
        reg = load_state_registry(state_file)
        for pkg in ("u_pkg_a", "u_pkg_b"):
            self.workspace_config.packages_enable[pkg] = False
            pdir = self.install_dir / pkg
            (pdir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
            (pdir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
                f'[package]\nname = "{pkg}"\ntarget_directory = "{self.system_target_dir.as_posix()}"\n',
                encoding="utf-8",
            )
            (self.system_target_dir / f"{pkg}.txt").write_text("x", encoding="utf-8")
            reg.packages[pkg] = PackageState(
                state="installed",
                target_directory=self.system_target_dir,
                install_method=InstallMethod.COPY,
                deployed_files=[Path(f"{pkg}.txt")],
            )
        save_state_registry(reg)
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Add u_pkg_a and u_pkg_b"], cwd=self.install_dir, check=True, capture_output=True)

        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                # 1. Dry-run uninstall (1 package) & dry-run detach (2 packages)
                with self.assertLogs("drift", level="INFO") as cm_dry_u:
                    run_primitive_7_uninstall_packages(
                        self.workspace_config, ["u_pkg_a"], options=UninstallOptions(dry_run=True)
                    )
                self.assertTrue(
                    any("🔍 [DRY-RUN] Simulating uninstallation for 1 package: u_pkg_a" in m for m in cm_dry_u.output)
                )

                with self.assertLogs("drift", level="INFO") as cm_dry_d:
                    run_primitive_7_uninstall_packages(
                        self.workspace_config,
                        ["u_pkg_a", "u_pkg_b"],
                        options=UninstallOptions(dry_run=True, detach=True),
                    )
                detach_lines = [m for m in cm_dry_d.output if "🔍 [DRY-RUN] Simulating detachment for 2 packages:" in m]
                self.assertEqual(len(detach_lines), 1)
                self.assertIn("u_pkg_a", detach_lines[0])
                self.assertIn("u_pkg_b", detach_lines[0])

                # 2. Live uninstall of 1 package
                with self.assertLogs("drift", level="INFO") as cm_live:
                    run_primitive_7_uninstall_packages(self.workspace_config, ["u_pkg_a"])
                self.assertTrue(any("🗑️  Uninstalling 1 package: u_pkg_a" in m for m in cm_live.output))
        finally:
            set_test_mode(True, enable_logging=False)

    def _setup_installed_pkg_for_drift_test(
        self,
        pkg: str,
        files: dict,
        install_method: InstallMethod = InstallMethod.COPY,
        enabled: bool = False,
    ) -> Path:
        self.workspace_config.packages_enable[pkg] = enabled
        pkg_dir = self.install_dir / pkg
        (pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg}"\ntarget_directory = "{self.system_target_dir.as_posix()}"\n'
            f'install_method = "{install_method.value}"\n',
            encoding="utf-8",
        )
        deployed: list = []
        for rel, content in files.items():
            src = pkg_dir / rel
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_text(content, encoding="utf-8")
            dst = self.system_target_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if install_method == InstallMethod.SYMLINK:
                dst.symlink_to(src)
            else:
                dst.write_text(content, encoding="utf-8")
            deployed.append(Path(rel))
        state_file = self.install_dir / "state.toml"
        reg = load_state_registry(state_file)
        reg.packages[pkg] = PackageState(
            state="installed",
            target_directory=self.system_target_dir,
            install_method=install_method,
            deployed_files=deployed,
        )
        save_state_registry(reg)
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", f"Add {pkg}"], cwd=self.install_dir, check=True, capture_output=True)
        return pkg_dir

    def test_uninstall_modified_copy_file_aborts_force_backs_up_keep_preserves(self) -> None:
        """Verifies default uninstall aborts on modified host copy files, --force backs up to backup/<pkg>/deleted/, and --keep-modified preserves them."""
        from io import StringIO
        from unittest.mock import patch
        from drift.core.constants import set_test_mode
        from drift.core.exceptions import DriftDetectedError

        pkg = "pkg_mod_copy"
        self._setup_installed_pkg_for_drift_test(pkg, {"clean.txt": "clean\n", "edited.txt": "orig\n"})
        host_clean = self.system_target_dir / "clean.txt"
        host_edited = self.system_target_dir / "edited.txt"
        host_edited.write_text("user local edit\n", encoding="utf-8")

        # 1. Default uninstall aborts BEFORE mutating host or state.toml
        with self.assertRaises(DriftDetectedError) as cm:
            run_primitive_7_uninstall_packages(self.workspace_config, [pkg])
        msg = str(cm.exception)
        self.assertIn("edited.txt", msg)
        self.assertIn("--keep-modified", msg)
        self.assertIn("--remove-modified", msg)
        self.assertIn("--force", msg)
        self.assertTrue(host_clean.exists())
        self.assertTrue(host_edited.exists())
        self.assertIn(pkg, load_state_registry(self.install_dir / "state.toml").packages)

        # 1b. Mutual exclusivity guard between keep_modified and remove_modified
        with self.assertRaises(ConfigError):
            run_primitive_7_uninstall_packages(
                self.workspace_config, [pkg], options=UninstallOptions(keep_modified=True, remove_modified=True)
            )

        # 2. --keep-modified removes clean.txt, keeps edited.txt on host with warning
        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                with self.assertLogs("drift", level="WARNING") as cm_keep:
                    res_keep = run_primitive_7_uninstall_packages(
                        self.workspace_config, [pkg], options=UninstallOptions(keep_modified=True)
                    )
        finally:
            set_test_mode(True, enable_logging=False)
        self.assertEqual(res_keep.status, "SUCCESS")
        self.assertFalse(host_clean.exists())
        self.assertTrue(host_edited.exists())
        self.assertEqual(host_edited.read_text(encoding="utf-8"), "user local edit\n")
        self.assertTrue(any("Kept 1 modified/foreign file" in m for m in cm_keep.output))
        self.assertNotIn(pkg, load_state_registry(self.install_dir / "state.toml").packages)

        # 3. --remove-modified backs up modified file to backup/<pkg>/deleted/ without needing --force
        pkg_rm = "pkg_mod_copy_rm"
        self._setup_installed_pkg_for_drift_test(pkg_rm, {"clean.txt": "clean\n", "edited.txt": "orig\n"})
        (self.system_target_dir / "edited.txt").write_text("user rm backup\n", encoding="utf-8")
        res_rm = run_primitive_7_uninstall_packages(
            self.workspace_config, [pkg_rm], options=UninstallOptions(remove_modified=True)
        )
        self.assertEqual(res_rm.status, "SUCCESS")
        self.assertFalse((self.system_target_dir / "clean.txt").exists())
        self.assertFalse((self.system_target_dir / "edited.txt").exists())
        rm_backup = self.backup_dir / pkg_rm / "deleted" / "edited.txt"
        self.assertTrue(rm_backup.is_file())
        self.assertEqual(rm_backup.read_text(encoding="utf-8"), "user rm backup\n")

        # 4. --force composes --adhoc + --no-deps + --remove-modified
        pkg_force = "pkg_mod_copy_force"
        self._setup_installed_pkg_for_drift_test(pkg_force, {"clean.txt": "clean\n", "edited.txt": "orig\n"})
        (self.system_target_dir / "edited.txt").write_text("user force backup\n", encoding="utf-8")
        res_force = run_primitive_7_uninstall_packages(
            self.workspace_config, [pkg_force], options=UninstallOptions(force=True)
        )
        self.assertEqual(res_force.status, "SUCCESS")
        self.assertFalse((self.system_target_dir / "clean.txt").exists())
        self.assertFalse((self.system_target_dir / "edited.txt").exists())
        backup_file = self.backup_dir / pkg_force / "deleted" / "edited.txt"
        self.assertTrue(backup_file.is_file())
        self.assertEqual(backup_file.read_text(encoding="utf-8"), "user force backup\n")
        self.assertIn("edited.txt", res_force.packages[0].removed_files)

    @unittest.skipUnless(check_can_symlink(), "Symlinks require elevated privileges on Windows")
    def test_uninstall_and_detach_foreign_symlink_protection(self) -> None:
        """Verifies foreign symlinks abort uninstall/detach by default, are preserved with --keep-modified, and backed up with --force."""
        from drift.core.exceptions import DriftDetectedError

        foreign_target = self.system_target_dir / "foreign_real.txt"
        foreign_target.write_text("foreign content\n", encoding="utf-8")

        pkg = "pkg_foreign_sym"
        self._setup_installed_pkg_for_drift_test(
            pkg, {"good.txt": "good\n", "hijacked.txt": "orig\n"}, install_method=InstallMethod.SYMLINK
        )
        host_hijacked = self.system_target_dir / "hijacked.txt"
        host_hijacked.unlink()
        host_hijacked.symlink_to(foreign_target)

        # 1. Standard uninstall aborts
        with self.assertRaises(DriftDetectedError) as cm_u:
            run_primitive_7_uninstall_packages(self.workspace_config, [pkg])
        self.assertIn("symlink points elsewhere", str(cm_u.exception))
        self.assertTrue(host_hijacked.is_symlink())

        # 2. Detach also aborts and suggests --detach in remediation commands
        with self.assertRaises(DriftDetectedError) as cm_d:
            run_primitive_7_uninstall_packages(self.workspace_config, [pkg], options=UninstallOptions(detach=True))
        self.assertIn("symlink points elsewhere", str(cm_d.exception))
        self.assertIn("--detach --keep-modified", str(cm_d.exception))
        self.assertIn("--detach --remove-modified", str(cm_d.exception))

        # 3. Detach with --keep-modified converts good.txt to copy and leaves hijacked.txt symlink untouched
        res_detach_keep = run_primitive_7_uninstall_packages(
            self.workspace_config, [pkg], options=UninstallOptions(detach=True, keep_modified=True)
        )
        self.assertEqual(res_detach_keep.status, "SUCCESS")
        self.assertTrue((self.system_target_dir / "good.txt").is_file())
        self.assertFalse((self.system_target_dir / "good.txt").is_symlink())
        self.assertTrue(host_hijacked.is_symlink())
        self.assertEqual(host_hijacked.resolve(), foreign_target.resolve())

    def test_uninstall_cli_keep_modified_flag_both_backends(self) -> None:
        """Verifies --keep-modified works on both Typer and Argparse CLI backends."""
        from io import StringIO
        from unittest.mock import patch
        from drift.cli import main
        from drift.cli.argparse_backend import run_argparse_cli
        from drift.core.constants import ExitCode
        from drift.primitives.workspace_init import init_drift_workspace

        init_drift_workspace(self.drift_root, force=True)
        for sub in ("render", "install"):
            subprocess.run(["git", "config", "user.name", "Test"], cwd=self.drift_root / sub, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.drift_root / sub, check=True, capture_output=True)

        for idx, runner in enumerate((main, run_argparse_cli)):
            pkg = f"pkg_cli_keep_{idx}"
            self._setup_installed_pkg_for_drift_test(pkg, {"cfg.txt": "orig\n"})
            host_cfg = self.system_target_dir / "cfg.txt"
            host_cfg.write_text(f"edited_{idx}\n", encoding="utf-8")

            # Without flag: exits with DRIFT_DETECTED (3)
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                with self.assertRaises(SystemExit) as cm_fail:
                    runner(["-C", self.drift_root.as_posix(), "uninstall", pkg])
                self.assertEqual(cm_fail.exception.code, ExitCode.DRIFT_DETECTED)
            self.assertTrue(host_cfg.exists())

            # With --keep-modified: succeeds and preserves edited file
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                runner(["-C", self.drift_root.as_posix(), "uninstall", pkg, "--keep-modified"])
            self.assertTrue(host_cfg.exists())
            self.assertEqual(host_cfg.read_text(encoding="utf-8"), f"edited_{idx}\n")

    def test_inspect_host_file_drift_enum_variants_and_exception_safety(self) -> None:
        """Verifies inspect_host_file_drift returns typed HostFileDriftKind variants and treats unreadable comparisons as CONTENT_MODIFIED."""
        from unittest.mock import patch
        from drift.core.folder_delivery import HostFileDriftKind, inspect_host_file_drift

        install_pkg = self.install_dir / "pkg_enum_drift"
        install_pkg.mkdir(parents=True, exist_ok=True)
        (install_pkg / "a.txt").write_text("base\n", encoding="utf-8")
        (self.system_target_dir / "a.txt").write_text("base\n", encoding="utf-8")

        # Clean copy -> None
        self.assertIsNone(
            inspect_host_file_drift(Path("a.txt"), self.system_target_dir, install_pkg, InstallMethod.COPY)
        )
        # Modified copy -> CONTENT_MODIFIED
        (self.system_target_dir / "a.txt").write_text("changed\n", encoding="utf-8")
        self.assertEqual(
            inspect_host_file_drift(Path("a.txt"), self.system_target_dir, install_pkg, InstallMethod.COPY),
            HostFileDriftKind.CONTENT_MODIFIED,
        )
        # Exception during contents_differ -> treated safely as CONTENT_MODIFIED
        with patch("drift.core.folder_delivery.contents_differ", side_effect=OSError("unreadable")):
            self.assertEqual(
                inspect_host_file_drift(Path("a.txt"), self.system_target_dir, install_pkg, InstallMethod.COPY),
                HostFileDriftKind.CONTENT_MODIFIED,
            )
        # Symlink mode with regular file on host -> SYMLINK_REPLACED_BY_FILE
        self.assertEqual(
            inspect_host_file_drift(Path("a.txt"), self.system_target_dir, install_pkg, InstallMethod.SYMLINK),
            HostFileDriftKind.SYMLINK_REPLACED_BY_FILE,
        )
        # Replaced by concrete directory -> REPLACED_BY_DIRECTORY
        (install_pkg / "d.txt").write_text("file\n", encoding="utf-8")
        (self.system_target_dir / "d.txt").mkdir(parents=True, exist_ok=True)
        self.assertEqual(
            inspect_host_file_drift(Path("d.txt"), self.system_target_dir, install_pkg, InstallMethod.COPY),
            HostFileDriftKind.REPLACED_BY_DIRECTORY,
        )
        # Copy mode with symlink on host -> FILE_REPLACED_BY_SYMLINK; symlink mode pointing elsewhere -> SYMLINK_POINTS_ELSEWHERE
        if check_can_symlink():
            (install_pkg / "s.txt").write_text("orig\n", encoding="utf-8")
            (install_pkg / "other.txt").write_text("other\n", encoding="utf-8")
            host_s = self.system_target_dir / "s.txt"
            host_s.symlink_to(install_pkg / "other.txt")
            self.assertEqual(
                inspect_host_file_drift(Path("s.txt"), self.system_target_dir, install_pkg, InstallMethod.COPY),
                HostFileDriftKind.FILE_REPLACED_BY_SYMLINK,
            )
            self.assertEqual(
                inspect_host_file_drift(Path("s.txt"), self.system_target_dir, install_pkg, InstallMethod.SYMLINK),
                HostFileDriftKind.SYMLINK_POINTS_ELSEWHERE,
            )
            host_s.unlink()
            host_s.symlink_to(os.path.relpath(install_pkg / "s.txt", self.system_target_dir))
            self.assertIsNone(
                inspect_host_file_drift(Path("s.txt"), self.system_target_dir, install_pkg, InstallMethod.SYMLINK)
            )
        # Every enum member has a non-empty description
        for kind in HostFileDriftKind:
            self.assertTrue(bool(kind.description))

    def test_audit_regressions_detach_refcount_keep_overwritten_empty_dir_and_format(self) -> None:
        """Regression tests for logic-reuse-audit findings #1, #2, #3, #4, #5, #6, and #12."""
        from io import StringIO
        from unittest.mock import patch
        from drift.cli import main
        from drift.cli.argparse_backend import run_argparse_cli
        from drift.core.constants import ExitCode
        from drift.core.folder_delivery import HostFileDriftKind, inspect_host_file_drift
        from drift.primitives.workspace_init import init_drift_workspace

        # Bug #2: --keep-modified must NOT overwrite a kept modified file with backup/<pkg>/overwritten/
        pkg_keep_bk = "pkg_keep_overwritten"
        self._setup_installed_pkg_for_drift_test(pkg_keep_bk, {"conf.txt": "installed_v1\n"})
        host_conf = self.system_target_dir / "conf.txt"
        host_conf.write_text("user_local_edit\n", encoding="utf-8")
        bk_over = self.backup_dir / pkg_keep_bk / "overwritten" / "conf.txt"
        bk_over.parent.mkdir(parents=True, exist_ok=True)
        bk_over.write_text("pre_install_backup\n", encoding="utf-8")

        dry_keep = run_primitive_7_uninstall_packages(
            self.workspace_config, [pkg_keep_bk], options=UninstallOptions(keep_modified=True, dry_run=True)
        )
        dry_text = dry_keep.format_text()
        self.assertNotIn("None - directory missing", dry_text)
        self.assertIn("1 kept (modified)", dry_text)

        run_primitive_7_uninstall_packages(
            self.workspace_config, [pkg_keep_bk], options=UninstallOptions(keep_modified=True)
        )
        self.assertEqual(host_conf.read_text(encoding="utf-8"), "user_local_edit\n")
        self.assertTrue(bk_over.is_file())

        # Bug #4: REPLACED_BY_DIRECTORY containing an empty subdir succeeds cleanly under detach --remove-modified
        pkg_dir_swap = "pkg_dir_with_empty_sub"
        self._setup_installed_pkg_for_drift_test(
            pkg_dir_swap, {"entry": "file_data\n"}, install_method=InstallMethod.SYMLINK if check_can_symlink() else InstallMethod.COPY
        )
        host_entry = self.system_target_dir / "entry"
        if host_entry.is_symlink() or host_entry.is_file():
            host_entry.unlink()
        (host_entry / "empty_sub").mkdir(parents=True, exist_ok=True)
        if check_can_symlink():
            res_swap = run_primitive_7_uninstall_packages(
                self.workspace_config, [pkg_dir_swap], options=UninstallOptions(detach=True, remove_modified=True)
            )
            self.assertEqual(res_swap.status, "SUCCESS")
            self.assertTrue(host_entry.is_file())
            self.assertEqual(host_entry.read_text(encoding="utf-8"), "file_data\n")
            swap_plan_text = res_swap.packages[0].plan.format_text()
            self.assertNotIn("1 to remove, 1 to backup", swap_plan_text)
            self.assertIn("1 to backup", swap_plan_text)

        # Bug #1 & #3 & #6 (symlink tests)
        if check_can_symlink():
            # Bug #1: mixed COPY + SYMLINK detach batch sharing shared.txt must preserve COPY's host file untouched
            shared_host = self.system_target_dir / "shared.txt"
            shared_host.write_text("copy_owned\n", encoding="utf-8")
            pkg_copy = "pkg_mix_copy"
            pkg_sym = "pkg_mix_sym"
            for name, method in ((pkg_copy, InstallMethod.COPY), (pkg_sym, InstallMethod.SYMLINK)):
                self.workspace_config.packages_enable[name] = False
                pdir = self.install_dir / name
                (pdir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
                (pdir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
                    f'[package]\nname = "{name}"\ntarget_directory = "{self.system_target_dir.as_posix()}"\n'
                    f'install_method = "{method.value}"\n',
                    encoding="utf-8",
                )
                (pdir / "shared.txt").write_text(f"{name}_data\n", encoding="utf-8")
            reg = load_state_registry(self.install_dir / "state.toml")
            reg.packages[pkg_copy] = PackageState(
                state="installed", target_directory=self.system_target_dir,
                install_method=InstallMethod.COPY, deployed_files=[Path("shared.txt")],
            )
            reg.packages[pkg_sym] = PackageState(
                state="installed", target_directory=self.system_target_dir,
                install_method=InstallMethod.SYMLINK, deployed_files=[Path("shared.txt")],
            )
            save_state_registry(reg)
            subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "Add mixed detach batch"], cwd=self.install_dir, check=True, capture_output=True)

            res_mix = run_primitive_7_uninstall_packages(
                self.workspace_config, [pkg_copy, pkg_sym], options=UninstallOptions(detach=True)
            )
            self.assertEqual(res_mix.status, "SUCCESS")
            self.assertEqual(shared_host.read_text(encoding="utf-8"), "copy_owned\n")

            # Bug #3: symlink-to-symlink baselines (broken diff targets & dir symlink)
            inst_s = self.install_dir / "pkg_sym_base"
            inst_s.mkdir(parents=True, exist_ok=True)
            (inst_s / "broken").symlink_to(self.system_target_dir / "missing_a")
            (self.system_target_dir / "broken").symlink_to(self.system_target_dir / "missing_b")
            self.assertEqual(
                inspect_host_file_drift(Path("broken"), self.system_target_dir, inst_s, InstallMethod.SYMLINK),
                HostFileDriftKind.SYMLINK_POINTS_ELSEWHERE,
            )
            real_dir = self.system_target_dir / "real_target_dir"
            real_dir.mkdir(parents=True, exist_ok=True)
            (inst_s / "dlink").symlink_to(real_dir)
            (self.system_target_dir / "dlink").symlink_to(real_dir)
            self.assertIsNone(
                inspect_host_file_drift(Path("dlink"), self.system_target_dir, inst_s, InstallMethod.SYMLINK)
            )

            # Bug #6: valid foreign symlink backed up via --remove-modified is preserved as a symlink (not dereferenced)
            ext_real = self.system_target_dir / "ext_real.txt"
            ext_real.write_text("ext\n", encoding="utf-8")
            pkg_bk_sym = "pkg_bk_foreign_sym"
            self._setup_installed_pkg_for_drift_test(pkg_bk_sym, {"lnk.txt": "orig\n"}, install_method=InstallMethod.SYMLINK)
            host_lnk = self.system_target_dir / "lnk.txt"
            host_lnk.unlink()
            host_lnk.symlink_to(ext_real)
            run_primitive_7_uninstall_packages(
                self.workspace_config, [pkg_bk_sym], options=UninstallOptions(remove_modified=True)
            )
            bk_lnk = self.backup_dir / pkg_bk_sym / "deleted" / "lnk.txt"
            self.assertTrue(bk_lnk.is_symlink())
            self.assertEqual(bk_lnk.resolve(), ext_real.resolve())

        # Low #12: dual-backend CLI --remove-modified and mutual exclusion --keep-modified --remove-modified
        init_drift_workspace(self.drift_root, force=True)
        for sub in ("render", "install"):
            subprocess.run(["git", "config", "user.name", "Test"], cwd=self.drift_root / sub, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.drift_root / sub, check=True, capture_output=True)

        for idx, runner in enumerate((main, run_argparse_cli)):
            pkg = f"pkg_cli_rm_{idx}"
            self._setup_installed_pkg_for_drift_test(pkg, {"cfg.txt": "orig\n"})
            host_cfg = self.system_target_dir / "cfg.txt"
            host_cfg.write_text(f"edited_rm_{idx}\n", encoding="utf-8")

            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                with self.assertRaises(SystemExit) as cm_mutex:
                    runner(["-C", self.drift_root.as_posix(), "uninstall", pkg, "--keep-modified", "--remove-modified"])
                self.assertEqual(cm_mutex.exception.code, ExitCode.CONFIG_ERROR)

            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                runner(["-C", self.drift_root.as_posix(), "uninstall", pkg, "--remove-modified"])
            self.assertFalse(host_cfg.exists())
            self.assertEqual(
                (self.backup_dir / pkg / "deleted" / "cfg.txt").read_text(encoding="utf-8"),
                f"edited_rm_{idx}\n",
            )


if __name__ == "__main__":
    unittest.main()
