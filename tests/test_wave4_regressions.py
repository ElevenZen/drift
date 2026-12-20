import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from drift.config.workspace_config import WorkspaceConfig
from drift.config.package_config import PackageConfig
from drift.config.package_context import PackageContext
from drift.utils.git_utils import (
    commit_repo_changes,
    unquote_git_path,
    parse_git_name_status_line,
    parse_git_status_porcelain,
)
from drift.primitives.workspace_repair import repair_drift_workspace
from drift.primitives.workspace_clone import convert_legacy_dotfiles_repo
from drift.primitives.workspace_gc import filter_candidate_package_dirs, run_primitive_9_purge_workspace_garbage
from drift.primitives.workspace_check import check_existing_workspace_status, check_engine_inputs
from drift.primitives.workspace_diff import run_primitive_15_workspace_diff
from drift.primitives.workspace_status import build_full_status
from drift.primitives.add_resource import prepare_add_resources
from drift.hooks.workspace_config_hook import apply_workspace_hook
from drift.hooks.lifecycle_hooks import _preflight_check_command
from drift.config.hook_models import HookCommand, HookCommandKind, HookSpec
from drift.models.workspace_models import PackageTier
from drift.models import WorkspaceDiffType
from drift.core.exceptions import ConfigError, HookMissingError, HookExecutionError
from drift.utils.env_utils import parse_env_text
from drift.utils.process_utils import run_command
from drift.utils.file_inspect import check_can_symlink

