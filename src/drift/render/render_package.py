"""Phase 3 Package Payload rendering and full single-package render orchestration.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Pass 1 — Initial Config & Hooks Compilation (_compile_config_and_hooks)
       - Snapshots render directory existence and initial render_lock.json text
         (_read_optional_lockfile_text).
       - Compiles Phase 1 (PackageConfig.compile_from_source_dir) and Phase 2
         (render_hooks) so requirements, probe, and prepare_source can execute.

    2. Requirements Evaluation & prepare_source (_evaluate_requirements_and_prepare_source)
       - Evaluates [package.requirements] and probe hook; on SKIPPED during a
         cold non-dry-run render (render/<pkg>/ did not exist beforehand), cleans
         up the newly created render/<pkg>/ via remove_tree and invalidates
         workspace_config.render_cache prefix before returning SKIPPED.
       - Triggers prepare_source via _trigger_prepare_source_with_notice; if
         prepare_source succeeds (source_may_change=True), invalidates the
         package render_cache prefix, re-runs _compile_config_and_hooks (Pass 2),
         and folds Pass 1 + Pass 2 actions with merge_render_actions.

    3. Phase 3 Payload Digestion & post_render Hook (_execute_phase3_payload)
       - Synchronizes .drift_ignore into .drift/ via handle_driftignore_file
         and validates against nested ignore files (DriftIgnore.load_from_dir).
       - Builds Phase 3 DAG (build_phase3_payload_dag -> _is_renderable_payload_item
         -> build_package_dag), digests into RenderBucket.PAYLOAD via
         digest_render_dag (passing env_impact on DigestionContext without
         mutating process-global os.environ), and triggers post_render lifecycle
         hook (pkg_config.hooks.trigger_post_render).

    4. Cross-Phase Render Input Pruning, Lockfile Diffing & Result Assembly (render_package)
       - Prunes obsolete `.drift/render/` intermediate inputs across Phases 1–3
         via prune_obsolete_render_inputs (shielding Phase 1 dry-run prunes).
       - Compares assembled RenderLockfile.to_json_text() against initial text
         (accounting for unmaterialized dry-run nodes) to emit SKIP_IDENTICAL
         vs WRITE_CACHE, folds all phase actions via merge_render_actions, and
         returns PackageRenderResult with status UP_TO_DATE or SUCCESS.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: DAG Construction & Candidate Filtering
        _is_renderable_payload_item(item, src_dir_to_render, pkg_config) -> bool
        build_phase3_payload_dag(pkg_config, render_cache) -> PackagePayloadNode

    Layer 2: Control-Plane Helpers & Sub-Stage Execution
        _log_render_control_action(action, drift_root, silent) -> None
        _merge_render_action_pair(prev, curr) -> FileAction
        merge_render_actions(*action_groups) -> List[FileAction]
        handle_driftignore_file(package_dir, render_pkg_dir, dry_run, no_cache, silent, drift_root) -> List[FileAction]
        _trigger_prepare_source_with_notice(pkg_config, render_cache, resolved_hook_flags) -> HookResult
        _execute_phase3_payload(pkg_config, render_cache, opts, resolved_hook_flags) -> Tuple[DigestionResult, List[FileAction], List[str], List[str]]
        _read_optional_lockfile_text(lock_path) -> Optional[str]
        _compile_config_and_hooks(workspace_config, package_dir, opts) -> Tuple[PackageConfig, DigestionResult, DigestionResult]
        _evaluate_requirements_and_prepare_source(pkg_config, workspace_config, opts, hook_flags) -> Tuple[Optional[PackageRenderResult], bool]

    Layer 3: Single-Package Pipeline Entry Point
        render_package(workspace_config, package_dir, options) -> PackageRenderResult
===============================================================================
"""

from __future__ import annotations

from itertools import chain
import logging
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from ..config.workspace_config import WorkspaceConfig
    from ..hooks.lifecycle_hooks import HookExecFlags, HookResult

