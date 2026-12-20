"""Primitive 5: Install (install/ -> active host system) & Primitive 6: Commit Install Repo.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Pre-flight Preparation & Assertion (Read-Only):
        prepare_install(workspace_config, target_pkgs=(), options=None) [Layer 3]
            - Loads StateRegistry from (install_path_mask or install_path) / state.toml
              and resolves hook flags via opts.get_hook_flags
            - Package Discovery & Selection (filter_install_packages_by_target)
            - Metadata Resolution (PackageConfig.from_install_dir) & enable_install filter
            - Pre-flight Readiness (assert_packages_install_ready [Layer 3], full_universe_deps=None, check_conflicts=True):
                * assert_packages_install_dirs_exist
                * assert_packages_not_in_midway_state (if not force)
                * assert_packages_target_dirs_valid (absolute & outside drift_root)
                * assert_packages_target_dirs_writable
                * assert_packages_hooks_exist (lifecycle hooks when not hook_flags.no_hooks)
                * assert_no_cross_package_conflicts
                * assert_no_cyclic_package_dependencies (when full_universe_deps is provided)
            - Universe Construction & Topological Ordering (resolve_target_package_order)
            - Autonomous Context Construction (PackageInstallContext.from_package)
            - Declarative Plan Compilation (plan_package_install [Layer 1] with target_migrated_from)
            - Skip Partitioning (partition splits packages_install_order and skipped_packages via plan.can_skip)
            -> Returns InstallPlan(state_registry, packages_install_order, options, contexts, package_plans, skipped_packages)

    2. Batch & Single-Package Installation Execution:
        execute_install(workspace_config, plan: InstallPlan) [Layer 3]
            - If dry_run -> compiles inspectable PackageInstallResult summaries
              (packages_install_order followed by skipped_packages)
            - Checks privilege escalation (assert_can_escalate only if a non-skipped package requires sudo)
            - Resolves hook flags (opts.get_hook_flags) and rollback policy (opts.resolve_rollback_policy)
            - Iterates over plan.packages_install_order in strict topological sequence:
                execute_package_install [Layer 2] (standalone single-pkg entry: install_one_package [Layer 2])
                    * Skips cleanly when plan.can_skip is True
                    * execute_package_install_impl [Layer 2]:
                        - clear_package_wal, capture previous_state, state_registry.set_package_state("installing") & save
                        - trigger_pre_install / trigger_pre_update (non-fatal HookExecutionError restores the
                          captured previous_state via state_registry.restore_package_state without rollback and re-raises)
                        - state_registry.sync_deployed_files & save (pre-delivery crash manifest)
                        - execute_package_actions [Layer 1] (clear_package_wal -> execute_delivery_actions)
                        - trigger_post_install / trigger_post_update (non-fatal HookExecutionError still
                          finalizes state via update_state_registry_post_install in finally and re-raises)
                        - update_state_registry_post_install [Layer 1] ("installed") & save
                * On exception: wraps subprocess.CalledProcessError via _wrap_subcommand_error [Layer 3];
                  if fatal and _should_trigger_auto_rollback [Layer 3] is True, invokes
                  _trigger_batch_auto_rollback [Layer 3] (run_primitive_8_rollback_recovery) before re-raising
            - Appends SKIPPED results for plan.skipped_packages at the end
            -> Returns Aggregated InstallResult

    3. Public Composite Primitive Entry Points:
        run_primitive_5_install(workspace_config, target_pkgs=(), options=None) [Layer 4]
            = prepare_install [Layer 3] >> execute_install [Layer 3]
        run_primitive_6_commit_install_repo(workspace_config, commit_message, target_pkgs=()) [Layer 4]
            - Stages & commits changes in install/ via commit_repo_changes
            - Cleans obsolete WAL backups via purge_redundant_wal_folders
            -> Returns bool (True if committed, False if repository was clean)

    4. Declarative Per-Package Install Planner (plan_package_install [Layer 1]):
        Pure read-only planner compiling a deterministic PackageInstallPlan:
        - Lifecycle Hook Selection: filters (pre_install, post_install) or (pre_update, post_update)
          against configured context.hooks.
        - Target Migration (target_migrated_from): emits migration INFO_MESSAGE, plans removals from
          the previous target directory via plan_file_removals, and resets active_deployed_files.
        - Folder Delivery Delegation: delegates per-path host delivery and orphan pruning to
          plan_folder_delivery(context.delivery_context, deployable_files, active_deployed_files).
        - Skip Eligibility: sets can_skip=True only when reinstall, run_hooks_when_unchanged,
          is_first_time, has_pending_state, target_migrated_from, and mutating actions are all absent.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Planning, Action Execution & State Registry Updates
        plan_package_install
        execute_package_actions
        update_state_registry_post_install
    Layer 2: Single-Package Installation Pipeline
        execute_package_install_impl
        execute_package_install
        install_one_package
    Layer 3: Batch Pre-flight Validation, Auto-Rollback & Sub-stages
        assert_packages_install_ready
        prepare_install
        _should_trigger_auto_rollback
        _wrap_subcommand_error
        _trigger_batch_auto_rollback
        execute_install
    Layer 4: Public Primitive Entry Points
        run_primitive_5_install
        run_primitive_6_commit_install_repo
===============================================================================
"""

