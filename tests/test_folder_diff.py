"""Comprehensive unit tests for compare_folders in drift.utils.folder_diff."""

import os
import sys
import shutil
import tempfile
import unittest
from pathlib import Path

from drift.core.constants import set_test_mode, DirMode
from drift.core.folder_diff import (
    compare_folders,
    list_folder_paths,
    FolderDiff,
    FolderListingContext,
    check_circular_dest_symlink,
)
from drift.core.ignore import DriftIgnore
from drift.utils.file_inspect import check_can_symlink

CAN_SYMLINK = check_can_symlink()


class TestFolderDiffBasic(unittest.TestCase):
    """Tests for standard directory comparisons without translation or special flags."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_empty_folders(self) -> None:
        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.modified, [])
        self.assertEqual(diff.deleted, [])
        self.assertEqual(diff.matches, [])

    def test_identical_files_in_root_and_subdirs(self) -> None:
        (self.src / "file1.txt").write_text("hello", encoding="utf-8")
        (self.dst / "file1.txt").write_text("hello", encoding="utf-8")

        sub_src = self.src / "sub" / "nested"
        sub_dst = self.dst / "sub" / "nested"
        sub_src.mkdir(parents=True, exist_ok=True)
        sub_dst.mkdir(parents=True, exist_ok=True)

        (sub_src / "file2.txt").write_text("world", encoding="utf-8")
        (sub_dst / "file2.txt").write_text("world", encoding="utf-8")

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.modified, [])
        self.assertEqual(diff.deleted, [])
        self.assertEqual(sorted(diff.matches), [Path("file1.txt"), Path("sub/nested/file2.txt")])

    def test_modified_files(self) -> None:
        (self.src / "file.txt").write_text("version 1", encoding="utf-8")
        (self.dst / "file.txt").write_text("version 2", encoding="utf-8")

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.modified, [Path("file.txt")])
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.deleted, [])
        self.assertEqual(diff.matches, [])

    def test_added_files(self) -> None:
        (self.src / "new.txt").write_text("new content", encoding="utf-8")
        (self.src / "sub").mkdir()
        (self.src / "sub" / "sub_new.txt").write_text("sub new", encoding="utf-8")

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(sorted(diff.added), [Path("new.txt"), Path("sub"), Path("sub/sub_new.txt")])
        self.assertEqual(diff.modified, [])
        self.assertEqual(diff.deleted, [])
        self.assertEqual(diff.matches, [])

    def test_deleted_files(self) -> None:
        (self.dst / "orphan.txt").write_text("orphan content", encoding="utf-8")
        (self.dst / "sub").mkdir()
        (self.dst / "sub" / "sub_orphan.txt").write_text("sub orphan", encoding="utf-8")

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(sorted(diff.deleted), [Path("orphan.txt"), Path("sub"), Path("sub/sub_orphan.txt")])
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.modified, [])
        self.assertEqual(diff.matches, [])

    def test_mixed_complex_tree(self) -> None:
        # Matches
        (self.src / "same.txt").write_text("same", encoding="utf-8")
        (self.dst / "same.txt").write_text("same", encoding="utf-8")

        # Modified
        (self.src / "mod.txt").write_text("src_mod", encoding="utf-8")
        (self.dst / "mod.txt").write_text("dst_mod", encoding="utf-8")

        # Added
        (self.src / "add.txt").write_text("add", encoding="utf-8")

        # Deleted
        (self.dst / "del.txt").write_text("del", encoding="utf-8")

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.matches, [Path("same.txt")])
        self.assertEqual(diff.modified, [Path("mod.txt")])
        self.assertEqual(diff.added, [Path("add.txt")])
        self.assertEqual(diff.deleted, [Path("del.txt")])

    def test_permission_change_detected_as_modified_and_mode_only_helper(self) -> None:
        if sys.platform == "win32":
            return

        # 1. Same content, executable bit difference (src: 0755, dst: 0644)
        src_script = self.src / "run.sh"
        dst_script = self.dst / "run.sh"
        src_script.write_text("#!/bin/bash\necho hello\n", encoding="utf-8")
        dst_script.write_text("#!/bin/bash\necho hello\n", encoding="utf-8")
        src_script.chmod(0o755)
        dst_script.chmod(0o644)

        # 2. Both content and mode different
        src_mod = self.src / "mod.sh"
        dst_mod = self.dst / "mod.sh"
        src_mod.write_text("src_version", encoding="utf-8")
        dst_mod.write_text("dst_version", encoding="utf-8")
        src_mod.chmod(0o755)
        dst_mod.chmod(0o644)

        # 3. Same content and same mode
        src_same = self.src / "same.sh"
        dst_same = self.dst / "same.sh"
        src_same.write_text("same", encoding="utf-8")
        dst_same.write_text("same", encoding="utf-8")
        src_same.chmod(0o755)
        dst_same.chmod(0o755)

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.matches, [Path("same.sh")])
        self.assertEqual(sorted(diff.modified), [Path("mod.sh"), Path("run.sh")])
        self.assertEqual(diff.permissions_differ, [Path("run.sh")])

        # Verify is_mode_only_change
        self.assertTrue(diff.is_mode_only_change(Path("run.sh")))
        self.assertFalse(diff.is_mode_only_change(Path("mod.sh")))
        self.assertFalse(diff.is_mode_only_change(Path("same.sh")))


class TestFolderDiffSingleFile(unittest.TestCase):
    """Tests for single-file compare_folders invocations (Path("") return value)."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_single_file_identical(self) -> None:
        f1 = self.base / "file1.txt"
        f2 = self.base / "file2.txt"
        f1.write_text("content", encoding="utf-8")
        f2.write_text("content", encoding="utf-8")

        diff = compare_folders(f1, f2)
        self.assertEqual(diff.matches, [Path("")])
        self.assertEqual(diff.modified, [])
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.deleted, [])

    def test_single_file_modified(self) -> None:
        f1 = self.base / "file1.txt"
        f2 = self.base / "file2.txt"
        f1.write_text("content 1", encoding="utf-8")
        f2.write_text("content 2", encoding="utf-8")

        diff = compare_folders(f1, f2)
        self.assertEqual(diff.modified, [Path("")])
        self.assertEqual(diff.matches, [])

    def test_single_file_src_only_added(self) -> None:
        f1 = self.base / "file1.txt"
        f2 = self.base / "file_nonexistent.txt"
        f1.write_text("content", encoding="utf-8")

        diff = compare_folders(f1, f2)
        self.assertEqual(diff.added, [Path("")])
        self.assertEqual(diff.matches, [])
        self.assertEqual(diff.modified, [])

    def test_single_file_dst_only_deleted(self) -> None:
        f1 = self.base / "file_nonexistent.txt"
        f2 = self.base / "file2.txt"
        f2.write_text("content", encoding="utf-8")

        diff = compare_folders(f1, f2)
        self.assertEqual(diff.deleted, [Path("")])
        self.assertEqual(diff.added, [])