from ..core.constants import (
    DRIFT_IGNORE_FILE_NAME,
    DRIFT_IGNORE_LEGACY_FILE_NAME,
    DRIFT_IGNORE_FILE_NAME_LIST,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_HOOKS_DIR_NAME,
    RENDER_LOCK_FILE_NAME,
    DirMode,
)
from ..config.package_config import PackageConfig
from ..core.file_action import (
    FileAction,
    FileActionType,
    NormalFileAction,
    format_action_line,
    is_mutating_action,
)
from ..models import PackageRenderResult, RenderOptions
from ..utils.file_inspect import contents_differ, permissions_differ
from ..utils.file_ops import copy_file, remove_tree
from ..utils.func_utils import branch, choose
from ..utils.path_utils import is_relative_to, to_relative_posix
from ..core.folder_diff import list_folder_paths
from .render_cache import RenderCache
from .render_dag import PackagePayloadNode
from .render_expansion import build_package_dag
from .render_digester import (
    DigestionContext,
    DigestionResult,
    digest_render_dag,
    is_drift_internal_path,
    prune_obsolete_render_inputs,
)
from .render_lock import RenderLockfile, RenderBucket

logger = logging.getLogger(__name__)


# =====================================================================
# Layer 1: DAG Construction & Candidate Filtering
# =====================================================================

def _is_renderable_payload_item(
    item: Path,
    src_dir_to_render: Path,
    pkg_config: PackageConfig,
) -> bool:
    """Filters out control-plane metadata, hidden files, and hooks from Phase 3 payload candidates."""
    rel = item.relative_to(src_dir_to_render)

    # 1. Skip if the file is the package config file or its template
    if pkg_config.is_package_config_file(item):
        return False

    # 2. Skip any '.*' files (except .drift_ignore) in rendering process and print info
    if rel.name.startswith(".") and rel.name not in DRIFT_IGNORE_FILE_NAME_LIST:
        logger.info(
            f"ℹ️  [SKIP] Skipping hidden file '{rel.as_posix()}' in rendering. "
            "All hidden files to be deployed must use the 'dot-' prefix in source templates."
        )
        return False

    # 3. Skip root .drift_ignore
    if len(rel.parts) == 1 and rel.name in DRIFT_IGNORE_FILE_NAME_LIST:
        return False

    # 4. Skip drift_hooks/ (handled in Phase 2) and .drift/ internal directory if present
    if is_relative_to(rel, Path(DRIFT_HOOKS_DIR_NAME)) or is_relative_to(rel, Path(DRIFT_INTERNAL_DIR_NAME)):
        return False

    return True


def build_phase3_payload_dag(
    pkg_config: PackageConfig,
    render_cache: "RenderCache",
) -> PackagePayloadNode:
    """Constructs and expands the Phase 3 AST Merkle DAG for package payload dotfiles."""
    pkg_name = pkg_config.name
    pkg_ctx = pkg_config.ctx

    src_dir_to_render = pkg_config.get_source_directory_to_render()
    if not src_dir_to_render.exists() or not src_dir_to_render.is_dir():
        raise FileNotFoundError(f"Package '{pkg_name}' source directory not found: '{src_dir_to_render.as_posix()}'")

    all_items = list_folder_paths(
        src_dir=src_dir_to_render,
        base_rel=src_dir_to_render,
        resolve_symlinks=True,
        dir_mode=DirMode.ONLY_EMPTY_DIR,
        ignore_junk_files=True,
    )
    payload_items = list(filter(
        lambda item: _is_renderable_payload_item(item, src_dir_to_render, pkg_config),
        all_items,
    ))

    return build_package_dag(
        root_cls=PackagePayloadNode,
        items=payload_items,
        pkg_ctx=pkg_ctx,
        render_cache=render_cache,
        path_translation={src_dir_to_render: pkg_ctx.render_dir},
    )


# =====================================================================
# Layer 2: Single-Package Pipeline Orchestration
# =====================================================================

def _log_render_control_action(
    action: FileAction,
    drift_root: Optional[Path] = None,
    silent: bool = False,
) -> None:
    """Logs a control-plane render action consistently with DigestionContext."""
    line = format_action_line(action, drift_root=drift_root)
    if silent or not is_mutating_action(action):
        logger.debug(line)
    else:
        logger.info(line)


def _merge_render_action_pair(prev: FileAction, curr: FileAction) -> FileAction:
    """Folds two sequential render actions targeting the same dst_path within one render run."""
    return branch(
        curr.action_type == FileActionType.SKIP_IDENTICAL and is_mutating_action(prev),
        lambda: prev,
        prev.action_type == FileActionType.CREATE_COPY and curr.action_type == FileActionType.UPDATE_COPY,
        lambda: replace(curr, action_type=FileActionType.CREATE_COPY),
        lambda: curr,
    )