from __future__ import annotations

import logging
import subprocess
import datetime
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Mapping, Iterable, Tuple

from ..config.workspace_config import WorkspaceConfig
from ..config.package_config import (
    PackageConfig,
    PackageDependencies,
)
from ..core.constants import (
    InstallMethod,
    RollbackPolicy,
)
from ..core.exceptions import (
    HookExecutionError,
    mark_logged,
)
from ..hooks.lifecycle_hooks import HookExecFlags
from ..core.state_registry import load_state_registry, StateRegistry
from .package_assertions import (
    assert_packages_hooks_exist,
    assert_packages_not_in_midway_state,
    assert_packages_install_dirs_exist,
    assert_packages_target_dirs_valid,
    assert_packages_target_dirs_writable,
    assert_no_cross_package_conflicts,
    assert_no_cyclic_package_dependencies,
    resolve_target_package_order,
)
from ..utils.process_utils import assert_can_escalate
from ..utils.func_utils import choose, format_counted_items, partition, pluralize
from ..core.file_action import (
    FileActionType,
    FileAction,
    NormalFileAction,
    is_mutating_action,
    clear_package_wal,
    execute_delivery_actions,
)
from ..core.folder_delivery import (
    plan_folder_delivery,
    plan_file_removals,
)
from ..models import (
    InstallOptions,
    PackageInstallContext,
    PackageInstallPlan,
    InstallPlan,
    PackageInstallResult,
    InstallResult,
)

logger = logging.getLogger(__name__)


# =============================================================================
# Layer 1: Planning, Action Execution & State Registry Updates
# =============================================================================

