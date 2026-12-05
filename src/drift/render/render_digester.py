"""Graph digestion engine, in-place file generation, cache verification, and scoped pruning.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Topological DAG Digestion (digest_render_dag -> topological_sort_nodes)
       - Sorts nodes from leaves (prerequisites) to root container via DFS
         post-order traversal (raising CyclicDependencyError on cycles) and
         invokes node.digest(context) sequentially.

    2. Lockfile Cache Verification (check_and_apply_cache)
       - Bypasses cache when context.force is True or when a configured hook
         output lacks executable bits (check_missing_executable_mode).
       - Queries context.lockfile.check_lockfile_matches; on hit, attaches
         collect_node_subtree_hashes(node) onto NodeHashes.subtree_hashes,
         updates context.result.skipped_paths, active_hashes, context.cache,
         and appends SKIP_IDENTICAL.

    3. Phase-Scoped Obsolete Pruning
       - prune_obsolete_config_files(context): prunes unrendered
         drift_package[.local].toml across .drift/, .drift/render/, and
         .drift/render/package/.
       - prune_obsolete_hooks(context): prunes obsolete scripts and empty
         directories under .drift/hooks/ via _prune_obsolete_entries.
       - prune_obsolete_payload_files(context): prunes obsolete payload files
         and empty directories via list_folder_paths(DirMode.ONLY_EMPTY_DIR)
         and _prune_obsolete_entries while shielding .drift/ via
         is_drift_internal_path.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Inspection & Predicates
        is_drift_internal_path(rel_path, package_render_dir) -> bool

    Layer 2: Digestion Models, Cache Application & Scoped Pruning
        DigestionResult (actions, rendered_paths, skipped_paths, pruned_paths,
        updated_lockfile, active_paths, rebase)
        DigestionContext (execution flags, template_env_scope, hash helpers,
        log_action, save_lockfile, add_active_hash)
        check_and_apply_cache(node, target_path, context) -> bool
        _prune_obsolete_entries(candidates, active_set, stop_dir, context) -> List[Path]
        prune_obsolete_config_files(context) -> List[Path]
        prune_obsolete_hooks(context) -> List[Path]
        prune_obsolete_payload_files(context) -> List[Path]

    Layer 3: Top-Level Graph Digester & Orchestrator
        topological_sort_nodes(root_node) -> List[Node]
        digest_render_dag(root, context) -> DigestionResult
===============================================================================
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ContextManager, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from ..utils.env_utils import EnvImpact

logger = logging.getLogger(__name__)

from ..core.constants import (
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_INTERNAL_RENDER_DIR_NAME,
    DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME,
    DRIFT_INTERNAL_HOOKS_DIR_NAME,
    PACKAGE_CONFIG_FILE_NAME,
    PACKAGE_CONFIG_LOCAL_FILE_NAME,
    DirMode,
)
from ..core.exceptions import CyclicDependencyError
from ..core.file_action import FileAction, NormalFileAction, FileActionType, format_action_line
from ..core.folder_diff import list_folder_paths
from ..utils.file_ops import prune_empty_parents
from ..utils.func_utils import when_none, when_not_none
from ..utils.path_utils import (
    rebase_path,
    resolve_hybrid_path,
    to_relative_path,
)
from .render_cache import RenderCache
from .render_lock import RenderLockfile, RenderBucket
from .render_dag import Node, check_missing_executable_mode


# =====================================================================
# Layer 1: Inspection & Predicates
# =====================================================================

def is_drift_internal_path(rel_path: Path, package_render_dir: Path) -> bool:
    """Checks if rel_path (relative to package_render_dir or absolute) is within package_render_dir/.drift/."""
    sub_rel = to_relative_path(rel_path, package_render_dir)
    return bool(sub_rel.parts and sub_rel.parts[0] == DRIFT_INTERNAL_DIR_NAME)


# =====================================================================
# Layer 2: Digestion Models & Cache Helpers
# =====================================================================

@dataclass
class DigestionResult:
    """Structured result container summarizing digestion execution."""

    actions: List[FileAction] = field(default_factory=list)
    rendered_paths: List[Path] = field(default_factory=list)
    skipped_paths: List[Path] = field(default_factory=list)
    pruned_paths: List[Path] = field(default_factory=list)
    updated_lockfile: RenderLockfile = field(default_factory=RenderLockfile)

    @property
    def active_paths(self) -> List[Path]:
        """All currently active files and empty directories (rendered + skipped)."""
        return self.rendered_paths + self.skipped_paths

    @property
    def rendered_count(self) -> int:
        return len(self.rendered_paths)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped_paths)

    @property
    def pruned_count(self) -> int:
        return len(self.pruned_paths)

    def rebase(self, old_base: Path, new_base: Path) -> "DigestionResult":
        """Returns a copy with all action and path lists rebased from `old_base` onto `new_base`."""
        if old_base == new_base:
            return self

        def _rebase_one(path: Path) -> Path:
            return when_none(rebase_path(path, old_base, new_base), path)

        return replace(
            self,
            actions=list(map(lambda a: a.rebased(old_base, new_base), self.actions)),
            rendered_paths=list(map(_rebase_one, self.rendered_paths)),
            skipped_paths=list(map(_rebase_one, self.skipped_paths)),
            pruned_paths=list(map(_rebase_one, self.pruned_paths)),
        )


@dataclass
class DigestionContext:
    """Execution context passed through Node.digest() calls."""

    drift_root: Path
    package_name: str
    # relative path to package render directory (e.g., "src/my_package/.drift/render/") or absolute path for external render directories
    package_render_dir: Path
    lockfile: RenderLockfile
    bucket: RenderBucket
    cache: RenderCache
    force: bool = False
    dry_run: bool = False
    silent: bool = False
    executable_src_paths: FrozenSet[Path] = field(default_factory=frozenset)
    executable_dst_paths: FrozenSet[Path] = field(default_factory=frozenset)
    env_impact: Optional["EnvImpact"] = None

    # Result container mutated during traversal (all paths relative to drift_root)
    result: DigestionResult = field(default_factory=DigestionResult)
    # Active hashes set accumulated for lockfile synchronization
    active_hashes: Set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if not self.result.updated_lockfile.get_all_hashes():
            self.result.updated_lockfile = self.lockfile

    def template_env_scope(self) -> ContextManager[Any]:
        """Returns an os.environ context manager scoped strictly to template engine invocations."""
        return when_none(when_not_none(self.env_impact, lambda imp: imp.scope()), nullcontext)

    @property
    def absolute_package_render_dir(self) -> Path:
        """Returns absolute path to the package render directory."""
        return resolve_hybrid_path(
            self.package_render_dir,
            self.drift_root,
            field_desc="package_render_dir",
            error_cls=ValueError,
        )

    def hash_file(self, file_path: Path) -> Optional[str]:
        """Computes file hash on disk, using package-relative path if within package render directory."""
        from .render_hasher import hash_file_disk
        return hash_file_disk(file_path, package_render_dir=self.absolute_package_render_dir)

    def hash_directory(self, dir_path: Path) -> Optional[str]:
        """Computes directory hash on disk, using package-relative path if within package render directory."""
        from .render_hasher import hash_directory_disk
        return hash_directory_disk(dir_path, package_render_dir=self.absolute_package_render_dir)

    def log_action(self, action: FileAction) -> None:
        """Logs action line using logger.debug when silent=True, or logger.info otherwise."""
        line = format_action_line(action, drift_root=self.drift_root)
        if self.silent:
            logger.debug(line)
        else:
            logger.info(line)

    def save_lockfile(self) -> None:
        """Saves updated lockfile to package render directory unless dry_run is set."""
        if not self.dry_run:
            self.lockfile.save_to_dir(self.absolute_package_render_dir)

    def add_active_hash(self, merkle_hash: Optional[str]) -> None:
        """Records a resolved Merkle hash in active_hashes if not None."""
        if merkle_hash is not None:
            self.active_hashes.add(merkle_hash)


def check_and_apply_cache(
    node: Node,
    target_path: Path,
    context: DigestionContext,
) -> bool:
    """Checks if the node is already cached in lockfile; if so, populates hashes and records as skipped.

    Returns True if cache hit (skipped), False if execution/generation is needed.
    """
    if context.force:
        logger.debug(f"[Cache] Force bypass (context.force=True) for '{target_path}'.")
        return False

    if check_missing_executable_mode(target_path, context.executable_dst_paths):
        logger.debug(f"[Cache] Executable permission missing for configured hook '{target_path}'; forcing update.")
        return False

    cached = context.lockfile.check_lockfile_matches(
        context.bucket,
        node,
        context.drift_root,
        package_render_dir=context.absolute_package_render_dir,
    )
    if cached is not None:
        from .render_dag import collect_node_subtree_hashes
        enriched = replace(cached, subtree_hashes=collect_node_subtree_hashes(node))
        node.hashes = enriched
        context.result.skipped_paths.append(target_path)
        context.add_active_hash(enriched.merkle_hash)
        src_path = getattr(node, "src_path", None)
        if context.cache is not None:
            context.cache.set(target_path, enriched, src_path=src_path)

        engine_name = getattr(getattr(node, "engine_config", None), "name", None)
        action = NormalFileAction(
            action_type=FileActionType.SKIP_IDENTICAL,
            src_path=src_path or target_path,
            dst_path=target_path,
            reason=engine_name or "<unnamed engine>",
        )
        context.result.actions.append(action)
        from .render_hasher import format_hash_log
        logger.debug(
            format_action_line(
                action,
                drift_root=context.drift_root,
            )
        )
        logger.debug(f"[Cache] Cache HIT for '{target_path}': merkle_hash={format_hash_log(cached.merkle_hash)}.")
        return True

    logger.debug(f"[Cache] Cache MISS for '{target_path}' (bucket={context.bucket.value}).")
    return False


# =====================================================================
# Layer 2: Scoped Pruning Subsystems
# =====================================================================

def prune_obsolete_config_files(context: DigestionContext) -> List[Path]:
    """Prunes unrendered config files (drift_package.toml, drift_package.local.toml) from .drift/ and .drift/render/."""
    package_render_dir = context.absolute_package_render_dir
    render_internal = package_render_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_RENDER_DIR_NAME
    candidates = [
        package_render_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME,
        package_render_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_LOCAL_FILE_NAME,
        render_internal / PACKAGE_CONFIG_FILE_NAME,
        render_internal / PACKAGE_CONFIG_LOCAL_FILE_NAME,
        render_internal / DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME / PACKAGE_CONFIG_FILE_NAME,
        render_internal / DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME / PACKAGE_CONFIG_LOCAL_FILE_NAME,
    ]
    active_set = set(context.result.active_paths)
    pruned: List[Path] = []

    for cand in candidates:
        if cand.is_file() and cand not in active_set:
            if not context.dry_run:
                cand.unlink()
            action = NormalFileAction(action_type=FileActionType.DELETE_ITEM, dst_path=cand)
            context.log_action(action)
            pruned.append(cand)

    return sorted(pruned)


def _prune_obsolete_entries(
    candidates: Sequence[Path],
    active_set: Set[Path],
    stop_dir: Path,
    context: DigestionContext,
) -> List[Path]:
    """Deletes obsolete files and empty directories from `candidates` not in `active_set`, logging each action."""
    pruned: List[Path] = []
    for cand in reversed(candidates):
        if cand in active_set:
            continue
        if cand.is_file():
            if not context.dry_run:
                cand.unlink()
                prune_empty_parents(cand.parent, stop_dir)
            context.log_action(NormalFileAction(action_type=FileActionType.DELETE_ITEM, dst_path=cand))
            pruned.append(cand)
        elif cand.is_dir():
            if not context.dry_run and not any(cand.iterdir()):
                cand.rmdir()
                prune_empty_parents(cand.parent, stop_dir)
            context.log_action(NormalFileAction(action_type=FileActionType.DELETE_ITEM, dst_path=cand))
            pruned.append(cand)
    return sorted(pruned)


def prune_obsolete_hooks(context: DigestionContext) -> List[Path]:
    """Removes obsolete hook scripts and empty directory placeholders from .drift/hooks/."""
    hooks_dir = context.absolute_package_render_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME
    if not hooks_dir.is_dir():
        return []
    candidates = list_folder_paths(hooks_dir, base_rel=hooks_dir, dir_mode=DirMode.ONLY_EMPTY_DIR)
    return _prune_obsolete_entries(candidates, set(context.result.active_paths), hooks_dir, context)


def prune_obsolete_payload_files(context: DigestionContext) -> List[Path]:
    """Removes obsolete payload files and empty directories, strictly shielding .drift/."""
    disk_pkg = context.absolute_package_render_dir
    if not disk_pkg.is_dir():
        return []
    candidates = list_folder_paths(disk_pkg, base_rel=disk_pkg, dir_mode=DirMode.ONLY_EMPTY_DIR)
    payload_candidates: Tuple[Path, ...] = tuple(
        filter(lambda cand: not is_drift_internal_path(cand, disk_pkg), candidates)
    )
    return _prune_obsolete_entries(payload_candidates, set(context.result.active_paths), disk_pkg, context)


# =====================================================================
# Layer 3: Top-Level Graph Digester & Orchestrator
# =====================================================================

def topological_sort_nodes(root_node: Node) -> List[Node]:
    """Topologically sorts a DAG using depth-first post-order traversal.

    Returns nodes in order from leaves (prerequisites) to root (dependent container).

    Raises:
        CyclicDependencyError: If a cyclic dependency is detected.
    """
    visited: Dict[int, int] = {}  # id(node) -> state: 1=visiting, 2=visited
    result: List[Node] = []

    def dfs(n: Node) -> None:
        nid = id(n)
        if visited.get(nid, 0) == 1:
            raise CyclicDependencyError(f"Cyclic dependency detected in render graph involving node: '{n.value}'")
        if visited.get(nid, 0) == 2:
            return

        visited[nid] = 1
        for dep in n.depends_on:
            dfs(dep)
        visited[nid] = 2
        result.append(n)

    dfs(root_node)
    return result


def digest_render_dag(root: Node, context: DigestionContext) -> DigestionResult:
    """Topologically walks the AST and executes polymorphic digestion across all nodes."""
    nodes = topological_sort_nodes(root)
    for node in nodes:
        node.digest(context)

    return context.result