class TestFolderDiffTranslationForward(unittest.TestCase):
    """Tests for translate_mode='forward' (dot- prefix in src -> leading dot in dst)."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_forward_translation_matches(self) -> None:
        (self.src / "dot-bashrc").write_text("bashrc content", encoding="utf-8")
        (self.dst / ".bashrc").write_text("bashrc content", encoding="utf-8")

        sub_src = self.src / "dot-config" / "app"
        sub_dst = self.dst / ".config" / "app"
        sub_src.mkdir(parents=True, exist_ok=True)
        sub_dst.mkdir(parents=True, exist_ok=True)
        (sub_src / "dot-settings.json").write_text("{}", encoding="utf-8")
        (sub_dst / ".settings.json").write_text("{}", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, translate_mode="forward")
        self.assertEqual(
            sorted(diff.matches),
            [Path("dot-bashrc"), Path("dot-config/app/dot-settings.json")]
        )
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.modified, [])
        self.assertEqual(diff.deleted, [])

    def test_forward_translation_added(self) -> None:
        (self.src / "dot-profile").write_text("profile content", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, translate_mode="forward")
        self.assertEqual(diff.added, [Path("dot-profile")])
        self.assertEqual(diff.deleted, [])

    def test_forward_translation_deleted(self) -> None:
        (self.dst / ".vimrc").write_text("vimrc content", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, translate_mode="forward")
        self.assertEqual(diff.deleted, [Path("dot-vimrc")])
        self.assertEqual(diff.added, [])

    def test_forward_translation_modified(self) -> None:
        (self.src / "dot-gitconfig").write_text("user=Alice", encoding="utf-8")
        (self.dst / ".gitconfig").write_text("user=Bob", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, translate_mode="forward")
        self.assertEqual(diff.modified, [Path("dot-gitconfig")])
        self.assertEqual(diff.matches, [])


class TestFolderDiffTranslationReverse(unittest.TestCase):
    """Tests for translate_mode='reverse' (leading dot in src -> dot- prefix in dst)."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_reverse_translation_matches(self) -> None:
        (self.src / ".bashrc").write_text("bashrc content", encoding="utf-8")
        (self.dst / "dot-bashrc").write_text("bashrc content", encoding="utf-8")

        sub_src = self.src / ".config" / "app"
        sub_dst = self.dst / "dot-config" / "app"
        sub_src.mkdir(parents=True, exist_ok=True)
        sub_dst.mkdir(parents=True, exist_ok=True)
        (sub_src / ".settings.json").write_text("{}", encoding="utf-8")
        (sub_dst / "dot-settings.json").write_text("{}", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, translate_mode="reverse")
        self.assertEqual(
            sorted(diff.matches),
            [Path(".bashrc"), Path(".config/app/.settings.json")]
        )
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.modified, [])
        self.assertEqual(diff.deleted, [])

    def test_reverse_translation_added(self) -> None:
        (self.src / ".profile").write_text("profile content", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, translate_mode="reverse")
        self.assertEqual(diff.added, [Path(".profile")])

    def test_reverse_translation_deleted(self) -> None:
        (self.dst / "dot-vimrc").write_text("vimrc content", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, translate_mode="reverse")
        self.assertEqual(diff.deleted, [Path(".vimrc")])

    def test_reverse_translation_modified(self) -> None:
        (self.src / ".gitconfig").write_text("user=Alice", encoding="utf-8")
        (self.dst / "dot-gitconfig").write_text("user=Bob", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, translate_mode="reverse")
        self.assertEqual(diff.modified, [Path(".gitconfig")])


