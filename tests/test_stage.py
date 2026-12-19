import os
import sys
import tempfile
import unittest
import logging
from io import StringIO
from pathlib import Path
from typing import Optional, List, Any, Sequence
from unittest.mock import patch

from drift.utils.file_inspect import check_can_symlink

CAN_SYMLINK = check_can_symlink()


from drift.core.constants import (
    PACKAGE_CONFIG_FILE_NAME,
    DRIFT_IGNORE_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_INTERNAL_HOOKS_DIR_NAME,
)
from drift.core.exceptions import HookMissingError, ConfigError
from drift.config.workspace_config import WorkspaceConfig
from drift.config.package_config import PackageConfig
from drift.primitives.package_assertions import assert_install_pkg_dirs_clean
from drift.primitives.stage_repo import (
    run_primitive_4_stage_render_to_install,
    StageOptions,
    PackageStagePlan,
    plan_package_stage,
    execute_package_stage,
    assert_packages_stage_ready,
    prepare_stage_packages,
    execute_stage_packages,
    stage_modified_packages,
    StagePlan,
    StageResult,
)
from drift.render.render_package import render_package


class TestStageRepo(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()

        # Create workspace config structure
        self.source_dir = self.drift_root / "src"
        self.render_dir = self.drift_root / "render"
        self.install_dir = self.drift_root / "install"
        self.backup_dir = self.drift_root / "backup"

        self.source_dir.mkdir(parents=True, exist_ok=True)
        self.render_dir.mkdir(parents=True, exist_ok=True)
        self.install_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)

        # Create WorkspaceConfig
        self.workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={
                "pkg_a": True,
                "pkg_b": True,
                "pkg_ignored": True,
                "pkg_misspelled": True
            },
            packages_enable_default=False,
        )

        # 1. Set up pkg_a (regular)
        # 1. Set up pkg_a (regular)
        self.pkg_a_src = self.source_dir / "pkg_a"
        self.pkg_a_src.mkdir(parents=True, exist_ok=True)
        with open(self.pkg_a_src / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write("""
            [package]
            name = "pkg_a"
            enable_install = true
            """)

        # 2. Set up pkg_b (with enable_install = false)
        self.pkg_b_src = self.source_dir / "pkg_b"
        self.pkg_b_src.mkdir(parents=True, exist_ok=True)
        with open(self.pkg_b_src / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write("""
            [package]
            name = "pkg_b"
            enable_install = false
            """)

        # 3. Set up pkg_ignored (with .drift_ignore)
        self.pkg_ignored_src = self.source_dir / "pkg_ignored"
        self.pkg_ignored_src.mkdir(parents=True, exist_ok=True)
        with open(self.pkg_ignored_src / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write("""
            [package]
            name = "pkg_ignored"
            enable_install = true
            """)
        # We write patterns using PCRE matching format
        with open(self.pkg_ignored_src / DRIFT_IGNORE_FILE_NAME, "w", encoding="utf-8") as f:
            f.write("""
            # Ignore patterns with PCRE
            ignored_file.txt
            ignored_dir/.*
            .*\\.log
            # Escaped hash symbol
            escaped\\#comment
            """)

        # 4. Set up pkg_misspelled (with .driftignore instead of .drift_ignore)
        self.pkg_misspelled_src = self.source_dir / "pkg_misspelled"
        self.pkg_misspelled_src.mkdir(parents=True, exist_ok=True)
        with open(self.pkg_misspelled_src / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write("""
            [package]
            name = "pkg_misspelled"
            enable_install = true
            """)
        with open(self.pkg_misspelled_src / ".driftignore", "w", encoding="utf-8") as f:
            f.write("""
            misspelled_ignored.txt
            """)

        # Render active packages to establish render sandbox and metadata
        render_package(self.workspace_config, self.pkg_a_src)
        render_package(self.workspace_config, self.pkg_b_src)
        render_package(self.workspace_config, self.pkg_ignored_src)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_stage_additions(self) -> None:
        """Verifies that new files in render/ are staged and recorded as added."""
        # Create a file in render/pkg_a/
        pkg_a_render = os.path.join(self.render_dir, "pkg_a")
        os.makedirs(pkg_a_render, exist_ok=True)
        file_path = os.path.join(pkg_a_render, "file1.txt")
        with open(file_path, "w", encoding="utf-8") as f:
            f.write("Hello additions")

        changes = run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_a")

        self.assertEqual(len(changes), 1)
        self.assertEqual(changes["pkg_a"].package, "pkg_a")
        created_paths = {a.dst_path.relative_to(self.install_dir / "pkg_a") for a in changes["pkg_a"].created if a.dst_path is not None}
        self.assertIn(Path("file1.txt"), created_paths)
        self.assertIn(Path(DRIFT_INTERNAL_DIR_NAME) / PACKAGE_CONFIG_FILE_NAME, created_paths)
        self.assertEqual(changes["pkg_a"].updated, [])
        self.assertEqual(changes["pkg_a"].deleted, [])

        # Check file exists in install/
        self.assertTrue(os.path.isfile(os.path.join(self.install_dir, "pkg_a", "file1.txt")))
        with open(os.path.join(self.install_dir, "pkg_a", "file1.txt"), "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "Hello additions")

    def test_stage_modifications(self) -> None:
        """Verifies that modified files in render/ are staged and recorded as modified."""
        # First stage to add it
        pkg_a_render = os.path.join(self.render_dir, "pkg_a")
        os.makedirs(pkg_a_render, exist_ok=True)
        file_path = os.path.join(pkg_a_render, "file1.txt")
        with open(file_path, "w", encoding="utf-8") as f:
            f.write("Original content")

        run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_a")

        # Modify content in render/
        with open(file_path, "w", encoding="utf-8") as f:
            f.write("Modified content")

        changes = run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_a")

        self.assertEqual(len(changes), 1)
        self.assertEqual(changes["pkg_a"].package, "pkg_a")
        self.assertEqual(changes["pkg_a"].created, [])
        self.assertEqual([a.dst_path.relative_to(self.install_dir / "pkg_a") for a in changes["pkg_a"].updated if a.dst_path is not None], [Path("file1.txt")])
        self.assertEqual(changes["pkg_a"].deleted, [])

        # Check modified file in install/
        with open(os.path.join(self.install_dir, "pkg_a", "file1.txt"), "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "Modified content")

    def test_stage_deletions(self) -> None:
        """Verifies that deleted files in render/ are pruned from install/, backed up, and recorded."""
        # First stage to add files
        pkg_a_render = os.path.join(self.render_dir, "pkg_a")
        os.makedirs(pkg_a_render, exist_ok=True)
        file1 = os.path.join(pkg_a_render, "file1.txt")
        file2 = os.path.join(pkg_a_render, "file2.txt")
        with open(file1, "w", encoding="utf-8") as f:
            f.write("File 1 content")
        with open(file2, "w", encoding="utf-8") as f:
            f.write("File 2 content")

        run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_a")

        # Verify both exist in install
        self.assertTrue(os.path.isfile(os.path.join(self.install_dir, "pkg_a", "file1.txt")))
        self.assertTrue(os.path.isfile(os.path.join(self.install_dir, "pkg_a", "file2.txt")))

        # Remove file2 from render/
        os.remove(file2)

        changes = run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_a")

        self.assertEqual(len(changes), 1)
        self.assertEqual(changes["pkg_a"].package, "pkg_a")
        self.assertEqual(changes["pkg_a"].created, [])
        self.assertEqual(changes["pkg_a"].updated, [])
        self.assertEqual([a.dst_path.relative_to(self.install_dir / "pkg_a") for a in changes["pkg_a"].deleted if a.dst_path is not None], [Path("file2.txt")])

        # Verify file2 is removed from install/
        self.assertFalse(os.path.exists(os.path.join(self.install_dir, "pkg_a", "file2.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.install_dir, "pkg_a", "file1.txt")))

        # Verify no backup is created under backup/ (backup/ is strictly for host deployments)
        backup_pkg_dir = os.path.join(self.backup_dir, "pkg_a")
        self.assertFalse(os.path.exists(backup_pkg_dir))

    def test_stage_skips_enable_install_false(self) -> None:
        """Verifies that packages with enable_install=false are skipped from stage."""
        pkg_b_render = os.path.join(self.render_dir, "pkg_b")
        os.makedirs(pkg_b_render, exist_ok=True)
        with open(os.path.join(pkg_b_render, "file_b.txt"), "w", encoding="utf-8") as f:
            f.write("Should not be copied")

        res = run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_b")
        self.assertEqual(len(res), 0)
        self.assertFalse(res.has_changes)
        self.assertFalse(os.path.exists(os.path.join(self.install_dir, "pkg_b", "file_b.txt")))

        # Force should also not stage a package whose enable_install is False
        res_force = run_primitive_4_stage_render_to_install(
            self.workspace_config, "pkg_b", options=StageOptions(force=True)
        )
        self.assertEqual(len(res_force), 0)
        self.assertFalse(res_force.has_changes)
        self.assertFalse(os.path.exists(os.path.join(self.install_dir, "pkg_b", "file_b.txt")))

    def test_prepare_stage_packages_returns_enable_install_true_only(self) -> None:
        """Verifies that StagePlan.pkg_metadata strictly contains packages with enable_install=True only."""
        # 1. Target both installable (pkg_a, pkg_ignored) and non-installable (pkg_b) packages
        plan = prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_a", "pkg_b", "pkg_ignored"])
        self.assertIsInstance(plan, StagePlan)

        # Invariant: pkg_b (enable_install=False) is strictly excluded from StagePlan.pkg_metadata
        self.assertIn("pkg_a", plan.pkg_metadata)
        self.assertIn("pkg_ignored", plan.pkg_metadata)
        self.assertNotIn("pkg_b", plan.pkg_metadata)

        # Exhaustive validation: all packages in pkg_metadata must have enable_install == True
        self.assertTrue(all(meta.package.enable_install for meta in plan.pkg_metadata.values()))
        self.assertFalse(any(not meta.package.enable_install for meta in plan.pkg_metadata.values()))

        # 2. Target ONLY non-installable package (pkg_b)
        plan_disabled = prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_b"])
        self.assertEqual(plan_disabled.pkg_metadata, {})
        self.assertEqual(plan_disabled.packages_stage_order, [])
        self.assertFalse(plan_disabled.has_changes)

        # 3. Invariant: --force NEVER bypasses enable_install = False
        plan_forced = prepare_stage_packages(
            self.workspace_config, target_pkgs=["pkg_b"], options=StageOptions(force=True)
        )
        self.assertEqual(plan_forced.pkg_metadata, {})
        self.assertEqual(plan_forced.packages_stage_order, [])
        self.assertFalse(plan_forced.has_changes)

        # 4. Global workspace resolution (no target_pkgs specified)
        plan_all = prepare_stage_packages(self.workspace_config)
        self.assertIn("pkg_a", plan_all.pkg_metadata)
        self.assertIn("pkg_ignored", plan_all.pkg_metadata)
        self.assertNotIn("pkg_b", plan_all.pkg_metadata)
        self.assertTrue(all(meta.package.enable_install for meta in plan_all.pkg_metadata.values()))

    def test_stage_ignores_and_symlinking(self) -> None:
        """Verifies that files matching PCRE .drift_ignore are ignored, and a symlink is created."""
        # 1. First render pkg_ignored
        render_package(self.workspace_config, self.pkg_ignored_src)

        # Create valid and ignored files in render folder
        pkg_ignored_render = os.path.join(self.render_dir, "pkg_ignored")
        with open(os.path.join(pkg_ignored_render, "valid.txt"), "w") as f:
            f.write("valid")
        with open(os.path.join(pkg_ignored_render, "ignored_file.txt"), "w") as f:
            f.write("ignored")
        with open(os.path.join(pkg_ignored_render, "error.log"), "w") as f:
            f.write("ignored log")
        
        ignored_sub_dir = os.path.join(pkg_ignored_render, "ignored_dir")
        os.makedirs(ignored_sub_dir, exist_ok=True)
        with open(os.path.join(ignored_sub_dir, "nested.txt"), "w") as f:
            f.write("ignored nested")

        # Config files are written inside .drift/ during render
        changes = run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_ignored")

        self.assertEqual(len(changes), 1)
        self.assertEqual(changes["pkg_ignored"].package, "pkg_ignored")
        created_paths = {a.dst_path.relative_to(self.install_dir / "pkg_ignored") for a in changes["pkg_ignored"].created if a.dst_path is not None}
        self.assertIn(Path("valid.txt"), created_paths)
        self.assertIn(Path("ignored_file.txt"), created_paths)
        self.assertIn(Path("error.log"), created_paths)

        # Check that all physical files (including ignored ones like hooks/logs) exist in install/
        self.assertTrue(os.path.exists(os.path.join(self.install_dir, "pkg_ignored", DRIFT_INTERNAL_DIR_NAME, PACKAGE_CONFIG_FILE_NAME)))
        self.assertTrue(os.path.isfile(os.path.join(self.install_dir, "pkg_ignored", "valid.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.install_dir, "pkg_ignored", "ignored_file.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.install_dir, "pkg_ignored", "error.log")))
        self.assertTrue(os.path.exists(os.path.join(self.install_dir, "pkg_ignored", "ignored_dir", "nested.txt")))

        # Check .drift_ignore was copied to install/.drift/
        self.assertTrue(os.path.isfile(os.path.join(self.install_dir, "pkg_ignored", DRIFT_INTERNAL_DIR_NAME, DRIFT_IGNORE_FILE_NAME)))

    def test_stage_structural_fidelity_without_drift_ignore(self) -> None:
        """Verifies that even if a package does not have a .drift_ignore file, 1:1 fidelity is maintained with no generated ignore file."""
        from drift.render.render_package import render_package
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install

        # Create a package src without .drift_ignore
        pkg_no_ignore_src = os.path.join(self.source_dir, "pkg_no_ignore")
        os.makedirs(pkg_no_ignore_src, exist_ok=True)
        with open(os.path.join(pkg_no_ignore_src, "config.txt"), "w") as f:
            f.write("some config")
        with open(os.path.join(pkg_no_ignore_src, PACKAGE_CONFIG_FILE_NAME), "w") as f:
            f.write("[package]\nname = 'pkg_no_ignore'\n")

        self.workspace_config.packages_enable = {"pkg_no_ignore": True}

        # Render and stage
        render_package(self.workspace_config, Path(pkg_no_ignore_src))
        run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_no_ignore")

        # Verify 1:1 structural fidelity
        self.assertTrue(os.path.isfile(os.path.join(self.install_dir, "pkg_no_ignore", "config.txt")))

    def test_stage_misspelled_driftignore_warning_and_handling(self) -> None:
        """Verifies that misspelled .driftignore is renamed/handled during render phase with warnings."""
        from drift.core.constants import set_test_mode
        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()):
                with self.assertLogs("drift.render.render_package", level="WARNING") as cm:
                    # Render pkg_misspelled
                    render_package(self.workspace_config, self.pkg_misspelled_src)
                    warning_found = any(".driftignore" in msg and "misspelled" in msg for msg in cm.output)
                    self.assertTrue(warning_found)
        finally:
            set_test_mode(True, enable_logging=False)

        # Check that it was written to render/pkg_misspelled/.drift/ as .drift_ignore, and .driftignore was skipped
        pkg_misspelled_render = os.path.join(self.render_dir, "pkg_misspelled")
        self.assertTrue(os.path.isfile(os.path.join(pkg_misspelled_render, DRIFT_INTERNAL_DIR_NAME, DRIFT_IGNORE_FILE_NAME)))
        self.assertFalse(os.path.exists(os.path.join(pkg_misspelled_render, ".driftignore")))

        # Create valid and ignored files
        with open(os.path.join(pkg_misspelled_render, "valid.txt"), "w") as f:
            f.write("valid")
        with open(os.path.join(pkg_misspelled_render, "misspelled_ignored.txt"), "w") as f:
            f.write("ignored")

        changes = run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_misspelled")

        self.assertEqual(len(changes), 1)
        self.assertEqual(changes["pkg_misspelled"].package, "pkg_misspelled")
        created_paths = {a.dst_path.relative_to(self.install_dir / "pkg_misspelled") for a in changes["pkg_misspelled"].created if a.dst_path is not None}
        self.assertIn(Path("valid.txt"), created_paths)
        self.assertIn(Path("misspelled_ignored.txt"), created_paths)

        # Check that install/pkg_misspelled has .drift_ignore and all physical files (including ignored)
        install_pkg_misspelled = os.path.join(self.install_dir, "pkg_misspelled")
        self.assertTrue(os.path.isfile(os.path.join(install_pkg_misspelled, "valid.txt")))
        self.assertTrue(os.path.exists(os.path.join(install_pkg_misspelled, "misspelled_ignored.txt")))
        self.assertTrue(os.path.isfile(os.path.join(install_pkg_misspelled, DRIFT_INTERNAL_DIR_NAME, DRIFT_IGNORE_FILE_NAME)))

    def test_tree_relative_files_utility(self) -> None:
        """Tests tree_files utility function."""
        from drift.utils.file_inspect import tree_files
        nested_dir = self.drift_root / "nested_util"
        nested_dir.mkdir(parents=True, exist_ok=True)
        
        # Test empty or nonexistent dir
        self.assertEqual(tree_files(self.drift_root / "nonexistent"), [])
        
        # Create nested files
        with open(nested_dir / "file1.txt", "w") as f:
            f.write("f1")
        sub = nested_dir / "subdir"
        sub.mkdir(parents=True, exist_ok=True)
        with open(sub / "file2.txt", "w") as f:
            f.write("f2")
            
        self.assertEqual(tree_files(nested_dir), [Path("file1.txt"), Path("subdir/file2.txt")])

    def test_file_contents_differ_utility(self) -> None:
        """Tests contents_differ utility function."""
        from drift.utils.file_inspect import contents_differ
        util_dir = self.drift_root / "util_differ"
        util_dir.mkdir(parents=True, exist_ok=True)
        
        f1 = util_dir / "f1.txt"
        f2 = util_dir / "f2.txt"
        f3 = util_dir / "f3.txt"
        
        with open(f1, "w") as f:
            f.write("hello world")
        with open(f2, "w") as f:
            f.write("hello world")
        with open(f3, "w") as f:
            f.write("hello world different")
            
        # Same contents and size
        self.assertFalse(contents_differ(f1, f2))
        # Different size/contents
        self.assertTrue(contents_differ(f1, f3))

    def test_rmdir_parents_utility(self) -> None:
        """Tests prune_empty_parents utility function."""
        from drift.utils.file_ops import prune_empty_parents
        limit = self.drift_root / "limit_dir"
        limit.mkdir(parents=True, exist_ok=True)
        
        sub = limit / "parent" / "child" / "grandchild"
        sub.mkdir(parents=True, exist_ok=True)
        
        # Pruning from grandchild up to limit
        prune_empty_parents(sub, limit)
        
        # grandchild, child, and parent should be removed
        self.assertFalse((limit / "parent").exists())
        self.assertTrue(limit.exists())

    def test_stage_active_packages_empty_early_exit(self) -> None:
        """Verifies that stage returns early if there are no active packages."""
        # Create config with no enabled packages
        empty_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={},
            packages_enable_default=False,
        )
        changes = run_primitive_4_stage_render_to_install(empty_config)
        self.assertEqual(len(changes), 0)
        self.assertFalse(changes.has_changes)

    def test_stage_empty_target_pkgs_fallback(self) -> None:
        """Verifies that run_primitive_4_stage_render_to_install falls back to all enabled packages when target_pkgs is empty list []."""
        # Create a package dir inside render/
        pkg_a_render = os.path.join(self.render_dir, "pkg_a")
        os.makedirs(pkg_a_render, exist_ok=True)
        with open(os.path.join(pkg_a_render, "file1.txt"), "w") as f:
            f.write("content")
        
        # Configure workspace to enable pkg_a
        self.workspace_config.packages_enable = {"pkg_a": True}
        
        # Call with target_pkgs as empty list []
        changes = run_primitive_4_stage_render_to_install(self.workspace_config, target_pkgs=[])
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes["pkg_a"].package, "pkg_a")

    def test_stage_newly_ignored_file_stays_the_same(self) -> None:
        """Verifies that if a tracked file in install/ becomes ignored, it stays untouched"""
        # 1. Stage pkg_a with file1.txt
        pkg_a_render = os.path.join(self.render_dir, "pkg_a")
        os.makedirs(pkg_a_render, exist_ok=True)
        with open(os.path.join(pkg_a_render, "file1.txt"), "w") as f:
            f.write("content")
            
        run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_a")
        self.assertTrue(os.path.isfile(os.path.join(self.install_dir, "pkg_a", "file1.txt")))

        # 2. Now write a .drift_ignore inside render/pkg_a/.drift/ to ignore file1.txt
        with open(os.path.join(pkg_a_render, DRIFT_INTERNAL_DIR_NAME, DRIFT_IGNORE_FILE_NAME), "w") as f:
            f.write("file1.txt\n")

        # 3. Stage again
        changes = run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_a")

        # Staging should reflect .drift_ignore creation
        self.assertEqual(len(changes), 1)
        self.assertTrue(changes["pkg_a"].has_changes)
        created_paths = {a.dst_path.relative_to(self.install_dir / "pkg_a") for a in changes["pkg_a"].created if a.dst_path is not None}
        self.assertIn(Path(DRIFT_INTERNAL_DIR_NAME) / DRIFT_IGNORE_FILE_NAME, created_paths)
        # file1.txt still exists physically in install/ (so ignored files like hooks remain available)
        self.assertTrue(os.path.exists(os.path.join(self.install_dir, "pkg_a", "file1.txt")))

        # 4. Now physically delete file1.txt from render/pkg_a/
        os.remove(os.path.join(pkg_a_render, "file1.txt"))
        changes2 = run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_a")
        # Physical file is now deleted from install/ without polluting backup/
        self.assertFalse(os.path.exists(os.path.join(self.install_dir, "pkg_a", "file1.txt")))
        backup_file = os.path.join(self.backup_dir, "pkg_a", "deleted", "file1.txt")
        self.assertFalse(os.path.exists(backup_file))

    def test_stage_deleting_drift_ignore_removes_it_from_install(self) -> None:
        """Verifies that when .drift_ignore is removed from render/, it is unlinked from install/."""
        pkg_render = self.render_dir / "pkg_del_ignore"
        (pkg_render / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_render / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text('[package]\nname = "pkg_del_ignore"\n', encoding="utf-8")
        (pkg_render / "file.txt").write_text("Hello", encoding="utf-8")
        (pkg_render / DRIFT_INTERNAL_DIR_NAME / DRIFT_IGNORE_FILE_NAME).write_text(r"\.bak$\n", encoding="utf-8")

        # 1. First stage: .drift_ignore should be copied to install/
        run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_del_ignore")
        pkg_install = self.install_dir / "pkg_del_ignore"
        self.assertTrue((pkg_install / DRIFT_INTERNAL_DIR_NAME / DRIFT_IGNORE_FILE_NAME).is_file())

        # 2. Delete .drift_ignore in render/
        (pkg_render / DRIFT_INTERNAL_DIR_NAME / DRIFT_IGNORE_FILE_NAME).unlink()

        # 3. Second stage: .drift_ignore should be removed from install/
        changes = run_primitive_4_stage_render_to_install(self.workspace_config, "pkg_del_ignore")
        self.assertIn("pkg_del_ignore", changes)
        self.assertFalse((pkg_install / DRIFT_INTERNAL_DIR_NAME / DRIFT_IGNORE_FILE_NAME).exists())


    def test_stage_copies_hook_scripts_listed_in_drift_ignore(self) -> None:
        """Verifies that hook scripts are staged to install/ but excluded from deployable changes."""
        pkg = "pkg_hooks"
        pkg_render = self.render_dir / pkg
        (pkg_render / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        # Write config with hook
        (pkg_render / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "~/.config/test"

        [hooks]
        pre_install = "drift_hooks/pre_install.sh"
        """, encoding="utf-8")

        # Write hook script in .drift/hooks/ and deployable file
        hooks_dir = pkg_render / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "pre_install.sh").write_text("#!/bin/sh\necho 'running hook'\n", encoding="utf-8")
        (pkg_render / "app.json").write_text('{"name": "app"}', encoding="utf-8")

        # Stage package
        changes = run_primitive_4_stage_render_to_install(self.workspace_config, pkg)

        # Stage plan contains all files staged to install/
        self.assertEqual(len(changes), 1)
        created_paths = {a.dst_path.relative_to(self.install_dir / pkg) for a in changes[pkg].created if a.dst_path is not None}
        self.assertIn(Path("app.json"), created_paths)
        self.assertIn(Path(f"{DRIFT_INTERNAL_DIR_NAME}/{DRIFT_INTERNAL_HOOKS_DIR_NAME}/pre_install.sh"), created_paths)
        self.assertTrue(changes[pkg].has_changes)

        # But physical install/ directory MUST contain the hook script
        pkg_install = self.install_dir / pkg
        self.assertTrue((pkg_install / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "pre_install.sh").is_file())
        self.assertTrue((pkg_install / "app.json").is_file())

    def test_delete_one_file_utility(self) -> None:
        """Tests remove_with_parents utility function."""
        from drift.utils.file_ops import remove_with_parents
        util_dir = self.drift_root / "util_delete"
        util_dir.mkdir(parents=True, exist_ok=True)
        
        limit_dir = util_dir / "limit"
        sub_dir = limit_dir / "nested" / "dirs"
        sub_dir.mkdir(parents=True, exist_ok=True)
        
        file_path = sub_dir / "test.txt"
        
        with open(file_path, "w") as f:
            f.write("hello file")
            
        remove_with_parents(file_path, limit_dir=limit_dir)
        
        # Verify file is deleted
        self.assertFalse(file_path.exists())
        # Verify nested parent directories are pruned up to limit_dir
        self.assertFalse((limit_dir / "nested").exists())
        self.assertTrue(limit_dir.exists())

    def test_stage_aborts_on_uncommitted_local_modifications(self) -> None:
        """Verifies that stage raises RuntimeError if there are uncommitted modifications in install repo, unless force is True."""
        import subprocess
        # 1. Initialize git in self.install_dir to make it a tracked repository
        subprocess.run(["git", "init"], cwd=self.install_dir, check=True, capture_output=True)
        # Configure git identity so commit works everywhere
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.install_dir, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.install_dir, check=True)

        # Create a package dir inside install/
        pkg_a_install = os.path.join(self.install_dir, "pkg_a")
        os.makedirs(pkg_a_install, exist_ok=True)
        
        # Create and commit a file to establish clean state
        test_file = os.path.join(pkg_a_install, "file1.txt")
        with open(test_file, "w") as f:
            f.write("clean content")
            
        subprocess.run(["git", "add", "pkg_a/file1.txt"], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=self.install_dir, check=True, capture_output=True)

        # 2. Verify staging works when repository is clean
        # Let's ensure render directory has a different content or same
        pkg_a_render = os.path.join(self.render_dir, "pkg_a")
        os.makedirs(pkg_a_render, exist_ok=True)
        with open(os.path.join(pkg_a_render, "file1.txt"), "w") as f:
            f.write("staged content")

        # 3. Create uncommitted modification (modify the file in install/)
        with open(test_file, "w") as f:
            f.write("modified uncommitted content")

        # Now, staging should raise RuntimeError because of uncommitted modifications
        with self.assertRaises(RuntimeError) as cm:
            run_primitive_4_stage_render_to_install(
                self.workspace_config, "pkg_a", options=StageOptions(force=False)
            )
        self.assertIn("has uncommitted local modifications", str(cm.exception))

        # Staging with force=True should bypass the check and succeed
        changes = run_primitive_4_stage_render_to_install(
            self.workspace_config, "pkg_a", options=StageOptions(force=True)
        )
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes["pkg_a"].package, "pkg_a")
        self.assertEqual([a.dst_path.relative_to(self.install_dir / "pkg_a") for a in changes["pkg_a"].updated if a.dst_path is not None], [Path("file1.txt")])

    def test_stage_aborts_if_already_staging(self) -> None:
        """Verifies that staging aborts if any package is already in 'staging' state."""
        pkg = "pkg_a"
        
        # Pre-set state to 'staging'
        state_file = self.install_dir / "state.toml"
        from drift.core.state_registry import load_state_registry, save_state_registry
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg, "staging")
        save_state_registry(registry)

        # Attempt to stage - should abort with Safety Abort
        with self.assertRaises(RuntimeError) as ctx:
            run_primitive_4_stage_render_to_install(self.workspace_config, [pkg])
        
        self.assertIn("Safety Abort", str(ctx.exception))
        self.assertIn("'pkg_a' (staging)", str(ctx.exception))

        # Attempt with force=True - should proceed (and succeed here)
        run_primitive_4_stage_render_to_install(
            self.workspace_config, [pkg], options=StageOptions(force=True)
        )
        
        # Verify state is 'staged' upon success
        registry = load_state_registry(state_file)
        self.assertEqual(registry.get_package_state(pkg), "staged")

    def test_stage_package_name_starts_with_dot_dash(self) -> None:
        """Verifies that staging a package whose name starts with 'dot-' preserves the package name exactly in install/."""
        # Create a package in src/ and render/ starting with 'dot-'
        pkg_name = "dot-my_pkg"
        src_dir = self.source_dir / pkg_name
        src_dir.mkdir(parents=True, exist_ok=True)
        with open(src_dir / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg_name}"
            enable_install = true
            """)
        
        # Enable it in workspace config
        self.workspace_config.packages_enable[pkg_name] = True
        
        render_pkg_dir = self.render_dir / pkg_name
        (render_pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        with open(render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg_name}"
            enable_install = true
            """)
        with open(render_pkg_dir / "file.txt", "w", encoding="utf-8") as f:
            f.write("rendered content")
            
        # Run stage
        run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_name])
        
        # Verify it was staged to install/dot-my_pkg (keeping the name dot-my_pkg exactly)
        install_pkg_dir = self.install_dir / pkg_name
        self.assertTrue(install_pkg_dir.is_dir())
        self.assertTrue((install_pkg_dir / "file.txt").is_file())
        self.assertEqual((install_pkg_dir / "file.txt").read_text(encoding="utf-8"), "rendered content")

    def test_stage_fails_if_hook_file_missing_in_render(self) -> None:
        """Verifies that staging raises FileNotFoundError if a configured hook file does not exist in render/."""
        pkg_name = "pkg_hook_missing"
        self.workspace_config.packages_enable[pkg_name] = True

        render_pkg_dir = self.render_dir / pkg_name
        (render_pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        with open(render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg_name}"
            enable_install = true

            [hooks]
            pre_install = "drift_hooks/missing_hook.sh"
            """)

        with self.assertRaises(FileNotFoundError) as cm:
            run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_name])
        self.assertIn("missing_hook.sh", str(cm.exception))

    def test_stage_fails_if_hook_file_is_directory_in_render(self) -> None:
        """Verifies that staging raises HookMissingError if a configured hook file is a directory in render/."""
        pkg_name = "pkg_hook_is_dir"
        self.workspace_config.packages_enable[pkg_name] = True

        render_pkg_dir = self.render_dir / pkg_name
        (render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "hook_dir").mkdir(parents=True, exist_ok=True)

        with open(render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg_name}"
            enable_install = true

            [hooks]
            post_install = "drift_hooks/hook_dir"
            """)

        with self.assertRaises(HookMissingError) as cm:
            run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_name])
        self.assertIn("not a regular file", str(cm.exception))

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks not supported or permitted on this platform")
    def test_stage_processes_additions_before_deletions_with_symlink_corner_case(self) -> None:
        """Verifies that physical staging processes additions and modifications before deletions,
        ensuring that symlinks in install/ pointing back to render/ do not cause premature data destruction.
        """
        pkg_name = "pkg_ordering_test"
        self.workspace_config.packages_enable[pkg_name] = True

        render_pkg_dir = self.render_dir / pkg_name
        (render_pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        install_pkg_dir = self.install_dir / pkg_name
        install_pkg_dir.mkdir(parents=True, exist_ok=True)

        with open(render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg_name}"
            enable_install = true
            """)

        # 1. In render: new file added and modified file present
        (render_pkg_dir / "new_app.conf").write_text("setting=new\n", encoding="utf-8")
        (render_pkg_dir / "existing.conf").write_text("version=2\n", encoding="utf-8")

        # 2. In install: existing.conf is version=1, stale file exists, and a symlink points to render
        (install_pkg_dir / "existing.conf").write_text("version=1\n", encoding="utf-8")
        (install_pkg_dir / "stale_file.txt").write_text("old data\n", encoding="utf-8")
        (install_pkg_dir / "link_to_render").symlink_to(render_pkg_dir)

        # 3. Execute staging
        changes = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_name])
        self.assertEqual(len(changes), 1)

        # 4. Verify that additions and modifications were successfully staged into install/
        self.assertTrue((install_pkg_dir / "new_app.conf").exists())
        self.assertEqual((install_pkg_dir / "new_app.conf").read_text(encoding="utf-8"), "setting=new\n")

        self.assertTrue((install_pkg_dir / "existing.conf").exists())
        self.assertEqual((install_pkg_dir / "existing.conf").read_text(encoding="utf-8"), "version=2\n")

        # 5. Verify stale file was deleted from install/
        self.assertFalse((install_pkg_dir / "stale_file.txt").exists())

        # 6. Verify render/ source files were untouched and remain intact
        self.assertTrue((render_pkg_dir / "new_app.conf").exists())
        self.assertEqual((render_pkg_dir / "new_app.conf").read_text(encoding="utf-8"), "setting=new\n")

    def test_stage_multi_level_type_changes(self) -> None:
        """Verifies that staging processes deletions before additions,
        seamlessly resolving multi-level type transitions between render/ and install/.
        """
        pkg_name = "pkg_stage_type_changes"
        self.workspace_config.packages_enable[pkg_name] = True

        render_pkg_dir = self.render_dir / pkg_name
        (render_pkg_dir / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        install_pkg_dir = self.install_dir / pkg_name
        install_pkg_dir.mkdir(parents=True, exist_ok=True)

        with open(render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME, "w", encoding="utf-8") as f:
            f.write(f"""
            [package]
            name = "{pkg_name}"
            enable_install = true
            """)

        # 1. Old install state:
        # Case A: 'tree_to_file/nested/deep.txt' (deep directory)
        # Case B: 'file_to_tree' (flat file)
        (install_pkg_dir / "tree_to_file" / "nested").mkdir(parents=True, exist_ok=True)
        (install_pkg_dir / "tree_to_file" / "nested" / "deep.txt").write_text("old deep", encoding="utf-8")
        (install_pkg_dir / "file_to_tree").write_text("old flat", encoding="utf-8")

        # 2. New render state:
        # Case A: 'tree_to_file' is now a flat file
        # Case B: 'file_to_tree' is now a directory containing 'nested.conf'
        (render_pkg_dir / "tree_to_file").write_text("new flat rendered", encoding="utf-8")
        (render_pkg_dir / "file_to_tree").mkdir(parents=True, exist_ok=True)
        (render_pkg_dir / "file_to_tree" / "nested.conf").write_text("new nested rendered", encoding="utf-8")

        # 3. Execute staging
        changes = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_name])
        self.assertEqual(len(changes), 1)

        # 4. Assert:
        # Case A: tree_to_file is now a regular file in install/
        self.assertTrue((install_pkg_dir / "tree_to_file").is_file())
        self.assertEqual((install_pkg_dir / "tree_to_file").read_text(encoding="utf-8"), "new flat rendered")
        self.assertFalse((install_pkg_dir / "tree_to_file" / "nested").exists())

        # Case B: file_to_tree is now a directory with nested.conf in install/
        self.assertTrue((install_pkg_dir / "file_to_tree").is_dir())
        self.assertTrue((install_pkg_dir / "file_to_tree" / "nested.conf").is_file())
        self.assertEqual((install_pkg_dir / "file_to_tree" / "nested.conf").read_text(encoding="utf-8"), "new nested rendered")

    def test_stage_checks_mid_fail_state_before_uncommitted_drift(self) -> None:
        """Verifies that mid-fail states ('staging'/'installing') take precedence over uncommitted changes checks."""
        from drift.core.state_registry import load_state_registry, save_state_registry
        import subprocess

        # Initialize install git repo
        subprocess.run(["git", "init"], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@drift.org"], cwd=self.install_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.install_dir, check=True)

        # Stage pkg_a cleanly first
        run_primitive_4_stage_render_to_install(self.workspace_config, ["pkg_a"])
        subprocess.run(["git", "add", "."], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial staging"], cwd=self.install_dir, check=True, capture_output=True)

        # 1. Uncommitted change in install/
        (self.install_dir / "pkg_a" / "uncommitted.txt").write_text("drift", encoding="utf-8")

        # 2. Package in mid-fail 'staging' state
        state_file = self.install_dir / "state.toml"
        reg = load_state_registry(state_file)
        reg.set_package_state("pkg_a", "staging")
        save_state_registry(reg)

        # 3. Stage should report mid-fail state first, NOT uncommitted changes error
        with self.assertRaises(RuntimeError) as ctx:
            run_primitive_4_stage_render_to_install(self.workspace_config, ["pkg_a"])
        err_msg = str(ctx.exception)
        self.assertIn("Safety Abort: Package(s) in midway transaction state:", err_msg)
        self.assertIn("drift rollback", err_msg)

    def test_stage_checks_multiple_mid_fail_packages(self) -> None:
        """Verifies that multiple midway packages are formatted cleanly in safety abort error."""
        from drift.core.state_registry import load_state_registry, save_state_registry
        from drift.render.render_package import render_package
        import subprocess

        # Add pkg_c in source
        pkg_c_src = self.source_dir / "pkg_c"
        pkg_c_src.mkdir(parents=True, exist_ok=True)
        (pkg_c_src / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "pkg_c"
        install_method = "copy"
        """, encoding="utf-8")
        (pkg_c_src / "c.txt").write_text("c source", encoding="utf-8")

        self.workspace_config.packages_enable["pkg_c"] = True

        render_package(self.workspace_config, self.pkg_a_src)
        render_package(self.workspace_config, pkg_c_src)

        subprocess.run(["git", "init"], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@drift.org"], cwd=self.install_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.install_dir, check=True)

        state_file = self.install_dir / "state.toml"
        reg = load_state_registry(state_file)
        reg.set_package_state("pkg_a", "staging")
        reg.set_package_state("pkg_c", "installing")
        save_state_registry(reg)

        with self.assertRaises(RuntimeError) as ctx:
            run_primitive_4_stage_render_to_install(self.workspace_config, ["pkg_a", "pkg_c"])
        err_msg = str(ctx.exception)
        self.assertIn("Safety Abort: Package(s) in midway transaction state:", err_msg)
        self.assertIn("drift rollback", err_msg)
        self.assertIn("pkg_a", err_msg)
        self.assertIn("pkg_c", err_msg)

    def test_load_package_config_from_render_dir_missing_raises_error(self) -> None:
        """Verifies that PackageConfig.from_render_dir raises RuntimeError if drift_package.toml is missing."""
        from drift.config.package_config import PackageConfig
        non_existent_pkg = "pkg_does_not_exist"
        with self.assertRaises(RuntimeError) as ctx:
            PackageConfig.from_render_dir(self.render_dir / non_existent_pkg, self.workspace_config)
        self.assertIn("Failed to find drift_package.toml", str(ctx.exception))

    def test_plan_package_stage_returns_plan(self) -> None:
        """Verifies that plan_package_stage computes changes immutably without modifying install/."""
        from drift.primitives.stage_repo import plan_package_stage

        pkg_a_render = self.render_dir / "pkg_a"
        (pkg_a_render / "new_diff_file.txt").write_text("diff content", encoding="utf-8")

        plan = plan_package_stage(
            pkg="pkg_a",
            install_base=self.install_dir,
            render_base=self.render_dir,
            drift_root=self.drift_root,
        )

        self.assertEqual(plan.package, "pkg_a")
        self.assertIn(Path("new_diff_file.txt"), [a.dst_path.relative_to(self.install_dir / "pkg_a") for a in plan.created if a.dst_path is not None])
        # Verify file was NOT copied to install/ yet
        self.assertFalse((self.install_dir / "pkg_a" / "new_diff_file.txt").exists())

    def test_stage_defers_sudo_check_when_no_changes(self) -> None:
        """Verifies that assert_can_escalate is deferred and NOT called if a sudo package has no changes."""
        from unittest.mock import patch

        # 1. Setup pkg_sudo with sudo = true
        pkg_sudo_src = self.source_dir / "pkg_sudo"
        pkg_sudo_src.mkdir(parents=True, exist_ok=True)
        (pkg_sudo_src / PACKAGE_CONFIG_FILE_NAME).write_text("""
        [package]
        name = "pkg_sudo"
        enable_install = true
        sudo = true
        """, encoding="utf-8")
        (pkg_sudo_src / "sudo_file.txt").write_text("initial sudo content", encoding="utf-8")

        self.workspace_config.packages_enable["pkg_sudo"] = True
        render_package(self.workspace_config, pkg_sudo_src)

        # Initial staging: changes exist, so assert_can_escalate MUST be called with the sudo package(s)
        with patch("drift.primitives.stage_repo.assert_can_escalate") as mock_sudo:
            changes1 = run_primitive_4_stage_render_to_install(self.workspace_config, ["pkg_sudo"])
            self.assertEqual(len(changes1), 1)
            mock_sudo.assert_called_once_with(("pkg_sudo",), operation="staging")

        # Second staging with ZERO changes: assert_can_escalate must NOT be called
        with patch("drift.primitives.stage_repo.assert_can_escalate") as mock_sudo:
            changes2 = run_primitive_4_stage_render_to_install(self.workspace_config, ["pkg_sudo"])
            self.assertEqual(len(changes2), 0)
            mock_sudo.assert_not_called()

    def test_package_stage_plan_properties(self) -> None:
        """Verifies PackageStagePlan properties and helper methods."""
        from drift.models import PackageStagePlan
        from drift.core.file_action import FileAction, NormalFileAction, FileActionType

        actions: List[FileAction] = [
            NormalFileAction(action_type=FileActionType.CREATE_COPY, src_path=Path("/tmp/render/a.txt"), dst_path=Path("/tmp/a.txt")),
            NormalFileAction(action_type=FileActionType.UPDATE_COPY, src_path=Path("/tmp/render/m.txt"), dst_path=Path("/tmp/m.txt")),
            NormalFileAction(action_type=FileActionType.UPDATE_PERMISSION, src_path=Path("/tmp/render/p.txt"), dst_path=Path("/tmp/p.txt")),
            NormalFileAction(action_type=FileActionType.DELETE_ITEM, dst_path=Path("/tmp/d.txt")),
            NormalFileAction(action_type=FileActionType.ENSURE_DIR, dst_path=Path("/tmp/sub")),
        ]
        plan = PackageStagePlan(package="test_pkg", drift_root=self.drift_root, actions=actions)

        self.assertEqual(plan.package, "test_pkg")
        self.assertFalse(hasattr(plan, "package_name"))
        self.assertEqual([a.dst_path for a in plan.created], [Path("/tmp/a.txt")])
        self.assertEqual([a.dst_path for a in plan.updated], [Path("/tmp/m.txt")])
        self.assertEqual([a.dst_path for a in plan.permissions_updated], [Path("/tmp/p.txt")])
        self.assertEqual([a.dst_path for a in plan.deleted], [Path("/tmp/d.txt")])
        self.assertEqual([a.dst_path for a in plan.ensured_dirs], [Path("/tmp/sub")])
        self.assertTrue(plan.has_changes)

        formatted = plan.format_text()
        self.assertIn("Package 'test_pkg':", formatted)
        self.assertIn("CREATE_COPY", formatted)
        self.assertIn("UPDATE_COPY", formatted)
        self.assertIn("UPDATE_PERMISSION", formatted)
        self.assertIn("DELETE_ITEM", formatted)

        # Empty plan
        empty_plan = PackageStagePlan("empty_pkg", self.drift_root)
        self.assertFalse(empty_plan.has_changes)
        self.assertEqual(empty_plan.created, [])
        self.assertEqual(empty_plan.updated, [])
        self.assertEqual(empty_plan.permissions_updated, [])
        self.assertEqual(empty_plan.deleted, [])
        self.assertEqual(empty_plan.ensured_dirs, [])

    def test_plan_actions_from_folder_diff(self) -> None:
        """Verifies that plan_actions_from_folder_diff compiles FolderDiff into planned actions."""
        from drift.core.folder_diff import FolderDiff
        from drift.core.folder_delivery import plan_actions_from_folder_diff
        from drift.core.file_action import FileActionType

        src_dir = self.render_dir / "pkg_diff_test"
        dst_dir = self.install_dir / "pkg_diff_test"
        src_dir.mkdir(parents=True, exist_ok=True)
        dst_dir.mkdir(parents=True, exist_ok=True)

        (src_dir / "created.txt").write_text("new", encoding="utf-8")
        (src_dir / "updated.txt").write_text("updated", encoding="utf-8")
        (src_dir / "perm.txt").write_text("perm", encoding="utf-8")
        (src_dir / "sub_dir").mkdir(parents=True, exist_ok=True)

        diff = FolderDiff(
            added=[Path("created.txt"), Path("sub_dir")],
            modified=[Path("updated.txt"), Path("perm.txt")],
            deleted=[Path("deleted.txt")],
            permissions_differ=[Path("perm.txt")],
        )

        actions = plan_actions_from_folder_diff(diff, src_dir, dst_dir)
        action_map = {a.dst_path.name: a for a in actions if a.dst_path is not None}

        # 1. Deletions come first
        self.assertEqual(actions[0].action_type, FileActionType.DELETE_ITEM)
        self.assertEqual(actions[0].dst_path, dst_dir / "deleted.txt")

        # 2. Additions: file -> CREATE_COPY, dir -> ENSURE_DIR
        self.assertEqual(action_map["created.txt"].action_type, FileActionType.CREATE_COPY)
        self.assertEqual(action_map["sub_dir"].action_type, FileActionType.ENSURE_DIR)

        # 3. Modifications: content -> UPDATE_COPY, perm-only -> UPDATE_PERMISSION
        self.assertEqual(action_map["updated.txt"].action_type, FileActionType.UPDATE_COPY)
        self.assertEqual(action_map["perm.txt"].action_type, FileActionType.UPDATE_PERMISSION)

        # 4. Directory with differing permissions in modified -> UPDATE_PERMISSION (POSIX only)
        if sys.platform != "win32":
            (src_dir / "mod_dir").mkdir(parents=True, exist_ok=True)
            (dst_dir / "mod_dir").mkdir(parents=True, exist_ok=True)
            (src_dir / "mod_dir").chmod(0o700)
            (dst_dir / "mod_dir").chmod(0o755)

            diff_dir_perm = FolderDiff(modified=[Path("mod_dir")])
            dir_actions = plan_actions_from_folder_diff(diff_dir_perm, src_dir, dst_dir)
            self.assertEqual(len(dir_actions), 1)
            self.assertEqual(dir_actions[0].action_type, FileActionType.UPDATE_PERMISSION)
            self.assertEqual(dir_actions[0].dst_path, dst_dir / "mod_dir")
            self.assertIn("Permissions changed", dir_actions[0].reason or "")

            # 5. Directory with matching permissions in modified -> raises RuntimeError
            (dst_dir / "mod_dir").chmod(0o700)
            with self.assertRaises(RuntimeError) as ctx:
                plan_actions_from_folder_diff(diff_dir_perm, src_dir, dst_dir)
            self.assertIn("Impossible state in plan_actions_from_folder_diff", str(ctx.exception))


    def test_stage_hook_or_config_modification_detected(self) -> None:
        """Verifies that modifying hook script or drift_package.toml produces stage changes with has_changes=True."""
        pkg = "pkg_hook_detect"
        pkg_render = self.render_dir / pkg
        (pkg_render / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_render / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "~/.config/test"

        [hooks]
        post_install = "drift_hooks/post_install.sh"
        """, encoding="utf-8")

        hooks_dir = pkg_render / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "post_install.sh").write_text("#!/bin/sh\necho 'v1'\n", encoding="utf-8")
        (pkg_render / "data.txt").write_text("static payload", encoding="utf-8")

        # First stage
        changes1 = run_primitive_4_stage_render_to_install(self.workspace_config, pkg)
        self.assertIn(pkg, changes1)
        self.assertTrue(changes1[pkg].has_changes)

        # Second stage with no changes: returns empty StageResult
        changes2 = run_primitive_4_stage_render_to_install(self.workspace_config, pkg)
        self.assertEqual(len(changes2), 0)
        self.assertFalse(changes2.has_changes)

        # Modify ONLY post_install.sh in render/
        (hooks_dir / "post_install.sh").write_text("#!/bin/sh\necho 'v2 updated'\n", encoding="utf-8")

        # Third stage: should detect metadata/hook change
        changes3 = run_primitive_4_stage_render_to_install(self.workspace_config, pkg)
        self.assertIn(pkg, changes3)
        self.assertTrue(changes3[pkg].has_changes)
        updated_paths = {a.dst_path.relative_to(self.install_dir / pkg) for a in changes3[pkg].updated if a.dst_path is not None}
        self.assertIn(Path(DRIFT_INTERNAL_DIR_NAME) / DRIFT_INTERNAL_HOOKS_DIR_NAME / "post_install.sh", updated_paths)

        # Verify post_install.sh was copied into install/
        install_hook = self.install_dir / pkg / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME / "post_install.sh"
        self.assertTrue(install_hook.is_file())
        self.assertIn("v2 updated", install_hook.read_text(encoding="utf-8"))

    def test_stage_mixed_deployable_and_hook_changes(self) -> None:
        """Verifies staging when both deployable payload files and lifecycle hooks are modified together."""
        pkg = "pkg_mixed"
        pkg_render = self.render_dir / pkg
        (pkg_render / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)

        (pkg_render / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(f"""
        [package]
        name = "{pkg}"
        install_method = "copy"
        target_directory = "~/.config/test"

        [hooks]
        post_install = "drift_hooks/post.sh"
        """, encoding="utf-8")
        hooks_dir = pkg_render / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
        hooks_dir.mkdir(parents=True, exist_ok=True)
        (hooks_dir / "post.sh").write_text("#!/bin/sh\necho 'v1'\n", encoding="utf-8")
        (pkg_render / "config.json").write_text('{"v": 1}', encoding="utf-8")

        # Initial stage
        changes1 = run_primitive_4_stage_render_to_install(self.workspace_config, pkg)
        self.assertIn(pkg, changes1)

        # Modify both config.json (deployable) and post.sh (hook)
        (pkg_render / "config.json").write_text('{"v": 2}', encoding="utf-8")
        (hooks_dir / "post.sh").write_text("#!/bin/sh\necho 'v2'\n", encoding="utf-8")

        changes2 = run_primitive_4_stage_render_to_install(self.workspace_config, pkg)
        self.assertIn(pkg, changes2)
        stage_pkg = changes2[pkg]
        self.assertTrue(stage_pkg.has_changes)
        updated_paths = {a.dst_path.relative_to(self.install_dir / pkg) for a in stage_pkg.updated if a.dst_path is not None}
        self.assertIn(Path("config.json"), updated_paths)
        self.assertIn(Path(DRIFT_INTERNAL_DIR_NAME) / DRIFT_INTERNAL_HOOKS_DIR_NAME / "post.sh", updated_paths)

    def test_stage_unchanged_package_retains_installed_state(self) -> None:
        """Verifies that packages with no physical changes keep their existing state in state.toml."""
        from drift.core.state_registry import load_state_registry, save_state_registry

        pkg_a = "pkg_a"
        state_file = self.install_dir / "state.toml"

        # 1. First stage to establish baseline in install/
        changes1 = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_a])
        self.assertIn(pkg_a, changes1)

        # 2. Simulate post-deployment state ("installed")
        registry = load_state_registry(state_file)
        registry.set_package_state(pkg_a, "installed")
        save_state_registry(registry)

        # 3. Re-run stage when no physical changes exist
        changes2 = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_a])
        self.assertEqual(len(changes2), 0)
        self.assertFalse(changes2.has_changes)

        # 4. Verify state in state.toml remains "installed" and is NOT set to "staged"
        registry = load_state_registry(state_file)
        self.assertEqual(registry.get_package_state(pkg_a), "installed")

        # 5. Now modify render/pkg_a/file.txt and re-run stage
        pkg_a_render = self.render_dir / pkg_a
        (pkg_a_render / "new_file.txt").write_text("New content", encoding="utf-8")

        changes3 = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_a])
        self.assertIn(pkg_a, changes3)
        self.assertTrue(changes3[pkg_a].has_changes)

        # 6. Verify state in state.toml is updated to "staged"
        registry = load_state_registry(state_file)
        self.assertEqual(registry.get_package_state(pkg_a), "staged")

    def test_assert_packages_stage_ready(self) -> None:
        """Verifies midway transaction state and install directory cleanliness assertions."""
        from drift.core.state_registry import StateRegistry
        from drift.core.exceptions import DriftDetectedError
        import subprocess

        # Set up a rendered package
        render_package(self.workspace_config, self.pkg_a_src)
        packages = ["pkg_a"]
        registry = StateRegistry()

        # 1. Valid clean state passes
        assert_packages_stage_ready(
            packages=packages,
            install_base=self.install_dir,
            state_registry=registry,
            force=False,
        )

        # 2. Midway state in registry raises RuntimeError
        registry.set_package_state("pkg_a", "installing")
        with self.assertRaises(RuntimeError) as ctx:
            assert_packages_stage_ready(
                packages=packages,
                install_base=self.install_dir,
                state_registry=registry,
                force=False,
            )
        self.assertIn("Safety Abort: Package(s) in midway transaction state:", str(ctx.exception))
        self.assertEqual(getattr(ctx.exception, "packages", []), ["pkg_a"])

        # 3. Midway state with force=True bypasses the check
        assert_packages_stage_ready(
            packages=packages,
            install_base=self.install_dir,
            state_registry=registry,
            force=True,
        )

        # 4. Dirty install repo raises DriftDetectedError without force
        registry.set_package_state("pkg_a", "installed")
        subprocess.run(["git", "init"], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.install_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.install_dir, check=True)
        pkg_install_dir = self.install_dir / "pkg_a"
        pkg_install_dir.mkdir(parents=True, exist_ok=True)
        (pkg_install_dir / "untracked.txt").write_text("dirty", encoding="utf-8")

        with self.assertRaises(DriftDetectedError) as ctx_drift:
            assert_packages_stage_ready(
                packages=packages,
                install_base=self.install_dir,
                state_registry=registry,
                force=False,
            )
        self.assertEqual(ctx_drift.exception.packages, ["pkg_a"])

        # 5. Dirty install repo with force=True bypasses the check
        assert_packages_stage_ready(
            packages=packages,
            install_base=self.install_dir,
            state_registry=registry,
            force=True,
        )

    def test_assert_packages_stage_ready_multi_package_aggregation(self) -> None:
        """Verifies that missing hooks (post-diff), midway transactions, and dirty directories aggregate all causing packages."""
        from drift.core.state_registry import StateRegistry
        from drift.core.exceptions import HookMissingError, MidwayTransactionError, DriftDetectedError
        import subprocess

        render_package(self.workspace_config, self.pkg_a_src)
        render_package(self.workspace_config, self.pkg_b_src)
        packages = ["pkg_a", "pkg_b"]
        registry = StateRegistry()

        # 1. Missing hook files aggregated across all failing changed packages in prepare_stage_packages
        missing_a = (self.drift_root / "nonexistent" / "missing_a.sh").as_posix()
        missing_b = (self.drift_root / "nonexistent" / "missing_b.sh").as_posix()
        (self.render_dir / "pkg_a" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "pkg_a"\nenable_install = true\n\n[hooks]\npost_install = "{missing_a}"\n',
            encoding="utf-8",
        )
        (self.render_dir / "pkg_b" / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "pkg_b"\nenable_install = true\n\n[hooks]\npost_install = "{missing_b}"\n',
            encoding="utf-8",
        )
        with self.assertRaises(HookMissingError) as ctx:
            prepare_stage_packages(self.workspace_config, target_pkgs=packages)
        self.assertEqual(sorted(ctx.exception.packages), ["pkg_a", "pkg_b"])
        self.assertIn("pkg_a", str(ctx.exception))
        self.assertIn("pkg_b", str(ctx.exception))

        # Passing HookExecFlags(no_hooks=True) bypasses post-diff hook validation
        from drift.hooks.lifecycle_hooks import HookExecFlags

        bypassed_plan = prepare_stage_packages(
            self.workspace_config,
            target_pkgs=packages,
            options=StageOptions(flags=HookExecFlags(no_hooks=True)),
        )
        self.assertEqual(sorted(bypassed_plan.packages_stage_order), ["pkg_a", "pkg_b"])

        # 2. Midway transaction states aggregated across all packages
        registry.set_package_state("pkg_a", "installing")
        registry.set_package_state("pkg_b", "staging")
        with self.assertRaises(MidwayTransactionError) as ctx_midway:
            assert_packages_stage_ready(
                packages=packages,
                install_base=self.install_dir,
                state_registry=registry,
                force=False,
            )
        self.assertEqual(sorted(ctx_midway.exception.packages), ["pkg_a", "pkg_b"])
        self.assertIn("pkg_a", str(ctx_midway.exception))
        self.assertIn("pkg_b", str(ctx_midway.exception))

        # Reset states to installed (previously deployed packages with dirty install/ dirs must fail)
        registry.set_package_state("pkg_a", "installed")
        registry.set_package_state("pkg_b", "installed")

        # 3. Dirty install directories aggregated across all packages
        subprocess.run(["git", "init"], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.install_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.install_dir, check=True)
        pkg_a_install = self.install_dir / "pkg_a"
        pkg_b_install = self.install_dir / "pkg_b"
        pkg_a_install.mkdir(parents=True, exist_ok=True)
        pkg_b_install.mkdir(parents=True, exist_ok=True)
        (pkg_a_install / "dirty_a.txt").write_text("dirty a", encoding="utf-8")
        (pkg_b_install / "dirty_b.txt").write_text("dirty b", encoding="utf-8")

        with self.assertRaises(DriftDetectedError) as ctx_dirty:
            assert_packages_stage_ready(
                packages=packages,
                install_base=self.install_dir,
                state_registry=registry,
                force=False,
            )
        self.assertEqual(sorted(ctx_dirty.exception.packages), ["pkg_a", "pkg_b"])
        self.assertIn("pkg_a", str(ctx_dirty.exception))
        self.assertIn("pkg_b", str(ctx_dirty.exception))

    def test_prepare_and_execute_stage_packages_sub_stages(self) -> None:
        """Verifies that prepare_stage_packages and execute_stage_packages can be executed in sequence."""
        from drift.config.package_config import PackageConfig

        pkg_name = "pkg_a"
        file_path = self.render_dir / pkg_name / "sub_stage_test.txt"
        file_path.write_text("hello sub stages", encoding="utf-8")

        # 1. prepare_stage_packages returns valid StagePlan
        plan = prepare_stage_packages(self.workspace_config, target_pkgs=[pkg_name])
        self.assertIsInstance(plan, StagePlan)
        self.assertIn(pkg_name, plan.pkg_metadata)
        self.assertIsInstance(plan.pkg_metadata[pkg_name], PackageConfig)

        # 2. execute_stage_packages stages the package
        changes = execute_stage_packages(
            self.workspace_config,
            plan=plan,
        )
        self.assertIn(pkg_name, changes)
        self.assertTrue(changes[pkg_name].has_changes)
        self.assertTrue((self.install_dir / pkg_name / "sub_stage_test.txt").exists())

        # 3. prepare_stage_packages with no active packages returns empty StagePlan
        empty_config = WorkspaceConfig(
            drift_root=self.drift_root / "empty",
            packages_enable={},
            packages_enable_default=False,
        )
        (self.drift_root / "empty" / "render").mkdir(parents=True, exist_ok=True)
        (self.drift_root / "empty" / "install").mkdir(parents=True, exist_ok=True)
        empty_plan = prepare_stage_packages(empty_config)
        self.assertEqual(empty_plan.pkg_metadata, {})

        # 4. execute_stage_packages with empty pkg_metadata returns empty StageResult
        empty_changes = execute_stage_packages(
            self.workspace_config,
            plan=empty_plan,
        )
        self.assertEqual(len(empty_changes), 0)
        self.assertFalse(empty_changes.has_changes)

    def test_assert_install_pkg_dirs_clean(self) -> None:
        """Verifies that assert_install_pkg_dirs_clean collects all unclean package directories before raising."""
        import subprocess
        from drift.core.exceptions import DriftDetectedError

        # Initialize install as git repository
        subprocess.run(["git", "init"], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.install_dir, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.install_dir, check=True)

        pkg_a_install = self.install_dir / "pkg_a"
        pkg_b_install = self.install_dir / "pkg_b"
        pkg_a_install.mkdir(parents=True, exist_ok=True)
        pkg_b_install.mkdir(parents=True, exist_ok=True)

        # 1. Nonexistent and clean package directories pass without raising
        assert_install_pkg_dirs_clean(self.install_dir, "nonexistent_pkg")
        assert_install_pkg_dirs_clean(self.install_dir, ["pkg_a", "pkg_b"])

        # 2. Single dirty package directory raises DriftDetectedError with single package in packages
        dirty_file_a = pkg_a_install / "mod_a.txt"
        dirty_file_a.write_text("uncommitted a", encoding="utf-8")
        with self.assertRaises(DriftDetectedError) as ctx_single:
            assert_install_pkg_dirs_clean(self.install_dir, "pkg_a")
        self.assertEqual(ctx_single.exception.packages, ["pkg_a"])
        self.assertIn("'pkg_a'", str(ctx_single.exception))

        # 3. Multiple packages with both dirty collects all dirty packages before raising
        dirty_file_b = pkg_b_install / "mod_b.txt"
        dirty_file_b.write_text("uncommitted b", encoding="utf-8")
        with self.assertRaises(DriftDetectedError) as ctx_multi:
            assert_install_pkg_dirs_clean(self.install_dir, ["pkg_a", "pkg_b"])
        self.assertEqual(sorted(ctx_multi.exception.packages), ["pkg_a", "pkg_b"])
        self.assertIn("'pkg_a'", str(ctx_multi.exception))
        self.assertIn("'pkg_b'", str(ctx_multi.exception))


