import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from drift.config.workspace_config import WorkspaceConfig
from drift.config.render_engine_config import RenderEngineRegistry, RenderEngineConfig
from drift.core.constants import DRIFT_KEEP_FILE_NAME, DRIFT_INTERNAL_DIR_NAME, DRIFT_INTERNAL_RENDER_DIR_NAME, DRIFT_INTERNAL_WORKSPACE_INPUT_DIR_NAME
from drift.render.render_cache import RenderCache, NodeHashes
from drift.render.render_digester import DigestionContext, digest_render_dag, prune_obsolete_render_inputs
from drift.render.render_dag import StaticFileNode, DirectoryNode, IndependentFileNode, EngineOutputFileNode, JsonNode
from drift.render.render_expansion import ExpansionContext, create_node_for_file
from drift.render.render_lock import RenderLockfile, RenderBucket
from drift.utils.env_utils import EnvImpact
from drift.core.file_action import FileActionType
from drift.utils.file_inspect import check_can_symlink

class TestWave2Regressions(unittest.TestCase):
    def test_w2_h1_cache_hit_validations(self) -> None:
        """W2-H1: RenderCache warm-cache false hits blind to st_mode, deleted .drift_keep, and dependency fingerprint."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dst_dir = root / "render" / "pkg"
            dst_dir.mkdir(parents=True)
            dst_file = dst_dir / "file.txt"
            dst_file.write_text("ok")
            src_file = root / "src" / "pkg" / "file.txt"
            src_file.parent.mkdir(parents=True)
            src_file.write_text("ok")
            
            cache = RenderCache()
            
            # 1. st_mode validation (Windows ignores 0o111 execute bits, so toggle S_IWRITE on win32)
            hashes = NodeHashes(own_hash="1", merkle_hash="2")
            cache.set(dst_file, hashes, src_path=src_file)
            self.assertTrue(cache.contains(dst_file, src_path=src_file))
            orig_mode = src_file.stat().st_mode
            mode_bit = stat.S_IWRITE if sys.platform == "win32" else 0o111
            src_file.chmod(orig_mode ^ mode_bit)
            try:
                self.assertFalse(cache.contains(dst_file, src_path=src_file))
            finally:
                src_file.chmod(orig_mode)
            
            # 2. .drift_keep validation
            empty_dir = dst_dir / "empty"
            empty_dir.mkdir()
            keep_file = empty_dir / DRIFT_KEEP_FILE_NAME
            keep_file.touch()
            cache.set(empty_dir, hashes)
            self.assertTrue(cache.contains(empty_dir))
            keep_file.unlink()
            self.assertFalse(cache.contains(empty_dir))
            
            # 3. dependency_fingerprint validation
            cache.set(dst_file, hashes, src_path=src_file, dependency_fingerprint="fp1")
            self.assertTrue(cache.contains(dst_file, src_path=src_file, dependency_fingerprint="fp1"))
            self.assertFalse(cache.contains(dst_file, src_path=src_file, dependency_fingerprint="fp2"))
            self.assertFalse(cache.contains(dst_file, src_path=src_file, dependency_fingerprint=None))

    def test_w2_h2_dry_run_existing_output(self) -> None:
        """W2-H2: dry_run=True computes bogus hashes when output already exists."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dst_file = root / "out.txt"
            dst_file.write_text("stale_content")
            src_file = root / "src.txt"
            src_file.write_text("new_content")
            
            node = StaticFileNode(dst_file, src_file)
            ctx = DigestionContext(
                drift_root=root,
                package_name="pkg",
                package_render_dir=root / "render",
                lockfile=RenderLockfile(),
                bucket=RenderBucket.PAYLOAD,
                cache=RenderCache(),
                env_impact=EnvImpact(),
                dry_run=True,
            )
            node.digest(ctx)
            
            # Should NOT compute own_hash or merkle_hash (they would mix stale out.txt bytes)
            self.assertIsNone(node.own_hash)
            self.assertIsNone(node.merkle_hash)
            self.assertEqual(len(ctx.active_hashes), 0)

    @unittest.skipUnless(check_can_symlink(), "Symlinks not supported")
    def test_w2_h3_symlink_prune(self) -> None:
        """W2-H3: Pruning directory symlinks and broken symlinks."""
        from drift.render.render_digester import _list_prune_candidates, _prune_obsolete_entries
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ext_dir = root / "ext"
            ext_dir.mkdir()
            (ext_dir / "safe.txt").touch()
            
            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            sym = pkg_dir / "sym"
            sym.symlink_to(ext_dir, target_is_directory=True)
            
            broken = pkg_dir / "broken"
            broken.symlink_to(root / "nonexistent")
            
            cands = _list_prune_candidates(pkg_dir)
            self.assertIn(sym, cands)
            self.assertIn(broken, cands)
            self.assertNotIn(ext_dir / "safe.txt", cands)
            
            actions = []
            _prune_obsolete_entries(cands, set(), pkg_dir, dry_run=False, log_action=actions.append)
            self.assertFalse(sym.exists())
            self.assertFalse(broken.is_symlink())
            self.assertTrue((ext_dir / "safe.txt").exists())

    def test_w2_m4_create_node_for_dir_collision(self) -> None:
        """W2-M4: create_node_for_dir checks RenderCache BEFORE collision map."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = RenderCache()
            
            ctx = ExpansionContext(
                drift_root=root,
                package_name="pkg",
                package_render_dir=root / "render",
                package_src_dir=root / "src",
                enable_render=True,
                env_node=JsonNode({}),
                render_engines=RenderEngineRegistry(),
                cache=cache,
                path_translation={root / "src": root / "render"},
            )
            
            dst = root / "render" / "foo"
            dst.mkdir(parents=True)
            (dst / DRIFT_KEEP_FILE_NAME).touch()
            
            # Prime cache
            cache.set(dst, NodeHashes("1", "2"))
            
            from drift.render.render_expansion import create_node_for_dir
            from drift.core.exceptions import RenderCollisionError
            
            # Map foo to a different source
            ctx.collision_map[dst] = root / "src" / "other"
            with self.assertRaises(RenderCollisionError):
                create_node_for_dir(root / "src" / "foo", ctx)

    def test_w2_m7_readonly_overwrite(self) -> None:
        """W2-M7: Non-atomic writes fail on read-only (0o444) overwrite."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dst_file = root / "out.txt"
            dst_file.write_text("old")
            dst_file.chmod(0o444)
            
            src_file = root / "src.txt"
            src_file.write_text("new")
            
            node = StaticFileNode(dst_file, src_file)
            ctx = DigestionContext(
                drift_root=root,
                package_name="pkg",
                package_render_dir=root / "render",
                lockfile=RenderLockfile(),
                bucket=RenderBucket.PAYLOAD,
                cache=RenderCache(),
                env_impact=EnvImpact(),
                dry_run=False,
            )
            node.digest(ctx)
            
            self.assertEqual(dst_file.read_text(), "new")
            self.assertTrue(dst_file.stat().st_mode & 0o777 >= 0o444)

    def test_w2_m8_prune_obsolete_render_inputs(self) -> None:
        """W2-M8: Obsolete intermediate engine artifacts leak in .drift/render/workspace/."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg_render = root / "render" / "pkg"
            ws_inputs = pkg_render / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_RENDER_DIR_NAME / DRIFT_INTERNAL_WORKSPACE_INPUT_DIR_NAME
            ws_inputs.mkdir(parents=True)
            
            active_f = ws_inputs / "active.txt"
            active_f.touch()
            stale_f = ws_inputs / "stale.txt"
            stale_f.touch()
            
            actions = []
            pruned = prune_obsolete_render_inputs(pkg_render, [active_f], dry_run=False, log_action=actions.append)
            
            self.assertEqual(pruned, [stale_f])
            self.assertTrue(active_f.exists())
            self.assertFalse(stale_f.exists())
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0].action_type, FileActionType.DELETE_ITEM)