def plan_package_install(
    context: PackageInstallContext,
    deployable_files: Sequence[Path],
    deployed_files: Sequence[Path] = (),
    target_migrated_from: Optional[Path] = None,
) -> PackageInstallPlan:
    """Pure, read-only planner that inspects package candidate paths and host state to produce a deterministic install plan.

    Does NOT modify the host filesystem, execute hooks, or touch state.toml.
    """
    candidate_hooks = choose(
        context.is_first_time,
        ("pre_install", "post_install"),
        ("pre_update", "post_update"),
    )
    hooks_to_trigger = list(filter(lambda h: context.hooks.get(h) is not None, candidate_hooks))
    actions: List[FileAction] = []

    # 1. Undeploy from previous location if target directory migrated
    if target_migrated_from is not None:
        actions.append(
            NormalFileAction(
                action_type=FileActionType.INFO_MESSAGE,
                reason=(
                    f"🔄 [MIGRATE] Target directory for package '{context.pkg_name}' changed: "
                    f"'{target_migrated_from.as_posix()}' -> '{context.target_dir.as_posix()}'. Undeploying from previous location."
                ),
            )
        )
        if deployed_files:
            migration_removals = plan_file_removals(
                deployed_files=deployed_files,
                target_dir=target_migrated_from,
            )
            actions.extend(migration_removals)
        active_deployed_files: Sequence[Path] = ()
    else:
        active_deployed_files = deployed_files

    # 2. Plan folder delivery actions to current target directory
    folder_actions = plan_folder_delivery(
        context=context.delivery_context,
        deployable_files=deployable_files,
        deployed_files=active_deployed_files,
    )
    actions.extend(folder_actions)

    has_mutations = any(
        is_mutating_action(a)
        for a in actions
    )
    can_skip = (
        not context.reinstall
        and not context.run_hooks_when_unchanged
        and not context.is_first_time
        and not context.has_pending_state
        and target_migrated_from is None
        and not has_mutations
    )

    return PackageInstallPlan(
        package=context.pkg_name,
        drift_root=context.drift_root,
        target_directory=context.target_dir.as_posix(),
        install_method=context.install_method,
        actions=actions,
        hooks_to_trigger=hooks_to_trigger,
        can_skip=can_skip,
    )


def execute_package_actions(
    context: PackageInstallContext,
    plan: PackageInstallPlan,
    resolve_symlinks: bool = True,
) -> None:
    """Executes all planned actions in deterministic order on the host filesystem."""
    clear_package_wal(context.backup_pkg_dir, sudo=context.sudo)
    action_ctx = replace(
        context.file_action_context,
        resolve_symlinks=resolve_symlinks,
    )
    execute_delivery_actions(action_ctx, plan.actions)


def update_state_registry_post_install(
    state_registry: StateRegistry,
    pkg: str,
    target_directory: Path,
    install_method: InstallMethod,
    deployable_files: Sequence[Path],
    sudo: bool = False,
) -> None:
    """Updates and saves state registry to reflect successful package installation."""
    now_str = datetime.datetime.now().isoformat()
    state_registry.set_package_state(
        pkg,
        "installed",
        last_deployed=now_str,
    )
    state_registry.sync_deployed_files(
        pkg=pkg,
        target_directory=target_directory,
        install_method=install_method,
        deployable_files=deployable_files,
        sudo=sudo,
    )
    state_registry.save()


# =============================================================================
# Layer 2: Single-Package Installation Pipeline
# =============================================================================

def execute_package_install_impl(
    context: PackageInstallContext,
    plan: PackageInstallPlan,
    state_registry: StateRegistry,
    hook_flags: HookExecFlags,
    options: InstallOptions,
) -> PackageInstallResult:
    """Performs state transition, hooks, physical file actions, and registry updates under active package envs."""
    action_verb = choose(context.is_first_time, "Installing", "Updating")
    logger.info(f"🚀 {action_verb} package '{context.pkg_name}'...")
    clear_package_wal(context.backup_pkg_dir, sudo=context.sudo)
    # Capture the pre-transaction state so a non-fatal pre-hook failure can restore it verbatim
    # (e.g. 'staged' packages must stay 'staged' rather than being marked 'installed' or dropped).
    previous_state = state_registry.get_package_state(context.pkg_name)
    state_registry.set_package_state(context.pkg_name, "installing")
    state_registry.save()

    # 1. Pre-install hooks
    try:
        if context.is_first_time:
            context.hooks.trigger_pre_install(flags=hook_flags)
        else:
            context.hooks.trigger_pre_update(flags=hook_flags)
    except HookExecutionError as e:
        if not e.is_fatal:
            state_registry.restore_package_state(context.pkg_name, previous_state)
            state_registry.save()
            logger.error(f"❌ Pre-install hook '{e.hook_name}' failed for package '{context.pkg_name}'. Installation stopped (no rollback needed).")
        raise

    # 2. Persist the target file manifest to state.toml before physical delivery
    # so that midway file installation crashes have an authoritative list of files to uninstall/rollback
    deployable_files = context.ignore_handler.filter_deployable_files(context.install_pkg_dir)
    state_registry.sync_deployed_files(
        pkg=context.pkg_name,
        target_directory=context.target_dir,
        install_method=context.install_method,
        deployable_files=deployable_files,
        sudo=context.sudo,
    )
    state_registry.save()

    # 3. Physical Actions Execution
    execute_package_actions(
        context=context,
        plan=plan,
        resolve_symlinks=options.resolve_symlinks,
    )
    logger.debug(f"   File delivery completed via {context.install_method}")

    # 4. Post-install hooks
    success = False
    no_rollback_err = False
    try:
        if context.is_first_time:
            context.hooks.trigger_post_install(flags=hook_flags)
        else:
            context.hooks.trigger_post_update(flags=hook_flags)
        success = True
    except HookExecutionError as e:
        if not e.is_fatal:
            no_rollback_err = True
            logger.error(f"❌ Post-install hook '{e.hook_name}' failed for package '{context.pkg_name}'. Files remain installed (no rollback needed).")
        raise
    finally:
        if success or no_rollback_err:
            update_state_registry_post_install(
                state_registry=state_registry,
                pkg=context.pkg_name,
                target_directory=context.target_dir,
                install_method=context.install_method,
                deployable_files=deployable_files,
                sudo=context.sudo,
            )

    logger.info(f"✨ Package '{context.pkg_name}' installed successfully.")

    return PackageInstallResult(
        plan=plan,
        is_first_time=context.is_first_time,
        status="SUCCESS",
    )


