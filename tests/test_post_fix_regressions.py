"""Regression tests for post-fix cold-context audit findings across Waves 1-4."""

import subprocess
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from drift.adopt.adopt_package import _resolve_stage_path_for_entry, _stage_resolved_paths
from drift.config.package_config import PackageConfig
from drift.config.workspace_config import WorkspaceConfig
from drift.core.constants import DRIFT_KEEP_FILE_NAME, STATE_REGISTRY_FILE_NAME, set_test_mode
from drift.core.exceptions import HookExecutionError
from drift.core.file_action import clear_package_wal, restore_wal_stash
from drift.core.state_registry import PackageState, StateRegistry
from drift.primitives.add_resource import prepare_add_resources
from drift.primitives.deploy_repo import execute_physical_install_step
from drift.primitives.workspace_clone import convert_legacy_dotfiles_repo
from drift.primitives.workspace_repair import repair_workspace_config
from drift.render.render_digester import _prune_obsolete_entries
from drift.render.render_package import render_package
from drift.utils.env_utils import EnvConfig, EnvResolve
from drift.utils.file_inspect import check_can_symlink
from drift.utils.file_ops import copy_file, prune_empty_parents
from drift.utils.git_utils import commit_repo_changes, parse_git_status_porcelain
from drift.utils.process_utils import run_command


