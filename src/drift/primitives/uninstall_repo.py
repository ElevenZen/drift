"""Primitive 7: Uninstall package from system and restore backups.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Pre-flight Preparation & Assertion (Read-Only):
        prepare_uninstall_packages(workspace_config, package_names=(), options=None) -> UninstallPlan [Layer 3]
            - Discovery & Safeguard Filter (filter_uninstallable_packages [Layer 1])
                * Automatic orphan sweep when package_names is empty via _check_is_orphan_installed_package -> _check_source_package_disables_install [Layer 1]
                * Raises PackageEnabledError safeguard when explicitly targeted packages remain enabled (unless force or adhoc)
            - Metadata Gathering (load_package_config_for_uninstall [Layer 1])
            - Pre-flight Readiness (assert_packages_uninstall_ready [Layer 3])
                * If not (options.force or options.no_deps): Dependency Integrity (assert_no_broken_dependencies_on_uninstall over remaining installed packages)
                * If not options.dry_run and needs_sudo: Escalation Privilege (assert_can_escalate)
                * If not options.detach and not hook_flags.no_hooks: Uninstall Hook Existence (assert_packages_hooks_exist(..., hook_names=UNINSTALL_HOOK_NAMES))
            - Reverse Topological Order Resolution (resolve_package_uninstall_order)
            - Autonomous Context Construction (_build_uninstall_contexts [Layer 3] -> PackageUninstallContext.from_package_state)
            - Shared Host Path Reference Counting (_count_host_target_refs [Layer 3] across all state_registry.packages deployed files)
            - Single-Pass Batch Claim & Drift Partition (_partition_batch_host_drift [Layer 3] -> _claim_unshared_deployed_files -> _partition_deployed_files_by_drift)
            - Pre-flight Host Drift Check (assert_no_uninstall_host_drift [Layer 3] over precomputed partitions):
                * Raises DriftDetectedError when locally modified files or foreign symlinks exist (unless keep_modified, remove_modified, or force)
            - Declarative Plan Compilation (plan_package_uninstall(context, drift_partition) [Layer 2]):
                * Pure planner consuming precomputed (clean_files, drifted_items) partition with zero host drift I/O
                * Clean files -> DELETE_ITEM (or symlink copy in detach); modified/foreign files -> kept_files (--keep-modified, excluded from backup restoration) or BACKUP_PRUNE to backup/<pkg>/deleted/ (--remove-modified / --force)
            -> Returns UninstallPlan(pkg_config_map, packages_to_uninstall, state_registry, ordered_packages, options, contexts, package_plans)

    2. Single-Package Execution & Coordination:
        execute_uninstall_packages(workspace_config, plan: UninstallPlan) -> UninstallResult [Layer 3]
            - If dry_run -> compiles inspectable result summaries (zero host or registry mutations)
            - Iterates over plan.ordered_packages:
                execute_package_uninstall [Layer 2]
                    * Missing Install Directory -> uninstall_missing_package [Layer 2] -> clean_up_package_directories [Layer 1]
                    * Detach Mode -> detach_one_package [Layer 2] -> execute_delivery_actions (converts symlinks to copies) -> clean_up_package_directories [Layer 1]
                    * Standard Uninstall -> uninstall_one_package [Layer 2] -> pre_uninstall hook -> execute_delivery_actions (file removals & backup restoration) -> remove restored backup files & prune empty backup parents -> post_uninstall hook -> clean_up_package_directories [Layer 1]
            - Directory & WAL Cleanup (clean_up_package_directories [Layer 1]): removes install/<pkg>, calls clear_package_wal, and prunes empty backup/<pkg> parent
            - State Registry & Install Repo Synchronization (when not dry_run):
                * plan.state_registry.remove_package & plan.state_registry.save
                * run_primitive_6_commit_install_repo
            -> Returns Aggregated UninstallResult

    3. Public Primitive Entry Point:
        run_primitive_7_uninstall_packages(workspace_config, package_names=(), options=None) -> UninstallResult [Layer 4]
            = prepare_uninstall_packages >> execute_uninstall_packages

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Pre-flight & Metadata / Cleanup Helpers
        _check_source_package_disables_install
        _check_is_orphan_installed_package
        filter_uninstallable_packages
        load_package_config_for_uninstall
        clean_up_package_directories
    Layer 2: Plan Generation & Single-Package Execution Handlers
        _claim_unshared_deployed_files
        _partition_deployed_files_by_drift
        _log_uninstall_drift_warnings
        format_kept_file
        _build_backup_prune
        _format_host_action_rel_path
        _plan_detach_actions
        _plan_standard_uninstall_actions
        plan_package_uninstall
        uninstall_missing_package
        detach_one_package
        uninstall_one_package
        execute_package_uninstall
    Layer 3: Batch Uninstall Pipelines & Preparation
        assert_packages_uninstall_ready
        _partition_batch_host_drift
        assert_no_uninstall_host_drift
        _build_uninstall_contexts
        _count_host_target_refs
        prepare_uninstall_packages
        execute_uninstall_packages
    Layer 4: Public Primitive Entry Point
        run_primitive_7_uninstall_packages
===============================================================================
"""

from __future__ import annotations