def merge_render_actions(*action_groups: Sequence[FileAction]) -> List[FileAction]:
    """Merges sequential render phase action groups, deduplicating by dst_path while preserving order."""
    all_items = tuple(chain.from_iterable(action_groups))
    passthru_actions = tuple(filter(lambda a: a.dst_path is None, all_items))
    path_actions = filter(lambda a: a.dst_path is not None, all_items)
    merged_by_dst: Dict[Path, FileAction] = {}
    for act in path_actions:
        assert act.dst_path is not None
        if act.dst_path in merged_by_dst:
            merged_by_dst[act.dst_path] = _merge_render_action_pair(merged_by_dst[act.dst_path], act)
        else:
            merged_by_dst[act.dst_path] = act
    return [*passthru_actions, *merged_by_dst.values()]


def handle_driftignore_file(
    package_dir: Path,
    render_pkg_dir: Path,
    dry_run: bool = False,
    no_cache: bool = False,
    silent: bool = False,
    drift_root: Optional[Path] = None,
) -> List[FileAction]:
    """Synchronizes .drift_ignore into .drift/ control plane and returns recorded FileActions."""
    package_name = package_dir.name
    misspelled_path = package_dir / DRIFT_IGNORE_LEGACY_FILE_NAME
    correct_path = package_dir / DRIFT_IGNORE_FILE_NAME
    dest_correct = render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / DRIFT_IGNORE_FILE_NAME

    src_ignore: Optional[Path] = None
    if correct_path.exists():
        if correct_path.is_dir():
            raise ValueError(f"The path '{correct_path.as_posix()}' is a directory, but must be a file.")
        if misspelled_path.is_file():
            logger.warning(
                f"Both '{DRIFT_IGNORE_FILE_NAME}' and legacy '{DRIFT_IGNORE_LEGACY_FILE_NAME}' exist in package '{package_name}'. "
                f"The misspelled file '{DRIFT_IGNORE_LEGACY_FILE_NAME}' will be ignored; using '{DRIFT_IGNORE_FILE_NAME}'."
            )
        src_ignore = correct_path
    elif misspelled_path.is_file():
        logger.warning(
            f"Package '{package_name}' contains a misspelled ignore file '{DRIFT_IGNORE_LEGACY_FILE_NAME}'. "
            f"Please rename it to '{DRIFT_IGNORE_FILE_NAME}'."
        )
        src_ignore = misspelled_path

    if src_ignore is not None:
        action_type = branch(
            not dest_correct.is_file(),
            lambda: FileActionType.CREATE_COPY,
            no_cache or contents_differ(src_ignore, dest_correct) or permissions_differ(src_ignore, dest_correct),
            lambda: FileActionType.UPDATE_COPY,
            lambda: FileActionType.SKIP_IDENTICAL,
        )
        action = NormalFileAction(
            action_type=action_type,
            src_path=src_ignore,
            dst_path=dest_correct,
        )
        _log_render_control_action(action, drift_root=drift_root, silent=silent)
        if not dry_run and action_type != FileActionType.SKIP_IDENTICAL:
            dest_correct.parent.mkdir(parents=True, exist_ok=True)
            copy_file(src_ignore, dest_correct)
        return [action]

    if dest_correct.is_file():
        if not dry_run:
            dest_correct.unlink()
        del_action = NormalFileAction(
            action_type=FileActionType.DELETE_ITEM,
            dst_path=dest_correct,
        )
        _log_render_control_action(del_action, drift_root=drift_root, silent=silent)
        return [del_action]

    return []


def _trigger_prepare_source_with_notice(
    pkg_config: PackageConfig,
    render_cache: "RenderCache",
    resolved_hook_flags: "HookExecFlags",
) -> "HookResult":
    """Triggers prepare_source hook, logging an informational notice when skipped in dry-run."""
    if resolved_hook_flags.dry_run and resolved_hook_flags.no_hooks:
        if pkg_config.hooks.prepare_source is not None:
            logger.info(
                f"🪝  [DRY-RUN] Skipped prepare_source hook for '{pkg_config.name}' (zero-mutation mode). "
                f"Note: Dynamically generated templates will not appear in this plan. "
                f"Pass '--with-hooks' to execute pre-flight hooks."
            )
    return pkg_config.hooks.trigger_prepare_source(
        render_cache=render_cache,
        flags=resolved_hook_flags,
    )