def execute_package_install(
    context: PackageInstallContext,
    plan: PackageInstallPlan,
    state_registry: StateRegistry,
    hook_flags: HookExecFlags,
    options: InstallOptions,
) -> PackageInstallResult:
    """Applies a pre-compiled PackageInstallPlan to the host system and updates state registry."""
    # NOTE [Host Mutation Heuristic & Non-Deployable File Limitation]:
    # Primitive 5's change-detection is purely host-driven: plan.actions evaluates discrepancies between
    # install/<pkg>/ deployable payload files and target host filesystem state.
    # PITFALL / DESIGN BOUNDARY: Primitive 5 has no awareness of non-deployable control-plane changes
    # (such as modifications to .drift/hooks/*, .drift/drift_package.toml, or .drift/.drift_ignore).
    # If only a hook script or package config was modified while deployable files on the host remain identical,
    # has_mutations evaluates to False and Primitive 5 will SKIP the package (and bypass hook execution)
    # unless options.reinstall or options.run_hooks_when_unchanged is True.
    # When invoking Primitive 5 via 'drift deploy', deploy_repo passes options.run_hooks_when_unchanged=True
    # on staging-filtered targets. When invoking 'drift stage' -> 'drift apply', context.has_pending_state
    # prevents skipping 'staged' packages so update hooks run and state transitions to 'installed'.
    # Already-'installed' packages with zero host mutations require -r / --reinstall to re-run hooks.
    if plan.can_skip:
        logger.info(f"Skipping package '{context.pkg_name}' installation (no changes detected and reinstall is False).")
        return PackageInstallResult(
            plan=plan,
            is_first_time=False,
            status="SKIPPED",
            skip_reason="No changes detected and reinstall is False",
        )

    return execute_package_install_impl(
        context=context,
        plan=plan,
        state_registry=state_registry,
        hook_flags=hook_flags,
        options=options,
    )