import logging
from collections import Counter
from itertools import chain, starmap
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..config.package_config import PackageConfig
from ..config.package_loader import check_has_source_package_config
from ..config.workspace_config import WorkspaceConfig
from ..core.constants import (
    UNINSTALL_HOOK_NAMES,
    BackupSubfolder,
    InstallMethod,
    PackageTier,
)
from ..core.exceptions import ConfigError, DriftDetectedError, PackageEnabledError, RenderError
from ..core.file_action import (
    BackupFileAction,
    FileAction,
    FileActionType,
    NormalFileAction,
    clear_package_wal,
    execute_delivery_actions,
)
from ..core.folder_delivery import (
    HostFileDriftKind,
    inspect_host_file_drift,
    plan_backup_restoration,
    plan_file_removals,
    plan_symlink_conversions,
)
from ..models import (
    UninstallOptions,
    PackageUninstallContext,
    PackageUninstallPlan,
    UninstallPlan,
    PackageUninstallResult,
    RestoredBackup,
    UninstallResult,
)
from ..core.state_registry import PackageState, StateRegistry, load_state_registry
from ..hooks.lifecycle_hooks import HookExecFlags
from ..utils.func_utils import branch, choose, format_counted_items, partition, pluralize, star_filter, star_partition
from ..utils.file_ops import prune_empty_parents, remove_tree
from ..utils.path_utils import decode_dot_prefix, encode_dot_prefix, is_relative_to
from ..utils.process_utils import assert_can_escalate
from .package_assertions import (
    assert_no_broken_dependencies_on_uninstall,
    assert_packages_hooks_exist,
    resolve_package_uninstall_order,
)

logger = logging.getLogger(__name__)


# =====================================================================
# Layer 1: Pre-flight & Metadata / Cleanup Helpers
# =====================================================================

def _check_source_package_disables_install(workspace_config: WorkspaceConfig, src_pkg_dir: Path) -> bool:
    """Returns True if `src/<pkg>` compiles cleanly and explicitly sets `enable_install = false`."""
    try:
        src_cfg = PackageConfig.from_source_dir(
            src_pkg_dir,
            workspace_config=workspace_config,
            dry_run=True,
            silent=True,
        )
        return not src_cfg.package.enable_install
    except (ConfigError, RenderError, OSError):
        return False


def _check_is_orphan_installed_package(
    workspace_config: WorkspaceConfig,
    pkg: str,
    pkg_state: PackageState,
) -> bool:
    """Returns True if an installed package is orphaned (disabled in workspace, deleted from src/, or enable_install=false)."""
    if not workspace_config.is_package_enabled(pkg):
        return True
    if pkg_state.state != "installed" or not (workspace_config.install_path / pkg).is_dir():
        return False
    src_pkg_dir = workspace_config.source_path / pkg
    if not check_has_source_package_config(workspace_config, src_pkg_dir):
        return True
    return _check_source_package_disables_install(workspace_config, src_pkg_dir)


def filter_uninstallable_packages(
    workspace_config: WorkspaceConfig,
    registry: StateRegistry,
    package_names: Sequence[str] = (),
    force: bool = False,
) -> Tuple[Dict[str, PackageState], List[str]]:
    """Filters which packages are safe to uninstall according to the workspace configuration and registry.

    When package_names is empty, targets all orphaned installed packages (disabled in workspace config,
    removed from src/, or configured with enable_install = false).
    Returns (packages_to_uninstall, active_but_rejected_names).
    Force will allow uninstalling even if the package is still enabled in workspace config.
    """
    installed_packages = registry.packages
    is_orphan_sweep = not bool(package_names)

    if not is_orphan_sweep:
        target_names = list(package_names)
    else:
        target_names = [
            pkg
            for pkg, state in installed_packages.items()
            if _check_is_orphan_installed_package(workspace_config, pkg, state)
        ]

    packages_to_uninstall = {}
    rejected = []

    for pkg in target_names:
        # Check active status FIRST for safeguard (skipped during automatic orphan sweep)
        if not is_orphan_sweep and workspace_config.is_package_enabled(pkg) and not force:
            rejected.append(pkg)
            continue

        if pkg not in installed_packages:
            logger.warning(f"⚠️  Package '{pkg}' is not registered as installed. Skipping.")
            continue

        packages_to_uninstall[pkg] = installed_packages[pkg]

    return packages_to_uninstall, rejected


def load_package_config_for_uninstall(
    workspace_config: WorkspaceConfig,
    pkg: str,
) -> PackageConfig:
    """Loads package configuration from install base, or constructs a default configuration if missing or invalid."""
    try:
        return PackageConfig.from_install_dir(workspace_config.install_path / pkg, workspace_config)
    except Exception as e:
        logger.warning(f"   Failed to load package config for '{pkg}': {e}. Using defaults.")
        return PackageConfig.default(pkg, workspace_config=workspace_config, tier=PackageTier.INSTALL)