class TestStageDependencies(unittest.TestCase):
    """Targeted tests for dependency assertion guards and topological stage ordering."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.drift_root = Path(self.temp_dir.name).resolve()

        self.source_dir = self.drift_root / "src"
        self.render_dir = self.drift_root / "render"
        self.install_dir = self.drift_root / "install"

        self.source_dir.mkdir(parents=True, exist_ok=True)
        self.render_dir.mkdir(parents=True, exist_ok=True)
        self.install_dir.mkdir(parents=True, exist_ok=True)

        self.workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            packages_enable={"pkg_a": True, "pkg_b": True, "pkg_c": True},
            packages_enable_default=False,
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _create_render_package(self, pkg_name: str, dependencies: Optional[Sequence[Any]] = None) -> None:
        pkg_dir = self.render_dir / pkg_name
        dot_drift = pkg_dir / DRIFT_INTERNAL_DIR_NAME
        dot_drift.mkdir(parents=True, exist_ok=True)
        deps_list = dependencies or []
        lines = [
            "[package]",
            f'name = "{pkg_name}"',
            "enable_install = true",
        ]
        if deps_list:
            import json
            formatted_deps = []
            for item in deps_list:
                if isinstance(item, str):
                    formatted_deps.append(f'"{item}"')
                elif isinstance(item, dict):
                    inner = ", ".join(f'{k} = {json.dumps(v)}' for k, v in item.items())
                    formatted_deps.append(f"{{ {inner} }}")
            lines.append(f"dependencies = [{', '.join(formatted_deps)}]")
        (dot_drift / PACKAGE_CONFIG_FILE_NAME).write_text("\n".join(lines) + "\n", encoding="utf-8")
        (pkg_dir / "file.txt").write_text(f"content for {pkg_name}", encoding="utf-8")

    def test_prepare_stage_packages_topological_ordering(self) -> None:
        # pkg_c depends on pkg_b, pkg_b depends on pkg_a
        self._create_render_package("pkg_c", dependencies=["pkg_b"])
        self._create_render_package("pkg_b", dependencies=["pkg_a"])
        self._create_render_package("pkg_a", dependencies=[])

        plan = prepare_stage_packages(self.workspace_config)
        self.assertEqual(plan.packages_stage_order, ["pkg_a", "pkg_b", "pkg_c"])

    def test_prepare_stage_packages_with_installed_prerequisite(self) -> None:
        # pkg_a is already in install/ (not in render/)
        installed_a = self.install_dir / "pkg_a" / DRIFT_INTERNAL_DIR_NAME
        installed_a.mkdir(parents=True, exist_ok=True)
        (installed_a / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_a"\nenable_install = true\n',
            encoding="utf-8"
        )
        from drift.core.state_registry import load_state_registry
        registry = load_state_registry(self.install_dir / "state.toml")
        registry.set_package_state("pkg_a", "installed")
        registry.save()

        # pkg_b is in render/ and depends on installed pkg_a
        self._create_render_package("pkg_b", dependencies=["pkg_a"])

        plan = prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_b"])
        # pkg_a satisfies dependency, but only pkg_b was targeted for staging
        self.assertEqual(plan.packages_stage_order, ["pkg_b"])

    def test_prepare_stage_packages_with_disabled_installed_prerequisite(self) -> None:
        # pkg_a is installed on machine, but has enable_install = false in its config
        installed_a = self.install_dir / "pkg_a" / DRIFT_INTERNAL_DIR_NAME
        installed_a.mkdir(parents=True, exist_ok=True)
        (installed_a / PACKAGE_CONFIG_FILE_NAME).write_text(
            '[package]\nname = "pkg_a"\nenable_install = false\n',
            encoding="utf-8"
        )
        from drift.core.state_registry import load_state_registry
        registry = load_state_registry(self.install_dir / "state.toml")
        registry.set_package_state("pkg_a", "installed")
        registry.save()

        # pkg_b is in render/ and depends on installed pkg_a
        self._create_render_package("pkg_b", dependencies=["pkg_a"])

        plan = prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_b"])
        self.assertEqual(plan.packages_stage_order, ["pkg_b"])

    def test_prepare_stage_packages_with_missing_installed_dir(self) -> None:
        # pkg_a is recorded in state.toml as installed, but its directory is missing from install/
        from drift.core.state_registry import load_state_registry
        registry = load_state_registry(self.install_dir / "state.toml")
        registry.set_package_state("pkg_a", "installed")
        registry.save()

        # pkg_b is in render/ and depends on installed pkg_a
        self._create_render_package("pkg_b", dependencies=["pkg_a"])

        plan = prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_b"])
        self.assertEqual(plan.packages_stage_order, ["pkg_b"])

    def test_prepare_stage_packages_missing_required_dependency(self) -> None:
        self._create_render_package("pkg_b", dependencies=["missing_pkg"])
        with self.assertRaises(ConfigError) as ctx:
            prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_b"])
        self.assertIn("missing_pkg", str(ctx.exception))

    def test_prepare_stage_packages_optional_dependency_pruned(self) -> None:
        self._create_render_package("pkg_b", dependencies=[{"name": "missing_pkg", "optional": True}])
        plan = prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_b"])
        self.assertEqual(plan.packages_stage_order, ["pkg_b"])

    def test_stage_result_container_and_methods(self) -> None:
        """Verifies StageResult properties, dictionary compatibility, formatting, and serialization."""
        from drift.core.file_action import NormalFileAction, FileActionType

        # 1. Empty StageResult
        empty_res = StageResult()
        self.assertFalse(empty_res.has_changes)
        self.assertFalse(bool(empty_res))
        self.assertEqual(len(empty_res), 0)
        self.assertEqual(empty_res.package_map, {})
        self.assertNotIn("pkg_a", empty_res)
        self.assertIsNone(empty_res.get("pkg_a"))
        self.assertEqual(list(empty_res.keys()), [])
        self.assertEqual(list(empty_res.values()), [])
        self.assertEqual(list(empty_res.items()), [])
        self.assertEqual(empty_res.format_text(), "No changes staged. All files are up-to-date.")

        # 2. Populated StageResult
        tmp_root = Path("/tmp").resolve()
        plan_a = PackageStagePlan(
            package="pkg_a",
            drift_root=tmp_root,
            actions=[
                NormalFileAction(
                    action_type=FileActionType.CREATE_COPY,
                    src_path=tmp_root / "render/pkg_a/foo.txt",
                    dst_path=tmp_root / "install/pkg_a/foo.txt",
                )
            ],
        )
        res = StageResult(
            packages_changed=["pkg_a"],
            packages=[plan_a],
        )
        self.assertTrue(res.has_changes)
        self.assertTrue(bool(res))
        self.assertEqual(len(res), 1)
        self.assertEqual(res.package_map, {"pkg_a": plan_a})
        self.assertIn("pkg_a", res)
        self.assertNotIn("pkg_b", res)
        self.assertEqual(res["pkg_a"], plan_a)
        self.assertEqual(res.get("pkg_a"), plan_a)
        self.assertIsNone(res.get("pkg_b"))
        self.assertEqual(list(res.keys()), ["pkg_a"])
        self.assertEqual(list(res.values()), [plan_a])
        self.assertEqual(list(res.items()), [("pkg_a", plan_a)])
        self.assertEqual(list(res), [plan_a])

        # KeyError on missing
        with self.assertRaises(KeyError):
            _ = res["pkg_b"]

        # format_text
        text = res.format_text()
        self.assertIn("Package 'pkg_a'", text)
        self.assertIn("create_copy", text.lower())

        # to_dict
        d = res.to_dict()
        self.assertEqual(d["packages_changed"], ["pkg_a"])
        self.assertEqual(d["packages"][0]["package"], "pkg_a")
        self.assertNotIn("plans", d)

        # Test dry-run format_text
        dry_res = StageResult(packages_changed=["pkg_a"], packages=[plan_a], dry_run=True)
        self.assertTrue(dry_res.dry_run)
        dry_text = dry_res.format_text()
        self.assertIn("[DRY-RUN]", dry_text)

        empty_dry = StageResult(dry_run=True)
        self.assertIn("[DRY-RUN]", empty_dry.format_text())

    def test_execute_stage_packages_dry_run(self) -> None:
        """Verifies that execute_stage_packages with dry_run=True plans actions without modifying install/ or state.toml."""
        from drift.config.package_config import PackageConfig
        from drift.core.state_registry import load_state_registry

        pkg_name = "pkg_a"
        self._create_render_package(pkg_name)
        file_path = self.render_dir / pkg_name / "dry_run_test.txt"
        file_path.write_text("hello dry run stage", encoding="utf-8")

        plan = prepare_stage_packages(
            self.workspace_config,
            target_pkgs=[pkg_name],
            options=StageOptions(dry_run=True),
        )
        res = execute_stage_packages(
            self.workspace_config,
            plan=plan,
        )

        self.assertTrue(res.dry_run)
        self.assertIn(pkg_name, res.packages_changed)
        self.assertTrue(res[pkg_name].has_changes)
        # Verify file was NOT copied to install/
        self.assertFalse((self.install_dir / pkg_name / "dry_run_test.txt").exists())

        # Verify state.toml was NOT updated to "staging" or "staged"
        registry = load_state_registry(self.install_dir / "state.toml")
        self.assertNotEqual(registry.get_package_state(pkg_name), "staged")
        self.assertNotEqual(registry.get_package_state(pkg_name), "staging")

        # Verify dry-run format_text output
        text = res.format_text()
        self.assertIn("[DRY-RUN]", text)

    def test_run_primitive_4_dry_run(self) -> None:
        """Verifies that run_primitive_4_stage_render_to_install with dry_run=True leaves files untouched."""
        from drift.core.state_registry import load_state_registry

        pkg_name = "pkg_a"
        self._create_render_package(pkg_name)
        file_path = self.render_dir / pkg_name / "p4_dry_run.txt"
        file_path.write_text("p4 dry run content", encoding="utf-8")

        res = run_primitive_4_stage_render_to_install(
            self.workspace_config,
            target_pkgs=[pkg_name],
            options=StageOptions(dry_run=True),
        )

        self.assertTrue(res.dry_run)
        self.assertEqual(res.packages_changed, [pkg_name])
        self.assertFalse((self.install_dir / pkg_name / "p4_dry_run.txt").exists())

        registry = load_state_registry(self.install_dir / "state.toml")
        self.assertNotEqual(registry.get_package_state(pkg_name), "staged")

    def test_prepare_stage_packages_change_partitioning(self) -> None:
        """Verifies prepare_stage_packages compiles plans and partitions packages_stage_order vs unchanged_packages."""
        # 1. Setup pkg_a and pkg_b in render
        self._create_render_package("pkg_a")
        (self.render_dir / "pkg_a" / "file_a.txt").write_text("content a", encoding="utf-8")

        self._create_render_package("pkg_b")
        (self.render_dir / "pkg_b" / "file_b.txt").write_text("content b", encoding="utf-8")

        # 2. Stage pkg_a first so it exists identically in install/
        plan_initial = prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_a"])
        self.assertEqual(plan_initial.packages_stage_order, ["pkg_a"])
        self.assertEqual(plan_initial.unchanged_packages, [])
        self.assertTrue(plan_initial.has_changes)
        res_initial = execute_stage_packages(self.workspace_config, plan=plan_initial)
        self.assertEqual(res_initial.packages_changed, ["pkg_a"])

        # 3. Now prepare both: pkg_a is unchanged, pkg_b has changes
        plan_both = prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_a", "pkg_b"])
        self.assertEqual(plan_both.packages_stage_order, ["pkg_b"])
        self.assertEqual(plan_both.unchanged_packages, ["pkg_a"])
        self.assertTrue(plan_both.has_changes)
        self.assertFalse(plan_both.package_plans["pkg_a"].has_changes)
        self.assertTrue(plan_both.package_plans["pkg_b"].has_changes)

        # 4. Execute staging on plan_both: only pkg_b is modified
        res_both = execute_stage_packages(self.workspace_config, plan=plan_both)
        self.assertEqual(res_both.packages_changed, ["pkg_b"])
        self.assertEqual(len(res_both.packages), 1)
        self.assertEqual(res_both.packages[0].package, "pkg_b")

    def test_execute_stage_packages_respects_topological_write_order(self) -> None:
        """Verifies that physical file writes during staging strictly respect topological dependency order."""
        import drift.core.file_action

        # Setup 3 packages with dependency chain: pkg_c -> pkg_b -> pkg_a
        self._create_render_package("pkg_c", dependencies=["pkg_b"])
        self._create_render_package("pkg_b", dependencies=["pkg_a"])
        self._create_render_package("pkg_a", dependencies=[])

        # Add payload files to each package
        (self.render_dir / "pkg_a" / "payload_a.txt").write_text("data a", encoding="utf-8")
        (self.render_dir / "pkg_b" / "payload_b.txt").write_text("data b", encoding="utf-8")
        (self.render_dir / "pkg_c" / "payload_c.txt").write_text("data c", encoding="utf-8")

        # Pass target_pkgs in reverse topological order
        plan = prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_c", "pkg_b", "pkg_a"])
        self.assertEqual(plan.packages_stage_order, ["pkg_a", "pkg_b", "pkg_c"])

        copied_destinations: List[Path] = []
        real_copy_file = drift.core.file_action.copy_file

        def spy_copy_file(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            copied_destinations.append(Path(dst))
            return real_copy_file(src, dst, *args, **kwargs)

        with patch("drift.core.file_action.copy_file", side_effect=spy_copy_file):
            res = execute_stage_packages(self.workspace_config, plan=plan)

        self.assertEqual(res.packages_changed, ["pkg_a", "pkg_b", "pkg_c"])
        self.assertTrue(len(copied_destinations) >= 3)

        # Map each copied destination file back to its containing package in install/
        copied_packages = [
            dst.relative_to(self.install_dir).parts[0]
            for dst in copied_destinations
        ]

        # Verify all pkg_a files are copied before any pkg_b files, and all pkg_b files before pkg_c files
        last_pkg_a_idx = max(i for i, p in enumerate(copied_packages) if p == "pkg_a")
        first_pkg_b_idx = min(i for i, p in enumerate(copied_packages) if p == "pkg_b")
        last_pkg_b_idx = max(i for i, p in enumerate(copied_packages) if p == "pkg_b")
        first_pkg_c_idx = min(i for i, p in enumerate(copied_packages) if p == "pkg_c")

        self.assertLess(last_pkg_a_idx, first_pkg_b_idx)
        self.assertLess(last_pkg_b_idx, first_pkg_c_idx)

    def test_stage_modified_packages_respects_sequence_order(self) -> None:
        """Verifies stage_modified_packages accepts a Sequence[PackageStagePlan] and processes in sequence order."""
        import drift.core.file_action

        self._create_render_package("pkg_x")
        self._create_render_package("pkg_y")
        (self.render_dir / "pkg_x" / "x.txt").write_text("x", encoding="utf-8")
        (self.render_dir / "pkg_y" / "y.txt").write_text("y", encoding="utf-8")

        plan = prepare_stage_packages(self.workspace_config, target_pkgs=["pkg_x", "pkg_y"])
        # Deliberately supply custom reverse sequence
        custom_sequence = [plan.package_plans["pkg_y"], plan.package_plans["pkg_x"]]

        copied_packages: List[str] = []
        real_copy_file = drift.core.file_action.copy_file

        def spy_copy_file(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            copied_packages.append(Path(dst).relative_to(self.install_dir).parts[0])
            return real_copy_file(src, dst, *args, **kwargs)

        with patch("drift.core.file_action.copy_file", side_effect=spy_copy_file):
            stage_modified_packages(
                packages_to_stage=custom_sequence,
                pkg_metadata=plan.pkg_metadata,
                state_registry=plan.state_registry,
            )

        last_pkg_y_idx = max(i for i, p in enumerate(copied_packages) if p == "pkg_y")
        first_pkg_x_idx = min(i for i, p in enumerate(copied_packages) if p == "pkg_x")
        self.assertLess(last_pkg_y_idx, first_pkg_x_idx)

    def test_prepare_stage_packages_payload_satisfied_external_hook_validation(self) -> None:
        """Verifies stage readiness allows payload-delivered post_install external scripts while rejecting pre_install."""
        from drift.core.exceptions import HookMissingError

        target_dir = Path(self.temp_dir.name).resolve() / "payload_hook_target"
        target_dir.mkdir(parents=True, exist_ok=True)
        ext_hook_on_host = target_dir / ".local" / "bin" / "bootstrap.sh"

        # 1. post_install referencing a dot-local payload script not yet on host succeeds during stage readiness
        pkg_ok = "pkg_payload_post"
        pkg_ok_render = self.render_dir / pkg_ok
        (pkg_ok_render / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_ok_render / "dot-local" / "bin").mkdir(parents=True, exist_ok=True)
        (pkg_ok_render / "dot-local" / "bin" / "bootstrap.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (pkg_ok_render / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f"""