class TestFolderDiffSrcOnly(unittest.TestCase):
    """Tests for src_only=True flag (skipping deletion detection from dst)."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_src_only_ignores_dst_extras(self) -> None:
        (self.src / "common.txt").write_text("hello", encoding="utf-8")
        (self.dst / "common.txt").write_text("hello", encoding="utf-8")

        # Extra file in dst
        (self.dst / "extra_dst.txt").write_text("extra", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, src_only=True)
        self.assertEqual(diff.matches, [Path("common.txt")])
        self.assertEqual(diff.deleted, [])  # NOT marked as deleted
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.modified, [])

    def test_src_only_still_detects_additions_and_modifications(self) -> None:
        (self.src / "mod.txt").write_text("v1", encoding="utf-8")
        (self.dst / "mod.txt").write_text("v2", encoding="utf-8")
        (self.src / "new.txt").write_text("new", encoding="utf-8")
        (self.dst / "dst_extra.txt").write_text("extra", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, src_only=True)
        self.assertEqual(diff.modified, [Path("mod.txt")])
        self.assertEqual(diff.added, [Path("new.txt")])
        self.assertEqual(diff.deleted, [])


class TestFolderDiffIgnoreHandler(unittest.TestCase):
    """Tests for DriftIgnore integration with compare_folders."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_ignored_file_missing_in_dst_is_completely_skipped(self) -> None:
        (self.src / "normal.txt").write_text("normal", encoding="utf-8")
        (self.src / "secret.key").write_text("secret", encoding="utf-8")

        ignore = DriftIgnore([r"\.key$"])
        diff = compare_folders(self.src, self.dst, ignore_handler=ignore)

        self.assertEqual(diff.added, [Path("normal.txt")])
        self.assertNotIn(Path("secret.key"), diff.added)

    def test_ignored_file_present_in_dst_is_not_marked_deleted(self) -> None:
        (self.src / "normal.txt").write_text("normal", encoding="utf-8")
        (self.dst / "normal.txt").write_text("normal", encoding="utf-8")

        # File is ignored in src, but exists in dst
        (self.src / "ignored.tmp").write_text("temp", encoding="utf-8")
        (self.dst / "ignored.tmp").write_text("temp", encoding="utf-8")

        ignore = DriftIgnore([r"\.tmp$"])
        diff = compare_folders(self.src, self.dst, ignore_handler=ignore)

        self.assertEqual(diff.matches, [Path("normal.txt")])
        self.assertEqual(diff.deleted, [])
        self.assertEqual(diff.added, [])

    def test_ignored_directory_does_not_delete_dst_contents(self) -> None:
        ignore_src = self.src / "build"
        ignore_dst = self.dst / "build"
        ignore_src.mkdir()
        ignore_dst.mkdir()

        (ignore_src / "output.bin").write_text("bin", encoding="utf-8")
        (ignore_dst / "output.bin").write_text("bin", encoding="utf-8")
        (ignore_dst / "other.bin").write_text("other", encoding="utf-8")

        ignore = DriftIgnore([r"^/build"])
        diff = compare_folders(self.src, self.dst, ignore_handler=ignore)

        self.assertEqual(diff.added, [])
        self.assertEqual(diff.deleted, [])

    def test_reverse_translation_with_ignore_handler(self) -> None:
        # In reverse translation, src is host system (.file), ignore patterns use repo format (dot-file)
        (self.src / ".private").write_text("private", encoding="utf-8")
        (self.dst / "dot-private").write_text("private", encoding="utf-8")

        ignore = DriftIgnore(["^dot-private$"])
        diff = compare_folders(self.src, self.dst, ignore_handler=ignore, translate_mode="reverse")

        self.assertEqual(diff.added, [])
        self.assertEqual(diff.deleted, [])
        self.assertEqual(diff.matches, [])

    def test_ignored_directory_with_trailing_slash_rule(self) -> None:
        """Verifies trailing slash ignore pattern matches actual folder."""
        ignore = DriftIgnore([r"^/build/"])
        ignore_src = self.src / "build"
        ignore_src.mkdir()
        (ignore_src / "output.bin").write_text("bin", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, ignore_handler=ignore)
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.deleted, [])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_ignored_symlink_to_directory_with_trailing_slash_rule(self) -> None:
        """Verifies trailing slash ignore pattern matches symlink to directory regardless of resolve_symlinks flag."""
        target = self.base / "real_dir"
        target.mkdir()
        (target / "data.txt").write_text("data", encoding="utf-8")

        link_src = self.src / "link_dir"
        link_src.symlink_to(target)

        ignore = DriftIgnore([r"^/link_dir/"])

        diff_resolve = compare_folders(self.src, self.dst, ignore_handler=ignore, resolve_symlinks=True)
        self.assertEqual(diff_resolve.added, [])

        diff_raw = compare_folders(self.src, self.dst, ignore_handler=ignore, resolve_symlinks=False)
        self.assertEqual(diff_raw.added, [])


@unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
class TestFolderDiffSymlinks(unittest.TestCase):
    """Tests for symlink handling with resolve_symlinks=True and False."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_resolve_symlinks_true_file_symlink_matching(self) -> None:
        target = self.base / "real_file.txt"
        target.write_text("target content", encoding="utf-8")

        # Symlink in src pointing to target
        os.symlink(target, self.src / "link.txt")
        (self.dst / "link.txt").write_text("target content", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertEqual(diff.matches, [Path("link.txt")])
        self.assertEqual(diff.modified, [])

    def test_resolve_symlinks_true_file_symlink_modified(self) -> None:
        target = self.base / "real_file.txt"
        target.write_text("version 1", encoding="utf-8")

        os.symlink(target, self.src / "link.txt")
        (self.dst / "link.txt").write_text("version 2", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertEqual(diff.modified, [Path("link.txt")])

    def test_resolve_symlinks_true_directory_symlink_recursive(self) -> None:
        real_dir = self.base / "real_dir"
        real_dir.mkdir()
        (real_dir / "inner.txt").write_text("inner", encoding="utf-8")

        os.symlink(real_dir, self.src / "sym_dir")
        (self.dst / "sym_dir").mkdir()
        (self.dst / "sym_dir" / "inner.txt").write_text("inner", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertEqual(diff.matches, [Path("sym_dir/inner.txt")])

    def test_resolve_symlinks_true_broken_symlink(self) -> None:
        broken_target = self.base / "nonexistent.txt"
        os.symlink(broken_target, self.src / "broken.txt")
        os.symlink(broken_target, self.dst / "broken.txt")

        # Both point to same broken link -> matching link targets
        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertEqual(diff.modified, [])

        # Dst has different broken target
        os.unlink(self.dst / "broken.txt")
        os.symlink(self.base / "other_nonexistent.txt", self.dst / "broken.txt")
        diff2 = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertEqual(diff2.modified, [Path("broken.txt")])

    def test_resolve_symlinks_false_raw_comparison(self) -> None:
        t1 = self.base / "target1.txt"
        t2 = self.base / "target2.txt"
        t1.write_text("content", encoding="utf-8")
        t2.write_text("content", encoding="utf-8")

        os.symlink(t1, self.src / "link.txt")
        os.symlink(t2, self.dst / "link.txt")

        # With resolve_symlinks=False, raw link targets differ
        diff = compare_folders(self.src, self.dst, resolve_symlinks=False)
        self.assertEqual(diff.modified, [Path("link.txt")])

    def test_resolve_symlinks_false_raw_matching(self) -> None:
        target = self.base / "target.txt"
        target.write_text("content", encoding="utf-8")

        os.symlink(target, self.src / "link.txt")
        os.symlink(target, self.dst / "link.txt")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=False)
        self.assertEqual(diff.matches, [Path("link.txt")])
        self.assertEqual(diff.modified, [])

    def test_resolve_symlinks_false_symlink_vs_regular_file(self) -> None:
        target = self.base / "target.txt"
        target.write_text("content", encoding="utf-8")

        os.symlink(target, self.src / "item.txt")
        (self.dst / "item.txt").write_text("content", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=False)
        self.assertEqual(diff.modified, [Path("item.txt")])

    def test_resolve_symlinks_false_src_file_vs_dst_symlink(self) -> None:
        target = self.base / "target.txt"
        target.write_text("content", encoding="utf-8")

        (self.src / "item.txt").write_text("content", encoding="utf-8")
        os.symlink(target, self.dst / "item.txt")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=False)
        self.assertEqual(diff.modified, [Path("item.txt")])

    def test_resolve_symlinks_false_src_symlink_vs_dst_dir(self) -> None:
        target = self.base / "target.txt"
        target.write_text("content", encoding="utf-8")

        os.symlink(target, self.src / "item")
        dst_dir = self.dst / "item"
        dst_dir.mkdir()
        (dst_dir / "child.txt").write_text("child content", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=False)
        self.assertEqual(diff.added, [Path("item")])
        self.assertEqual(diff.deleted, [Path("item"), Path("item/child.txt")])
        self.assertEqual(diff.modified, [])

    def test_resolve_symlinks_true_symlink_dir_vs_symlink_dir(self) -> None:
        real1 = self.base / "real_dir1"
        real1.mkdir()
        (real1 / "f.txt").write_text("same", encoding="utf-8")
        real2 = self.base / "real_dir2"
        real2.mkdir()
        (real2 / "f.txt").write_text("same", encoding="utf-8")

        os.symlink(real1, self.src / "dir_link")
        os.symlink(real2, self.dst / "dir_link")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertEqual(diff.matches, [Path("dir_link/f.txt")])
        self.assertEqual(diff.modified, [])


class TestFolderDiffTypeMismatchesAndRoots(unittest.TestCase):
    """Tests for type mismatches (dir vs file) and non-existent roots."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.src = self.base / "src"
        self.dst = self.base / "dst"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_src_dir_dst_file_mismatch(self) -> None:
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

        # src has directory 'item', dst has file 'item'
        item_dir = self.src / "item"
        item_dir.mkdir()
        (item_dir / "child.txt").write_text("child", encoding="utf-8")
        (self.dst / "item").write_text("regular file", encoding="utf-8")

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.deleted, [Path("item")])
        self.assertEqual(diff.added, [Path("item"), Path("item/child.txt")])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_src_dir_dst_symlink_mismatch_resolve_symlinks_false(self) -> None:
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

        # src has directory 'item', dst has symlink 'item' (pointing to external file or dir)
        item_dir = self.src / "item"
        item_dir.mkdir()
        (item_dir / "child.txt").write_text("child content", encoding="utf-8")

        external_target = self.base / "external_target.txt"
        external_target.write_text("external", encoding="utf-8")
        os.symlink(external_target, self.dst / "item")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=False)
        self.assertEqual(diff.deleted, [Path("item")])
        self.assertEqual(diff.added, [Path("item"), Path("item/child.txt")])
        self.assertEqual(diff.modified, [])

    def test_src_file_dst_dir_mismatch(self) -> None:
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

        # src has file 'item', dst has directory 'item'
        (self.src / "item").write_text("regular file", encoding="utf-8")
        item_dir = self.dst / "item"
        item_dir.mkdir()
        (item_dir / "child.txt").write_text("child", encoding="utf-8")

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.added, [Path("item")])
        self.assertEqual(diff.deleted, [Path("item"), Path("item/child.txt")])

    def test_nonexistent_src_root(self) -> None:
        self.dst.mkdir(parents=True, exist_ok=True)
        (self.dst / "existing.txt").write_text("content", encoding="utf-8")

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.deleted, [Path("existing.txt")])
        self.assertEqual(diff.added, [])

    def test_nonexistent_dst_root(self) -> None:
        self.src.mkdir(parents=True, exist_ok=True)
        (self.src / "new.txt").write_text("content", encoding="utf-8")

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.added, [Path("new.txt")])
        self.assertEqual(diff.deleted, [])

    def test_both_roots_nonexistent(self) -> None:
        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.deleted, [])
        self.assertEqual(diff.modified, [])
        self.assertEqual(diff.matches, [])