def clean_up_package_directories(context: PackageUninstallContext) -> None:
    """Cleans up the package directory under install_path and empty package directory under backup_path."""
    if context.install_pkg_dir.exists():
        try:
            remove_tree(context.install_pkg_dir)
        except Exception as e:
            logger.warning(f"   Failed to clean up install directory {context.install_pkg_dir}: {e}")

    clear_package_wal(context.backup_pkg_dir, sudo=context.sudo)
    prune_empty_parents(context.backup_pkg_dir, context.backup_pkg_dir.parent, sudo=context.sudo)


# =====================================================================
# Layer 2: Plan Generation & Single-Package Execution Handlers
# =====================================================================

def _claim_unshared_deployed_files(
    deployed_files: Sequence[Path],
    target_dir: Path,
    ref_counts: Dict[Path, int],
) -> Tuple[Path, ...]:
    """Decrements `ref_counts` in place for each repo (`dot-`) path and returns those reaching <= 0."""
    unshared: List[Path] = []
    for rel_file in deployed_files:
        host_target = target_dir / encode_dot_prefix(rel_file)
        ref_counts[host_target] -= 1
        if ref_counts[host_target] <= 0:
            unshared.append(rel_file)
    return tuple(unshared)


def _partition_deployed_files_by_drift(
    deployed_files: Sequence[Path],
    context: PackageUninstallContext,
) -> Tuple[Tuple[Path, ...], Tuple[Tuple[Path, HostFileDriftKind], ...]]:
    """Splits deployed files into `(clean_files, drifted_(rel_path, kind)_pairs)` in one functional pass."""
    classified: Tuple[Tuple[Path, Optional[HostFileDriftKind]], ...] = tuple(
        map(
            lambda rel_file: (
                rel_file,
                inspect_host_file_drift(
                    rel_file, context.target_dir, context.install_pkg_dir, context.install_method
                ),
            ),
            deployed_files,
        )
    )
    clean_pairs, drifted_pairs = star_partition(
        lambda _rel, drift_kind: drift_kind is None,
        classified,
    )
    clean_files: Tuple[Path, ...] = tuple(starmap(lambda rel, _kind: rel, clean_pairs))
    drifted_items: Tuple[Tuple[Path, HostFileDriftKind], ...] = tuple(
        (rel, drift_kind) for rel, drift_kind in drifted_pairs if drift_kind is not None
    )
    return clean_files, drifted_items


def _log_uninstall_drift_warnings(
    context: PackageUninstallContext,
    plan: PackageUninstallPlan,
) -> None:
    """Logs warnings for locally modified or foreign paths kept on host or backed up during uninstall/detach."""
    if plan.kept_files:
        logger.warning(
            f"⚠️  Kept {len(plan.kept_files)} modified/foreign {pluralize(len(plan.kept_files), 'file')} "
            f"for '{context.pkg_name}': {', '.join(plan.kept_files)}"
        )
    if plan.backed_up:
        backup_deleted_dir = context.backup_pkg_dir / BackupSubfolder.DELETED.value
        suffix = choose(plan.detach_mode, " before replacement.", " before removal.")
        logger.warning(
            f"📦 Backed up {len(plan.backed_up)} modified/foreign {pluralize(len(plan.backed_up), 'file')} "
            f"for '{context.pkg_name}' to '{backup_deleted_dir.as_posix()}'{suffix}"
        )


def format_kept_file(
    context: PackageUninstallContext,
    rel_file: Path,
    drift_kind: HostFileDriftKind,
) -> str:
    """Formats a kept modified/foreign host path and its drift reason (`rel_file` is repo `dot-` form)."""
    host_target = context.target_dir / encode_dot_prefix(rel_file)
    return f"{host_target.as_posix()} ({drift_kind.description})"


def _build_backup_prune(
    context: PackageUninstallContext,
    rel_file: Path,
    drift_kind: HostFileDriftKind,
) -> BackupFileAction:
    """Builds a BACKUP_PRUNE action (`rel_file` is repo `dot-` form matching `install/` and `backup/`)."""
    host_target = context.target_dir / encode_dot_prefix(rel_file)
    backup_dst = context.backup_pkg_dir / BackupSubfolder.DELETED.value / rel_file
    action_desc = choose(context.detach, "before replacement", "before removal")
    return BackupFileAction(
        action_type=FileActionType.BACKUP_PRUNE,
        src_path=host_target,
        dst_path=backup_dst,
        reason=f"Backup modified file {action_desc} ({drift_kind.description})",
        backup_package_dir=context.backup_pkg_dir,
    )


def _format_host_action_rel_path(action: FileAction, target_dir: Path) -> str:
    """Converts an action's host path (`src_path` for BACKUP_PRUNE, else `dst_path`) to repo (`dot-`) POSIX form."""
    target: Optional[Path] = choose(
        action.action_type == FileActionType.BACKUP_PRUNE,
        action.src_path,
        action.dst_path,
    )
    if target is None:
        return ""
    return branch(
        is_relative_to(target, target_dir),
        lambda: decode_dot_prefix(target.relative_to(target_dir)).as_posix(),
        lambda: target.as_posix(),
    )


def _resolve_drift_handling(
    context: PackageUninstallContext,
    drifted_items: Sequence[Tuple[Path, HostFileDriftKind]],
    build_action_fn,
) -> Tuple[List[str], List[FileAction]]:
    """Dispatches drifted items into `(kept_files, actions)` according to `context.keep_modified`."""
    return branch(
        context.keep_modified,
        lambda: (list(starmap(lambda r, k: format_kept_file(context, r, k), drifted_items)), []),
        lambda: ([], list(build_action_fn(drifted_items))),
    )