class TestWave4Regressions(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name).resolve()
        
    def tearDown(self):
        self.td.cleanup()

    def test_w4_h1_unquote_git_path_and_rc_parsing(self):
        # W4-H1 test
        self.assertEqual(unquote_git_path('"pkg/a\\\\tb.txt"'), "pkg/a\\tb.txt")
        res1 = parse_git_name_status_line("R100\told_file.txt\tnew_file.txt")
        self.assertIsNotNone(res1)
        self.assertEqual(res1.status, "R")
        self.assertEqual(res1.path, "new_file.txt")
        self.assertEqual(res1.old_path, "old_file.txt")

    def test_w4_h2_commit_repo_changes_unstages_untrackables(self):
        run_command(["git", "init", "-q"], cwd=self.root)
        run_command(["git", "config", "user.name", "test"], cwd=self.root)
        run_command(["git", "config", "user.email", "a@b"], cwd=self.root)
        
        (self.root / "trackable.txt").write_text("t")
        run_command(["git", "add", "trackable.txt"], cwd=self.root)
        run_command(["git", "commit", "-m", "init"], cwd=self.root)
        
        (self.root / ".file.swp").write_text("temp")
        
        res = commit_repo_changes(self.root, "Should not commit", ())
        self.assertFalse(res)
        
        status = run_command(["git", "status", "--porcelain"], cwd=self.root, text=True, capture_output=True)
        self.assertNotIn("A  .file.swp", status.stdout)

    def test_w4_h3_repair_dry_run_legacy_local(self):
        config_dir = self.root / "config"
        config_dir.mkdir()
        (config_dir / "drift_workspace.toml").write_text("[workspace]\n[packages.enable]\n")
        (config_dir / "drift.local.toml").write_text("[workspace]\n")
        
        actions = repair_drift_workspace(self.root, dry_run=True)
        self.assertTrue(any("drift.local.toml" in a for a in actions))

    def test_w4_h4_double_resolve_env_configs_preserves_escaped_var(self):
        config_dir = self.root / "config"
        config_dir.mkdir()
        (config_dir / "drift_workspace.toml").write_text("""
[workspace]
[packages.enable]
[env.default]
ESCAPED_VAR = "\\\\$MY_LITERAL"
""")
        ws = WorkspaceConfig.from_workspace_dir(self.root)
        
        self.assertEqual(ws.env_resolve.effective.default.get("ESCAPED_VAR"), "$MY_LITERAL")
        
        pkg_dir = self.root / "src" / "pkg1"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "drift_package.toml").write_text('[package]\nname = "pkg1"\ninstall_method = "symlink"\ntarget_directory = "~"')
        pkg_config = PackageConfig.from_source_dir(pkg_dir, ws)
        
        self.assertEqual(pkg_config.env_resolve.effective.default.get("ESCAPED_VAR"), "$MY_LITERAL")

    def test_w4_m5_parse_git_status_tc_handling(self):
        with patch("drift.utils.git_utils.get_git_status_porcelain") as mock_get:
            mock_get.return_value = ["T  type_changed.txt", "C  copied.txt", "A  file -> name.txt"]
            res = parse_git_status_porcelain(self.root)
            self.assertTrue(Path("type_changed.txt") in res.modified)
            self.assertTrue(Path("copied.txt") in res.added)
            self.assertTrue(Path("file -> name.txt") in res.added)

    def test_w4_m6_convert_legacy_dotfiles_repo(self):
        with self.assertRaises(ConfigError):
            convert_legacy_dotfiles_repo(self.root, "bad/name")
            
        config_dir = self.root / "config"
        config_dir.mkdir()
        config_file = config_dir / "drift_workspace.toml"
        config_file.write_text("[packages.enable]\nother = true\n")
        
        run_command(["git", "init", "-q"], cwd=self.root)
        convert_legacy_dotfiles_repo(self.root, "valid_pkg")
        
        content = config_file.read_text()
        self.assertIn("valid_pkg = true", content)

    def test_w4_m7_gc_handles_directory_symlinks(self):
        if not check_can_symlink():
            self.skipTest("Symlinks not supported")
            
        render_dir = self.root / "render"
        render_dir.mkdir()
        real_dir = self.root / "real"
        real_dir.mkdir()
        symlink_dir = render_dir / "pkg_link"
        symlink_dir.symlink_to(real_dir)
        
        items = list(filter_candidate_package_dirs(render_dir))
        self.assertEqual(len(items), 0)

    def test_w4_m8_workspace_check_hybrid_engine_inputs(self):
        config_dir = self.root / "config"
        config_dir.mkdir()
        (config_dir / "drift_workspace.toml").write_text("""
[workspace]
[packages.enable]
[render.custom]
render_command = ["echo", "%i"]
input_file = "file.json"
suffix = "json"
""")
        ws = WorkspaceConfig.from_workspace_dir(self.root)
        res = check_engine_inputs(self.root, ws)
        self.assertEqual(res.status, "NOT_FOUND")

    def test_w4_m9_workspace_diff_surfaces_render_errors(self):
        config_dir = self.root / "config"
        config_dir.mkdir()
        (config_dir / "drift_workspace.toml").write_text("[workspace]\n[packages.enable]\npkg1 = true")
        pkg_dir = self.root / "src" / "pkg1"
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "drift_package.toml").write_text('[package]\nname = "pkg1"\ninstall_method = "symlink"\ntarget_directory = "~"\\n[env.default]\\nBROKEN_VAR = "${MISSING}"')
        
        ws = WorkspaceConfig.from_workspace_dir(self.root)
        with self.assertRaises(RuntimeError) as cm:
            run_primitive_15_workspace_diff(ws, diff_type=WorkspaceDiffType.PENDING)
        self.assertIn("Template rendering failed", str(cm.exception))
        
        with self.assertRaises(RuntimeError) as cm2:
            build_full_status(ws)
        self.assertIn("Template rendering failed", str(cm2.exception))

    def test_w4_m11_workspace_source_directory_path_validation(self):
        config_dir = self.root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "drift_workspace.py").write_text("def configure_workspace(ctx): return ctx.config")
        with self.assertRaises(ConfigError):
            apply_workspace_hook(self.root, {"workspace": {"source_directory": "/absolute/path"}})

    def test_w4_l12_preflight_check_aggregates_hook_missing_error(self):
        config_dir = self.root / "config"
        config_dir.mkdir()
        (config_dir / "drift_workspace.toml").write_text("[workspace]\n[packages.enable]\n")
        ws = WorkspaceConfig.from_workspace_dir(self.root)
        ctx = PackageContext.create(
            package_name="pkg1",
            workspace_config=ws,
            target_dir_override=None,
            render_engines_override=None,
            env_resolve=None,
            source_payload_subdir=Path("."),
            enable_render=True,
        )
        cmd = HookCommand(
            raw="missing.sh",
            ctx=ctx,
            kind=HookCommandKind.EXTERNAL_SCRIPT,
            tier=PackageTier.INSTALL,
            external_path=self.root / "does_not_exist.sh",
            args=(),
            cwd=self.root,
            binary_name=None,
        )
        spec = HookSpec(ctx=ctx, hook_name="pre_install", tier=PackageTier.INSTALL, commands=(cmd,), is_fatal=True, preflight_check=True, timeout=None)
        res = _preflight_check_command(cmd, spec)
        self.assertIsNotNone(res)
        self.assertEqual(res.exit_code, 126)
        self.assertIsInstance(res.error, HookMissingError)

    def test_w4_l13_parse_env_text_preserves_single_quotes(self):
        res = parse_env_text("A=\"\nB=\x27")
        self.assertEqual(res["A"], '"')
        self.assertEqual(res["B"], "'")

if __name__ == "__main__":
    unittest.main()
