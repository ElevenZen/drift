import unittest
import os
import io
import tempfile
import subprocess
from pathlib import Path
from unittest.mock import patch, MagicMock
from drift.config.workspace_config import WorkspaceConfig, WorkspaceSectionConfig
from drift.primitives.workspace_diff import run_primitive_15_workspace_diff

# Disable interactive pagers during tests to prevent blocking and pop-up windows.
os.environ["PAGER"] = "cat"
os.environ["GIT_PAGER"] = "cat"

class TestDiff(unittest.TestCase):
    def setUp(self):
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
            
        self.workspace_config = WorkspaceConfig(
            drift_root=self.drift_root,
            workspace=WorkspaceSectionConfig(
                default_target_directory=self.system_target_dir,
            ),
            packages_enable={"pkg_a": True}
        )
        
        # Initialize Git in render and install
        for d in [self.render_dir, self.install_dir]:
            subprocess.run(["git", "init"], cwd=d, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=d, capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=d, capture_output=True, check=True)
            subprocess.run(["git", "config", "core.autocrlf", "false"], cwd=d, capture_output=True, check=True)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_diff_template(self):
        """Verifies Diff A (Template Evolution)."""
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"')
        (pkg_src_dir / "file.txt").write_text("initial content")
        
        from drift.primitives.render_repo import run_primitive_2_render_packages, run_primitive_3_commit_render_repo
        
        # 1. Render and Commit
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_3_commit_render_repo(self.workspace_config, "initial render")
        
        # 2. Modify Template
        (pkg_src_dir / "file.txt").write_text("modified content")
        
        from drift.models import WorkspaceDiffType
        # 3. Run Diff A
        with io.StringIO() as stdout, patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.TEMPLATE)
            self.assertIn("modified content", stdout.getvalue())

    def test_diff_system(self):
        """Verifies Diff B (System Drift)."""
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"')
        (pkg_src_dir / "file.txt").write_text("content")
        
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install, run_primitive_6_commit_install_repo
        from drift.models import WorkspaceDiffType
        
        # 1. Full Deploy
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        run_primitive_6_commit_install_repo(self.workspace_config, "initial install")
        
        # 2. Drift System
        (self.system_target_dir / "file.txt").write_text("drifted content")
        
        # 3. Run Diff B
        with io.StringIO() as stdout, patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.SYSTEM)
            self.assertIn("drifted content", stdout.getvalue())

    def test_diff_pending(self):
        """Verifies Diff Δ (Pending Delta)."""
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"')
        (pkg_src_dir / "file.txt").write_text("content")
        
        from drift.primitives.render_repo import run_primitive_2_render_packages
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install, run_primitive_6_commit_install_repo
        from drift.models import WorkspaceDiffType
        
        # 1. Full Deploy
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        run_primitive_6_commit_install_repo(self.workspace_config, "initial install")
        
        # 2. Modify Template (Ready to be staged/deployed)
        (pkg_src_dir / "file.txt").write_text("new version content")
        
        # 3. Run Diff Δ
        with io.StringIO() as stdout, patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.PENDING)
            self.assertIn("new version content", stdout.getvalue())

    def test_diff_managed_config_files(self):
        """Verifies changes to drift_package.toml appear in Template and Pending diffs."""
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"\n')
        (pkg_src_dir / "file.txt").write_text("content\n")

        from drift.primitives.render_repo import run_primitive_2_render_packages, run_primitive_3_commit_render_repo
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install, run_primitive_6_commit_install_repo
        from drift.models import WorkspaceDiffType

        # 1. Full Deploy and commit
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_3_commit_render_repo(self.workspace_config, "initial render")
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        run_primitive_6_commit_install_repo(self.workspace_config, "initial install")

        # 2. Modify drift_package.toml in src/
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="symlink"\n')

        # 3. Diff A (Template Evolution) should show change in drift_package.toml
        with io.StringIO() as stdout, patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.TEMPLATE)
            out = stdout.getvalue()
            self.assertIn("drift_package.toml", out)
            self.assertIn("install_method", out)
            self.assertIn("symlink", out)

        # 4. Diff Δ (Pending Delta) should show change in drift_package.toml
        with io.StringIO() as stdout, patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.PENDING)
            out = stdout.getvalue()
            self.assertIn("drift_package.toml", out)
            self.assertIn("install_method", out)
            self.assertIn("symlink", out)

    def test_diff_pending_clean_after_stage_and_install(self):
        """Verifies 1:1 structural fidelity between render/ and install/ produces empty Pending diff."""
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"\n')
        (pkg_src_dir / "file.txt").write_text("content\n")

        from drift.primitives.render_repo import run_primitive_2_render_packages, run_primitive_3_commit_render_repo
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install, run_primitive_6_commit_install_repo
        from drift.models import WorkspaceDiffType

        # 1. Full Deploy and commit
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_3_commit_render_repo(self.workspace_config, "initial render")
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        run_primitive_6_commit_install_repo(self.workspace_config, "initial install")

        # Verify 1:1 structural fidelity for payload + deployment control plane (excluding render-only cache/intermediate artifacts)
        from drift.utils.file_inspect import tree_files, is_render_only_control_path
        expected_install_files = [
            p for p in tree_files(self.render_dir / pkg)
            if not is_render_only_control_path(p)
        ]
        self.assertEqual(tree_files(self.install_dir / pkg), expected_install_files)
        self.assertFalse((self.install_dir / pkg / ".drift" / "render_lock.json").exists())
        self.assertFalse((self.install_dir / pkg / ".drift" / "render").exists())

        # 2. Diff Δ should be completely empty
        with io.StringIO() as stdout, patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.PENDING)
            out = stdout.getvalue()
            self.assertNotIn("diff --git", out)

    def test_diff_enum_types(self):
        """Verifies run_primitive_15_workspace_diff accepts WorkspaceDiffType enum members."""
        from drift.models import WorkspaceDiffType
        with io.StringIO() as stdout, patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.PENDING)
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.TEMPLATE)
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.SYSTEM)

    def test_invalid_diff_type_casting(self):
        """Verifies invalid diff_type strings fail with ValueError during cast."""
        from drift.models import WorkspaceDiffType
        with self.assertRaises(ValueError):
            WorkspaceDiffType("invalid_type")

    @patch("drift.primitives.workspace_diff.launch_side_by_side_editor")
    def test_diff_side_by_side_template_evolution(self, mock_launch: MagicMock) -> None:
        """Verifies run_primitive_15_workspace_diff with side_by_side=True extracts HEAD and calls launch_side_by_side_editor."""
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"')
        (pkg_src_dir / "file.txt").write_text("initial content")

        from drift.primitives.render_repo import run_primitive_2_render_packages, run_primitive_3_commit_render_repo
        from drift.models import WorkspaceDiffType

        # 1. Render and commit
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_3_commit_render_repo(self.workspace_config, "initial render")

        # 2. Modify template
        (pkg_src_dir / "file.txt").write_text("modified content")

        captured_pairs = []

        def side_effect(pairs):
            for l, r in pairs:
                captured_pairs.append((l.read_text(encoding="utf-8"), r))

        mock_launch.side_effect = side_effect

        # 3. Run Diff A with side_by_side=True
        run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.TEMPLATE, side_by_side=True)
        mock_launch.assert_called_once()
        self.assertEqual(len(captured_pairs), 1)
        left_content, right = captured_pairs[0]
        self.assertEqual(right, self.render_dir / pkg / "file.txt")
        self.assertEqual(left_content, "initial content")

    @patch("drift.primitives.workspace_diff.launch_side_by_side_editor")
    def test_diff_side_by_side_pending_delta(self, mock_launch: MagicMock) -> None:
        """Verifies run_primitive_15_workspace_diff with side_by_side=True pairs install and render files."""
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"')
        (pkg_src_dir / "file.txt").write_text("content v1")

        from drift.primitives.render_repo import run_primitive_2_render_packages, run_primitive_3_commit_render_repo
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install, run_primitive_6_commit_install_repo
        from drift.models import WorkspaceDiffType

        # 1. Full Deploy
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_3_commit_render_repo(self.workspace_config, "initial render")
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        run_primitive_6_commit_install_repo(self.workspace_config, "initial install")

        # 2. Modify Template
        (pkg_src_dir / "file.txt").write_text("content v2")

        # 3. Run Diff Δ with side_by_side=True
        run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.PENDING, side_by_side=True)
        mock_launch.assert_called_once()
        pairs = mock_launch.call_args[0][0]
        self.assertEqual(len(pairs), 1)
        left, right = pairs[0]
        self.assertEqual(left, self.install_dir / pkg / "file.txt")
        self.assertEqual(right, self.render_dir / pkg / "file.txt")

    def test_diff_side_by_side_unset_editor_raises_error(self) -> None:
        """Verifies run_primitive_15_workspace_diff with side_by_side=True raises RuntimeError if EDITOR is unset."""
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"')
        (pkg_src_dir / "file.txt").write_text("content v1")

        from drift.primitives.render_repo import run_primitive_2_render_packages, run_primitive_3_commit_render_repo
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install, run_primitive_6_commit_install_repo
        from drift.models import WorkspaceDiffType

        # 1. Full Deploy
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_3_commit_render_repo(self.workspace_config, "initial render")
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        run_primitive_6_commit_install_repo(self.workspace_config, "initial install")

        # 2. Modify Template so diff exists
        (pkg_src_dir / "file.txt").write_text("content v2")

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.PENDING, side_by_side=True)
            self.assertIn("Environment variable $VISUAL or $EDITOR is not set", str(ctx.exception))


    def test_diff_excludes_temporary_files_in_pending(self) -> None:
        """Verifies editor temporary and OS metadata files are excluded from Pending diff."""
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"\n')
        (pkg_src_dir / "file.txt").write_text("v1\n")

        from drift.primitives.render_repo import run_primitive_2_render_packages, run_primitive_3_commit_render_repo
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install, run_primitive_6_commit_install_repo
        from drift.models import WorkspaceDiffType

        # 1. Full Deploy
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_3_commit_render_repo(self.workspace_config, "initial render")
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        run_primitive_6_commit_install_repo(self.workspace_config, "initial install")

        # 2. Add editor temp files in install and render
        (self.install_dir / pkg / "#file.txt#").write_text("emacs auto save")
        (self.install_dir / pkg / ".#file.txt").write_text("emacs lock")
        (self.install_dir / pkg / "file.txt~").write_text("backup")
        (self.install_dir / pkg / ".file.txt.swp").write_text("vim swap")
        (self.install_dir / pkg / ".DS_Store").write_text("os metadata")

        # 3. Modify actual file
        (pkg_src_dir / "file.txt").write_text("v2\n")

        # 4. Run Diff Δ
        with io.StringIO() as stdout, patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.PENDING)
            out = stdout.getvalue()
            self.assertIn("v2", out)
            self.assertNotIn("#file.txt#", out)
            self.assertNotIn(".#file.txt", out)
            self.assertNotIn("file.txt~", out)
            self.assertNotIn(".file.txt.swp", out)
            self.assertNotIn(".DS_Store", out)

    @patch("drift.primitives.workspace_diff.launch_side_by_side_editor")
    def test_diff_side_by_side_excludes_temporary_files(self, mock_launch: MagicMock) -> None:
        """Verifies side-by-side diff pairs exclude editor temporary and OS metadata files."""
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"\n')
        (pkg_src_dir / "file.txt").write_text("v1\n")

        from drift.primitives.render_repo import run_primitive_2_render_packages, run_primitive_3_commit_render_repo
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install, run_primitive_6_commit_install_repo
        from drift.models import WorkspaceDiffType

        # 1. Full Deploy
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_3_commit_render_repo(self.workspace_config, "initial render")
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        run_primitive_6_commit_install_repo(self.workspace_config, "initial install")

        # 2. Add editor temp files in install/
        (self.install_dir / pkg / "#file.txt#").write_text("emacs auto save")
        (self.install_dir / pkg / ".DS_Store").write_text("os metadata")

        # 3. Modify template
        (pkg_src_dir / "file.txt").write_text("v2\n")

        # 4. Run Diff Δ with side_by_side=True
        run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.PENDING, side_by_side=True)
        mock_launch.assert_called_once()
        pairs = mock_launch.call_args[0][0]
        self.assertEqual(len(pairs), 1)
        left, right = pairs[0]
        self.assertEqual(left, self.install_dir / pkg / "file.txt")
        self.assertEqual(right, self.render_dir / pkg / "file.txt")

    def test_execute_diff_fails_fast_when_workspace_structure_broken(self) -> None:
        """Verifies execute_diff fails with ConfigError and hints 'drift repair' when workspace structure is broken."""
        from drift.cli.actions import execute_diff
        from drift.core.constants import PACKAGE_CONFIG_FILE_NAME
        from drift.core.exceptions import ConfigError
        from drift.primitives.workspace_init import init_drift_workspace

        init_drift_workspace(self.drift_root, force=True)

        # Put a legacy root metadata file in render/pkg_a
        pkg_render = self.render_dir / "pkg_a"
        pkg_render.mkdir(parents=True, exist_ok=True)
        (pkg_render / PACKAGE_CONFIG_FILE_NAME).write_text("[package]\n", encoding="utf-8")

        with self.assertRaises(ConfigError) as ctx:
            execute_diff(self.drift_root)
        self.assertIn("drift repair", str(ctx.exception))
        self.assertIn("Package Metadata Structure", str(ctx.exception))

    def test_get_pending_delta_worklist_with_generator(self) -> None:
        """Verifies get_pending_delta_worklist accepts unmaterialized generator expressions."""
        from drift.primitives.workspace_diff import get_pending_delta_worklist

        (self.render_dir / "pkg_a").mkdir(parents=True, exist_ok=True)
        (self.install_dir / "pkg_a").mkdir(parents=True, exist_ok=True)

        pkg_gen = (p for p in ["pkg_a", "nonexistent"])
        to_diff, new_pkgs, orphan_pkgs = get_pending_delta_worklist(self.workspace_config, pkg_gen)
        self.assertEqual(len(to_diff), 1)
        self.assertEqual(to_diff[0][0], "pkg_a")
        self.assertEqual(new_pkgs, [])
        self.assertEqual(orphan_pkgs, [])

    def test_pending_delta_diff_filters_out_concrete_directories(self) -> None:
        """Verifies pending delta diff collectors ignore intermediate directory items from compare_folders."""
        from drift.primitives.workspace_diff import (
            collect_pending_delta_pairs,
            collect_pending_folder_diff_details,
        )

        pkg = "pkg_a"
        render_pkg = self.render_dir / pkg
        install_pkg = self.install_dir / pkg

        # Create nested directory tree with file in render
        nested_file = render_pkg / "nested" / "sub" / "deep" / "file.txt"
        nested_file.parent.mkdir(parents=True, exist_ok=True)
        nested_file.write_text("deep render content\n")

        # Create directory with file in install to be deleted
        obsolete_file = install_pkg / "obsolete" / "old.txt"
        obsolete_file.parent.mkdir(parents=True, exist_ok=True)
        obsolete_file.write_text("obsolete content\n")

        # 1. Verify side-by-side visual diff pairs do not create directories as files or crash with NotADirectoryError
        with tempfile.TemporaryDirectory() as td:
            pairs = collect_pending_delta_pairs(self.workspace_config, [pkg], Path(td))
            self.assertEqual(len(pairs), 2)
            for left, right in pairs:
                self.assertFalse(left.is_dir(), f"Left path {left} must be a file, not a directory")
                self.assertFalse(right.is_dir(), f"Right path {right} must be a file, not a directory")

        # 2. Verify structured file diff details list only files, not directory nodes
        details = collect_pending_folder_diff_details(self.workspace_config, pkg)
        paths = [d.path for d in details]
        self.assertIn("pkg_a/nested/sub/deep/file.txt", paths)
        self.assertIn("pkg_a/obsolete/old.txt", paths)
        self.assertNotIn("pkg_a/nested", paths)
        self.assertNotIn("pkg_a/nested/sub", paths)
        self.assertNotIn("pkg_a/nested/sub/deep", paths)
        self.assertNotIn("pkg_a/obsolete", paths)

    def test_diff_preserves_user_render_lock_file(self) -> None:
        """Verifies that user configuration files named render_lock.json outside .drift/
        are included in diffs, while internal .drift/render_lock.json is excluded.
        """
        pkg = "pkg_a"
        pkg_src_dir = self.source_dir / pkg
        pkg_src_dir.mkdir(parents=True, exist_ok=True)
        (pkg_src_dir / "drift_package.toml").write_text(f'[package]\nname="{pkg}"\ninstall_method="copy"\n')
        # User config file named render_lock.json
        user_conf_lock = pkg_src_dir / "custom" / "render_lock.json"
        user_conf_lock.parent.mkdir(parents=True, exist_ok=True)
        user_conf_lock.write_text('{"user_config": 1}\n')

        from drift.primitives.render_repo import run_primitive_2_render_packages, run_primitive_3_commit_render_repo
        from drift.primitives.stage_repo import run_primitive_4_stage_render_to_install
        from drift.primitives.install_repo import run_primitive_5_install, run_primitive_6_commit_install_repo
        from drift.core.constants import DRIFT_INTERNAL_DIR_NAME, RENDER_LOCK_FILE_NAME
        from drift.models import WorkspaceDiffType

        # 1. Full Deploy and commit
        run_primitive_2_render_packages(self.workspace_config)
        run_primitive_3_commit_render_repo(self.workspace_config, "initial render")
        run_primitive_4_stage_render_to_install(self.workspace_config)
        run_primitive_5_install(self.workspace_config)
        run_primitive_6_commit_install_repo(self.workspace_config, "initial install")

        # 2. Modify both user render_lock.json and internal .drift/render_lock.json
        user_conf_lock.write_text('{"user_config": 2}\n')
        internal_lock = self.render_dir / pkg / DRIFT_INTERNAL_DIR_NAME / RENDER_LOCK_FILE_NAME
        internal_lock.write_text('{"internal_state": "changed"}\n')

        # 3. Diff Δ (Pending Delta) must display user render_lock.json, but NOT .drift/render_lock.json
        with io.StringIO() as stdout, patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.PENDING)
            out = stdout.getvalue()
            self.assertIn("custom/render_lock.json", out)
            self.assertIn("user_config", out)
            self.assertNotIn(".drift/render_lock.json", out)
            self.assertNotIn("internal_state", out)

        # 4. Diff Δ with stat=True must also display custom/render_lock.json and exclude .drift/render_lock.json
        with io.StringIO() as stdout, patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()):
            run_primitive_15_workspace_diff(self.workspace_config, diff_type=WorkspaceDiffType.PENDING, stat=True)
            stat_out = stdout.getvalue()
            self.assertIn("custom/render_lock.json", stat_out)
            self.assertNotIn(".drift/render_lock.json", stat_out)

    def test_extract_paths_from_diff_header_corner_cases(self) -> None:
        """Verifies extract_paths_from_diff_header handles git, no-index, quotes, and ANSI color codes."""
        from drift.primitives.workspace_diff import extract_paths_from_diff_header

        # 1. Standard `diff --git` with `a/` and `b/` prefixes
        self.assertEqual(
            extract_paths_from_diff_header("diff --git a/pkg_a/file.txt b/pkg_a/file.txt"),
            ("pkg_a/file.txt", "pkg_a/file.txt"),
        )
        # 2. `diff --no-index` without `a/` or `b/` prefixes
        self.assertEqual(
            extract_paths_from_diff_header("diff --no-index install/pkg_a/file.txt render/pkg_a/file.txt"),
            ("install/pkg_a/file.txt", "render/pkg_a/file.txt"),
        )
        # 3. Quoted paths containing spaces
        self.assertEqual(
            extract_paths_from_diff_header('diff --git "a/pkg_a/my file.txt" "b/pkg_a/my file.txt"'),
            ("pkg_a/my file.txt", "pkg_a/my file.txt"),
        )
        # 4. Leading and trailing ANSI color escape sequences
        self.assertEqual(
            extract_paths_from_diff_header("\x1b[1mdiff --git a/pkg_a/.drift/render_lock.json b/pkg_a/.drift/render_lock.json\x1b[m"),
            ("pkg_a/.drift/render_lock.json", "pkg_a/.drift/render_lock.json"),
        )
        # 5. Non-header line
        self.assertEqual(
            extract_paths_from_diff_header(" pkg_a/file.txt | 2 +-"),
            (None, None),
        )

    def test_is_stat_line_candidate_corner_cases(self) -> None:
        """Verifies is_stat_line_candidate across single-path, brace-compressed, and unbraced arrow formats."""
        from drift.primitives.workspace_diff import is_stat_line_candidate

        # 1. Single path format (repo `git diff --stat`)
        self.assertTrue(is_stat_line_candidate(" pkg_a/file.txt | 2 +-"))
        self.assertTrue(is_stat_line_candidate(" pkg_a/.drift/drift_package.toml | 1 +"))
        self.assertTrue(is_stat_line_candidate(" pkg_a/custom/render_lock.json | 1 +"))
        self.assertFalse(is_stat_line_candidate(" pkg_a/.drift/render_lock.json | 1 +"))
        self.assertFalse(is_stat_line_candidate(" pkg_a/.file.txt.swp | 1 +"))
        self.assertFalse(is_stat_line_candidate(" pkg_a/.DS_Store | 1 +"))

        # 2. Brace-compressed arrow format with spaces around `=>` (`{install => render}/...`)
        # Crucially verifies that the shared suffix after `}` is preserved on BOTH paths.
        self.assertTrue(is_stat_line_candidate(" {install => render}/pkg_a/file.txt | 2 +-"))
        self.assertTrue(is_stat_line_candidate(" {install => render}/pkg_a/custom/render_lock.json | 2 +-"))
        self.assertFalse(is_stat_line_candidate(" {install => render}/pkg_a/.drift/render_lock.json | 2 +-"))
        self.assertFalse(is_stat_line_candidate(" {install => render}/pkg_a/.DS_Store | 1 +"))
        self.assertFalse(is_stat_line_candidate(" pkg_a/{valid.txt => .valid.txt.swp} | 0"))
        self.assertFalse(is_stat_line_candidate(" pkg_a/{.valid.txt.swp => valid.txt} | 0"))

        # 3. Unbraced arrow format (`/dev/null => ...` or disjoint directories)
        self.assertTrue(is_stat_line_candidate(" /dev/null => render/pkg_a/file.txt | 1 +"))
        self.assertTrue(is_stat_line_candidate(" install/pkg_a/file.txt => /dev/null | 1 -"))
        self.assertFalse(is_stat_line_candidate(" /dev/null => render/pkg_a/.drift/render_lock.json | 1 +"))
        self.assertFalse(is_stat_line_candidate(" install/pkg_a/.drift/render_lock.json => /dev/null | 1 -"))
        self.assertFalse(is_stat_line_candidate(" /tmp/empty => render/pkg_a/.DS_Store | 1 +"))

        # 4. ANSI escape sequences, C-quoted Windows backslash paths, and summary footer lines
        self.assertFalse(is_stat_line_candidate("\x1b[32m {install => render}/pkg_a/.drift/render_lock.json\x1b[m | 2 +-"))
        self.assertFalse(is_stat_line_candidate(' .../render_lock.json" => "render\\\\pkg_a/.drift/render_lock.json" | 4 ++--'))
        self.assertTrue(is_stat_line_candidate(' .../render_lock.json" => "render\\\\pkg_a/custom/render_lock.json" | 2 +-'))
        self.assertTrue(is_stat_line_candidate(" 2 files changed, 4 insertions(+), 1 deletion(-)"))

    def test_filter_diff_output_patch_and_stat_corner_cases(self) -> None:
        """Verifies filter_diff_output handles single-chunk patches, multi-chunk patches, and --stat output."""
        from drift.primitives.workspace_diff import filter_diff_output

        # 1. Single-file patch containing ONLY an excluded lockfile -> filtered to empty string
        single_excluded_patch = (
            "\x1b[1mdiff --git a/pkg_a/.drift/render_lock.json b/pkg_a/.drift/render_lock.json\x1b[m\n"
            "index 1111111..2222222 100644\n"
            "--- a/pkg_a/.drift/render_lock.json\n"
            "+++ b/pkg_a/.drift/render_lock.json\n"
            "@@ -1 +1 @@\n"
            "-{}\n"
            '+{"a": 1}\n'
        )
        self.assertEqual(filter_diff_output(single_excluded_patch), "")

        # 2. Single-file patch containing a valid file -> preserved intact
        single_valid_patch = (
            "\x1b[1mdiff --git a/pkg_a/file.txt b/pkg_a/file.txt\x1b[m\n"
            "--- a/pkg_a/file.txt\n"
            "+++ b/pkg_a/file.txt\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        )
        self.assertEqual(filter_diff_output(single_valid_patch), single_valid_patch)

        # 3. Multi-chunk patch mixing valid files and excluded temp/lock files
        temp_patch = (
            "\x1b[1mdiff --no-index install/pkg_a/.DS_Store render/pkg_a/.DS_Store\x1b[m\n"
            "Binary files differ\n"
        )
        combined_patch = single_excluded_patch + single_valid_patch + temp_patch
        self.assertEqual(filter_diff_output(combined_patch), single_valid_patch)

        # 4. Stat output mixing valid and excluded lines
        stat_text = (
            " {install => render}/pkg_a/.drift/render_lock.json | 2 +-\n"
            " {install => render}/pkg_a/custom/render_lock.json | 2 +-\n"
            " {install => render}/pkg_a/.DS_Store               | 1 +\n"
            " {install => render}/pkg_a/file.txt                | 2 +-\n"
            " 4 files changed, 4 insertions(+), 3 deletions(-)\n"
        )
        filtered_stat = filter_diff_output(stat_text)
        self.assertNotIn(".drift/render_lock.json", filtered_stat)
        self.assertNotIn(".DS_Store", filtered_stat)
        self.assertIn("custom/render_lock.json", filtered_stat)
        self.assertIn("pkg_a/file.txt", filtered_stat)
        self.assertIn("4 files changed", filtered_stat)

    def test_unquote_git_path_and_porcelain_octal_utf8(self) -> None:
        """Verifies unquote_git_path decodes C-style escapes and octal UTF-8 sequences in git status and diff headers."""
        from drift.utils.git_utils import unquote_git_path, parse_git_status_porcelain
        from drift.primitives.workspace_diff import extract_paths_from_diff_header

        # 1. Direct unquote_git_path cases
        self.assertEqual(unquote_git_path("pkg/normal.txt"), "pkg/normal.txt")
        self.assertEqual(unquote_git_path('"pkg/my file.txt"'), "pkg/my file.txt")
        self.assertEqual(
            unquote_git_path('"render\\\\pkg/.drift/render_lock.json"'),
            "render\\pkg/.drift/render_lock.json",
        )
        # Octal UTF-8 for "中文" (\344\270\255\346\226\207)
        self.assertEqual(
            unquote_git_path(r'"pkg/\344\270\255\346\226\207.txt"'),
            "pkg/中文.txt",
        )
        self.assertEqual(
            extract_paths_from_diff_header(r'diff --git "a/pkg/\344\270\255\346\226\207.swp" "b/pkg/\344\270\255\346\226\207.swp"'),
            ("pkg/中文.swp", "pkg/中文.swp"),
        )

        # 2. End-to-end git status --porcelain with non-ASCII filename and temp file
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            pkg_dir = repo / "pkg_utf8"
            pkg_dir.mkdir()
            (pkg_dir / "中文配置.conf").write_text("val=1\n", encoding="utf-8")
            (pkg_dir / "中文临时.swp").write_text("swap\n", encoding="utf-8")

            status_diff = parse_git_status_porcelain(repo, "pkg_utf8")
            self.assertEqual(status_diff.added, [Path("中文配置.conf")])


if __name__ == "__main__":
    unittest.main()