def _plan_detach_actions(
    context: PackageUninstallContext,
    clean_symlinks: Sequence[Path],
    drifted_items: Sequence[Tuple[Path, HostFileDriftKind]],
) -> Tuple[List[FileAction], List[str]]:
    """Plans actions and kept files for detach mode (returns empty tuples for COPY packages)."""
    if context.install_method != InstallMethod.SYMLINK:
        return [], []

    def _build_detach_replace_actions(rel_file: Path, drift_kind: HostFileDriftKind) -> Tuple[FileAction, ...]:
        src_file = context.install_pkg_dir / rel_file
        if not src_file.is_file():
            logger.warning(f"Source file not found in install/ repository: {src_file.as_posix()}")
            return ()
        return (
            _build_backup_prune(context, rel_file, drift_kind),
            NormalFileAction(
                action_type=FileActionType.CREATE_COPY,
                src_path=src_file,
                dst_path=context.target_dir / encode_dot_prefix(rel_file),
                reason=f"Replace drifted host path with copy ({drift_kind.description})",
            ),
        )

    kept_files, drift_actions = _resolve_drift_handling(
        context,
        drifted_items,
        lambda items: chain.from_iterable(starmap(_build_detach_replace_actions, items)),
    )
    conversion_actions = plan_symlink_conversions(
        deployed_files=clean_symlinks,
        target_dir=context.target_dir,
        install_pkg_dir=context.install_pkg_dir,
    )
    return [*drift_actions, *conversion_actions], kept_files


def _plan_standard_uninstall_actions(
    context: PackageUninstallContext,
    clean_files: Sequence[Path],
    drifted_items: Sequence[Tuple[Path, HostFileDriftKind]],
) -> Tuple[List[FileAction], List[str]]:
    """Plans removals, drift backup/keep handling, and backup restoration for standard uninstall."""
    removal_actions = plan_file_removals(
        deployed_files=clean_files,
        target_dir=context.target_dir,
    )
    sorted_drifts: Tuple[Tuple[Path, HostFileDriftKind], ...] = tuple(
        sorted(drifted_items, key=lambda item: item[0], reverse=True)
    )
    kept_files, drift_actions = _resolve_drift_handling(
        context,
        sorted_drifts,
        lambda items: starmap(lambda r, k: _build_backup_prune(context, r, k), items),
    )
    kept_host_targets: Tuple[Path, ...] = branch(
        context.keep_modified,
        lambda: tuple(starmap(lambda r, _k: context.target_dir / encode_dot_prefix(r), sorted_drifts)),
        lambda: (),
    )
    restore_actions = plan_backup_restoration(
        backup_overwritten_dir=context.backup_pkg_dir / BackupSubfolder.OVERWRITTEN.value,
        target_dir=context.target_dir,
        drift_root=context.drift_root,
        exclude_targets=kept_host_targets,
    )
    return [*removal_actions, *drift_actions, *restore_actions], kept_files


def plan_package_uninstall(
    context: PackageUninstallContext,
    drift_partition: _PkgDriftPartition,
) -> PackageUninstallPlan:
    """Compiles a deterministic PackageUninstallPlan from a precomputed `(clean_files, drifted_items)` partition."""
    if context.is_missing_install_dir:
        return PackageUninstallPlan(
            package=context.pkg_name,
            drift_root=context.drift_root,
            target_directory=context.target_dir.as_posix(),
            install_method=context.install_method,
            detach_mode=context.detach,
            actions=[],
            hooks_to_trigger=[],
        )

    hooks_to_trigger: List[str] = branch(
        context.detach,
        lambda: [],
        lambda: list(
            filter(
                None,
                (
                    choose(context.hooks.pre_uninstall is not None, "pre_uninstall", None),
                    choose(context.hooks.post_uninstall is not None, "post_uninstall", None),
                ),
            )
        ),
    )
    clean_files, drifted_items = drift_partition

    actions, kept_files = branch(
        context.detach,
        lambda: _plan_detach_actions(context, clean_files, drifted_items),
        lambda: _plan_standard_uninstall_actions(context, clean_files, drifted_items),
    )

    return PackageUninstallPlan(
        package=context.pkg_name,
        drift_root=context.drift_root,
        target_directory=context.target_dir.as_posix(),
        install_method=context.install_method,
        detach_mode=context.detach,
        actions=actions,
        hooks_to_trigger=hooks_to_trigger,
        kept_files=kept_files,
    )


def uninstall_missing_package(
    context: PackageUninstallContext,
    plan: PackageUninstallPlan,
    dry_run: bool = False,
) -> PackageUninstallResult:
    """Handles uninstallation and cleanup for a package whose directory is missing in the install repository."""
    if not dry_run:
        logger.warning(
            f"⚠️  Package directory not found in install repository for '{context.pkg_name}'. "
            f"Removing entry from state registry."
        )
        clean_up_package_directories(context)
    return PackageUninstallResult(
        plan=plan,
        removed_files=[],
        converted_symlinks=[],
        restored_backups=[],
        status="SUCCESS",
    )