def install_one_package(
    workspace_config: WorkspaceConfig,
    state_registry: StateRegistry,
    metadata: PackageConfig,
    options: Optional[InstallOptions] = None,
) -> PackageInstallResult:
    """Executes installation planning, lifecycle hooks, file deliveries, and state registry updates for a single package."""
    opts = options or InstallOptions()
    context = PackageInstallContext.from_package(
        workspace_config=workspace_config,
        state_registry=state_registry,
        metadata=metadata,
        reinstall=opts.reinstall,
        run_hooks_when_unchanged=opts.run_hooks_when_unchanged,
    )
    assert_packages_install_dirs_exist(workspace_config.install_path, [context.pkg_name])

    target_dir = context.target_dir
    target_migrated_from = state_registry.get_target_migrated_from(context.pkg_name, target_dir)

    deployable_files = context.ignore_handler.filter_deployable_files(context.install_pkg_dir)
    deployed_files = state_registry.get_package_deployed_files(context.pkg_name)

    # 1. Pure Planning (Inspect and compile planned actions without mutating state)
    plan = plan_package_install(
        context=context,
        deployable_files=deployable_files,
        deployed_files=deployed_files,
        target_migrated_from=target_migrated_from,
    )

    if opts.dry_run:
        action_word = pluralize(len(plan.actions), "action")
        logger.info(f"🔍 [DRY-RUN] Planned {len(plan.actions)} {action_word} for package '{context.pkg_name}'.")
        return PackageInstallResult(
            plan=plan,
            is_first_time=context.is_first_time,
            status="SUCCESS",
        )

    if plan.can_skip:
        logger.info(f"Skipping package '{context.pkg_name}' installation (no changes detected and reinstall is False).")
        return PackageInstallResult(
            plan=plan,
            is_first_time=False,
            status="SKIPPED",
            skip_reason="No changes detected and reinstall is False",
        )

    if context.sudo:
        assert_can_escalate((context.pkg_name,), operation="installation")

    hook_flags = opts.get_hook_flags(settings=workspace_config.settings)
    return execute_package_install(
        context=context,
        plan=plan,
        state_registry=state_registry,
        hook_flags=hook_flags,
        options=opts,
    )


# =============================================================================
# Layer 3: Batch Pre-flight Validation, Auto-Rollback & Sub-stages
# =============================================================================

def assert_packages_install_ready(
    workspace_config: WorkspaceConfig,
    discovered_packages: Iterable[str],
    pkg_metadata_map: Mapping[str, PackageConfig],
    hook_flags: HookExecFlags,
    state_registry: StateRegistry,
    force: bool = False,
    full_universe_deps: Optional[Mapping[str, PackageDependencies]] = None,
    check_conflicts: bool = True,
) -> None:
    """Pre-flight checks for permissions, lifecycle hook scripts, and cross-package file conflicts before deployment.

    Raises:
        HookMissingError: If any configured lifecycle hook files are missing or invalid.
        CrossPackageCollisionError: If two or more packages claim colliding destination host paths.
        MidwayTransactionError: If one or more packages are in a midway transaction state and force is False.
        PackageInstallDirMissingError: If a package install directory does not exist on disk.
        ConfigError: If a target directory is not an absolute path or dependency cycle detected.
        InstallCollisionError: If a target directory resolves inside or equal to drift_root.
        TargetPermissionError: If any target directory is not writable.
    """
    discovered_list = list(discovered_packages)
    active_packages = {
        pkg: metadata
        for pkg, metadata in pkg_metadata_map.items()
        if metadata.package.enable_install
    }

    # 1. Staged install directories must exist
    assert_packages_install_dirs_exist(workspace_config.install_path, discovered_list)

    # 2. Midway transaction state lock
    if not force:
        assert_packages_not_in_midway_state(discovered_list, state_registry)

    # 3. Target directories validity (absolute and outside drift_root)
    assert_packages_target_dirs_valid(active_packages, workspace_config)

    # 4. Target directories permissions
    assert_packages_target_dirs_writable(active_packages)

    # 5. Lifecycle hook scripts
    if not hook_flags.no_hooks:
        assert_packages_hooks_exist(active_packages, will_install_payload=True)

    # 6. Audit cross-package destination collisions
    if check_conflicts:
        assert_no_cross_package_conflicts(
            workspace_config=workspace_config,
            discovered_packages=discovered_list,
            pkg_metadata_map=pkg_metadata_map,
            state_registry=state_registry,
        )

    # 7. Package dependency DAG validation (skipped if None)
    if full_universe_deps is not None:
        assert_no_cyclic_package_dependencies(full_universe_deps)


