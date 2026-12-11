"""Phase 2 Lifecycle & Custom Hooks rendering and Merkle DAG digestion.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Layer 2: Pipeline Orchestration
    - render_hooks(hooks, render_cache, settings, ...) -> DigestionResult

Layer 1: DAG Construction & Path Translation
    - build_phase2_hooks_dag(pkg_ctx, render_cache, expected_executable_src_paths, expected_executable_dst_paths) -> PackageHooksNode
===============================================================================
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import FrozenSet, TYPE_CHECKING

if TYPE_CHECKING:
    from ..config.package_context import PackageContext
    from ..config.package_hooks import PackageHooks
    from ..config.workspace_config import SettingsConfig

from ..core.constants import (
    DirMode,
    PackageTier,
)
from ..core.folder_diff import list_folder_paths
from ..utils.func_utils import branch, when_not_none
from .render_cache import RenderCache
from .render_dag import PackageHooksNode
from .render_digester import (
    DigestionContext,
    DigestionResult,
    digest_render_dag,
)
from .render_expansion import build_package_dag
from .render_lock import RenderLockfile, RenderBucket

logger = logging.getLogger(__name__)


def build_phase2_hooks_dag(
    pkg_ctx: "PackageContext",
    render_cache: "RenderCache",
    expected_executable_src_paths: FrozenSet[Path] = frozenset(),
    expected_executable_dst_paths: FrozenSet[Path] = frozenset(),
) -> PackageHooksNode:
    """Constructs and expands the Phase 2 AST Merkle DAG for all files and directories in drift_hooks/."""
    pkg_name = pkg_ctx.package_name
    hooks_src_dir = pkg_ctx.hooks_dir(PackageTier.SOURCE)

    if not hooks_src_dir.is_dir():
        return PackageHooksNode(pkg_name=pkg_name, hook_nodes=[])

    dst_prefix = pkg_ctx.hooks_dir(PackageTier.RENDER)
    all_items = list_folder_paths(
        src_dir=hooks_src_dir,
        base_rel=hooks_src_dir,
        resolve_symlinks=True,
        dir_mode=DirMode.ONLY_EMPTY_DIR,
        ignore_junk_files=True,
    )
    return build_package_dag(
        root_cls=PackageHooksNode,
        items=all_items,
        pkg_ctx=pkg_ctx,
        render_cache=render_cache,
        path_translation={hooks_src_dir: dst_prefix},
        expected_executable_src_paths=expected_executable_src_paths,
        expected_executable_dst_paths=expected_executable_dst_paths,
    )


def render_hooks(
    hooks: "PackageHooks",
    render_cache: "RenderCache",
    settings: "SettingsConfig",
    dry_run: bool = False,
    silent: bool = False,
    no_cache: bool = False,
) -> DigestionResult:
    """Renders all lifecycle & custom hooks in src/<pkg>/drift_hooks into <pkg_render_dir>/.drift/hooks.

    Passes `expected_executable_src_paths` (when `settings.ensure_hooks_executable_in_src` is True) and
    `expected_executable_dst_paths` into the Phase 2 Merkle DAG so `IndependentFileNode.digest` and
    `StaticFileNode` / `EngineOutputFileNode.digest` apply `0o755` immediately before Merkle hashing,
    prunes obsolete hook files, and updates `lockfile.hook_hashes`.
    """
    pkg_ctx = hooks.ctx
    eff_cache = branch(dry_run or no_cache, RenderCache, lambda: render_cache)

    expected_executable_srcs: FrozenSet[Path] = branch(
        settings.ensure_hooks_executable_in_src,
        lambda: frozenset(
            filter(
                None,
                map(
                    lambda cmd: when_not_none(cmd.resolve_source_match(), lambda m: m.path),
                    hooks.internal_commands,
                ),
            )
        ),
        frozenset,
    )
    expected_executable_dsts: FrozenSet[Path] = frozenset(
        filter(None, map(lambda cmd: cmd.render_path, hooks.internal_commands))
    )
    hooks_root = build_phase2_hooks_dag(
        pkg_ctx=pkg_ctx,
        render_cache=eff_cache,
        expected_executable_src_paths=expected_executable_srcs,
        expected_executable_dst_paths=expected_executable_dsts,
    )

    lockfile = RenderLockfile.load_from_dir(pkg_ctx.render_dir)

    ctx = DigestionContext(
        drift_root=pkg_ctx.drift_root,
        package_name=pkg_ctx.package_name,
        package_render_dir=pkg_ctx.render_dir,
        lockfile=lockfile,
        bucket=RenderBucket.HOOKS,
        cache=eff_cache,
        force=no_cache,
        dry_run=dry_run,
        silent=silent,
        expected_executable_src_paths=expected_executable_srcs,
        expected_executable_dst_paths=expected_executable_dsts,
        env_impact=pkg_ctx.env_resolve.impact,
    )

    digest_render_dag(hooks_root, ctx)

    return ctx.result