def detach_one_package(
    context: PackageUninstallContext,
    plan: PackageUninstallPlan,
    dry_run: bool = False,
) -> PackageUninstallResult:
    """Decouples/detaches a single package from Drift, replacing symlinks with physical copies."""
    converted: List[str] = list(map(
        lambda a: _format_host_action_rel_path(a, context.target_dir), plan.converted
    ))
    if not dry_run:
        logger.info(f"🔌 Detaching package: {context.pkg_name} (converting to independent system config)")
        execute_delivery_actions(context.file_action_context, plan.actions)
        _log_uninstall_drift_warnings(context, plan)
        logger.info(f"🔌 Successfully detached and converted {context.pkg_name} files to independent configurations on the host.")
        clean_up_package_directories(context)
    return PackageUninstallResult(
        plan=plan,
        removed_files=[],
        converted_symlinks=converted,
        restored_backups=[],
        status="SUCCESS",
    )


def uninstall_one_package(
    context: PackageUninstallContext,
    plan: PackageUninstallPlan,
    hook_flags: HookExecFlags,
    dry_run: bool = False,
) -> PackageUninstallResult:
    """Orchestrates standard uninstallation of a single package."""
    removed: List[str] = list(map(
        lambda a: _format_host_action_rel_path(a, context.target_dir), plan.removed
    ))
    restored: List[RestoredBackup] = list(map(
        lambda a: RestoredBackup(
            source_backup=a.src_path.as_posix() if a.src_path is not None else "",
            restored_to=a.dst_path.as_posix() if a.dst_path is not None else "",
        ),
        plan.restored,
    ))
    if not dry_run:
        logger.info(f"🗑️  Uninstalling package: {context.pkg_name}")
        # 1. Pre-uninstall hook (load_envs-gated via PackageHooks.trigger)
        if context.hooks.pre_uninstall is not None:
            context.hooks.trigger_pre_uninstall(flags=hook_flags)

        # 2. Execute plan actions (removes deployed files + recreates directories + copies restored backups)
        execute_delivery_actions(context.file_action_context, plan.actions)
        _log_uninstall_drift_warnings(context, plan)

        # 3. Clean up restored backup files from backup store
        backup_overwritten = context.backup_pkg_dir / BackupSubfolder.OVERWRITTEN.value
        if backup_overwritten.is_dir():
            for a in plan.restored:
                if a.src_path and (a.src_path.exists() or a.src_path.is_symlink()):
                    # Preserve sudo: backups from sudo packages can be root-owned in backup/<pkg>/overwritten/.
                    remove_tree(a.src_path, context.sudo)
                    prune_empty_parents(a.src_path.parent, context.backup_pkg_dir, sudo=context.sudo)
            prune_empty_parents(backup_overwritten, context.backup_pkg_dir, sudo=context.sudo)

        # 4. Post-uninstall hook (load_envs-gated via PackageHooks.trigger)
        if context.hooks.post_uninstall is not None:
            context.hooks.trigger_post_uninstall(flags=hook_flags)

        clean_up_package_directories(context)

    return PackageUninstallResult(
        plan=plan,
        removed_files=removed,
        converted_symlinks=[],
        restored_backups=restored,
        status="SUCCESS",
    )


def execute_package_uninstall(
    context: PackageUninstallContext,
    plan: PackageUninstallPlan,
    hook_flags: HookExecFlags,
    dry_run: bool = False,
) -> PackageUninstallResult:
    """Applies planned actions deterministically to host and returns PackageUninstallResult."""
    if context.is_missing_install_dir:
        return uninstall_missing_package(context, plan, dry_run=dry_run)

    if context.detach:
        return detach_one_package(context, plan, dry_run=dry_run)

    return uninstall_one_package(context, plan, hook_flags=hook_flags, dry_run=dry_run)


# =====================================================================
# Layer 3: Batch Uninstall Pipelines & Preparation
# =====================================================================