def prepare_install(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str] = (),
    options: Optional[InstallOptions] = None,
) -> InstallPlan:
    """Pre-flight checks for permissions, lifecycle hook scripts, and cross-package conflicts before installation.

    Runs pre-flight assertion guards (sudo escalation, install dirs exist, midway transaction state,
    target directory validity, target directory permissions, hook script existence, cross-package collisions).
    Does NOT modify the host filesystem or mutate state registry.

    Args:
        workspace_config: The workspace configuration instance.
        target_pkgs: Specific package name(s) to install, or empty sequence for all installed packages.
        options: Optional InstallOptions controlling installation behavior.

    Returns:
        InstallPlan containing validated package metadata mapping, state registry, discovered packages in
        topological order, and options.
    """
    opts = options or InstallOptions()
    install_base = workspace_config.install_path
    state_file = (workspace_config.install_path_mask or install_base) / "state.toml"
    hook_flags = opts.get_hook_flags(settings=workspace_config.settings)

    state_registry = load_state_registry(state_file)

    # Targeted packages for this installation
    discovered_packages = workspace_config.filter_install_packages_by_target(
        target_packages=target_pkgs or None,
    )

    # 1. Collect: Load metadata for targeted packages from INSTALL directory
    all_metadata: Dict[str, PackageConfig] = {
        pkg: PackageConfig.from_install_dir(install_base / pkg, workspace_config)
        for pkg in discovered_packages
    }

    # 2. Filter: Retain only packages enabled for installation
    pkg_metadata_map = {
        pkg: meta for pkg, meta in all_metadata.items()
        if meta.package.enable_install
    }
    if not pkg_metadata_map:
        logger.info("No active packages are enabled for installation. Skipping.")
        return InstallPlan(
            state_registry=state_registry,
            packages_install_order=[],
            options=opts,
        )

    # Pre-flight assertions on targeted packages (full_universe_deps=None skips redundant DAG sort)
    assert_packages_install_ready(
        workspace_config=workspace_config,
        discovered_packages=list(pkg_metadata_map.keys()),
        pkg_metadata_map=pkg_metadata_map,
        hook_flags=hook_flags,
        state_registry=state_registry,
        force=opts.force,
        full_universe_deps=None,
    )

    # Construct full installable universe and resolve topological action order
    action_order = resolve_target_package_order(
        target_metadata=pkg_metadata_map,
        state_registry=state_registry,
        workspace_config=workspace_config,
        no_deps=(opts.force or opts.no_deps),
    )

    contexts = {
        pkg: PackageInstallContext.from_package(
            workspace_config=workspace_config,
            state_registry=state_registry,
            metadata=pkg_metadata_map[pkg],
            reinstall=opts.reinstall,
            run_hooks_when_unchanged=opts.run_hooks_when_unchanged,
        )
        for pkg in action_order
        if pkg in pkg_metadata_map
    }

    package_plans = {
        pkg: plan_package_install(
            context=contexts[pkg],
            deployable_files=contexts[pkg].ignore_handler.filter_deployable_files(contexts[pkg].install_pkg_dir),
            deployed_files=state_registry.get_package_deployed_files(pkg),
            target_migrated_from=state_registry.get_target_migrated_from(pkg, contexts[pkg].target_dir),
        )
        for pkg in action_order
        if pkg in pkg_metadata_map
    }

    packages_install_order, skipped_packages = partition(
        lambda pkg: not package_plans[pkg].can_skip,
        [pkg for pkg in action_order if pkg in package_plans],
    )

    return InstallPlan(
        state_registry=state_registry,
        packages_install_order=packages_install_order,
        options=opts,
        contexts=contexts,
        package_plans=package_plans,
        skipped_packages=skipped_packages,
    )


def _should_trigger_auto_rollback(
    policy: RollbackPolicy,
    context: PackageInstallContext,
) -> bool:
    """Determines whether a fatal installation failure should trigger automatic rollback."""
    if policy == RollbackPolicy.ALWAYS:
        return True
    if policy == RollbackPolicy.NEVER:
        return False
    return context.auto_rollback


