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
            - Autonomous Context Construction (PackageUninstallContext.from_package_state)
            - Shared Host Path Reference Counting (host_ref_counts Counter across all state_registry.packages deployed files)
            - Declarative Plan Compilation (plan_package_uninstall(context, host_ref_counts=host_ref_counts) [Layer 2])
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
        plan_package_uninstall
        uninstall_missing_package
        detach_one_package
        uninstall_one_package
        execute_package_uninstall
    Layer 3: Batch Uninstall Pipelines & Preparation
        assert_packages_uninstall_ready
        prepare_uninstall_packages
        execute_uninstall_packages
    Layer 4: Public Primitive Entry Point
        run_primitive_7_uninstall_packages
===============================================================================
"""

from __future__ import annotations

import logging
from collections import Counter
from itertools import starmap
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from ..config.package_config import PackageConfig
from ..config.package_loader import check_has_source_package_config
from ..config.workspace_config import WorkspaceConfig
from ..core.constants import (
    UNINSTALL_HOOK_NAMES,
    BackupSubfolder,
    InstallMethod,
    PackageTier,
)
from ..core.exceptions import ConfigError, PackageEnabledError, RenderError
from ..core.file_action import (
    FileAction,
    clear_package_wal,
    execute_delivery_actions,
)
from ..core.folder_delivery import (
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
from ..utils.func_utils import choose, format_counted_items, partition, pluralize, star_filter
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
    prune_empty_parents(context.backup_pkg_dir, context.backup_pkg_dir.parent)


# =====================================================================
# Layer 2: Plan Generation & Single-Package Execution Handlers
# =====================================================================

def plan_package_uninstall(
    context: PackageUninstallContext,
    host_ref_counts: Optional[Dict[Path, int]] = None,
) -> PackageUninstallPlan:
    """Compiles a deterministic PackageUninstallPlan without modifying host files or registry."""
    actions: List[FileAction] = []
    hooks_to_trigger: List[str] = []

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

    def _claim_file_removal(rel_file: Path) -> bool:
        if host_ref_counts is None:
            return True
        host_target = context.target_dir / encode_dot_prefix(rel_file)
        host_ref_counts[host_target] -= 1
        return host_ref_counts[host_target] <= 0

    effective_deployed_files = [
        rel_file for rel_file in context.deployed_files
        if _claim_file_removal(rel_file)
    ]

    if context.detach:
        if context.install_method == InstallMethod.SYMLINK:
            actions.extend(
                plan_symlink_conversions(
                    deployed_files=effective_deployed_files,
                    target_dir=context.target_dir,
                    install_pkg_dir=context.install_pkg_dir,
                )
            )
        # If COPY, no filesystem mutations needed
    else:
        # Standard uninstall: hooks + file removals + backup restoration
        if context.hooks.pre_uninstall is not None:
            hooks_to_trigger.append("pre_uninstall")
        if context.hooks.post_uninstall is not None:
            hooks_to_trigger.append("post_uninstall")

        actions.extend(
            plan_file_removals(
                deployed_files=effective_deployed_files,
                target_dir=context.target_dir,
            )
        )
        backup_overwritten = context.backup_pkg_dir / BackupSubfolder.OVERWRITTEN.value
        actions.extend(
            plan_backup_restoration(
                backup_overwritten_dir=backup_overwritten,
                target_dir=context.target_dir,
                drift_root=context.drift_root,
            )
        )

    return PackageUninstallPlan(
        package=context.pkg_name,
        drift_root=context.drift_root,
        target_directory=context.target_dir.as_posix(),
        install_method=context.install_method,
        detach_mode=context.detach,
        actions=actions,
        hooks_to_trigger=hooks_to_trigger,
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
    converted = [
        decode_dot_prefix(a.dst_path.relative_to(context.target_dir)).as_posix()
        if a.dst_path and is_relative_to(a.dst_path, context.target_dir)
        else (a.dst_path.as_posix() if a.dst_path else "")
        for a in plan.converted
    ]
    if not dry_run:
        logger.info(f"🔌 Detaching package: {context.pkg_name} (converting to independent system config)")
        execute_delivery_actions(context.file_action_context, plan.actions)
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
    removed = [
        decode_dot_prefix(a.dst_path.relative_to(context.target_dir)).as_posix()
        if a.dst_path and is_relative_to(a.dst_path, context.target_dir)
        else (a.dst_path.as_posix() if a.dst_path else "")
        for a in plan.removed
    ]
    restored = [
        RestoredBackup(
            source_backup=a.src_path.as_posix() if a.src_path else "",
            restored_to=a.dst_path.as_posix() if a.dst_path else "",
        )
        for a in plan.restored
    ]
    if not dry_run:
        logger.info(f"🗑️  Uninstalling package: {context.pkg_name}")
        # 1. Pre-uninstall hook (load_envs-gated via PackageHooks.trigger)
        if context.hooks.pre_uninstall is not None:
            context.hooks.trigger_pre_uninstall(flags=hook_flags)

        # 2. Execute plan actions (removes deployed files + recreates directories + copies restored backups)
        execute_delivery_actions(context.file_action_context, plan.actions)

        # 3. Clean up restored backup files from backup store
        backup_overwritten = context.backup_pkg_dir / BackupSubfolder.OVERWRITTEN.value
        if backup_overwritten.is_dir():
            for a in plan.restored:
                if a.src_path and a.src_path.exists():
                    remove_tree(a.src_path, context.sudo)
            prune_empty_parents(backup_overwritten, context.backup_pkg_dir)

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
) -> None:
    """Pre-flight checks for dependencies, sudo permissions, and uninstall hooks before uninstallation.

    Raises:
        ConfigError: If removing targeted packages breaks dependencies of remaining installed packages.
        SubprocessError: If sudo escalation is required but unavailable.
        HookMissingError: If any configured uninstall hook files are missing.
    """
    hook_flags = options.get_hook_flags(settings=workspace_config.settings)

    # 1. Dependency integrity check on remaining installed packages
    if not (options.force or options.no_deps):
        all_installed = list(map(lambda pair: pair[0], state_registry.filter_by_states(["installed"])))
        _, remaining_pkgs = partition(lambda pkg: pkg in packages_to_uninstall, all_installed)
        remaining_metadata = dict(map(
                lambda pkg: (pkg, load_package_config_for_uninstall(workspace_config, pkg)),
                remaining_pkgs,
            ))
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


def prepare_uninstall_packages(
    workspace_config: WorkspaceConfig,
    package_names: Sequence[str] = (),
    options: Optional[UninstallOptions] = None,
) -> UninstallPlan:
    """Discovers, validates, and prepares packages for uninstallation or detachment.

    When package_names is empty, targets all orphaned installed packages (disabled in workspace config).
    Runs pre-flight assertion guards (safeguards, dependency integrity, sudo escalation, hook existence),
    computes topologically sorted uninstallation order (reverse of installation order), compiles autonomous
    PackageUninstallContext objects, and generates declarative PackageUninstallPlan structures.
    Does NOT modify the filesystem, remove deployed files, or mutate the state registry.
    """
    opts = options or UninstallOptions()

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
    )

    # 5. Resolve reverse topological order for uninstallation
    uninstall_deps = {pkg: meta.package.dependencies for pkg, meta in pkg_config_map.items()}
    ordered_packages = resolve_package_uninstall_order(uninstall_deps)

    # 6. Build autonomous contexts and compile uninstallation plans
    contexts = {
        pkg: PackageUninstallContext.from_package_state(
            workspace_config=workspace_config,
            pkg=pkg,
            pkg_state=packages_to_uninstall[pkg],
            pkg_config=pkg_config_map[pkg],
            detach=opts.detach,
        )
        for pkg in ordered_packages
    }

    def _resolve_pkg_target_dir(pkg_name: str, pkg_state: PackageState) -> Path:
        if pkg_state.target_directory is not None:
            return pkg_state.target_directory
        # if the installed target_directory is not recorded in StateRegistry
        # then we have to read it from package config.
        if pkg_name in contexts:
            return contexts[pkg_name].target_dir
        pkg_cfg = load_package_config_for_uninstall(workspace_config, pkg_name)
        return pkg_cfg.get_target_directory()

    host_ref_counts: Counter[Path] = Counter(
        _resolve_pkg_target_dir(pkg_name, pkg_state) / encode_dot_prefix(rel_file)
        for pkg_name, pkg_state in state_registry.packages.items()
        for rel_file in pkg_state.deployed_files
    )

    package_plans = {
        pkg: plan_package_uninstall(contexts[pkg], host_ref_counts=host_ref_counts)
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
) -> UninstallResult:
    """Uninstalls or detaches specific packages (or all orphaned disabled packages when package_names is empty) from the system (Primitive 7)."""
    plan = prepare_uninstall_packages(
        workspace_config=workspace_config,
        package_names=package_names,
        options=options,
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