def assert_packages_uninstall_ready(
    workspace_config: WorkspaceConfig,
    packages_to_uninstall: Mapping[str, PackageState],
    pkg_config_map: Mapping[str, PackageConfig],
    state_registry: StateRegistry,
    options: UninstallOptions,
    *,
    remaining_metadata_overrides: Optional[Mapping[str, PackageConfig]] = None,
) -> None:
    """Pre-flight checks for dependencies, sudo permissions, and uninstall hooks before uninstallation.

    Raises:
        ConfigError: If removing targeted packages breaks dependencies of remaining installed packages.
        SubprocessError: If sudo escalation is required but unavailable.
        HookMissingError: If any configured uninstall hook files are missing.
    """
    hook_flags = options.get_hook_flags(settings=workspace_config.settings)
    overrides = remaining_metadata_overrides or {}

    # 1. Dependency integrity check on remaining installed (and planned-to-install) packages
    if not (options.force or options.no_deps):
        all_installed: Tuple[str, ...] = tuple(map(lambda pair: pair[0], state_registry.filter_by_states(["installed"])))
        remaining_universe: Tuple[str, ...] = tuple(dict.fromkeys(chain(all_installed, overrides.keys())))
        _, remaining_pkgs = partition(lambda pkg: pkg in packages_to_uninstall, remaining_universe)
        remaining_metadata: Dict[str, PackageConfig] = dict(
            map(
                lambda pkg: (
                    pkg,
                    branch(
                        pkg in overrides,
                        lambda: overrides[pkg],
                        lambda: load_package_config_for_uninstall(workspace_config, pkg),
                    ),
                ),
                remaining_pkgs,
            )
        )
        assert_no_broken_dependencies_on_uninstall(
            packages_to_uninstall=packages_to_uninstall.keys(),
            remaining_metadata=remaining_metadata,
        )

    # 2. Host privilege escalation check (skipped in dry-run) and hook existence pre-check
    if not options.dry_run:
        sudo_pkgs: Tuple[str, ...] = tuple(
            starmap(
                lambda pkg, _state: pkg,
                star_filter(
                    lambda pkg, state: state.sudo or (pkg in pkg_config_map and pkg_config_map[pkg].package.sudo),
                    packages_to_uninstall.items(),
                ),
            )
        )
        if sudo_pkgs:
            assert_can_escalate(sudo_pkgs, operation="uninstallation")

    if not options.detach and not hook_flags.no_hooks:
        assert_packages_hooks_exist(
            pkg_config_map,
            hook_names=UNINSTALL_HOOK_NAMES,
        )


_PkgDriftPartition = Tuple[Tuple[Path, ...], Tuple[Tuple[Path, HostFileDriftKind], ...]]


def _partition_batch_host_drift(
    ordered_packages: Sequence[str],
    contexts: Mapping[str, PackageUninstallContext],
    host_ref_counts: Mapping[Path, int],
) -> Dict[str, _PkgDriftPartition]:
    """Claims unshared host targets and partitions `(clean_files, drifted_items)` once per package."""
    sim_ref_counts = Counter(host_ref_counts)

    def _is_inspectable(pkg: str) -> bool:
        ctx = contexts[pkg]
        return not ctx.is_missing_install_dir and not (ctx.detach and ctx.install_method != InstallMethod.SYMLINK)

    def _partition_one(pkg: str) -> Tuple[str, _PkgDriftPartition]:
        ctx = contexts[pkg]
        claimed_files = _claim_unshared_deployed_files(ctx.deployed_files, ctx.target_dir, sim_ref_counts)
        return pkg, _partition_deployed_files_by_drift(claimed_files, ctx)

    inspectable_pkgs: Tuple[str, ...] = tuple(filter(_is_inspectable, ordered_packages))
    return dict(map(_partition_one, inspectable_pkgs))


def assert_no_uninstall_host_drift(
    drift_partitions: Mapping[str, _PkgDriftPartition],
    contexts: Mapping[str, PackageUninstallContext],
    *,
    detach: bool,
    command_name: str = "uninstall",
) -> None:
    """Read-only guard raising DriftDetectedError when unshared host target paths diverge from install/."""
    drifted_by_pkg: Dict[str, Tuple[Tuple[Path, HostFileDriftKind], ...]] = dict(
        starmap(
            lambda pkg, part: (pkg, part[1]),
            star_filter(lambda _pkg, part: bool(part[1]), drift_partitions.items()),
        )
    )
    if not drifted_by_pkg:
        return

    drifted_pkgs: Tuple[str, ...] = tuple(drifted_by_pkg.keys())

    def _format_pkg_drift_lines(pkg: str, items: Sequence[Tuple[Path, HostFileDriftKind]]) -> Iterator[str]:
        ctx = contexts[pkg]
        return starmap(
            lambda rel_file, drift_kind: f"  - {pkg}: {format_kept_file(ctx, rel_file, drift_kind)}",
            items,
        )

    details = "\n".join(chain.from_iterable(starmap(_format_pkg_drift_lines, drifted_by_pkg.items())))
    pkgs_arg = " ".join(drifted_pkgs)
    action_verb = choose(detach, "detachment", "uninstallation")
    detach_flag = choose(detach, " --detach", "")
    remove_effect = choose(detach, "replace them with copies", "remove them")
    hint_example = branch(
        command_name == "gc",
        lambda: "e.g. 'drift gc --keep-modified' or 'drift gc --remove-modified'",
        command_name == "deploy --gc",
        lambda: "e.g. 'drift gc --keep-modified', 'drift gc --remove-modified', or 'drift deploy --gc --force'",
        lambda: (
            f"e.g. 'drift uninstall {pkgs_arg}{detach_flag} --keep-modified' or "
            f"'drift uninstall {pkgs_arg}{detach_flag} --remove-modified'"
        ),
    )
    raise DriftDetectedError(
        f"Locally modified or foreign host files detected before {action_verb}:\n"
        f"{details}\n"
        f"Pass '--keep-modified' to keep these files on the host, or '--remove-modified' (included in '--force') "
        f"to back them up to backup/<pkg>/deleted/ and {remove_effect} ({hint_example}).",
        packages=drifted_pkgs,
    )