def _wrap_subcommand_error(pkg: str, e: subprocess.CalledProcessError) -> RuntimeError:
    """Formats, logs, and wraps a subprocess.CalledProcessError into a logged RuntimeError."""
    stderr_str = e.stderr.decode("utf-8", errors="replace") if isinstance(e.stderr, bytes) else str(e.stderr or "")
    stdout_str = e.stdout.decode("utf-8", errors="replace") if isinstance(e.stdout, bytes) else str(e.stdout or "")
    err_msg = (
        f"Subcommand failed during package '{pkg}' installation.\n"
        f"Command: {shlex.join(e.cmd) if isinstance(e.cmd, list) else str(e.cmd)}\n"
        f"Exit Code: {e.returncode}"
    )
    if stderr_str.strip():
        err_msg += f"\nStderr:\n{stderr_str.strip()}"
    if stdout_str.strip():
        err_msg += f"\nStdout:\n{stdout_str.strip()}"
    logger.error(err_msg)
    return mark_logged(RuntimeError(err_msg))


def _trigger_batch_auto_rollback(
    workspace_config: WorkspaceConfig,
    state_registry: StateRegistry,
    attempted_pkgs: Sequence[str],
    batch_candidates: Sequence[str],
    failing_pkg: str,
    hook_flags: HookExecFlags,
    exc: BaseException,
) -> None:
    """Executes automatic rollback across all attempted and rollback-eligible packages in the current batch."""
    from .rollback_repo import run_primitive_8_rollback_recovery

    install_base = workspace_config.install_path
    try:
        eligible_in_batch = [
            p for p, _ in state_registry.get_rollback_eligible_packages(
                target_packages=batch_candidates,
                install_base=install_base,
            )
        ]
        rollback_targets = list(dict.fromkeys(list(attempted_pkgs) + eligible_in_batch))
        logger.warning(
            f"🔄 Auto-rollback triggered by failure in package '{failing_pkg}'. "
            f"Reverting batch packages: {', '.join(rollback_targets)}"
        )
        run_primitive_8_rollback_recovery(
            workspace_config=workspace_config,
            package_names=rollback_targets,
            force=False,
            flags=hook_flags,
        )
        setattr(exc, "auto_rolled_back", True)
    except Exception as rb_exc:
        logger.error(f"❌ Auto-rollback failed: {rb_exc}")
        setattr(exc, "auto_rolled_back", False)