def _execute_phase3_payload(
    pkg_config: PackageConfig,
    render_cache: "RenderCache",
    opts: RenderOptions,
    resolved_hook_flags: "HookExecFlags",
) -> Tuple[DigestionResult, List[FileAction], List[str], List[str]]:
    """Executes .drift_ignore synchronization, Phase 3 payload DAG digestion, and post_render hook."""
    from ..core.ignore import DriftIgnore

    package_name = pkg_config.name
    pkg_ctx = pkg_config.ctx
    package_dir = pkg_ctx.source_dir
    render_pkg_dir = pkg_ctx.render_dir

    driftignore_actions = handle_driftignore_file(
        package_dir=package_dir,
        render_pkg_dir=render_pkg_dir,
        dry_run=opts.dry_run,
        no_cache=opts.no_cache,
        silent=opts.silent,
        drift_root=pkg_ctx.drift_root,
    )

    # Proactively check for nested ignore files and trigger clean validation
    DriftIgnore.load_from_dir(package_dir, is_source=True)

    # Phase 3 AST Merkle DAG construction & expansion (isolate cache on dry_run / no_cache so simulated nodes never pollute workspace_config.render_cache)
    eff_cache = branch(opts.dry_run or opts.no_cache, RenderCache, lambda: render_cache)
    payload_root = build_phase3_payload_dag(
        pkg_config=pkg_config,
        render_cache=eff_cache,
    )

    # Digestion & scoped pruning (strictly shielding .drift/)
    lockfile = RenderLockfile.load_from_dir(render_pkg_dir)
    ctx = DigestionContext(
        drift_root=pkg_ctx.drift_root,
        package_name=package_name,
        package_render_dir=render_pkg_dir,
        lockfile=lockfile,
        bucket=RenderBucket.PAYLOAD,
        cache=eff_cache,
        force=opts.no_cache,
        dry_run=opts.dry_run,
        silent=opts.silent,
        env_impact=pkg_ctx.env_resolve.impact,
    )

    digest_render_dag(payload_root, ctx)

    if any(a.dst_path is None for a in ctx.result.actions):
        raise RuntimeError(f"Unexpected render action with dst_path=None in package '{package_name}'.")
    payload_actions: Tuple[FileAction, ...] = tuple(
        filter(
            lambda a: not is_drift_internal_path(a.dst_path, render_pkg_dir),  # type: ignore[arg-type]
            ctx.result.actions,
        )
    )

    rendered_files: List[str] = list(map(
        lambda a: to_relative_posix(a.dst_path, render_pkg_dir),  # type: ignore[arg-type]
        filter(
            lambda a: a.action_type == FileActionType.RENDER_ITEM,
            payload_actions,
        ),
    ))
    copied_files: List[str] = list(map(
        lambda a: to_relative_posix(a.dst_path, render_pkg_dir),  # type: ignore[arg-type]
        filter(
            lambda a: a.action_type in (FileActionType.CREATE_COPY, FileActionType.UPDATE_COPY),
            payload_actions,
        ),
    ))

    pkg_config.hooks.trigger_post_render(
        flags=resolved_hook_flags,
    )
    if opts.silent:
        logger.debug(f"✨ Package '{package_name}' rendered successfully.")
    else:
        logger.info(f"✨ Package '{package_name}' rendered successfully.")

    return ctx.result, driftignore_actions, rendered_files, copied_files


def _read_optional_lockfile_text(lock_path: Path) -> Optional[str]:
    """Reads existing render_lock.json text if present on disk, returning None otherwise."""
    if not lock_path.is_file():
        return None
    try:
        return lock_path.read_text(encoding="utf-8")
    except OSError:
        return None