class TestFolderDiffSpecialEdgeCases(unittest.TestCase):
    """Tests for edge cases: empty directories, special dot- segment folding, circular symlinks."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_empty_directory_added(self) -> None:
        # An empty directory in src is tracked in added
        empty_dir = self.src / "empty_folder"
        empty_dir.mkdir()

        diff = compare_folders(self.src, self.dst, ignore_handler=None)
        self.assertEqual(diff.added, [Path("empty_folder")])

    def test_empty_directory_deleted(self) -> None:
        # An empty directory in dst (with no ignore handler) is tracked in deleted
        empty_dir = self.dst / "empty_folder"
        empty_dir.mkdir()

        diff = compare_folders(self.src, self.dst, ignore_handler=None)
        self.assertEqual(diff.deleted, [Path("empty_folder")])

    def test_empty_directory_with_ignore_handler(self) -> None:
        # When an ignore handler is provided, empty directory recursion does not emit empty folder path
        empty_src = self.src / "empty_folder"
        empty_src.mkdir()
        ignore = DriftIgnore([])

        diff = compare_folders(self.src, self.dst, ignore_handler=ignore)
        self.assertEqual(diff.added, [Path("empty_folder")])

    def test_forward_translation_isolated_dot_dash_folder(self) -> None:
        # 'dot-' alone as a folder segment is preserved as a literal directory name 'dot-'
        special_src = self.src / "dot-"
        special_src.mkdir()
        (special_src / "dot-bashrc").write_text("content", encoding="utf-8")
        
        special_dst = self.dst / "dot-"
        special_dst.mkdir()
        (special_dst / ".bashrc").write_text("content", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, translate_mode="forward")
        self.assertEqual(diff.matches, [Path("dot-/dot-bashrc")])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_broken_symlink_in_add_children_as_added(self) -> None:
        # Non-existent dst root, src has a broken symlink
        nonexistent_target = self.base / "ghost.txt"
        os.symlink(nonexistent_target, self.src / "broken_link.txt")
        shutil.rmtree(self.dst)

        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertEqual(diff.added, [Path("broken_link.txt")])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_broken_symlink_in_add_children_as_deleted(self) -> None:
        # Non-existent src root, dst has a broken symlink
        nonexistent_target = self.base / "ghost.txt"
        os.symlink(nonexistent_target, self.dst / "broken_link.txt")
        shutil.rmtree(self.src)

        diff = compare_folders(self.src, self.dst)
        self.assertEqual(diff.deleted, [Path("broken_link.txt")])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_symlink_target_cycle_handled_gracefully(self) -> None:
        # Circular symlinks (link1 -> link2 -> link1)
        l1 = self.src / "cycle1"
        l2 = self.src / "cycle2"
        os.symlink(l2, l1)
        os.symlink(l1, l2)

        # compare_folders should catch the exception and mark as broken/modified without infinite loop crash
        (self.dst / "cycle1").write_text("regular", encoding="utf-8")
        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertIn(Path("cycle1"), diff.modified)


class TestListFolderPaths(unittest.TestCase):
    """Tests for list_folder_paths helper function."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.root = self.base / "pkg_root"
        self.root.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_list_folder_paths_basic(self) -> None:
        (self.root / "file1.txt").write_text("1", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "file2.txt").write_text("2", encoding="utf-8")
        (self.root / "empty_dir").mkdir()

        # Default dir_mode is ALL_DIRS (unifying with compare_folders and matching find)
        paths = list_folder_paths(self.root)
        self.assertEqual(paths, [Path("empty_dir"), Path("file1.txt"), Path("sub"), Path("sub/file2.txt")])

    def test_list_folder_paths_dir_mode_only_empty_dir(self) -> None:
        (self.root / "file1.txt").write_text("1", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "file2.txt").write_text("2", encoding="utf-8")
        (self.root / "empty_dir").mkdir()

        paths = list_folder_paths(self.root, dir_mode="only_empty_dir")
        self.assertEqual(paths, [Path("empty_dir"), Path("file1.txt"), Path("sub/file2.txt")])
        paths_enum = list_folder_paths(self.root, dir_mode=DirMode.ONLY_EMPTY_DIR)
        self.assertEqual(paths_enum, [Path("empty_dir"), Path("file1.txt"), Path("sub/file2.txt")])

    def test_list_folder_paths_dir_mode_no_dir(self) -> None:
        (self.root / "file1.txt").write_text("1", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "file2.txt").write_text("2", encoding="utf-8")
        (self.root / "empty_dir").mkdir()

        paths = list_folder_paths(self.root, dir_mode="no_dir")
        self.assertEqual(paths, [Path("file1.txt"), Path("sub/file2.txt")])
        paths_enum = list_folder_paths(self.root, dir_mode=DirMode.NO_DIR)
        self.assertEqual(paths_enum, [Path("file1.txt"), Path("sub/file2.txt")])

    def test_list_folder_paths_dir_mode_all_dirs(self) -> None:
        (self.root / "file1.txt").write_text("1", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "file2.txt").write_text("2", encoding="utf-8")
        (self.root / "empty_dir").mkdir()

        paths = list_folder_paths(self.root, dir_mode="all_dirs")
        self.assertEqual(paths, [Path("empty_dir"), Path("file1.txt"), Path("sub"), Path("sub/file2.txt")])
        paths_enum = list_folder_paths(self.root, dir_mode=DirMode.ALL_DIRS)
        self.assertEqual(paths_enum, [Path("empty_dir"), Path("file1.txt"), Path("sub"), Path("sub/file2.txt")])

    def test_list_folder_paths_dir_mode_invalid(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            list_folder_paths(self.root, dir_mode="invalid-mode")
        self.assertIn("Invalid dir_mode", str(ctx.exception))

    def test_list_folder_paths_with_base_rel(self) -> None:
        (self.root / "sub").mkdir()
        (self.root / "sub" / "file.txt").write_text("content", encoding="utf-8")

        paths = list_folder_paths(self.root / "sub", base_rel=Path("sub"))
        self.assertEqual(paths, [Path("sub/file.txt")])

    def test_list_folder_paths_with_ignore_handler(self) -> None:
        (self.root / "keep.txt").write_text("keep", encoding="utf-8")
        (self.root / "ignore_me.bak").write_text("ignored", encoding="utf-8")

        ignore = DriftIgnore([r"\.bak$"])
        paths = list_folder_paths(self.root, ignore_handler=ignore)
        self.assertEqual(paths, [Path("keep.txt")])

    def test_list_folder_paths_single_file(self) -> None:
        f = self.root / "single.txt"
        f.write_text("hello", encoding="utf-8")
        paths = list_folder_paths(f, base_rel=Path("single.txt"))
        self.assertEqual(paths, [Path("single.txt")])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_list_folder_paths_symlinked_dir_resolved(self) -> None:
        target_dir = self.base / "target_dir"
        target_dir.mkdir()
        (target_dir / "child.txt").write_text("target child", encoding="utf-8")

        link_dir = self.root / "link_dir"
        link_dir.symlink_to(target_dir)

        # resolve_symlinks=True follows symlink to directory
        paths_resolved = list_folder_paths(link_dir, base_rel=Path("link_dir"), resolve_symlinks=True)
        self.assertEqual(paths_resolved, [Path("link_dir/child.txt")])

        # resolve_symlinks=False treats it as a single symlink entry
        paths_unresolved = list_folder_paths(link_dir, base_rel=Path("link_dir"), resolve_symlinks=False)
        self.assertEqual(paths_unresolved, [Path("link_dir")])

        # resolve_symlinks=False with dir_mode=NO_DIR must preserve symlink to directory as a terminal leaf
        paths_unresolved_no_dir = list_folder_paths(
            link_dir, base_rel=Path("link_dir"), resolve_symlinks=False, dir_mode=DirMode.NO_DIR
        )
        self.assertEqual(paths_unresolved_no_dir, [Path("link_dir")])

        # Walked from parent root with resolve_symlinks=False and dir_mode=NO_DIR
        paths_from_root = list_folder_paths(
            self.root, resolve_symlinks=False, dir_mode=DirMode.NO_DIR
        )
        self.assertEqual(paths_from_root, [Path("link_dir")])


    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_list_folder_paths_dest_dir_circular_symlink_guard(self) -> None:
        """Verifies that an anomalous directory symlink resolving into dest_dir differing from
        its counterpart is warned and skipped, while canonical symlinks are traversed."""
        dest_dir = self.base / "repo_install"
        (dest_dir / "plugins" / "base.plugin").parent.mkdir(parents=True, exist_ok=True)
        (dest_dir / "plugins" / "base.plugin").write_text("base", encoding="utf-8")

        host_plugins = self.root / "plugins"
        host_plugins.mkdir(parents=True, exist_ok=True)
        (host_plugins / "dynamic.txt").write_text("dynamic", encoding="utf-8")

        # 1. Circular / mismatched symlink: host/plugins/link_to_repo -> dest_dir/plugins
        (host_plugins / "link_to_repo").symlink_to(dest_dir / "plugins")

        # 2. Canonical symlink: host/plugins/canonical_sub -> dest_dir/plugins/canonical_sub
        (dest_dir / "plugins" / "canonical_sub").mkdir(parents=True, exist_ok=True)
        (dest_dir / "plugins" / "canonical_sub" / "leaf.txt").write_text("leaf", encoding="utf-8")
        (host_plugins / "canonical_sub").symlink_to(dest_dir / "plugins" / "canonical_sub")

        set_test_mode(True, enable_logging=True)
        try:
            with self.assertLogs("drift.core.folder_diff", level="WARNING") as cm:
                paths = list_folder_paths(
                    src_dir=host_plugins,
                    base_rel=Path("plugins"),
                    dest_dir=dest_dir,
                    dir_mode="no_dir",
                )
        finally:
            set_test_mode(True, enable_logging=False)

        # Warning logged for link_to_repo
        self.assertTrue(any("Circular self-referential directory symlink detected" in log for log in cm.output))
        # Canonical sub is traversed
        self.assertIn(Path("plugins/canonical_sub/leaf.txt"), paths)
        # Normal host file is included
        self.assertIn(Path("plugins/dynamic.txt"), paths)
        # Anomalous circular link was skipped
        self.assertNotIn(Path("plugins/link_to_repo/base.plugin"), paths)


class TestFolderDiffCyclicReferences(unittest.TestCase):
    """Tests to verify compare_folders handles cyclic symlinks and graphs gracefully without recursion loops."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir()
        self.dst.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_compare_folders_self_referencing_cyclic_symlink(self) -> None:
        """Verifies that self-referencing symlinks in src and dst do not cause infinite recursion."""
        (self.src / "loop").symlink_to(self.src)
        (self.dst / "loop").symlink_to(self.dst)
        (self.src / "app.conf").write_text("setting=1\n", encoding="utf-8")
        (self.dst / "app.conf").write_text("setting=1\n", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertIn(Path("app.conf"), diff.matches)
        self.assertEqual(diff.modified, [])
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.deleted, [])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_compare_folders_mutual_referencing_cyclic_symlinks(self) -> None:
        """Verifies that mutual circular symlinks between subdirectories do not cause infinite recursion."""
        sub_a = self.src / "dir_a"
        sub_b = self.src / "dir_b"
        sub_a.mkdir()
        sub_b.mkdir()
        (sub_a / "to_b").symlink_to(sub_b)
        (sub_b / "to_a").symlink_to(sub_a)
        (sub_a / "file_a.txt").write_text("a", encoding="utf-8")

        dst_sub_a = self.dst / "dir_a"
        dst_sub_b = self.dst / "dir_b"
        dst_sub_a.mkdir()
        dst_sub_b.mkdir()
        (dst_sub_a / "to_b").symlink_to(dst_sub_b)
        (dst_sub_b / "to_a").symlink_to(dst_sub_a)
        (dst_sub_a / "file_a.txt").write_text("a", encoding="utf-8")

        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertIn(Path("dir_a/file_a.txt"), diff.matches)
        self.assertEqual(diff.modified, [])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_compare_folders_cyclic_symlink_in_src_only(self) -> None:
        """Verifies that cyclic symlinks in added src directories do not hang in add_children_as_added."""
        (self.src / "loop").symlink_to(self.src)
        (self.src / "valid.txt").write_text("valid", encoding="utf-8")
        # dst is empty

        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertIn(Path("valid.txt"), diff.added)

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_compare_folders_cyclic_symlink_in_dst_only(self) -> None:
        """Verifies that cyclic symlinks in deleted dst directories do not hang in add_children_as_deleted."""
        (self.dst / "loop").symlink_to(self.dst)
        (self.dst / "deleted.txt").write_text("deleted", encoding="utf-8")
        # src is empty

        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertIn(Path("deleted.txt"), diff.deleted)

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_compare_folders_dag_multiple_links_to_shared_target(self) -> None:
        """Verifies that DAG structures (multiple symlinks pointing to the same directory)
        are correctly evaluated without false loop aborts.
        """
        shared_src = self.base / "shared_src"
        shared_src.mkdir()
        (shared_src / "shared.txt").write_text("shared content", encoding="utf-8")

        (self.src / "link_1").symlink_to(shared_src)
        (self.src / "link_2").symlink_to(shared_src)

        shared_dst = self.base / "shared_dst"
        shared_dst.mkdir()
        (shared_dst / "shared.txt").write_text("shared content", encoding="utf-8")

        (self.dst / "link_1").symlink_to(shared_dst)
        (self.dst / "link_2").symlink_to(shared_dst)

        diff = compare_folders(self.src, self.dst, resolve_symlinks=True)
        self.assertIn(Path("link_1/shared.txt"), diff.matches)
        self.assertIn(Path("link_2/shared.txt"), diff.matches)
        self.assertEqual(diff.modified, [])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_compare_folders_dst_symlink_pointing_to_src(self) -> None:
        """Verifies compare_folders behavior when dst contains a symlink pointing back to src."""
        (self.src / "app.conf").write_text("hello", encoding="utf-8")
        (self.dst / "app.conf").write_text("hello", encoding="utf-8")
        (self.dst / "link_to_src").symlink_to(self.src)

        # src_only=True: link_to_src is ignored since it does not exist in src
        diff_src_only = compare_folders(self.src, self.dst, src_only=True, resolve_symlinks=True)
        self.assertEqual(diff_src_only.matches, [Path("app.conf")])
        self.assertEqual(diff_src_only.deleted, [])

        # src_only=False: link_to_src is traversed and reported in deleted
        diff_full = compare_folders(self.src, self.dst, src_only=False, resolve_symlinks=True)
        self.assertEqual(diff_full.matches, [Path("app.conf")])
        self.assertIn(Path("link_to_src/app.conf"), diff_full.deleted)

    def test_compare_folders_nested_src_inside_dst(self) -> None:
        """Verifies compare_folders behavior when src is physically nested inside dst."""
        workspace = self.base / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "root.txt").write_text("root", encoding="utf-8")

        nested_src = workspace / "render" / "pkg"
        nested_src.mkdir(parents=True, exist_ok=True)
        (nested_src / "pkg.txt").write_text("pkg", encoding="utf-8")

        # src_only=True: only checks pkg.txt against workspace/pkg.txt
        diff_src_only = compare_folders(nested_src, workspace, src_only=True)
        self.assertEqual(diff_src_only.added, [Path("pkg.txt")])
        self.assertEqual(diff_src_only.deleted, [])

        # src_only=False: also reports unclaimed workspace files as deleted
        diff_full = compare_folders(nested_src, workspace, src_only=False)
        self.assertEqual(diff_full.added, [Path("pkg.txt")])
        self.assertIn(Path("root.txt"), diff_full.deleted)
        self.assertIn(Path("render/pkg/pkg.txt"), diff_full.deleted)


class TestCompareFoldersDirMode(unittest.TestCase):
    """Tests for compare_folders dir_mode parameter (DirMode.ALL_DIRS, DirMode.ONLY_EMPTY_DIR, DirMode.NO_DIR)."""

    def setUp(self) -> None:
        set_test_mode(True)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir(parents=True, exist_ok=True)
        self.dst.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _setup_hierarchy(self, root: Path) -> None:
        (root / "root_file.txt").write_text("root", encoding="utf-8")
        (root / "sub").mkdir(parents=True, exist_ok=True)
        (root / "sub" / "file.txt").write_text("sub_file", encoding="utf-8")
        (root / "empty_sub").mkdir(parents=True, exist_ok=True)

    def test_compare_folders_dir_mode_all_dirs(self) -> None:
        self._setup_hierarchy(self.src)
        # Added (src has hierarchy, dst is empty)
        diff = compare_folders(self.src, self.dst, dir_mode=DirMode.ALL_DIRS)
        self.assertEqual(
            diff.added,
            [Path("empty_sub"), Path("root_file.txt"), Path("sub"), Path("sub/file.txt")]
        )
        # Deleted (src is empty, dst has hierarchy)
        diff_rev = compare_folders(self.dst, self.src, dir_mode="all_dirs")
        self.assertEqual(
            diff_rev.deleted,
            [Path("empty_sub"), Path("root_file.txt"), Path("sub"), Path("sub/file.txt")]
        )

    def test_compare_folders_dir_mode_only_empty_dir(self) -> None:
        self._setup_hierarchy(self.src)
        # Added (empty_sub included, intermediate sub excluded)
        diff = compare_folders(self.src, self.dst, dir_mode=DirMode.ONLY_EMPTY_DIR)
        self.assertEqual(
            diff.added,
            [Path("empty_sub"), Path("root_file.txt"), Path("sub/file.txt")]
        )
        # Deleted
        diff_rev = compare_folders(self.dst, self.src, dir_mode="only_empty_dir")
        self.assertEqual(
            diff_rev.deleted,
            [Path("empty_sub"), Path("root_file.txt"), Path("sub/file.txt")]
        )

    def test_compare_folders_dir_mode_no_dir(self) -> None:
        self._setup_hierarchy(self.src)
        # Added (all directories excluded, only files returned)
        diff = compare_folders(self.src, self.dst, dir_mode=DirMode.NO_DIR)
        self.assertEqual(
            diff.added,
            [Path("root_file.txt"), Path("sub/file.txt")]
        )
        # Deleted
        diff_rev = compare_folders(self.dst, self.src, dir_mode="no_dir")
        self.assertEqual(
            diff_rev.deleted,
            [Path("root_file.txt"), Path("sub/file.txt")]
        )

    def test_compare_folders_dir_mode_invalid(self) -> None:
        for invalid in ("invalid-mode", "no-dir", "only-empty-dir", "all-dirs"):
            with self.assertRaises(ValueError) as ctx:
                compare_folders(self.src, self.dst, dir_mode=invalid)
            self.assertIn("Invalid dir_mode", str(ctx.exception))

    def test_compare_folders_single_empty_dir_across_modes(self) -> None:
        empty_dir = self.base / "empty_standalone"
        empty_dir.mkdir(parents=True, exist_ok=True)
        missing_dst = self.base / "nonexistent"

        # ALL_DIRS: empty directory root is returned
        diff_all = compare_folders(empty_dir, missing_dst, dir_mode=DirMode.ALL_DIRS)
        self.assertEqual(diff_all.added, [Path("")])

        # ONLY_EMPTY_DIR: empty directory root is returned
        diff_only = compare_folders(empty_dir, missing_dst, dir_mode=DirMode.ONLY_EMPTY_DIR)
        self.assertEqual(diff_only.added, [Path("")])

        # NO_DIR: directory is omitted entirely
        diff_none = compare_folders(empty_dir, missing_dst, dir_mode=DirMode.NO_DIR)
        self.assertEqual(diff_none.added, [])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_compare_folders_dir_symlink_with_no_dir_unresolved(self) -> None:
        """Verifies that symlinks pointing to directories are preserved as terminal leaf items
        when resolve_symlinks=False, even under dir_mode=NO_DIR."""
        external_dir = self.base / "external_target"
        external_dir.mkdir(parents=True, exist_ok=True)
        (external_dir / "target_file.txt").write_text("content", encoding="utf-8")

        # 1. Symlink in src, dst empty
        (self.src / "link_dir").symlink_to(external_dir)
        diff_added = compare_folders(
            self.src, self.dst, resolve_symlinks=False, dir_mode=DirMode.NO_DIR
        )
        self.assertEqual(diff_added.added, [Path("link_dir")])
        self.assertEqual(diff_added.deleted, [])

        # 2. Symlink in dst, src empty
        diff_deleted = compare_folders(
            self.dst, self.src, resolve_symlinks=False, dir_mode=DirMode.NO_DIR
        )
        self.assertEqual(diff_deleted.deleted, [Path("link_dir")])
        self.assertEqual(diff_deleted.added, [])

        # 3. Symlink in src replacing physical directory with files in dst
        (self.dst / "link_dir").mkdir(parents=True, exist_ok=True)
        (self.dst / "link_dir" / "old.txt").write_text("old", encoding="utf-8")
        diff_replace = compare_folders(
            self.src, self.dst, resolve_symlinks=False, dir_mode=DirMode.NO_DIR
        )
        self.assertIn(Path("link_dir"), diff_replace.added)
        self.assertIn(Path("link_dir/old.txt"), diff_replace.deleted)


class TestFolderListingHelpers(unittest.TestCase):
    """Targeted unit tests for extracted helpers: check_circular_dest_symlink and FolderListingContext."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name).resolve()
        self.dest_dir = self.base / "repo_install"
        self.dest_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_check_circular_dest_symlink_dest_dir_none(self) -> None:
        file_path = self.base / "regular.txt"
        file_path.write_text("hello", encoding="utf-8")
        self.assertFalse(
            check_circular_dest_symlink(file_path, None, Path("regular.txt"))
        )

    def test_check_circular_dest_symlink_not_a_symlink(self) -> None:
        dir_path = self.base / "real_dir"
        dir_path.mkdir()
        self.assertFalse(
            check_circular_dest_symlink(dir_path, self.dest_dir, Path("real_dir"))
        )

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_check_circular_dest_symlink_external_target(self) -> None:
        external_target = self.base / "external"
        external_target.mkdir()
        link_path = self.base / "link"
        link_path.symlink_to(external_target)
        self.assertFalse(
            check_circular_dest_symlink(link_path, self.dest_dir, Path("link"))
        )

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_check_circular_dest_symlink_canonical_target(self) -> None:
        canonical_target = self.dest_dir / "plugins" / "foo"
        canonical_target.mkdir(parents=True, exist_ok=True)
        link_path = self.base / "foo"
        link_path.symlink_to(canonical_target)
        self.assertFalse(
            check_circular_dest_symlink(link_path, self.dest_dir, Path("plugins/foo"))
        )

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_check_circular_dest_symlink_anomalous_loop(self) -> None:
        repo_sub = self.dest_dir / "plugins"
        repo_sub.mkdir(parents=True, exist_ok=True)
        link_path = self.base / "bad_link"
        link_path.symlink_to(repo_sub)

        set_test_mode(True, enable_logging=True)
        try:
            with self.assertLogs("drift.core.folder_diff", level="WARNING") as cm:
                is_anomalous = check_circular_dest_symlink(
                    link_path, self.dest_dir, Path("different/path")
                )
            self.assertTrue(is_anomalous)
            self.assertTrue(any("Circular self-referential directory symlink detected" in log for log in cm.output))
        finally:
            set_test_mode(True, enable_logging=False)

    def test_folder_listing_context_immutability_and_defaults(self) -> None:
        ctx = FolderListingContext()
        self.assertEqual(ctx.root_rel_prefix, Path(""))
        self.assertIsNone(ctx.ignore_handler)
        self.assertTrue(ctx.resolve_symlinks)
        self.assertIsNone(ctx.translate_mode)
        self.assertEqual(ctx.dir_mode, DirMode.ALL_DIRS)
        self.assertIsNone(ctx.dest_dir)

        # Frozen dataclass raises FrozenInstanceError on mutation
        with self.assertRaises((AttributeError, Exception)):
            ctx.dir_mode = DirMode.NO_DIR  # type: ignore

    def test_compare_folders_unclaimed_dst_dot_prefix_literal(self) -> None:
        """Unclaimed literal 'dot-foo' in dst is reported as deleted rather than colliding with src/'dot-foo'."""
        src = self.base / "src_dot"
        dst = self.base / "dst_dot"
        src.mkdir()
        dst.mkdir()
        (src / "dot-foo").write_text("for .foo", encoding="utf-8")
        (dst / ".foo").write_text("for .foo", encoding="utf-8")
        (dst / "dot-foo").write_text("literal orphan", encoding="utf-8")

        diff = compare_folders(src, dst, translate_mode="forward", dir_mode=DirMode.NO_DIR)
        self.assertEqual(diff.added, [])
        self.assertEqual(diff.modified, [])
        self.assertEqual(diff.deleted, [Path("dot-foo")])
        self.assertEqual(diff.matches, [Path("dot-foo")])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_check_circular_dest_symlink_unresolved_dest_dir(self) -> None:
        """check_circular_dest_symlink resolves dest_dir before containment checks."""
        real_dest = self.base / "real_dest"
        real_dest.mkdir()
        (real_dest / "plugins").mkdir()
        dest_alias = self.base / "dest_alias"
        dest_alias.symlink_to(real_dest)

        bad_link = self.base / "bad_alias_link"
        bad_link.symlink_to(real_dest / "plugins")

        set_test_mode(True, enable_logging=True)
        try:
            with self.assertLogs("drift.core.folder_diff", level="WARNING"):
                self.assertTrue(
                    check_circular_dest_symlink(bad_link, dest_alias, Path("other/location"))
                )
        finally:
            set_test_mode(True, enable_logging=False)

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_compare_folders_symlink_normalizes_windows_extended_prefix(self) -> None:
        """compare_folders compares symlink targets through normalize_readlink_target on Windows."""
        src = self.base / "sym_src"
        dst = self.base / "sym_dst"
        src.mkdir()
        dst.mkdir()
        src_link = src / "cfg"
        dst_link = dst / "cfg"
        src_link.symlink_to(self.base / "missing_a")
        dst_link.symlink_to(self.base / "missing_b")

        def _fake_readlink(p: Path) -> str:
            return r"\\?\UNC\srv\share\cfg" if p == src_link else r"\\srv\share\cfg"

        from unittest.mock import patch

        with patch("drift.utils.path_utils.sys.platform", "win32"), patch(
            "drift.utils.file_inspect.os.readlink", side_effect=_fake_readlink
        ):
            diff = compare_folders(src, dst, resolve_symlinks=False)
            self.assertEqual(diff.modified, [])
            self.assertEqual(diff.matches, [Path("cfg")])

    def test_compare_folders_matches_sorted_and_deduplicated(self) -> None:
        """compare_folders returns sorted, deduplicated matches just like added/modified/deleted."""
        src = self.base / "match_src"
        dst = self.base / "match_dst"
        src.mkdir()
        dst.mkdir()
        for name in ("z.txt", "a.txt", "m.txt"):
            (src / name).write_text("same", encoding="utf-8")
            (dst / name).write_text("same", encoding="utf-8")

        diff = compare_folders(src, dst, dir_mode=DirMode.NO_DIR)
        self.assertEqual(diff.matches, [Path("a.txt"), Path("m.txt"), Path("z.txt")])

    @unittest.skipUnless(CAN_SYMLINK, "Symlinks require elevated privileges on Windows")
    def test_list_folder_paths_trailing_slash_ignore_and_no_recurse_when_unresolved(self) -> None:
        """_walk_folder_entry computes is_dir once (matching dir symlinks for ignore rules) and does not recurse when resolve_symlinks=False."""
        target_dir = self.base / "real_dir_target"
        target_dir.mkdir()
        (target_dir / "inner.txt").write_text("inner", encoding="utf-8")
        root = self.base / "list_root"
        root.mkdir()
        (root / "dir_link").symlink_to(target_dir)

        seen_is_dir = {}

        class _RecordingIgnore:
            def match_path(self, rel_path: Path, is_dir: bool = False) -> bool:
                seen_is_dir[rel_path] = is_dir
                return False

        listed = list_folder_paths(
            root,
            ignore_handler=_RecordingIgnore(),  # type: ignore[arg-type]
            resolve_symlinks=False,
        )
        self.assertEqual(listed, [Path("dir_link")])
        self.assertTrue(seen_is_dir[Path("dir_link")])


if __name__ == "__main__":
    unittest.main()