def execute_install(
    workspace_config: WorkspaceConfig,
    plan: InstallPlan,
) -> InstallResult:
    """Applies validated configuration changes to host system and updates state registry.

    Args:
        workspace_config: The workspace configuration instance.
        plan: Pre-flight validated InstallPlan containing package metadata, state registry,
              packages_install_order, contexts, package_plans, skipped_packages, and install options.

    Returns:
        InstallResult with detailed per-package install results.
    """
    opts = plan.options
    batch_candidates = [*plan.packages_install_order, *plan.skipped_packages]

    if opts.dry_run:
        logger.info(f"🔍 [DRY-RUN] Simulating installation for {format_counted_items(batch_candidates, 'package')}")
        package_results = [
            PackageInstallResult(
                plan=plan.package_plans[pkg],
                is_first_time=plan.contexts[pkg].is_first_time,
                status="SUCCESS",
            )
            for pkg in plan.packages_install_order
        ] + [
            PackageInstallResult(
                plan=plan.package_plans[pkg],
                is_first_time=False,
                status="SKIPPED",
                skip_reason="No changes detected and reinstall is False",
            )
            for pkg in plan.skipped_packages
        ]
        return InstallResult(
            status="SUCCESS",
            packages=package_results,
            dry_run=True,
        )

    if batch_candidates:
        logger.info(f"🚀 Installing {format_counted_items(batch_candidates, 'package')}")

    # Check privilege escalation upfront ONLY if any non-skipped package requires sudo
    sudo_pkgs: Tuple[str, ...] = tuple(filter(lambda pkg: plan.contexts[pkg].sudo, plan.packages_install_order))
    if sudo_pkgs:
        assert_can_escalate(sudo_pkgs, operation="installation")

    hook_flags = opts.get_hook_flags(settings=workspace_config.settings)
    rollback_policy = opts.resolve_rollback_policy(settings=workspace_config.settings)
    results: List[PackageInstallResult] = []
    attempted_pkgs: List[str] = []

    # 1. Execute physical installation strictly in topological packages_install_order
    for pkg in plan.packages_install_order:
        context = plan.contexts[pkg]
        pkg_plan = plan.package_plans[pkg]
        attempted_pkgs.append(pkg)
        try:
            pkg_res = execute_package_install(
                context=context,
                plan=pkg_plan,
                state_registry=plan.state_registry,
                hook_flags=hook_flags,
                options=opts,
            )
            results.append(pkg_res)
        except Exception as e:
            target_exc = _wrap_subcommand_error(pkg, e) if isinstance(e, subprocess.CalledProcessError) else e
            is_fatal = target_exc.is_fatal if isinstance(target_exc, HookExecutionError) else True
            if is_fatal and _should_trigger_auto_rollback(rollback_policy, context):
                _trigger_batch_auto_rollback(
                    workspace_config=workspace_config,
                    state_registry=plan.state_registry,
                    attempted_pkgs=attempted_pkgs,
                    batch_candidates=batch_candidates,
                    failing_pkg=pkg,
                    hook_flags=hook_flags,
                    exc=target_exc,
                )
            raise target_exc

    # 2. Append skipped packages results at last
    for pkg in plan.skipped_packages:
        logger.info(f"Skipping package '{pkg}' installation (no changes detected and reinstall is False).")
        results.append(
            PackageInstallResult(
                plan=plan.package_plans[pkg],
                is_first_time=False,
                status="SKIPPED",
                skip_reason="No changes detected and reinstall is False",
            )
        )

    return InstallResult(
        status="SUCCESS",
        packages=results,
        dry_run=False,
    )


# =============================================================================
# Layer 4: Public Primitive Entry Points
# =============================================================================

def run_primitive_5_install(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str] = (),
    options: Optional[InstallOptions] = None,
) -> InstallResult:
    """Applies changes from the install/ state database to the active host system (Primitive 5).

    Args:
        workspace_config: The workspace configuration instance.
        target_pkgs: Specific package name(s) to install, or empty/omitted for all installed packages.
        options: Optional InstallOptions controlling install behavior (resolve_symlinks, force, reinstall, flags).

    Returns:
        InstallResult with detailed per-package install results.
    """
    plan = prepare_install(
        workspace_config=workspace_config,
        target_pkgs=target_pkgs,
        options=options,
    )
    return execute_install(workspace_config, plan=plan)


def run_primitive_6_commit_install_repo(
    workspace_config: WorkspaceConfig,
    commit_message: str,
    target_pkgs: Sequence[str] = ()
) -> bool:
    """Stages and commits changes inside the install/ state Git repository (Primitive 6).

    If target_pkgs is non-empty, only those packages' subdirectories (plus state.toml) are staged and committed;
    an empty sequence stages and commits all changes across install/.
    If there are no changes to commit, it returns False gracefully without raising an error.
    """
    from ..utils.git_utils import commit_repo_changes
    from .workspace_gc import purge_redundant_wal_folders
    
    install_dir = workspace_config.install_path
    
    committed = commit_repo_changes(
        repo_path=install_dir,
        commit_message=commit_message,
        target_pkgs=target_pkgs,
        repo_name="install repo"
    )
    
    if committed:
        logger.info(f"💾 Committed install repo changes: {commit_message}")
    else:
        logger.info("Nothing to commit, install repository is clean.")

    purge_redundant_wal_folders(
        workspace_config,
        target_pkgs=target_pkgs,
        log_level=logging.DEBUG,
    )
    return committed