def _build_uninstall_contexts(
    workspace_config: WorkspaceConfig,
    ordered_packages: Sequence[str],
    packages_to_uninstall: Mapping[str, PackageState],
    pkg_config_map: Mapping[str, PackageConfig],
    options: UninstallOptions,
) -> Dict[str, PackageUninstallContext]:
    """Builds autonomous PackageUninstallContext objects for each targeted package in uninstall order."""
    return dict(
        map(
            lambda pkg: (
                pkg,
                PackageUninstallContext.from_package_state(
                    workspace_config=workspace_config,
                    pkg=pkg,
                    pkg_state=packages_to_uninstall[pkg],
                    pkg_config=pkg_config_map[pkg],
                    detach=options.detach,
                    keep_modified=options.keep_modified,
                ),
            ),
            ordered_packages,
        )
    )


def _count_host_target_refs(
    workspace_config: WorkspaceConfig,
    state_registry: StateRegistry,
    contexts: Mapping[str, PackageUninstallContext],
) -> Counter[Path]:
    """Counts how many registered packages in state_registry reference each encoded host target path."""
    def _resolve_pkg_target_dir(pkg_name: str, pkg_state: PackageState) -> Path:
        if pkg_state.target_directory is not None:
            return pkg_state.target_directory
        if pkg_name in contexts:
            return contexts[pkg_name].target_dir
        pkg_cfg = load_package_config_for_uninstall(workspace_config, pkg_name)
        return pkg_cfg.get_target_directory()

    def _iter_pkg_host_targets(pkg_name: str, pkg_state: PackageState) -> Iterator[Path]:
        if not pkg_state.deployed_files:
            return iter(())
        target_dir = _resolve_pkg_target_dir(pkg_name, pkg_state)
        # `rel_file` entries in `deployed_files` are repo (`dot-`) form; encode to host `.` form.
        return map(lambda rel_file: target_dir / encode_dot_prefix(rel_file), pkg_state.deployed_files)

    return Counter(
        chain.from_iterable(starmap(_iter_pkg_host_targets, state_registry.packages.items()))
    )


def prepare_uninstall_packages(
    workspace_config: WorkspaceConfig,
    package_names: Sequence[str] = (),
    options: Optional[UninstallOptions] = None,
    *,
    command_name: str = "uninstall",
    remaining_metadata_overrides: Optional[Mapping[str, PackageConfig]] = None,
) -> UninstallPlan:
    """Discovers, validates, and prepares packages for uninstallation or detachment.

    When package_names is empty, targets all orphaned installed packages (disabled in workspace config).
    Runs pre-flight assertion guards (safeguards, dependency integrity, sudo escalation, hook existence),
    computes topologically sorted uninstallation order (reverse of installation order), compiles autonomous
    PackageUninstallContext objects, and generates declarative PackageUninstallPlan structures.
    Does NOT modify the filesystem, remove deployed files, or mutate the state registry.
    """
    opts = options or UninstallOptions()
    if opts.keep_modified and opts.remove_modified:
        raise ConfigError("Cannot specify both '--keep-modified' and '--remove-modified'.")
    should_check_drift = not (opts.keep_modified or opts.remove_modified or opts.force)

    # 1. Load state registry (if exists, otherwise empty)
    state_file = workspace_config.install_path / "state.toml"
    state_registry = load_state_registry(state_file)

    # 2. Filter target packages and validate safeguards
    packages_to_uninstall, rejected_pkgs = filter_uninstallable_packages(
        workspace_config, state_registry, package_names, force=(opts.force or opts.adhoc)
    )

    if rejected_pkgs:
        for pkg in rejected_pkgs:
            logger.error(f"🛡️  [SAFEGUARD] Package '{pkg}' is still active/enabled in workspace configuration.")
        logger.error("   To safely uninstall, run 'drift disable <pkg>' first, or pass --adhoc (or --force).")
        raise PackageEnabledError(
            f"Safeguard abort: Package(s) {', '.join(rejected_pkgs)} are active. "
            f"Run 'drift disable {' '.join(rejected_pkgs)}' or pass --adhoc / --force.",
            packages=rejected_pkgs,
        )

    if not packages_to_uninstall:
        return UninstallPlan(
            pkg_config_map={},
            packages_to_uninstall={},
            state_registry=state_registry,
            ordered_packages=[],
            options=opts,
        )

    # 3. Gather package configuration for all target packages
    pkg_config_map = {
        pkg: load_package_config_for_uninstall(workspace_config, pkg)
        for pkg in packages_to_uninstall
    }

    # 4. Pre-flight checks on dependencies, sudo escalation, and lifecycle hooks
    assert_packages_uninstall_ready(
        workspace_config=workspace_config,
        packages_to_uninstall=packages_to_uninstall,
        pkg_config_map=pkg_config_map,
        state_registry=state_registry,
        options=opts,
        remaining_metadata_overrides=remaining_metadata_overrides,
    )

    # 5. Resolve reverse topological order for uninstallation
    uninstall_deps = {pkg: meta.package.dependencies for pkg, meta in pkg_config_map.items()}
    ordered_packages = resolve_package_uninstall_order(uninstall_deps)

    # 6. Build autonomous uninstall contexts
    contexts = _build_uninstall_contexts(
        workspace_config=workspace_config,
        ordered_packages=ordered_packages,
        packages_to_uninstall=packages_to_uninstall,
        pkg_config_map=pkg_config_map,
        options=opts,
    )

    # 7. Count shared host target path references across all registered packages
    host_ref_counts = _count_host_target_refs(
        workspace_config=workspace_config,
        state_registry=state_registry,
        contexts=contexts,
    )

    # 8. Partition claimed files once and enforce pre-flight host drift safeguard
    drift_partitions = _partition_batch_host_drift(
        ordered_packages=ordered_packages,
        contexts=contexts,
        host_ref_counts=host_ref_counts,
    )
    if should_check_drift:
        assert_no_uninstall_host_drift(
            drift_partitions=drift_partitions,
            contexts=contexts,
            detach=opts.detach,
            command_name=command_name,
        )

    # 9. Compile declarative per-package uninstall plans from precomputed drift partitions
    package_plans = {
        pkg: plan_package_uninstall(
            contexts[pkg],
            drift_partitions.get(pkg, ((), ())),
        )
        for pkg in ordered_packages
    }

    return UninstallPlan(
        pkg_config_map=pkg_config_map,
        packages_to_uninstall=packages_to_uninstall,
        state_registry=state_registry,
        ordered_packages=ordered_packages,
        options=opts,
        contexts=contexts,
        package_plans=package_plans,
    )


