"""Tests for Primitive 1 Reverse Sync."""

import os
import shutil
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from drift.core.constants import (
    PACKAGE_CONFIG_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_IGNORE_FILE_NAME,
    DRIFT_KEEP_FILE_NAME,
    BackupSubfolder,
    set_test_mode,
)

from drift.utils.file_inspect import check_can_symlink

CAN_SYMLINK = check_can_symlink()

from drift.config.workspace_config import WorkspaceConfig
from drift.config.package_config import PackageConfig
from drift.core.ignore import DriftIgnore
from drift.core.constants import InstallMethod
from drift.core.file_action import (
    FileActionExecutionContext,
    FileActionType,
    execute_delivery_actions,
)
from drift.core.folder_delivery import (
    DeliveryInspectionContext,
    plan_folder_delivery,
)
from drift.primitives.reverse_sync import (
    run_primitive_1_reverse_sync,
    reverse_sync_package,
    plan_package_reverse_sync,
    execute_package_reverse_sync,
    prepare_reverse_sync,
    execute_reverse_sync_plan,
    _gather_single_tracked_candidate,
    gather_tracked_reverse_sync_files,
    gather_single_fcd_reverse_sync_files,
    gather_fcd_reverse_sync_files,
    record_sync_result,
)


class TestReverseSync(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        temp_root = Path(self.temp_dir.name).resolve()
        self.drift_root = temp_root / "drift_workspace"
        self.system_target_dir = temp_root / "system_home"

        # Create workspace structures
        self.source_dir = self.drift_root / "src"
        self.render_dir = self.drift_root / "render"
        self.install_dir = self.drift_root / "install"
        self.backup_dir = self.drift_root / "backup"

        self.source_dir.mkdir(parents=True, exist_ok=True)
        self.render_dir.mkdir(parents=True, exist_ok=True)
        self.install_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.system_target_dir.mkdir(parents=True, exist_ok=True)

        # Default WorkspaceConfig
        self.workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_reverse_sync_missing_symlink(self) -> None:
        """Verifies that if a symlink on the system is missing, its counterpart in install/ is deleted."""
        pkg = "pkg_symlink"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        # Write config
        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "symlink"
            target_directory = "{self.system_target_dir.as_posix()}"
            """)

        # Setup expected files in local DB
        test_file = pkg_install_dir / "dot-bashrc"
        test_file.write_text("Hello bashrc", encoding="utf-8")

        # System target does not exist at all (simulates deletion on system)
        system_target = self.system_target_dir / ".bashrc"
        self.assertFalse(system_target.exists())

        # Run reverse sync
        run_primitive_1_reverse_sync(self.workspace_config, [pkg])

        # Counterpart in install/ should be deleted
        self.assertFalse(test_file.exists())

    def test_reverse_sync_symlink_replaced_by_regular_file(self) -> None:
        """Verifies that if a symlink is replaced by a regular physical file containing edits, those contents are copied back."""
        pkg = "pkg_symlink"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        # Write config
        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "symlink"
            target_directory = "{self.system_target_dir.as_posix()}"
            """)

        # Setup expected files in local DB
        test_file = pkg_install_dir / "dot-bashrc"
        test_file.write_text("Hello bashrc", encoding="utf-8")

        # Create system target as a physical file with edits instead of a symlink
        system_target = self.system_target_dir / ".bashrc"
        system_target.write_text("Slightly edited local bashrc config", encoding="utf-8")

        # Run reverse sync
        run_primitive_1_reverse_sync(self.workspace_config, [pkg])

        # Counterpart in install/ should have the updated contents
        self.assertTrue(test_file.exists())
        self.assertEqual(test_file.read_text(encoding="utf-8"), "Slightly edited local bashrc config")

    def test_reverse_sync_copy_missing_file(self) -> None:
        """Verifies that if a copied system file is missing, its counterpart in install/ is deleted."""
        pkg = "pkg_copy"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        # Write config
        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "copy"
            target_directory = "{self.system_target_dir.as_posix()}"
            """)

        # Setup expected files in local DB
        test_file = pkg_install_dir / "config.ini"
        test_file.write_text("some content", encoding="utf-8")

        # System target is missing
        system_target = self.system_target_dir / "config.ini"
        self.assertFalse(system_target.exists())

        # Run reverse sync
        run_primitive_1_reverse_sync(self.workspace_config, [pkg])

        # Counterpart in install/ should be deleted
        self.assertFalse(test_file.exists())

    def test_reverse_sync_copy_modified_file(self) -> None:
        """Verifies that if a copied system file is modified, its edits are synced back to install/."""
        pkg = "pkg_copy"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        # Write config
        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "copy"
            target_directory = "{self.system_target_dir.as_posix()}"
            """)

        # Setup expected files in local DB
        test_file = pkg_install_dir / "config.ini"
        test_file.write_text("original content", encoding="utf-8")

        # System target contains modifications
        system_target = self.system_target_dir / "config.ini"
        system_target.write_text("modified content directly on host", encoding="utf-8")

        # Run reverse sync
        run_primitive_1_reverse_sync(self.workspace_config, [pkg])

        # Counterpart in install/ should be updated
        self.assertTrue(test_file.exists())
        self.assertEqual(test_file.read_text(encoding="utf-8"), "modified content directly on host")

    def test_reverse_sync_fully_controlled_dirs(self) -> None:
        """Verifies that untracked files in FCD subdirectories are reverse-synchronized back to install/."""
        pkg = "pkg_fcd"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        # Write config
        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "copy"
            target_directory = "{self.system_target_dir.as_posix()}"
            fully_controlled_dirs = ["nested_sub"]
            """)

        # System target FCD exists with an untracked file starting with '.'
        target_fcd = self.system_target_dir / "nested_sub"
        target_fcd.mkdir(parents=True, exist_ok=True)
        untracked_file = target_fcd / ".wild_config"
        untracked_file.write_text("FCD content", encoding="utf-8")

        # Run reverse sync
        run_primitive_1_reverse_sync(self.workspace_config, [pkg])

        # Untracked file should be reverse copied and name translated to dot-
        expected_install_file = pkg_install_dir / "nested_sub" / "dot-wild_config"
        self.assertTrue(expected_install_file.is_file())
        self.assertEqual(expected_install_file.read_text(encoding="utf-8"), "FCD content")

    def test_reverse_sync_disabled_package(self) -> None:
        """Verifies that if enable_install is False, reverse sync is completely skipped."""
        pkg = "pkg_disabled"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        # Write config with enable_install = false
        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            enable_install = false
            install_method = "copy"
            target_directory = "{self.system_target_dir.as_posix()}"
            """)

        # Setup expected files in local DB
        test_file = pkg_install_dir / "config.txt"
        test_file.write_text("some content", encoding="utf-8")

        # File is missing on host, which would trigger deletion if sync ran
        system_target = self.system_target_dir / "config.txt"
        self.assertFalse(system_target.exists())

        # Run reverse sync
        run_primitive_1_reverse_sync(self.workspace_config, [pkg])

        # Counterpart in install/ should NOT be deleted because sync was skipped
        self.assertTrue(test_file.exists())

    def test_reverse_sync_system_target_is_directory(self) -> None:
        """Verifies that if a system target becomes a directory, its contents are copied back recursively."""
        pkg = "pkg_dir_sync"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "copy"
            target_directory = "{self.system_target_dir.as_posix()}"
            """)

        # Setup expected file in local DB
        test_file = pkg_install_dir / "target_item"
        test_file.write_text("file content", encoding="utf-8")

        # System target is actually a directory with files
        system_target = self.system_target_dir / "target_item"
        system_target.mkdir(parents=True, exist_ok=True)
        (system_target / "sub_file.txt").write_text("sub file content", encoding="utf-8")

        # Run reverse sync
        run_primitive_1_reverse_sync(self.workspace_config, [pkg])

        # Counterpart in install/ should now be a directory containing the subfile
        self.assertTrue(test_file.is_dir())
        self.assertTrue((test_file / "sub_file.txt").is_file())
        self.assertEqual((test_file / "sub_file.txt").read_text(encoding="utf-8"), "sub file content")

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks not supported or permitted on this platform")
    def test_reverse_sync_broken_symlink_copying(self) -> None:
        """Verifies that if a symlink on the system is broken, its counterpart in install/ is deleted."""
        pkg = "pkg_broken_link"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "symlink"
            target_directory = "{self.system_target_dir.as_posix()}"
            """)

        # Setup expected file in local DB
        test_file = pkg_install_dir / "my_link"
        test_file.write_text("old text", encoding="utf-8")

        # Create broken link on system target
        system_target = self.system_target_dir / "my_link"
        system_target.symlink_to("non_existent_target_path")

        # Run reverse sync
        run_primitive_1_reverse_sync(self.workspace_config, [pkg])

        # Counterpart in install/ should be deleted when system target is a broken symlink
        self.assertFalse(test_file.exists())

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks not supported or permitted on this platform")
    def test_reverse_sync_fcd_file_and_broken_link_at_root(self) -> None:
        """Verifies that if an FCD target path is a file it is synced back, while broken symlinks are not created."""

        pkg = "pkg_fcd_root"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        with open(pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg}"
            install_method = "copy"
            target_directory = "{self.system_target_dir.as_posix()}"
            fully_controlled_dirs = ["file_fcd", "broken_link_fcd"]
            """)

        # 1. FCD target is a file
        system_file = self.system_target_dir / "file_fcd"
        system_file.write_text("fcd file content", encoding="utf-8")

        # 2. FCD target is a broken link
        system_link = self.system_target_dir / "broken_link_fcd"
        system_link.symlink_to("fcd_broken_dest")

        # Run reverse sync
        run_primitive_1_reverse_sync(self.workspace_config, [pkg])

        # Verify file FCD is synced back
        install_file = pkg_install_dir / "file_fcd"
        self.assertTrue(install_file.is_file())
        self.assertEqual(install_file.read_text(encoding="utf-8"), "fcd file content")

        # Verify broken link FCD is not copied into install/
        install_link = pkg_install_dir / "broken_link_fcd"
        self.assertFalse(install_link.exists() or install_link.is_symlink())

    def test_reverse_sync_missing_target_managed_config_files_not_deleted(self) -> None:
        """Verifies that missing managed config files (drift_package.toml, .drift_ignore) on target system do NOT trigger deletion in install/."""
        pkg = "pkg_managed_configs"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        # 1. Setup install/ with managed config files and a regular file
        pkg_config_path = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME
        pkg_config_path.write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        """, encoding="utf-8")

        drift_ignore_path = pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_IGNORE_FILE_NAME
        drift_ignore_path.write_text("*.tmp\n", encoding="utf-8")

        regular_file = pkg_install_dir / "regular_file.txt"
        regular_file.write_text("I should be deleted", encoding="utf-8")

        # 2. On host system, none of the above files exist
        self.assertFalse((self.system_target_dir / PACKAGE_CONFIG_FILE_NAME).exists())
        self.assertFalse((self.system_target_dir / DRIFT_IGNORE_FILE_NAME).exists())
        self.assertFalse((self.system_target_dir / "regular_file.txt").exists())

        # 3. Run reverse sync
        res = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res.status, "SUCCESS")

        # 4. Managed config files MUST still exist in install/
        self.assertTrue(pkg_config_path.exists(), "drift_package.toml in install/ must not be deleted!")
        self.assertTrue(drift_ignore_path.exists(), ".drift_ignore in install/ must not be deleted!")

        # 5. Regular file should have been deleted because it was missing on host
        self.assertFalse(regular_file.exists(), "regular_file.txt should be deleted as it is missing on host!")

    def test_reverse_sync_ignored_file_in_target_dir_not_deleted_in_install(self) -> None:
        """Verifies that:
        1. An ignored file in install/ that does NOT exist in target dir is NOT deleted by reverse sync.
        2. An ignored file in install/ that exists in target dir is NOT overwritten or deleted.
        3. A non-ignored tracked file in install/ that is missing in target dir IS deleted.
        4. A non-ignored tracked file in install/ that is modified in target dir IS updated.
        """
        pkg = "pkg_ignored_reverse"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        # 1. Setup install/ with config, .drift_ignore, ignored scripts, and tracked files
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        """, encoding="utf-8")

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_IGNORE_FILE_NAME).write_text("ignored_hook_present.sh\nignored_hook_missing_on_target.sh\n", encoding="utf-8")
        
        ignored_present_install = pkg_install_dir / "ignored_hook_present.sh"
        ignored_present_install.write_text("#!/bin/sh\necho 'hook present'\n", encoding="utf-8")

        ignored_missing_install = pkg_install_dir / "ignored_hook_missing_on_target.sh"
        ignored_missing_install.write_text("#!/bin/sh\necho 'hook missing on target'\n", encoding="utf-8")

        tracked_modified_install = pkg_install_dir / "app_modified.conf"
        tracked_modified_install.write_text("setting=1\n", encoding="utf-8")

        tracked_deleted_install = pkg_install_dir / "app_deleted.conf"
        tracked_deleted_install.write_text("delete_me=true\n", encoding="utf-8")

        # 2. Setup target dir:
        # - ignored_hook_present.sh exists on host with different content
        # - ignored_hook_missing_on_target.sh does NOT exist on host
        # - app_modified.conf is modified on host
        # - app_deleted.conf does NOT exist on host
        (self.system_target_dir / "ignored_hook_present.sh").write_text("#!/bin/sh\necho 'different on host'\n", encoding="utf-8")
        self.assertFalse((self.system_target_dir / "ignored_hook_missing_on_target.sh").exists())
        (self.system_target_dir / "app_modified.conf").write_text("setting=2\n", encoding="utf-8")
        self.assertFalse((self.system_target_dir / "app_deleted.conf").exists())

        # 3. Run reverse sync
        res = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res.status, "SUCCESS")

        # 4. Assert:
        # A. ignored_hook_missing_on_target.sh in install/ is NOT deleted!
        self.assertTrue(ignored_missing_install.exists(), "Ignored file missing on target must not be deleted from install/!")
        self.assertEqual(ignored_missing_install.read_text(encoding="utf-8"), "#!/bin/sh\necho 'hook missing on target'\n")

        # B. ignored_hook_present.sh in install/ is NOT deleted and NOT overwritten!
        self.assertTrue(ignored_present_install.exists(), "Ignored file present on target must not be deleted from install/!")
        self.assertEqual(ignored_present_install.read_text(encoding="utf-8"), "#!/bin/sh\necho 'hook present'\n")

        # C. Non-ignored tracked file missing on host IS deleted
        self.assertFalse(tracked_deleted_install.exists(), "Tracked file missing on host should be deleted from install/!")

        # D. Non-ignored tracked file modified on host IS updated
        self.assertEqual(tracked_modified_install.read_text(encoding="utf-8"), "setting=2\n")

    def test_reverse_sync_fcd_with_ignore_patterns(self) -> None:
        """Verifies that ignored files inside an FCD directory are NOT reverse-synced,
        while non-ignored wild files inside the FCD are reverse-synced.
        """
        pkg = "pkg_fcd_ignores"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = ["themes"]
        """, encoding="utf-8")

        # Ignore .*\.log and themes/cache/ inside the package (Drift uses PCRE regex syntax)
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_IGNORE_FILE_NAME).write_text(".*\\.log$\nthemes/cache/\n", encoding="utf-8")

        # Setup files on host system inside FCD
        host_themes = self.system_target_dir / "themes"
        host_themes.mkdir(parents=True, exist_ok=True)
        (host_themes / "valid_dark.theme").write_text("theme data", encoding="utf-8")
        (host_themes / "debug.log").write_text("log data", encoding="utf-8")
        
        host_cache = host_themes / "cache"
        host_cache.mkdir(parents=True, exist_ok=True)
        (host_cache / "temp.dat").write_text("cached data", encoding="utf-8")

        # Run reverse sync
        res = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res.status, "SUCCESS")

        # 1. Non-ignored wild file in FCD is reverse-synced
        self.assertTrue((pkg_install_dir / "themes" / "valid_dark.theme").exists())
        self.assertEqual((pkg_install_dir / "themes" / "valid_dark.theme").read_text(encoding="utf-8"), "theme data")

        # 2. Ignored files in FCD are NOT reverse-synced
        self.assertFalse((pkg_install_dir / "themes" / "debug.log").exists())
        self.assertFalse((pkg_install_dir / "themes" / "cache").exists())

    def test_reverse_sync_fcd_dot_notation_variants(self) -> None:
        """Verifies that FCD entries defined with repo notation ('dot-config/app') or
        system dot notation ('.config/app') both correctly match host additions.
        """
        pkg = "pkg_fcd_dot_variants"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = ["dot-config/app/plugins", ".config/app/themes"]
        """, encoding="utf-8")

        # Host system has additions in both directories
        host_plugins = self.system_target_dir / ".config" / "app" / "plugins"
        host_plugins.mkdir(parents=True, exist_ok=True)
        (host_plugins / "ext.py").write_text("print('plugin')", encoding="utf-8")

        host_themes = self.system_target_dir / ".config" / "app" / "themes"
        host_themes.mkdir(parents=True, exist_ok=True)
        (host_themes / "dark.css").write_text("body { color: black; }", encoding="utf-8")

        # Run reverse sync
        res = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res.status, "SUCCESS")

        # Both should be reverse-synced to repo path format (dot-config/...)
        synced_plugin = pkg_install_dir / "dot-config" / "app" / "plugins" / "ext.py"
        synced_theme = pkg_install_dir / "dot-config" / "app" / "themes" / "dark.css"

        self.assertTrue(synced_plugin.exists())
        self.assertEqual(synced_plugin.read_text(encoding="utf-8"), "print('plugin')")
        self.assertTrue(synced_theme.exists())
        self.assertEqual(synced_theme.read_text(encoding="utf-8"), "body { color: black; }")

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks not supported or permitted on this platform")
    def test_reverse_sync_fcd_symlink_preservation(self) -> None:
        """Verifies that valid symlinks created inside an FCD on host are synced back
        while broken symlinks are safely ignored and not copied to install/.
        """
        pkg = "pkg_fcd_symlinks"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = ["plugins"]
        """, encoding="utf-8")

        # Setup host target with valid file outside FCD and symlinks inside FCD
        host_shared = self.system_target_dir / "shared"
        host_shared.mkdir(parents=True, exist_ok=True)
        (host_shared / "base_theme.json").write_text('{"theme": "base"}', encoding="utf-8")

        host_plugins = self.system_target_dir / "plugins"
        host_plugins.mkdir(parents=True, exist_ok=True)

        # 1. Valid symlink inside FCD
        valid_link = host_plugins / "current_theme.json"
        valid_link.symlink_to(host_shared / "base_theme.json")

        # 2. Broken symlink inside FCD
        broken_link = host_plugins / "broken_ext.so"
        broken_link.symlink_to("non_existent_binary.so")

        # Run reverse sync
        res = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res.status, "SUCCESS")

        # Verify links in install/
        synced_valid_link = pkg_install_dir / "plugins" / "current_theme.json"
        synced_broken_link = pkg_install_dir / "plugins" / "broken_ext.so"

        self.assertTrue(synced_valid_link.exists() or synced_valid_link.is_symlink())
        self.assertFalse(synced_broken_link.exists() or synced_broken_link.is_symlink())

    def test_reverse_sync_fcd_selective_directory_filtering(self) -> None:
        """Verifies that only additions in designated FCD directories are reverse-synced,
        while additions in non-FCD sibling directories or root are ignored.
        """
        pkg = "pkg_fcd_selective"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = ["controlled_zone"]
        """, encoding="utf-8")

        # 1. Addition inside FCD
        fcd_dir = self.system_target_dir / "controlled_zone"
        fcd_dir.mkdir(parents=True, exist_ok=True)
        (fcd_dir / "fcd_file.txt").write_text("in fcd", encoding="utf-8")

        # 2. Addition inside non-FCD directory
        uncontrolled_dir = self.system_target_dir / "uncontrolled_zone"
        uncontrolled_dir.mkdir(parents=True, exist_ok=True)
        (uncontrolled_dir / "other_file.txt").write_text("not in fcd", encoding="utf-8")

        # 3. Addition at root level
        (self.system_target_dir / "root_wild_file.txt").write_text("root file", encoding="utf-8")

        # Run reverse sync
        res = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res.status, "SUCCESS")

        # Assert:
        # FCD addition is synced
        self.assertTrue((pkg_install_dir / "controlled_zone" / "fcd_file.txt").exists())
        self.assertEqual((pkg_install_dir / "controlled_zone" / "fcd_file.txt").read_text(encoding="utf-8"), "in fcd")

        # Non-FCD additions are NOT synced
        self.assertFalse((pkg_install_dir / "uncontrolled_zone").exists())
        self.assertFalse((pkg_install_dir / "root_wild_file.txt").exists())

    def test_reverse_sync_fcd_in_symlink_package_lifecycle(self) -> None:
        """Verifies end-to-end FCD lifecycle under symlink deployment:
        deploy symlink -> create wild file on host -> reverse-sync -> deploy update.
        """
        from drift.primitives.install_repo import run_primitive_5_install
        pkg = "pkg_fcd_symlink_lifecycle"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "symlink"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = ["plugins"]
        """, encoding="utf-8")

        (pkg_install_dir / "initial.conf").write_text("init=1\n", encoding="utf-8")
        (pkg_install_dir / "plugins" / "base.plugin").parent.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / "plugins" / "base.plugin").write_text("base plugin", encoding="utf-8")

        # 1. Initial symlink deployment
        res_dep1 = run_primitive_5_install(self.workspace_config, [pkg])
        self.assertEqual(res_dep1.status, "SUCCESS")

        # 2. Host app dynamically creates a new plugin file
        host_plugins = self.system_target_dir / "plugins"
        # If symlink created plugins as a symlink or directory, ensure target file exists
        if host_plugins.is_symlink():
            (host_plugins / "dynamic.plugin").write_text("dynamic plugin", encoding="utf-8")
        else:
            host_plugins.mkdir(parents=True, exist_ok=True)
            (host_plugins / "dynamic.plugin").write_text("dynamic plugin", encoding="utf-8")

        # 3. Reverse sync detects and syncs it back
        res_sync = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res_sync.status, "SUCCESS")

        self.assertTrue((pkg_install_dir / "plugins" / "dynamic.plugin").exists())
        self.assertEqual((pkg_install_dir / "plugins" / "dynamic.plugin").read_text(encoding="utf-8"), "dynamic plugin")

        # 4. Subsequent symlink deployment succeeds without collision errors
        res_dep2 = run_primitive_5_install(self.workspace_config, [pkg])
        self.assertEqual(res_dep2.status, "SUCCESS")

    def test_reverse_sync_tracked_dot_prefix_files_modification_and_deletion(self) -> None:
        """Verifies that tracked files using 'dot-' prefix in install/ are accurately detected
        and reverse-synced when modified or deleted on the host system.
        """
        pkg = "pkg_dot_tracked"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        """, encoding="utf-8")

        # 1. Setup tracked files in install/ with 'dot-' prefixes
        dot_zshrc_install = pkg_install_dir / "dot-zshrc"
        dot_zshrc_install.write_text("export ORIGINAL=1\n", encoding="utf-8")

        nested_dot_dir = pkg_install_dir / "dot-config" / "myapp"
        nested_dot_dir.mkdir(parents=True, exist_ok=True)
        dot_settings_install = nested_dot_dir / "dot-settings.json"
        dot_settings_install.write_text('{"version": 1}', encoding="utf-8")

        normal_conf_install = nested_dot_dir / "config.ini"
        normal_conf_install.write_text("theme=light\n", encoding="utf-8")

        dot_local_data_install = pkg_install_dir / "dot-local" / "share" / "data.txt"
        dot_local_data_install.parent.mkdir(parents=True, exist_ok=True)
        dot_local_data_install.write_text("historical data\n", encoding="utf-8")

        # 2. Setup host system state:
        # - .zshrc is MODIFIED on host
        # - .config/myapp/.settings.json is DELETED on host (missing)
        # - .config/myapp/config.ini is MODIFIED on host
        # - .local/share/data.txt is DELETED on host (missing)
        host_zshrc = self.system_target_dir / ".zshrc"
        host_zshrc.write_text("export MODIFIED_ON_HOST=2\n", encoding="utf-8")

        host_myapp_dir = self.system_target_dir / ".config" / "myapp"
        host_myapp_dir.mkdir(parents=True, exist_ok=True)
        # Note: host_myapp_dir / ".settings.json" is deliberately NOT created (simulating deletion)
        host_config_ini = host_myapp_dir / "config.ini"
        host_config_ini.write_text("theme=dark\n", encoding="utf-8")
        # Note: self.system_target_dir / ".local" / "share" / "data.txt" is NOT created (simulating deletion)

        # 3. Run reverse sync
        res = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res.status, "SUCCESS")

        pkg_res = res.packages[0]
        self.assertEqual(pkg_res.status, "SUCCESS")

        # 4. Assert:
        # A. Modified dot-file is updated in install/
        self.assertTrue(dot_zshrc_install.exists())
        self.assertEqual(dot_zshrc_install.read_text(encoding="utf-8"), "export MODIFIED_ON_HOST=2\n")

        # B. Deleted nested dot-file is removed from install/
        self.assertFalse(dot_settings_install.exists(), "dot-config/myapp/dot-settings.json should have been deleted!")

        # C. Modified regular file inside dot-folder is updated
        self.assertTrue(normal_conf_install.exists())
        self.assertEqual(normal_conf_install.read_text(encoding="utf-8"), "theme=dark\n")

        # D. Deleted deep dot-path is removed from install/
        self.assertFalse(dot_local_data_install.exists(), "dot-local/share/data.txt should have been deleted!")

        # Verify reported drifted and synced lists
        self.assertIn(".zshrc", pkg_res.drifted_files)
        self.assertIn("dot-zshrc", pkg_res.synced_files)
        self.assertIn(".config/myapp/.settings.json", pkg_res.drifted_files)
        self.assertIn("dot-config/myapp/dot-settings.json", pkg_res.synced_files)
        self.assertIn(".config/myapp/config.ini", pkg_res.drifted_files)
        self.assertIn("dot-config/myapp/config.ini", pkg_res.synced_files)
        self.assertIn(".local/share/data.txt", pkg_res.drifted_files)
        self.assertIn("dot-local/share/data.txt", pkg_res.synced_files)

    def test_record_sync_result_helper(self) -> None:
        """Verifies that record_sync_result correctly deduplicates entries."""
        drifted: list[str] = []
        synced: list[str] = []

        record_sync_result(".bashrc", "dot-bashrc", drifted, synced)
        self.assertEqual(drifted, [".bashrc"])
        self.assertEqual(synced, ["dot-bashrc"])

        # Duplicate addition should be ignored
        record_sync_result(".bashrc", "dot-bashrc", drifted, synced)
        self.assertEqual(drifted, [".bashrc"])
        self.assertEqual(synced, ["dot-bashrc"])

        # Different file should be appended
        record_sync_result(".zshrc", "dot-zshrc", drifted, synced)
        self.assertEqual(drifted, [".bashrc", ".zshrc"])
        self.assertEqual(synced, ["dot-bashrc", "dot-zshrc"])

    def test_gather_tracked_reverse_sync_files_direct(self) -> None:
        """Directly verifies gather_tracked_reverse_sync_files helper function."""
        pkg_dir = self.install_dir / "pkg_direct"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "dot-gitconfig").write_text("[user]\n  name = Original\n", encoding="utf-8")
        (pkg_dir / "deleted.conf").write_text("old=true\n", encoding="utf-8")

        # Host system has modified .gitconfig and missing deleted.conf
        (self.system_target_dir / ".gitconfig").write_text("[user]\n  name = Updated\n", encoding="utf-8")

        ignore_handler = DriftIgnore()
        deployable, deployed = gather_tracked_reverse_sync_files(
            install_pkg_dir=pkg_dir,
            target_dir_path=self.system_target_dir,
            ignore_handler=ignore_handler,
        )

        self.assertEqual(sorted(deployable), [Path("deleted.conf"), Path("dot-gitconfig")])
        self.assertEqual(sorted(deployed), [Path("deleted.conf"), Path("dot-gitconfig")])

    def test_gather_fcd_reverse_sync_files_direct(self) -> None:
        """Directly verifies gather_fcd_reverse_sync_files helper function."""
        pkg_dir = self.install_dir / "pkg_fcd_direct"
        pkg_dir.mkdir(parents=True, exist_ok=True)

        host_fcd1 = self.system_target_dir / "fcd_one"
        host_fcd1.mkdir(parents=True, exist_ok=True)
        (host_fcd1 / "extra1.txt").write_text("extra 1", encoding="utf-8")

        host_fcd2 = self.system_target_dir / ".fcd_two"
        host_fcd2.mkdir(parents=True, exist_ok=True)
        (host_fcd2 / ".wild.json").write_text('{"wild": true}', encoding="utf-8")

        ignore_handler = DriftIgnore()
        fcd_deployable, fcd_deployed = gather_fcd_reverse_sync_files(
            install_pkg_dir=pkg_dir,
            target_dir_path=self.system_target_dir,
            fully_controlled_dirs=[Path("fcd_one"), Path("dot-fcd_two")],
            ignore_handler=ignore_handler,
        )

        self.assertEqual(
            sorted(fcd_deployable),
            [Path("dot-fcd_two/dot-wild.json"), Path("fcd_one/extra1.txt")]
        )
        self.assertEqual(fcd_deployed, [])

    def test_gather_single_fcd_reverse_sync_files_direct(self) -> None:
        """Directly verifies gather_single_fcd_reverse_sync_files helper function."""
        pkg_dir = self.install_dir / "pkg_single_fcd_direct"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "dot-plugins" / "installed.txt").parent.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "dot-plugins" / "installed.txt").write_text("installed", encoding="utf-8")

        host_plugins = self.system_target_dir / ".plugins"
        host_plugins.mkdir(parents=True, exist_ok=True)
        (host_plugins / "active.txt").write_text("active", encoding="utf-8")

        ignore_handler = DriftIgnore()
        deployable, deployed = gather_single_fcd_reverse_sync_files(
            fcd=Path("dot-plugins"),
            install_pkg_dir=pkg_dir,
            target_dir_path=self.system_target_dir,
            ignore_handler=ignore_handler,
        )

        self.assertEqual(deployable, [Path("dot-plugins/active.txt")])
        self.assertEqual(deployed, [Path("dot-plugins/installed.txt")])

    def test_gather_single_tracked_candidate_direct(self) -> None:
        """Directly verifies _gather_single_tracked_candidate helper function."""
        (self.system_target_dir / ".gitconfig").write_text("[user]\n  name = Test\n", encoding="utf-8")
        ignore_handler = DriftIgnore()

        # Regular single file candidate
        dep, depl = _gather_single_tracked_candidate(
            rel=Path("dot-gitconfig"),
            target_dir_path=self.system_target_dir,
            ignore_handler=ignore_handler,
        )
        self.assertEqual(dep, [Path("dot-gitconfig")])
        self.assertEqual(depl, [Path("dot-gitconfig")])

        # Directory candidate on host
        host_app = self.system_target_dir / ".app"
        host_app.mkdir(parents=True, exist_ok=True)
        (host_app / "sub.json").write_text("{}", encoding="utf-8")

        dep_dir, depl_dir = _gather_single_tracked_candidate(
            rel=Path("dot-app"),
            target_dir_path=self.system_target_dir,
            ignore_handler=ignore_handler,
        )
        self.assertEqual(dep_dir, [Path("dot-app/sub.json")])
        self.assertEqual(depl_dir, [Path("dot-app")])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks not supported or permitted on this platform")
    def test_reverse_sync_package_fcd_with_symlink_to_source(self) -> None:
        """Verifies that reverse-syncing an FCD directory with additions and an anomalous symlink back to repo
        warns about the circular self-referential symlink, skips recursive duplication, applies additions
        before deletions, and maintains idempotency across consecutive sync runs.
        """
        pkg = "pkg_fcd_symlink_corner"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = ["plugins"]
        """, encoding="utf-8")

        (pkg_install_dir / "plugins" / "base.plugin").parent.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / "plugins" / "base.plugin").write_text("base plugin", encoding="utf-8")

        # Host system has additions inside plugins and a symlink pointing back to repo
        host_plugins = self.system_target_dir / "plugins"
        host_plugins.mkdir(parents=True, exist_ok=True)
        (host_plugins / "dynamic.plugin").write_text("dynamic plugin", encoding="utf-8")
        (host_plugins / "link_to_repo").symlink_to(pkg_install_dir / "plugins")

        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()):
                with self.assertLogs("drift.core.folder_diff", level="WARNING") as cm:
                    res = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
                self.assertEqual(res.status, "SUCCESS")
                self.assertTrue(any("Circular self-referential directory symlink detected" in log for log in cm.output))
        finally:
            set_test_mode(True, enable_logging=False)

        # Verify additions synced
        self.assertTrue((pkg_install_dir / "plugins" / "dynamic.plugin").exists())
        self.assertEqual((pkg_install_dir / "plugins" / "dynamic.plugin").read_text(encoding="utf-8"), "dynamic plugin")

        # Verify circular symlink was not recursively duplicated into install repo
        self.assertFalse((pkg_install_dir / "plugins" / "link_to_repo").exists())

        # Second sync should be idempotent and not create nested directories
        res2 = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res2.status, "SUCCESS")
        self.assertFalse((pkg_install_dir / "plugins" / "link_to_repo").exists())

    def test_reverse_sync_fcd_multi_level_type_changes(self) -> None:
        """Verifies that FCD reverse sync processes additions before deletions,
        seamlessly resolving multi-level type changes (e.g. file replacing a directory tree and vice-versa).
        """
        pkg = "pkg_fcd_type_changes"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = ["plugins"]
        """, encoding="utf-8")

        # 1. Old install state:
        # Case A: 'plugins/tree_to_file/sub/leaf.txt' (deep directory)
        # Case B: 'plugins/file_to_tree' (regular file)
        (pkg_install_dir / "plugins" / "tree_to_file" / "sub").mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / "plugins" / "tree_to_file" / "sub" / "leaf.txt").write_text("old leaf", encoding="utf-8")

        (pkg_install_dir / "plugins").mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / "plugins" / "file_to_tree").write_text("old flat file", encoding="utf-8")

        # 2. Host system state (type transitions):
        # Case A: 'plugins/tree_to_file' is now a flat file
        # Case B: 'plugins/file_to_tree' is now a directory containing 'nested.txt'
        host_plugins = self.system_target_dir / "plugins"
        host_plugins.mkdir(parents=True, exist_ok=True)

        (host_plugins / "tree_to_file").write_text("new flat file content", encoding="utf-8")

        (host_plugins / "file_to_tree").mkdir(parents=True, exist_ok=True)
        (host_plugins / "file_to_tree" / "nested.txt").write_text("new nested content", encoding="utf-8")

        # 3. Execute reverse sync
        res = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res.status, "SUCCESS")

        # 4. Assert:
        # Case A: tree_to_file is now a physical regular file in install/
        self.assertTrue((pkg_install_dir / "plugins" / "tree_to_file").is_file())
        self.assertEqual((pkg_install_dir / "plugins" / "tree_to_file").read_text(encoding="utf-8"), "new flat file content")
        self.assertFalse((pkg_install_dir / "plugins" / "tree_to_file" / "sub").exists())

        # Case B: file_to_tree is now a physical directory containing nested.txt in install/
        self.assertTrue((pkg_install_dir / "plugins" / "file_to_tree").is_dir())
        self.assertTrue((pkg_install_dir / "plugins" / "file_to_tree" / "nested.txt").is_file())
        self.assertEqual((pkg_install_dir / "plugins" / "file_to_tree" / "nested.txt").read_text(encoding="utf-8"), "new nested content")

    def test_execute_reverse_sync_fails_fast_when_workspace_structure_broken(self) -> None:
        """Verifies execute_reverse_sync fails with ConfigError and hints 'drift repair' when workspace structure is broken."""
        from drift.cli.actions import execute_reverse_sync
        from drift.core.constants import PACKAGE_CONFIG_FILE_NAME
        from drift.core.exceptions import ConfigError
        from drift.primitives.workspace_init import init_drift_workspace

        init_drift_workspace(self.drift_root, force=True)

        # Put a legacy root metadata file in render/pkg_a
        pkg_render = self.render_dir / "pkg_a"
        pkg_render.mkdir(parents=True, exist_ok=True)
        (pkg_render / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")

        with self.assertRaises(ConfigError) as ctx:
            execute_reverse_sync(self.drift_root)
        self.assertIn("drift repair", str(ctx.exception))

    def test_reverse_sync_fcd_parent_addition_syncs_tree_and_skips_descendants(self) -> None:
        """Verifies that when a directory with nested files is added in an FCD on host,
        all nested files are recorded and synced without duplicate copies.
        """
        pkg = "pkg_fcd_tree_sync"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = ["plugins"]
        """, encoding="utf-8")

        # Host has a deep directory hierarchy added inside plugins
        host_tree = self.system_target_dir / "plugins" / "my_plugin" / "nested"
        host_tree.mkdir(parents=True, exist_ok=True)
        (host_tree / "init.py").write_text("init", encoding="utf-8")
        (host_tree / "config.json").write_text('{"ok": true}', encoding="utf-8")

        res = run_primitive_1_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(res.status, "SUCCESS")

        pkg_res = res.packages[0]
        # Assert files in install/
        self.assertTrue((pkg_install_dir / "plugins" / "my_plugin" / "nested" / "init.py").exists())
        self.assertTrue((pkg_install_dir / "plugins" / "my_plugin" / "nested" / "config.json").exists())

        # Assert all leaf files were recorded in drifted_files and synced_files
        self.assertIn("plugins/my_plugin/nested/init.py", pkg_res.drifted_files)
        self.assertIn("plugins/my_plugin/nested/init.py", pkg_res.synced_files)
        self.assertIn("plugins/my_plugin/nested/config.json", pkg_res.drifted_files)
        self.assertIn("plugins/my_plugin/nested/config.json", pkg_res.synced_files)

    def test_plan_and_execute_package_reverse_sync_pipeline(self) -> None:
        """Verifies decoupled planning and execution of package reverse sync."""
        pkg = "pkg_plan_exec"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = ["config"]
        """, encoding="utf-8")

        # Initial tracked file
        (pkg_install_dir / "dot-zshrc").write_text("orig", encoding="utf-8")

        # System modifications:
        # 1. Tracked file modified on host
        (self.system_target_dir / ".zshrc").write_text("modified", encoding="utf-8")
        # 2. Wild addition in FCD
        (self.system_target_dir / "config").mkdir(parents=True, exist_ok=True)
        (self.system_target_dir / "config" / "app.conf").write_text("app conf", encoding="utf-8")

        # 1. Pure Plan
        plan = plan_package_reverse_sync(pkg, self.install_dir, self.workspace_config)
        self.assertEqual(plan.package, pkg)
        self.assertEqual(plan.status, "PENDING")
        self.assertTrue(len(plan.actions) > 0)
        self.assertEqual(len(plan.created), 1)   # config/app.conf
        self.assertEqual(len(plan.updated), 1)   # dot-zshrc

        # Verify plan did NOT modify repo filesystem yet
        self.assertEqual((pkg_install_dir / "dot-zshrc").read_text(encoding="utf-8"), "orig")
        self.assertFalse((pkg_install_dir / "config" / "app.conf").exists())

        # 2. Execute Plan
        result = execute_package_reverse_sync(plan, self.install_dir)
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual((pkg_install_dir / "dot-zshrc").read_text(encoding="utf-8"), "modified")
        self.assertTrue((pkg_install_dir / "config" / "app.conf").exists())
        self.assertEqual((pkg_install_dir / "config" / "app.conf").read_text(encoding="utf-8"), "app conf")

    def test_prepare_and_execute_reverse_sync_workspace_level(self) -> None:
        """Verifies workspace-level prepare_reverse_sync and execute_reverse_sync_plan."""
        pkg = "pkg_ws_plan"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        """, encoding="utf-8")

        (pkg_install_dir / "tracked.txt").write_text("local", encoding="utf-8")
        (self.system_target_dir / "tracked.txt").write_text("drifted", encoding="utf-8")

        # Workspace prepare
        ws_plan = prepare_reverse_sync(self.workspace_config, [pkg])
        self.assertEqual(len(ws_plan.plans), 1)
        self.assertTrue(ws_plan.has_changes)

        # Workspace execute
        ws_result = execute_reverse_sync_plan(self.workspace_config, ws_plan)
        self.assertEqual(ws_result.status, "SUCCESS")
        self.assertEqual((pkg_install_dir / "tracked.txt").read_text(encoding="utf-8"), "drifted")

    def test_reverse_sync_fcd_empty_dir_creates_keep_file(self) -> None:
        """Verifies that reverse-syncing an FCD with a newly created empty directory creates .drift_keep in install/."""
        pkg = "pkg_fcd_empty"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = [".config/my_app"]
        """, encoding="utf-8")

        # Create FCD directory on host with an empty folder leaf
        host_fcd = self.system_target_dir / ".config" / "my_app"
        (host_fcd / "empty_sub").mkdir(parents=True, exist_ok=True)

        # Run reverse sync
        result = reverse_sync_package(pkg, self.install_dir, self.workspace_config)
        self.assertEqual(result.status, "SUCCESS")

        # Verify .drift_keep created in install/ state database
        expected_keep = pkg_install_dir / "dot-config" / "my_app" / "empty_sub" / DRIFT_KEEP_FILE_NAME
        self.assertTrue(expected_keep.is_file())
        self.assertEqual(expected_keep.read_bytes(), b"")

        # Verify recorded in synced and drifted files
        rel_str = (Path("dot-config") / "my_app" / "empty_sub" / DRIFT_KEEP_FILE_NAME).as_posix()
        self.assertIn(rel_str, result.synced_files)

    def test_reverse_sync_fcd_empty_dir_deleted_on_host_prunes_keep_file(self) -> None:
        """Verifies that when an empty directory in an FCD is deleted on the host, reverse sync removes it via DELETE_TREE."""
        pkg = "pkg_fcd_del_empty"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = [".config/my_app"]
        """, encoding="utf-8")

        # Pre-populate install/ with an empty folder tracked by .drift_keep
        repo_empty_dir = pkg_install_dir / "dot-config" / "my_app" / "old_empty"
        repo_empty_dir.mkdir(parents=True, exist_ok=True)
        (repo_empty_dir / DRIFT_KEEP_FILE_NAME).write_bytes(b"")

        # On host, create the FCD but omit the empty folder (simulating deletion on host)
        host_fcd = self.system_target_dir / ".config" / "my_app"
        host_fcd.mkdir(parents=True, exist_ok=True)
        (host_fcd / "other_file.txt").write_text("other", encoding="utf-8")

        # Run reverse sync
        result = reverse_sync_package(pkg, self.install_dir, self.workspace_config)
        self.assertEqual(result.status, "SUCCESS")

        # Verify the empty folder and .drift_keep are completely pruned in install/
        self.assertFalse(repo_empty_dir.exists())

    def test_reverse_sync_fcd_empty_dir_populated_prunes_keep_file(self) -> None:
        """Verifies that when a previously empty folder in an FCD is populated with files on host, .drift_keep is pruned."""
        pkg = "pkg_fcd_pop_empty"
        pkg_install_dir = self.install_dir / pkg
        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "{self.system_target_dir.as_posix()}"
        fully_controlled_dirs = [".config/my_app"]
        """, encoding="utf-8")

        # Pre-populate install/ with an empty folder tracked by .drift_keep
        repo_sub = pkg_install_dir / "dot-config" / "my_app" / "sub"
        repo_sub.mkdir(parents=True, exist_ok=True)
        (repo_sub / DRIFT_KEEP_FILE_NAME).write_bytes(b"")

        # On host, populate the directory with a new file
        host_sub = self.system_target_dir / ".config" / "my_app" / "sub"
        host_sub.mkdir(parents=True, exist_ok=True)
        (host_sub / "new_file.txt").write_text("content", encoding="utf-8")

        # Run reverse sync
        result = reverse_sync_package(pkg, self.install_dir, self.workspace_config)
        self.assertEqual(result.status, "SUCCESS")

        # Verify file is synced and .drift_keep is pruned
        self.assertTrue((repo_sub / "new_file.txt").is_file())
        self.assertFalse((repo_sub / DRIFT_KEEP_FILE_NAME).exists())

    def test_orphan_prune_forward_mode_preserves_populated_host_directory(self) -> None:
        """Verifies that in forward mode (reverse_mode=False), orphan pruning uses DELETE_ITEM and preserves populated host dirs."""
        src_pkg = self.install_dir / "pkg_forward"
        src_pkg.mkdir(parents=True, exist_ok=True)

        # Host has a directory that was originally deployed as empty, but user later populated with files
        host_dir = self.system_target_dir / "my_dir"
        host_dir.mkdir(parents=True, exist_ok=True)
        user_file = host_dir / "important_user_file.txt"
        user_file.write_text("do not delete!", encoding="utf-8")

        # Forward delivery context (reverse_mode=False)
        ctx = DeliveryInspectionContext(
            target_dir=self.system_target_dir,
            source_dir=src_pkg,
            drift_root=self.drift_root,
            install_method=InstallMethod.COPY,
            is_first_time=False,
            backup_pkg_dir=None,
            backup_subfolder=BackupSubfolder.DELETED,
            reverse_mode=False,
        )

        # Package now has NO files (deployable_files=[]), so my_dir is an orphan in deployed_files
        actions = plan_folder_delivery(
            context=ctx,
            deployable_files=[],
            deployed_files=[Path("my_dir")],
        )

        # Crucial invariant: must plan DELETE_ITEM (or BACKUP), NOT DELETE_TREE!
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].action_type, FileActionType.DELETE_ITEM)
        self.assertEqual(actions[0].dst_path, host_dir)

        # Execute actions
        exec_ctx = FileActionExecutionContext(sudo=False)
        execute_delivery_actions(exec_ctx, actions)

        # Crucial invariant: populated directory and user file MUST be preserved!
        self.assertTrue(host_dir.is_dir())
        self.assertTrue(user_file.is_file())
        self.assertEqual(user_file.read_text(encoding="utf-8"), "do not delete!")

    def test_reverse_sync_skips_never_installed_and_restaged_non_installed_packages(self) -> None:
        """Verifies reverse-sync skips packages in non-'installed' states (never-installed staged, re-staged, midway) without deleting or clobbering install/."""
        from drift.core.constants import STATE_REGISTRY_FILE_NAME
        from drift.core.state_registry import PackageState, StateRegistry, save_state_registry

        # 1. Never-installed 'staged' package on a fresh machine (host has NO deployed files)
        pkg_fresh = "pkg_fresh_staged"
        fresh_install_dir = self.install_dir / pkg_fresh
        (fresh_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (fresh_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_fresh}"\ninstall_method = "copy"\n'
            f'target_directory = "{self.system_target_dir.as_posix()}"\n',
            encoding="utf-8",
        )
        fresh_staged_file = fresh_install_dir / "dot-zshrc"
        fresh_staged_file.write_text("export FOO=staged\n", encoding="utf-8")

        # 2. Previously-installed package later re-staged to v2 in install/ while host still has v1
        pkg_restaged = "pkg_restaged"
        restaged_install_dir = self.install_dir / pkg_restaged
        (restaged_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (restaged_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_restaged}"\ninstall_method = "copy"\n'
            f'target_directory = "{self.system_target_dir.as_posix()}"\n',
            encoding="utf-8",
        )
        restaged_file = restaged_install_dir / "app.conf"
        restaged_file.write_text("version=2_staged\n", encoding="utf-8")
        host_v1 = self.system_target_dir / "app.conf"
        host_v1.write_text("version=1_installed\n", encoding="utf-8")

        # 3. Midway 'staging' and 'installing' packages
        pkg_midway = "pkg_midway"
        midway_install_dir = self.install_dir / pkg_midway
        (midway_install_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (midway_install_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_midway}"\ninstall_method = "copy"\n'
            f'target_directory = "{self.system_target_dir.as_posix()}"\n',
            encoding="utf-8",
        )
        midway_file = midway_install_dir / "mid.conf"
        midway_file.write_text("midway\n", encoding="utf-8")

        reg = StateRegistry(
            packages={
                pkg_fresh: PackageState(state="staged"),
                pkg_restaged: PackageState(
                    state="staged",
                    target_directory=self.system_target_dir,
                    last_deployed="2026-01-01T00:00:00",
                    install_method=InstallMethod.COPY,
                    deployed_files=[Path("app.conf")],
                ),
                pkg_midway: PackageState(state="staging"),
            },
            state_file=self.install_dir / STATE_REGISTRY_FILE_NAME,
        )
        save_state_registry(reg)
        self.assertTrue(reg.check_is_never_installed_staged(pkg_fresh))
        self.assertFalse(reg.check_has_been_deployed(pkg_fresh))
        self.assertTrue(reg.check_has_been_deployed(pkg_restaged))
        self.assertFalse(reg.check_is_never_installed_staged(pkg_restaged))

        res = run_primitive_1_reverse_sync(self.workspace_config, [pkg_fresh, pkg_restaged, pkg_midway])
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual([p.status for p in res.packages], ["SKIPPED", "SKIPPED", "SKIPPED"])

        # Crucial invariants: NONE of the staged/midway files in install/ were deleted or overwritten!
        self.assertTrue(fresh_staged_file.is_file())
        self.assertEqual(fresh_staged_file.read_text(encoding="utf-8"), "export FOO=staged\n")
        self.assertEqual(restaged_file.read_text(encoding="utf-8"), "version=2_staged\n")
        self.assertEqual(midway_file.read_text(encoding="utf-8"), "midway\n")


if __name__ == "__main__":
    unittest.main()
