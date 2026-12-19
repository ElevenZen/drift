"""Reusable utility functions and mixins for drift test suites."""

import os
import re
import unittest
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Union

from drift.core.constants import PackageTier, set_test_mode

if TYPE_CHECKING:
    from drift.config.package_hooks import PackageHooks
    from drift.config.workspace_config import WorkspaceConfig

# Ensure test mode is active across test runs
set_test_mode(True, enable_logging=False)


def strip_ansi(text: str) -> str:
    """Strips ANSI escape codes from the given string."""
    return re.sub(r'\x1b\[[0-9;]*[a-zA-Z]', '', text)


def normalize_whitespace(text: str) -> str:
    """Collapses consecutive whitespace sequences into a single space and strips ends."""
    return re.sub(r'\s+', ' ', text).strip()


def assert_in_stripped(expected: str, actual: str, test_case: Optional[unittest.TestCase] = None) -> None:
    """
    Asserts that `expected` is contained within `actual` after stripping ANSI codes
    and normalizing whitespace.
    """
    stripped_actual = re.sub(r'\s+', ' ', strip_ansi(actual))
    expected_norm = re.sub(r'\s+', ' ', expected)
    if test_case is not None:
        test_case.assertIn(expected_norm, stripped_actual)
    else:
        assert expected_norm in stripped_actual, f"'{expected_norm}' not found in '{stripped_actual}'"


def add_template_suffix(filename: Union[str, Path], suffix: str = "envst") -> str:
    """
    Inserts a template suffix before the file extension.
    Example: 'drift_package.toml' -> 'drift_package.envst.toml'
    """
    from drift.utils.path_utils import as_posix
    filename_str = as_posix(filename)
    stem, ext = os.path.splitext(filename_str)
    return f"{stem}.{suffix}{ext}"


def add_envst(filename: Union[str, Path]) -> str:
    """Convenience helper to insert '.envst' suffix before file extension."""
    return add_template_suffix(filename, suffix="envst")


class TestCaseUtilityMixin:
    """Mixin for unittest.TestCase classes providing shared assertion helpers."""

    def assertIn_stripped(self, expected: str, actual: str) -> None:
        assert_in_stripped(expected, actual, test_case=self if isinstance(self, unittest.TestCase) else None)


class TestTestUtils(TestCaseUtilityMixin, unittest.TestCase):
    """Unit tests for test utility helpers."""

    def test_strip_ansi(self) -> None:
        colored = "\x1b[31mRed text\x1b[0m and \x1b[1;32mBold Green\x1b[0m"
        self.assertEqual(strip_ansi(colored), "Red text and Bold Green")

    def test_normalize_whitespace(self) -> None:
        messy = "  hello   \n\t world  \n"
        self.assertEqual(normalize_whitespace(messy), "hello world")

    def test_assert_in_stripped(self) -> None:
        actual = "\x1b[32m✨ Initialized\n  workspace!\x1b[0m"
        self.assertIn_stripped("Initialized workspace!", actual)

    def test_add_template_suffix_and_add_envst(self) -> None:
        self.assertEqual(add_template_suffix("drift_package.toml", "mustache"), "drift_package.mustache.toml")
        self.assertEqual(add_envst("drift_package.toml"), "drift_package.envst.toml")
        self.assertEqual(add_envst(Path("config.bash")), "config.envst.bash")

    def test_pluralize_and_format_counted_items(self) -> None:
        from drift.utils.func_utils import format_counted_items, pluralize

        self.assertEqual(pluralize(0, "package"), "packages")
        self.assertEqual(pluralize(1, "package"), "package")
        self.assertEqual(pluralize(2, "package"), "packages")
        self.assertEqual(pluralize(1, "entry", "entries"), "entry")
        self.assertEqual(pluralize(3, "entry", "entries"), "entries")

        self.assertEqual(format_counted_items([], "package"), "0 packages")
        self.assertEqual(format_counted_items(["mise"], "package"), "1 package: mise")
        self.assertEqual(format_counted_items(["mise", "git"], "package"), "2 packages: mise, git")
        self.assertEqual(format_counted_items(["a", "b"], "entry", "entries"), "2 entries: a, b")


if __name__ == "__main__":
    unittest.main()


def make_test_package_context(
    package_name: str = "default_pkg",
    drift_root: Optional[Path] = None,
    source_dir: Optional[Path] = None,
    render_dir: Optional[Path] = None,
    install_dir: Optional[Path] = None,
    target_dir: Optional[Path] = None,
    **kwargs,
):
    """Builds a canonical PackageContext with valid absolute paths for unit tests."""
    from drift.config.package_context import PackageContext

    root = (drift_root or Path("/workspace")).resolve()
    return PackageContext(
        package_name=package_name,
        source_dir=(source_dir or (root / "src" / package_name)),
        render_dir=(render_dir or (root / "render" / package_name)),
        install_dir=(install_dir or (root / "install" / package_name)),
        target_dir=(target_dir or (root.parent / "target_home")),
        drift_root=root,
        **kwargs,
    )


def make_package_hooks(
    data: dict,
    workspace_config: "WorkspaceConfig",
    package_name: str = "default_pkg",
    tier: PackageTier = PackageTier.SOURCE,
) -> "PackageHooks":
    """Builds a PackageContext from workspace_config and parses PackageHooks.from_dict(data, ctx, tier)."""
    from drift.config.package_context import PackageContext
    from drift.config.package_hooks import PackageHooks

    ctx = PackageContext.create(package_name=package_name, workspace_config=workspace_config)
    return PackageHooks.from_dict(
        data,
        ctx=ctx,
        tier=tier,
        default_timeout=workspace_config.settings.hook_timeout,
    )