def _compile_config_and_hooks(
    workspace_config: WorkspaceConfig,
    package_dir: Path,
    opts: RenderOptions,
) -> Tuple[PackageConfig, DigestionResult, DigestionResult]:
    """Compiles Phase 1 package configuration and Phase 2 lifecycle/custom hooks."""
    from .render_hooks import render_hooks

    pkg_config, phase1_res = PackageConfig.compile_from_source_dir(
        package_dir=package_dir,
        workspace_config=workspace_config,
        dry_run=opts.dry_run,
        silent=opts.silent,
        no_cache=opts.no_cache,
    )
    phase2_res = render_hooks(
        hooks=pkg_config.hooks,
        render_cache=workspace_config.render_cache,
        settings=workspace_config.settings,
        dry_run=opts.dry_run,
        silent=opts.silent,
        no_cache=opts.no_cache,
    )
    return pkg_config, phase1_res, phase2_res


def _evaluate_requirements_and_prepare_source(
    pkg_config: PackageConfig,
    workspace_config: WorkspaceConfig,
    opts: RenderOptions,
    hook_flags: "HookExecFlags",
) -> Tuple[Optional[PackageRenderResult], bool]:
    """Evaluates `[package.requirements]` / `probe` and triggers `prepare_source`.

    Why `render_package` runs Phase 1 + Phase 2 *before* this stage and conditionally *after* it:
    1. `[package.requirements]` and `[hooks]` live inside compiled `drift_package[.envst].toml` / `drift_package.py`
       (Phase 1), and `probe` / `prepare_source` scripts in `drift_hooks/` may be templates (Phase 2).
    2. Declarative `[package.requirements]` checks genuine host facts and host startup `os.environ` without
       mutating `os.environ`, while `probe` and `prepare_source` build explicit subprocess `env=` dicts
       internally via `hook_flags` (`load_envs=True`).
    3. When `prepare_source` executes (`prep_res.status == "SUCCESS"`), it may dynamically generate or
       mutate config files or hook scripts in `src/<pkg>/`, requiring a second Phase 1 + Phase 2 pass
       before Phase 3 payload rendering begins.

    Returns:
        `(skip_result, source_may_change)`: `skip_result` is populated when requirements fail;
        `source_may_change` is True iff `prepare_source` executed and succeeded.
    """
    package_name = pkg_config.name
    is_satisfied, failure_reason = pkg_config.evaluate_requirements(
        render_cache=workspace_config.render_cache,
        flags=hook_flags,
    )
    if not is_satisfied:
        if opts.silent:
            logger.debug(f"ℹ️  [SKIP] Skipping package '{package_name}': {failure_reason}")
        else:
            logger.info(f"ℹ️  [SKIP] Skipping package '{package_name}': {failure_reason}")
        return (
            PackageRenderResult(
                package=package_name,
                drift_root=workspace_config.drift_root,
                status="SKIPPED",
                skip_reason=failure_reason,
            ),
            False,
        )

    prep_res = _trigger_prepare_source_with_notice(
        pkg_config=pkg_config,
        render_cache=workspace_config.render_cache,
        resolved_hook_flags=hook_flags,
    )
    return None, prep_res.status == "SUCCESS"