def execute_uninstall_packages(
    workspace_config: WorkspaceConfig,
    plan: UninstallPlan,
) -> UninstallResult:
    """Executes uninstallation or detachment of packages according to the validated UninstallPlan.

    In dry_run mode, compiles inspectable result models with zero host or registry mutations.
    """
    opts = plan.options
    package_results: List[PackageUninstallResult] = []
    successfully_uninstalled: List[str] = []

    if plan.ordered_packages:
        batch_summary = format_counted_items(plan.ordered_packages, "package")
        if opts.dry_run:
            mode_noun = choose(opts.detach, "detachment", "uninstallation")
            logger.info(f"🔍 [DRY-RUN] Simulating {mode_noun} for {batch_summary}")
        else:
            batch_header = choose(
                opts.detach,
                f"🔌 Detaching {batch_summary}",
                f"🗑️  Uninstalling {batch_summary}",
            )
            logger.info(batch_header)
    elif opts.dry_run:
        mode_noun = choose(opts.detach, "detachment", "uninstallation")
        logger.info(f"🔍 [DRY-RUN] Simulating {mode_noun} for 0 packages")

    hook_flags = opts.get_hook_flags(settings=workspace_config.settings)

    for pkg in plan.ordered_packages:
        ctx = plan.contexts[pkg]
        pkg_plan = plan.package_plans[pkg]

        pkg_res = execute_package_uninstall(
            context=ctx,
            plan=pkg_plan,
            hook_flags=hook_flags,
            dry_run=opts.dry_run,
        )
        package_results.append(pkg_res)

        if not opts.dry_run and pkg_res.status == "SUCCESS":
            successfully_uninstalled.append(pkg)
            plan.state_registry.remove_package(pkg)

    if opts.dry_run:
        return UninstallResult(
            status="SUCCESS",
            detach_mode=opts.detach,
            packages=package_results,
            dry_run=True,
        )

    # Save state registry & commit changes in install repo
    if successfully_uninstalled:
        plan.state_registry.save()
        from .install_repo import run_primitive_6_commit_install_repo
        action_name = choose(opts.detach, "Detach", "Uninstall")
        pkg_word = pluralize(len(successfully_uninstalled), "package")
        commit_msg = f"{action_name}: Removed {pkg_word} {', '.join(successfully_uninstalled)}"
        run_primitive_6_commit_install_repo(workspace_config, commit_msg, successfully_uninstalled)
        logger.info(f"✨ Successfully {action_name.lower()}ed {len(successfully_uninstalled)} {pkg_word}!")
    else:
        logger.info("Nothing was uninstalled.")

    return UninstallResult(
        status="SUCCESS",
        detach_mode=opts.detach,
        packages=package_results,
        dry_run=False,
    )


# =====================================================================
# Layer 4: Public Primitive Entry Point
# =====================================================================

def run_primitive_7_uninstall_packages(
    workspace_config: WorkspaceConfig,
    package_names: Sequence[str] = (),
    options: Optional[UninstallOptions] = None,
    *,
    command_name: str = "uninstall",
    remaining_metadata_overrides: Optional[Mapping[str, PackageConfig]] = None,
) -> UninstallResult:
    """Uninstalls or detaches specific packages (or all orphaned disabled packages when package_names is empty) from the system (Primitive 7)."""
    plan = prepare_uninstall_packages(
        workspace_config=workspace_config,
        package_names=package_names,
        options=options,
        command_name=command_name,
        remaining_metadata_overrides=remaining_metadata_overrides,
    )
    if not plan.packages_to_uninstall:
        if package_names:
            logger.info("Nothing to uninstall.")
        return UninstallResult(
            status="SUCCESS",
            detach_mode=plan.options.detach,
            packages=[],
            dry_run=plan.options.dry_run,
        )
    return execute_uninstall_packages(workspace_config, plan)