class TestPostFixAuditRegressions(unittest.TestCase):
    """Covers high/medium/low findings discovered by the post-fix cold-context logic audit."""

    def setUp(self) -> None:
        set_test_mode(True, enable_logging=False)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()

    def tearDown(self) -> None:
        set_test_mode(True, enable_logging=False)
        self.tmp.cleanup()

    def test_deploy_non_fatal_pre_hook_does_not_commit_unattempted_sibling(self) -> None:
        """Non-fatal pre-hook failure on pkg_a must NOT commit unattempted --reinstall sibling pkg_b."""
        reg = StateRegistry(state_file=self.root / "state.toml")
        reg.packages["pkg_a"] = PackageState(state="staged")
        reg.packages["pkg_b"] = PackageState(state="installed")

        install_plan = MagicMock()
        install_plan.packages_install_order = ["pkg_a", "pkg_b"]
        install_plan.state_registry = reg

        ws = MagicMock()
        err = HookExecutionError("pkg_a", "pre_update", "non-fatal", is_fatal=False)
        with patch("drift.primitives.deploy_repo.execute_install", side_effect=err), patch(
            "drift.primitives.deploy_repo.run_primitive_6_commit_install_repo"
        ) as mock_commit:
            with self.assertRaises(RuntimeError):
                execute_physical_install_step(
                    ws,
                    install_plan=install_plan,
                    pkgs_to_install=["pkg_a", "pkg_b"],
                    target_pkgs=["pkg_a", "pkg_b"],
                )
            mock_commit.assert_not_called()

    def test_prune_empty_parents_and_copy_file_handle_sudo_permission_errors(self) -> None:
        """Under sudo=True, PermissionError from iterdir() proceeds to sudo rmdir and unreadable src skips mode-only."""
        limit = self.root / "backup" / "pkg"
        nested = limit / "overwritten" / "secret_dir"
        nested.mkdir(parents=True)

        with patch("drift.utils.file_ops.sys.platform", "linux"), patch.object(
            Path, "iterdir", side_effect=PermissionError("0o700")
        ), patch("drift.utils.file_ops.run_command") as mock_run:
            prune_empty_parents(nested, limit, sudo=True)
            cmds = [c.args[0] for c in mock_run.call_args_list]
            self.assertEqual(
                cmds,
                [
                    ["rmdir", nested.as_posix()],
                    ["rmdir", (limit / "overwritten").as_posix()],
                ],
            )

        src = self.root / "root_src"
        dst = self.root / "root_dst"
        src.write_text("a", encoding="utf-8")
        dst.write_text("b", encoding="utf-8")
        with patch("drift.utils.file_ops.sys.platform", "linux"), patch(
            "drift.utils.file_ops.os.access", return_value=False
        ), patch("drift.utils.file_ops.is_mode_only_change", side_effect=AssertionError("must not read")), patch(
            "drift.utils.file_ops._atomic_copy_elevated"
        ) as mock_elevated:
            copy_file(src, dst, sudo=True)
            mock_elevated.assert_called_once_with(src, dst)

    def test_clear_package_wal_and_restore_wal_stash_sudo_unreadable_dirs(self) -> None:
        """clear_package_wal delegates to remove_file_or_empty_dir; restore_wal_stash falls back to sudo find."""
        pkg_backup = self.root / "backup" / "pkg_sudo"
        (pkg_backup / "wal" / "stash" / "overwritten" / "priv").mkdir(parents=True)
        stashed = pkg_backup / "wal" / "stash" / "overwritten" / "priv" / "secret.conf"
        stashed.write_text("secret", encoding="utf-8")

        fake_find = MagicMock(stdout=f"{stashed.as_posix()}\0", returncode=0)
        with patch("drift.core.file_action.sys.platform", "linux"), patch(
            "drift.core.file_action.list_folder_paths", side_effect=PermissionError("0o700")
        ), patch("drift.utils.process_utils.run_command", return_value=fake_find), patch(
            "drift.core.file_action._restore_single_stash_path"
        ) as mock_restore, patch("drift.core.file_action.remove_tree"):
            restore_wal_stash(pkg_backup, sudo=True)
            mock_restore.assert_called_once_with(
                Path("overwritten/priv/secret.conf"),
                pkg_backup / "wal" / "stash",
                pkg_backup,
                True,
            )

        with patch("drift.core.file_action.remove_tree"), patch(
            "drift.core.file_action.remove_file_or_empty_dir"
        ) as mock_rm:
            (pkg_backup / "overwritten").mkdir(parents=True, exist_ok=True)
            clear_package_wal(pkg_backup, sudo=True)
            called_paths = [c.args[0] for c in mock_rm.call_args_list]
            self.assertIn(pkg_backup / "overwritten", called_paths)
            self.assertIn(pkg_backup, called_paths)

    def test_commit_repo_changes_unstages_on_unborn_head(self) -> None:
        """commit_repo_changes cleans staged non-trackables even in a brand-new 0-commit repo (unborn HEAD)."""
        repo = self.root / "fresh_repo"
        repo.mkdir()
        run_command(["git", "-C", repo.as_posix(), "init"])
        run_command(["git", "-C", repo.as_posix(), "config", "user.name", "test_user"])
        run_command(["git", "-C", repo.as_posix(), "config", "user.email", "test@example.com"])

        (repo / "pkg" / ".drift").mkdir(parents=True)
        (repo / "pkg" / ".drift" / "render_lock.json").write_text("{}", encoding="utf-8")

        committed = commit_repo_changes(repo, "empty commit", target_pkgs=["pkg"])
        self.assertFalse(committed)
        staged = run_command(["git", "-C", repo.as_posix(), "ls-files", "--cached"], text=True).stdout.strip()
        self.assertEqual(staged, "")

    def test_stage_resolved_paths_does_not_recursively_rm_skipped_siblings(self) -> None:
        """Deleting sub/.drift_keep in adopt stages only sub/.drift_keep, never a skipped sibling sub/keep_me.txt."""
        repo = self.root / "install"
        pkg_dir = repo / "pkg"
        sub = pkg_dir / "sub"
        sub.mkdir(parents=True)
        run_command(["git", "-C", repo.as_posix(), "init"])
        run_command(["git", "-C", repo.as_posix(), "config", "user.name", "test_user"])
        run_command(["git", "-C", repo.as_posix(), "config", "user.email", "test@example.com"])

        (sub / DRIFT_KEEP_FILE_NAME).write_text("", encoding="utf-8")
        (sub / "keep_me.txt").write_text("v1", encoding="utf-8")
        run_command(["git", "-C", repo.as_posix(), "add", "--all"])
        run_command(["git", "-C", repo.as_posix(), "commit", "-m", "init"])

        # Delete entire sub/ on disk, then adopt only the .drift_keep deletion (keep_me.txt was skipped)
        (sub / DRIFT_KEEP_FILE_NAME).unlink()
        (sub / "keep_me.txt").unlink()
        sub.rmdir()

        stage_path = _resolve_stage_path_for_entry(repo, "pkg", pkg_dir, Path("sub"))
        self.assertEqual(stage_path, Path("sub") / DRIFT_KEEP_FILE_NAME)
        self.assertTrue(_stage_resolved_paths(repo, "pkg", [stage_path]))

        cached_files = run_command(["git", "-C", repo.as_posix(), "ls-files", "--cached"], text=True).stdout.splitlines()
        self.assertNotIn("pkg/sub/.drift_keep", cached_files)
        self.assertIn("pkg/sub/keep_me.txt", cached_files)

    def test_package_env_escaped_dollar_literal_not_double_evaluated(self) -> None:
        """Escaped \\$MY_LITERAL inside drift_package.toml [env.default] compiles and reloads without ConfigError."""
        ws_root = self.root / "ws_env"
        (ws_root / "config").mkdir(parents=True)
        (ws_root / "src" / "pkg_e").mkdir(parents=True)
        (ws_root / "render").mkdir()
        (ws_root / "install").mkdir()
        (ws_root / "backup").mkdir()
        tgt = self.root / "tgt_e"
        tgt.mkdir()

        (ws_root / "config" / "drift_workspace.toml").write_text(
            '[workspace]\n\n[packages.enable]\npkg_e = true\n\n'
            '[render.internal]\nsuffix = "envst"\nrender_command = "internal"\n',
            encoding="utf-8",
        )
        (ws_root / "src" / "pkg_e" / "drift_package.toml").write_text(
            f'[package]\nname = "pkg_e"\ntarget_directory = "{tgt.as_posix()}"\n\n'
            '[env.default]\nESCAPED = "\\\\$UNSET_LITERAL_VAR"\n',
            encoding="utf-8",
        )
        (ws_root / "src" / "pkg_e" / "cfg.envst.txt").write_text("val=${ESCAPED}\n", encoding="utf-8")

        ws = WorkspaceConfig.from_workspace_dir(ws_root)
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            res = render_package(ws, ws.source_path / "pkg_e")
        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual((ws.render_path / "pkg_e" / "cfg.txt").read_text(encoding="utf-8"), "val=$UNSET_LITERAL_VAR\n")

        # Reloading compiled render/<pkg>/.drift/drift_package.toml must also preserve literal '$UNSET_LITERAL_VAR'
        reloaded = PackageConfig.from_render_dir(ws.render_path / "pkg_e", ws)
        self.assertEqual(reloaded.env_resolve.effective.default["ESCAPED"], "$UNSET_LITERAL_VAR")

    def test_prepare_add_resources_computes_worklist_after_prepare_source(self) -> None:
        """prepare_add_resources builds worklist against the post-prepare_source target_directory."""
        ws_root = self.root / "ws_add"
        (ws_root / "config").mkdir(parents=True)
        pkg_src = ws_root / "src" / "pkg_a"
        (pkg_src / "drift_hooks").mkdir(parents=True)
        (ws_root / "render").mkdir()
        (ws_root / "install").mkdir()
        (ws_root / "backup").mkdir()

        old_tgt = self.root / "old_tgt"
        new_tgt = self.root / "new_tgt"
        old_tgt.mkdir()
        new_tgt.mkdir()
        import_file = new_tgt / "app.conf"
        import_file.write_text("hello\n", encoding="utf-8")

        (ws_root / "config" / "drift_workspace.toml").write_text(
            "[workspace]\n\n[packages.enable]\npkg_a = true\n",
            encoding="utf-8",
        )
        hook_script = pkg_src / "drift_hooks" / "prep.py"
        hook_script.write_text(
            "from pathlib import Path\n"
            f"cfg = Path({(pkg_src / 'drift_package.toml').as_posix()!r})\n"
            f"cfg.write_text('[package]\\nname = \"pkg_a\"\\ntarget_directory = \"{new_tgt.as_posix()}\"\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        (pkg_src / "drift_package.toml").write_text(
            f'[package]\nname = "pkg_a"\ntarget_directory = "{old_tgt.as_posix()}"\n\n'
            '[hooks]\nprepare_source = "drift_hooks/prep.py"\n',
            encoding="utf-8",
        )

        ws = WorkspaceConfig.from_workspace_dir(ws_root)
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            plan = prepare_add_resources(ws, "pkg_a", [import_file], dry_run=False)
        self.assertEqual(plan.target_directory, new_tgt.resolve())
        self.assertEqual(len(plan.actions), 1)
        self.assertEqual(plan.actions[0].dst_path, pkg_src / "app.conf")

    def test_repair_workspace_config_dry_run_legacy_main_does_not_report_default_gen(self) -> None:
        """repair_workspace_config(..., dry_run=True) with legacy drift.toml does not also claim default generation."""
        ws_root = self.root / "ws_legacy"
        (ws_root / "config").mkdir(parents=True)
        (ws_root / "config" / "drift.toml").write_text(
            "[workspace]\n\n[packages.enable]\n",
            encoding="utf-8",
        )
        actions, _ = repair_workspace_config(ws_root, dry_run=True)
        self.assertTrue(any("Renamed legacy" in a for a in actions))
        self.assertFalse(any("Generated default" in a for a in actions))

    def test_convert_legacy_dotfiles_repo_quotes_dotted_package_name(self) -> None:
        """convert_legacy_dotfiles_repo writes valid quoted TOML keys via set_toml_table_bools for dotted names."""
        repo = self.root / "my.dotfiles"
        repo.mkdir()
        run_command(["git", "-C", repo.as_posix(), "init"])
        run_command(["git", "-C", repo.as_posix(), "config", "user.name", "test_user"])
        run_command(["git", "-C", repo.as_posix(), "config", "user.email", "test@example.com"])
        (repo / ".bashrc").write_text("export FOO=1\n", encoding="utf-8")
        run_command(["git", "-C", repo.as_posix(), "add", "--all"])
        run_command(["git", "-C", repo.as_posix(), "commit", "-m", "init legacy"])
        with patch("sys.stdout", StringIO()), patch("sys.stderr", StringIO()):
            convert_legacy_dotfiles_repo(repo, "my.dotfiles")
        ws = WorkspaceConfig.from_workspace_dir(repo)
        self.assertTrue(ws.is_package_enabled("my.dotfiles"))

    def test_parse_git_status_porcelain_rd_entry_and_env_resolve_raw_default(self) -> None:
        """RD porcelain line maps to deleted old_path (not broken rename); EnvResolve.create defaults raw from current."""
        with patch(
            "drift.utils.git_utils.get_git_status_porcelain",
            return_value=["RD pkg/old.txt -> pkg/gone.txt"],
        ):
            changes = parse_git_status_porcelain(self.root, "pkg")
        self.assertEqual(changes.renamed, [])
        self.assertEqual(changes.deleted, [Path("old.txt")])

        cur = EnvConfig(default={"A": "1"})
        resolved = EnvResolve.create(current=cur, effective=cur)
        self.assertEqual(resolved.raw, cur)

    def test_prune_obsolete_entries_skips_non_empty_dir_even_in_dry_run(self) -> None:
        """_prune_obsolete_entries never logs or records non-empty directories as pruned."""
        non_empty = self.root / "non_empty"
        non_empty.mkdir()
        (non_empty / "child.txt").write_text("x", encoding="utf-8")
        logged = []
        pruned = _prune_obsolete_entries(
            [non_empty],
            active_set=set(),
            stop_dir=self.root,
            dry_run=True,
            log_action=logged.append,
        )
        self.assertEqual(pruned, [])
        self.assertEqual(logged, [])

    @unittest.skipUnless(check_can_symlink(), "Symlinks require privileges on Windows")
    def test_prune_obsolete_config_files_unlinks_broken_symlink(self) -> None:
        """prune_obsolete_config_files removes broken symlinks at obsolete config paths."""
        from drift.render.render_cache import RenderCache
        from drift.render.render_digester import DigestionContext, prune_obsolete_config_files
        from drift.render.render_lock import RenderBucket, RenderLockfile
        from drift.utils.env_utils import EnvImpact

        pkg_render = self.root / "render" / "pkg"
        (pkg_render / ".drift").mkdir(parents=True)
        broken = pkg_render / ".drift" / "drift_package.local.toml"
        broken.symlink_to(self.root / "missing.toml")

        ctx = DigestionContext(
            drift_root=self.root,
            package_name="pkg",
            package_render_dir=pkg_render,
            lockfile=RenderLockfile(),
            bucket=RenderBucket.CONFIG,
            cache=RenderCache(),
            env_impact=EnvImpact(),
            dry_run=False,
        )
        pruned = prune_obsolete_config_files(ctx)
        self.assertEqual(pruned, [broken])
        self.assertFalse(broken.is_symlink())


if __name__ == "__main__":
    unittest.main()