def render_package(
    workspace_config: WorkspaceConfig,
    package_dir: Path,
    options: Optional[RenderOptions] = None,
) -> PackageRenderResult:
    """Renders all templates, control-plane metadata, and static files in a package folder into render/."""
    package_name = package_dir.name
    opts = RenderOptions.resolve(options)
    hook_flags = opts.get_hook_flags(settings=workspace_config.settings)

    render_header = choose(
        opts.dry_run,
        f"📦 [DRY-RUN] Rendering package '{package_name}'...",
        f"📦 Rendering package '{package_name}'...",
    )
    if opts.silent:
        logger.debug(render_header)
    else:
        logger.info(render_header)

    real_render_pkg_dir = workspace_config.render_path / package_name
    had_render_dir = real_render_pkg_dir.exists()
    lock_path = real_render_pkg_dir / DRIFT_INTERNAL_DIR_NAME / RENDER_LOCK_FILE_NAME
    initial_lock_text = _read_optional_lockfile_text(lock_path)

    # Pass 1: Compile initial Phase 1 (config) & Phase 2 (hooks) so [package.requirements], probe, and prepare_source can run
    pkg_config, phase1_res, phase2_res = _compile_config_and_hooks(
        workspace_config=workspace_config,
        package_dir=package_dir,
        opts=opts,
    )

    skip_res, source_may_change = _evaluate_requirements_and_prepare_source(
        pkg_config=pkg_config,
        workspace_config=workspace_config,
        opts=opts,
        hook_flags=hook_flags,
    )
    if skip_res is not None:
        if not opts.dry_run and not had_render_dir and real_render_pkg_dir.exists():
            remove_tree(real_render_pkg_dir)
            workspace_config.render_cache.invalidate_prefix(real_render_pkg_dir)
        return skip_res

    phase1_actions: Sequence[FileAction] = phase1_res.actions
    phase1_final_res: DigestionResult = phase1_res
    phase2_actions: Sequence[FileAction] = phase2_res.actions
    phase2_final_res: DigestionResult = phase2_res

    # Pass 2: Re-compile Phase 1 & Phase 2 iff prepare_source ran and may have mutated src/<pkg>/
    if source_may_change:
        workspace_config.render_cache.invalidate_prefix(pkg_config.ctx.render_dir)
        pkg_config, phase1_post, phase2_post = _compile_config_and_hooks(
            workspace_config=workspace_config,
            package_dir=package_dir,
            opts=opts,
        )
        phase1_actions = merge_render_actions(phase1_res.actions, phase1_post.actions)
        phase1_final_res = phase1_post
        phase2_actions = merge_render_actions(phase2_res.actions, phase2_post.actions)
        phase2_final_res = phase2_post

    phase3_res, driftignore_actions, rendered_files, copied_files = _execute_phase3_payload(
        pkg_config=pkg_config,
        render_cache=workspace_config.render_cache,
        opts=opts,
        resolved_hook_flags=hook_flags,
    )

    # In dry_run mode, Phase 1 already rebased and logged deletions for obsolete config inputs under
    # .drift/render/package/ (which remain on disk), so shield them from duplicate DELETE_ITEM logging.
    already_pruned_dry_run: Tuple[Path, ...] = branch(
        opts.dry_run,
        lambda: tuple(phase1_final_res.pruned_paths),
        lambda: (),
    )
    pruned_inputs = prune_obsolete_render_inputs(
        real_render_pkg_dir,
        active_paths=chain(
            phase1_final_res.active_paths,
            phase2_final_res.active_paths,
            phase3_res.active_paths,
            already_pruned_dry_run,
        ),
        dry_run=opts.dry_run,
        log_action=lambda a: _log_render_control_action(a, drift_root=workspace_config.drift_root, silent=opts.silent),
    )
    phase3_res.pruned_paths.extend(pruned_inputs)
    phase3_res.actions.extend(
        NormalFileAction(action_type=FileActionType.DELETE_ITEM, dst_path=p)
        for p in pruned_inputs
    )

    final_lockfile = RenderLockfile(
        config_hashes=set(phase1_final_res.updated_lockfile.config_hashes),
        hook_hashes=set(phase2_final_res.updated_lockfile.hook_hashes),
        payload_hashes=set(phase3_res.updated_lockfile.payload_hashes),
    )
    has_unmaterialized_dry_run_nodes = opts.dry_run and any(
        r.rendered_paths or r.pruned_paths
        for r in (phase1_final_res, phase2_final_res, phase3_res)
    )
    lock_unchanged = (
        initial_lock_text is not None
        and not has_unmaterialized_dry_run_nodes
        and final_lockfile.to_json_text() == initial_lock_text
    )

    lock_action = NormalFileAction(
        action_type=choose(lock_unchanged, FileActionType.SKIP_IDENTICAL, FileActionType.WRITE_CACHE),
        src_path=lock_path,
        dst_path=lock_path,
    )
    _log_render_control_action(
        lock_action,
        drift_root=workspace_config.drift_root,
        silent=opts.silent,
    )

    all_actions = merge_render_actions(
        phase1_actions,
        phase2_actions,
        driftignore_actions,
        phase3_res.actions,
        (lock_action,),
    )
    has_mutating = any(map(is_mutating_action, all_actions))
    status = choose(
        not has_mutating and bool(all_actions),
        "UP_TO_DATE",
        "SUCCESS",
    )

    return PackageRenderResult(
        package=package_name,
        drift_root=pkg_config.ctx.drift_root,
        status=status,
        actions=all_actions,
        rendered_files=rendered_files,
        copied_static_files=copied_files,
    )