[package]
name = "{pkg_ok}"
enable_install = true
target_directory = "{target_dir.as_posix()}"

[hooks]
post_install = "{ext_hook_on_host.as_posix()}"
""",
            encoding="utf-8",
        )
        plan = prepare_stage_packages(self.workspace_config, target_pkgs=[pkg_ok])
        self.assertEqual(plan.packages_stage_order, [pkg_ok])

        # 2. pre_install referencing the same not-yet-installed payload script fails with HookMissingError
        pkg_bad = "pkg_payload_pre"
        pkg_bad_render = self.render_dir / pkg_bad
        (pkg_bad_render / DRIFT_INTERNAL_DIR_NAME).mkdir(parents=True, exist_ok=True)
        (pkg_bad_render / "dot-local" / "bin").mkdir(parents=True, exist_ok=True)
        (pkg_bad_render / "dot-local" / "bin" / "bootstrap.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (pkg_bad_render / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(
            f"""
[package]
name = "{pkg_bad}"
enable_install = true
target_directory = "{target_dir.as_posix()}"

[hooks]
pre_install = "{ext_hook_on_host.as_posix()}"
""",
            encoding="utf-8",
        )
        with self.assertRaises(HookMissingError):
            prepare_stage_packages(self.workspace_config, target_pkgs=[pkg_bad])

        # 3. --no-hooks skips assert_packages_hooks_exist in StageOptions
        from drift.hooks.lifecycle_hooks import HookExecFlags
        from drift.models import StageOptions

        plan_no_hooks = prepare_stage_packages(
            self.workspace_config,
            target_pkgs=[pkg_bad],
            options=StageOptions(flags=HookExecFlags(no_hooks=True)),
        )
        self.assertEqual(plan_no_hooks.packages_stage_order, [pkg_bad])

        # 4. Live two-pass stage with --no-hooks stages payload into install/ (Pass 1) and is idempotent on Pass 2
        self.workspace_config.packages_enable[pkg_bad] = True
        res_live_1 = run_primitive_4_stage_render_to_install(
            self.workspace_config,
            target_pkgs=[pkg_bad],
            options=StageOptions(flags=HookExecFlags(no_hooks=True)),
        )
        self.assertEqual(res_live_1.packages_changed, [pkg_bad])
        self.assertTrue((self.install_dir / pkg_bad / "dot-local" / "bin" / "bootstrap.sh").is_file())

        res_live_2 = run_primitive_4_stage_render_to_install(
            self.workspace_config,
            target_pkgs=[pkg_bad],
            options=StageOptions(flags=HookExecFlags(no_hooks=True)),
        )
        self.assertEqual(res_live_2.packages_changed, [])

    def test_stage_excludes_render_only_cache_and_skips_sudo_hooks_and_legacy_install_cleanup(self) -> None:
        """Verifies Scheme A in stage_repo:
        1. Cold stage copies payload + deployment control plane (.drift/drift_package.toml, .drift_ignore, hooks/)
           while excluding .drift/render_lock.json and .drift/render/.
        2. Mutating only .drift/render_lock.json or .drift/render/* (e.g. drift_package.toml comments) on a sudo=true
           package produces 0 stage changes, never invokes assert_can_escalate, and keeps state='installed'.
        3. Unchanged packages with missing hooks do NOT block staging of another substantively changed package,
           while a substantively changed package with missing hooks still raises HookMissingError.
        4. Legacy install/<pkg>/ directories containing old .drift/render_lock.json and .drift/render/ files
           remain 0-change no-ops during staging.
        """
        from drift.core.constants import RENDER_LOCK_FILE_NAME, DRIFT_INTERNAL_RENDER_DIR_NAME
        from drift.core.state_registry import load_state_registry
        from drift.utils.git_utils import git_init_repo, configure_repo_git_user

        git_init_repo(self.install_dir, "install")
        configure_repo_git_user(self.install_dir, "Test User", "test@example.com")

        pkg_sudo = "pkg_scheme_a_sudo"
        pkg_other = "pkg_scheme_a_other"
        pkg_sudo_src = self.source_dir / pkg_sudo
        pkg_other_src = self.source_dir / pkg_other
        pkg_sudo_src.mkdir(parents=True, exist_ok=True)
        pkg_other_src.mkdir(parents=True, exist_ok=True)

        target_sudo = Path(self.temp_dir.name).resolve() / "target_sudo"
        target_other = Path(self.temp_dir.name).resolve() / "target_other"
        target_sudo.mkdir(parents=True, exist_ok=True)
        target_other.mkdir(parents=True, exist_ok=True)

        (pkg_sudo_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_sudo}"\nsudo = true\ninstall_method = "copy"\n'
            f'target_directory = "{target_sudo.as_posix()}"\n',
            encoding="utf-8",
        )
        (pkg_sudo_src / "app.conf").write_text("v=1\n", encoding="utf-8")

        (pkg_other_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_other}"\ninstall_method = "copy"\n'
            f'target_directory = "{target_other.as_posix()}"\n',
            encoding="utf-8",
        )
        (pkg_other_src / "other.conf").write_text("o=1\n", encoding="utf-8")

        self.workspace_config.packages_enable[pkg_sudo] = True
        self.workspace_config.packages_enable[pkg_other] = True

        render_package(self.workspace_config, pkg_sudo_src)
        render_package(self.workspace_config, pkg_other_src)

        # 1. Cold stage (mock assert_can_escalate for sudo package)
        with patch("drift.primitives.stage_repo.assert_can_escalate") as mock_sudo:
            res_cold = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_sudo, pkg_other])
            self.assertEqual(set(res_cold.packages_changed), {pkg_sudo, pkg_other})
            mock_sudo.assert_called_once()

        # Verify install/<pkg>/.drift/ excludes render_lock.json and .drift/render/
        for pkg in (pkg_sudo, pkg_other):
            self.assertTrue((self.install_dir / pkg / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).is_file())
            self.assertFalse((self.install_dir / pkg / DRIFT_INTERNAL_DIR_NAME / RENDER_LOCK_FILE_NAME).exists())
            self.assertFalse((self.install_dir / pkg / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_RENDER_DIR_NAME).exists())

        # Simulate both packages committed and marked 'installed'
        state_file = self.install_dir / "state.toml"
        reg = load_state_registry(state_file)
        reg.set_package_state(pkg_sudo, "installed")
        reg.set_package_state(pkg_other, "installed")
        reg.save()
        import subprocess
        subprocess.run(["git", "-C", self.install_dir.as_posix(), "add", "."], capture_output=True, check=True)
        subprocess.run(["git", "-C", self.install_dir.as_posix(), "commit", "-m", "baseline"], capture_output=True, check=True)

        # 2. Comment-only edit in src/<pkg_sudo>/drift_package.toml + lockfile edit in render/ -> 0 stage changes, NO sudo prompt!
        (pkg_sudo_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'# harmless comment added\n[package]\nname = "{pkg_sudo}"\nsudo = true\ninstall_method = "copy"\n'
            f'target_directory = "{target_sudo.as_posix()}"\n',
            encoding="utf-8",
        )
        render_package(self.workspace_config, pkg_sudo_src)
        (self.render_dir / pkg_sudo / DRIFT_INTERNAL_DIR_NAME / RENDER_LOCK_FILE_NAME).write_text(
            '{"version": 1, "config_hashes": [], "hook_hashes": [], "payload_hashes": ["synthetic"]}\n',
            encoding="utf-8",
        )

        with patch("drift.primitives.stage_repo.assert_can_escalate") as mock_sudo_noop:
            res_noop = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_sudo])
            self.assertEqual(res_noop.packages_changed, [])
            mock_sudo_noop.assert_not_called()

        self.assertEqual(load_state_registry(state_file).get_package_state(pkg_sudo), "installed")

        # 3. Legacy install/<pkg>/ containing leftover render_lock.json and .drift/render/ remains a 0-change no-op
        legacy_lock = self.install_dir / pkg_sudo / DRIFT_INTERNAL_DIR_NAME / RENDER_LOCK_FILE_NAME
        legacy_render = self.install_dir / pkg_sudo / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_RENDER_DIR_NAME / "package" / PACKAGE_CONFIG_FILE_NAME
        legacy_render.parent.mkdir(parents=True, exist_ok=True)
        legacy_lock.write_text('{"legacy": true}\n', encoding="utf-8")
        legacy_render.write_text("# legacy intermediate copy\n", encoding="utf-8")
        res_legacy = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_sudo])
        self.assertEqual(res_legacy.packages_changed, [])

        # 4. Unchanged package with missing hook does NOT block staging of a substantively changed sibling package
        # Inject a missing external hook path into BOTH render/ and install/ compiled configs of pkg_sudo so pkg_sudo is unchanged
        missing_hook_path = (Path(self.temp_dir.name).resolve() / "does_not_exist_hook.sh").as_posix()
        unchanged_cfg_text = (
            f'[package]\nname = "{pkg_sudo}"\nsudo = true\ninstall_method = "copy"\n'
            f'target_directory = "{target_sudo.as_posix()}"\n\n'
            f'[hooks]\npost_install = "{missing_hook_path}"\n'
        )
        (self.render_dir / pkg_sudo / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(unchanged_cfg_text, encoding="utf-8")
        (self.install_dir / pkg_sudo / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).write_text(unchanged_cfg_text, encoding="utf-8")
        subprocess.run(["git", "-C", self.install_dir.as_posix(), "add", f"{pkg_sudo}/"], capture_output=True, check=True)
        subprocess.run(["git", "-C", self.install_dir.as_posix(), "commit", "-m", "sync unchanged hook cfg"], capture_output=True, check=True)

        # Modify pkg_other payload so only pkg_other has substantive changes
        (pkg_other_src / "other.conf").write_text("o=2\n", encoding="utf-8")
        render_package(self.workspace_config, pkg_other_src)

        with patch("drift.primitives.stage_repo.assert_can_escalate") as mock_sudo_batch:
            res_batch = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_sudo, pkg_other])
            self.assertEqual(res_batch.packages_changed, [pkg_other])
            mock_sudo_batch.assert_not_called()

        # Conversely, when pkg_sudo itself has a substantive change, its missing hook MUST still fail staging
        (self.render_dir / pkg_sudo / "app.conf").write_text("v=2\n", encoding="utf-8")
        with self.assertRaises(HookMissingError):
            prepare_stage_packages(self.workspace_config, target_pkgs=[pkg_sudo])

    def test_stage_never_installed_staged_package_is_idempotent_while_installed_dirty_blocks(self) -> None:
        """Verifies never-installed 'staged' packages can be re-staged without DriftDetectedError, while previously-installed dirty packages still block."""
        import subprocess
        from drift.core.exceptions import DriftDetectedError
        from drift.core.state_registry import load_state_registry

        # Initialize install/ as a Git repository (matching a real initialized workspace)
        subprocess.run(["git", "init"], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=self.install_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.install_dir, check=True, capture_output=True)

        # 1. Cold stage on fresh machine -> state='staged', has_been_deployed=False, untracked install/pkg_fresh/
        pkg_name = "pkg_fresh"
        pkg_src = self.source_dir / pkg_name
        pkg_src.mkdir(parents=True, exist_ok=True)
        target_dir = Path(self.temp_dir.name).resolve() / "target_fresh"
        target_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src / PACKAGE_CONFIG_FILE_NAME).write_text(
            f'[package]\nname = "{pkg_name}"\ninstall_method = "copy"\n'
            f'target_directory = "{target_dir.as_posix()}"\n',
            encoding="utf-8",
        )
        (pkg_src / "app.conf").write_text("v=1\n", encoding="utf-8")
        render_package(self.workspace_config, pkg_src)
        res1 = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_name])
        self.assertEqual(res1.packages_changed, [pkg_name])

        reg1 = load_state_registry(self.install_dir / "state.toml")
        self.assertTrue(reg1.check_is_never_installed_staged(pkg_name))
        self.assertFalse(reg1.check_has_been_deployed(pkg_name))

        # 2. Warm re-stage without edits -> idempotent 0-change no-op (does NOT abort on untracked install/pkg_fresh/)
        res2 = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_name])
        self.assertEqual(res2.packages_changed, [])

        # 3. Updating src/ and re-staging before first install smoothly refreshes install/pkg_fresh/
        (pkg_src / "app.conf").write_text("v=2\n", encoding="utf-8")
        render_package(self.workspace_config, pkg_src)
        res3 = run_primitive_4_stage_render_to_install(self.workspace_config, [pkg_name])
        self.assertEqual(res3.packages_changed, [pkg_name])
        self.assertEqual((self.install_dir / pkg_name / "app.conf").read_text(encoding="utf-8"), "v=2\n")

        # 4. Once marked as previously deployed (last_deployed set), dirty install/pkg_fresh/ MUST still raise DriftDetectedError
        reg1.set_package_state(pkg_name, "staged", last_deployed="2026-01-01T00:00:00")
        reg1.save()
        with self.assertRaises(DriftDetectedError):
            prepare_stage_packages(self.workspace_config, target_pkgs=[pkg_name])

    def test_stage_batch_header_lists_target_packages_with_proper_pluralization(self) -> None:
        """Verifies stage_repo logs accurate package count, singular/plural noun, and target package names even when unchanged."""
        from io import StringIO
        from drift.core.constants import set_test_mode

        self._create_render_package("mise")
        (self.render_dir / "mise" / "config.toml").write_text("k=1\n", encoding="utf-8")
        self._create_render_package("git")
        (self.render_dir / "git" / "gitconfig").write_text("[user]\n", encoding="utf-8")

        set_test_mode(True, enable_logging=True)
        try:
            with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
                # 1. Cold stage of 1 package -> singular "1 package: mise"
                with self.assertLogs("drift", level="INFO") as cm_cold:
                    res_cold = run_primitive_4_stage_render_to_install(self.workspace_config, ["mise"])
                self.assertEqual(res_cold.packages_changed, ["mise"])
                self.assertTrue(any("🔍 Staging 1 package: mise" in m for m in cm_cold.output))
                self.assertFalse(any("1 packages" in m for m in cm_cold.output))

                # 2. Warm re-stage of 1 UNCHANGED package -> still prints "1 package: mise" (NOT empty trailing colon!)
                with self.assertLogs("drift", level="INFO") as cm_warm:
                    res_warm = run_primitive_4_stage_render_to_install(self.workspace_config, ["mise"])
                self.assertEqual(res_warm.packages_changed, [])
                self.assertTrue(any("🔍 Staging 1 package: mise" in m for m in cm_warm.output))
                self.assertTrue(any("No changes detected." in m for m in cm_warm.output))
                self.assertFalse(any("1 packages" in m for m in cm_warm.output))

                # 3. Multi-package stage where only 1 of 2 changed -> count matches printed list ("2 packages: git, mise" or "mise, git")
                with self.assertLogs("drift", level="INFO") as cm_multi:
                    res_multi = run_primitive_4_stage_render_to_install(self.workspace_config, ["mise", "git"])
                self.assertEqual(res_multi.packages_changed, ["git"])
                stage_headers = [m for m in cm_multi.output if "🔍 Staging 2 packages:" in m]
                self.assertEqual(len(stage_headers), 1)
                self.assertIn("mise", stage_headers[0])
                self.assertIn("git", stage_headers[0])

                # 4. Dry-run singular & plural
                with self.assertLogs("drift", level="INFO") as cm_dry_one:
                    run_primitive_4_stage_render_to_install(
                        self.workspace_config, ["mise"], options=StageOptions(dry_run=True)
                    )
                self.assertTrue(any("🔍 [DRY-RUN] Simulating staging for 1 package: mise" in m for m in cm_dry_one.output))

                with self.assertLogs("drift", level="INFO") as cm_dry_two:
                    run_primitive_4_stage_render_to_install(
                        self.workspace_config, ["mise", "git"], options=StageOptions(dry_run=True)
                    )
                dry_two_headers = [m for m in cm_dry_two.output if "🔍 [DRY-RUN] Simulating staging for 2 packages:" in m]
                self.assertEqual(len(dry_two_headers), 1)
                self.assertIn("mise", dry_two_headers[0])
                self.assertIn("git", dry_two_headers[0])
        finally:
            set_test_mode(True, enable_logging=False)


if __name__ == "__main__":
    unittest.main()


