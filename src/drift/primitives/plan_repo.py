"""Primitive: Deployment Planning and Preview (`drift plan` / `drift deploy --dry-run`).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Target Discovery, Safeguards & Pre-Flight Audit (Read-Only):
        preview_deploy(workspace_config, target_pkgs=(), options=None, command_name="plan") [Layer 4]
            - Discovers source targets via workspace_config.filter_source_packages_by_target;
              when target_pkgs is explicit, enforces assert_target_packages_enabled (returns
              FAILED WorkspaceDeployPreview with global_errors on violation)
            - Loads StateRegistry (install/state.toml) and inspects midway transaction states
              via check_midway_states [Layer 1] (skipped when force=True)
            - Loads source PackageConfig metadata with dry_run=True via
              load_source_package_metadata [Layer 1]
            - Resolves topological install order via resolve_target_package_order
              (returns FAILED preview with global_errors on dependency error)
            - Phase 0 Audit: executes read-only host drift inspection via
              audit_host_drift [Layer 1] (prepare_reverse_sync)

    2. Multi-Phase Deployment Planning (Direct `render/` Refresh + Non-Mutating Stage/Install):
        Compiles directly into the workspace's `render/` working tree (matching `drift status`,
        `drift diff`, and `drift adopt` without creating `render/.git` commits or mutating
        `install/`, `state.toml`, or host files):
            - Phase 1 (Render): execute_plan_render_phase [Layer 2]
                * Seeds errors with midway_errors and blocks packages with failed required dependencies
                * Compiles source templates directly into canonical `render/` (`render_package`)
                * Propagates status == "SKIPPED" (benign requirement skip) without error
                * Verifies compiled output via check_has_compiled_package_config (missing
                  .drift/drift_package.toml marks package FAILED)
            - Phase 2 (Stage): execute_plan_stage_phase [Layer 2]
                * Excludes packages in render_errors, skipped_pkgs, or with enable_install=False
                * Diffs canonical `render/` against canonical `install/` via plan_package_stage
            - Phase 3 (Install): execute_plan_install_phase [Layer 2]
                * Excludes packages in render_errors, stage_errors, skipped_pkgs, or enable_install=False
                * Redirects `install_directory` to canonical `render/` via with_install_sandbox
                * Loads compiled metadata via PackageConfig.from_install_dir
                * Runs post-skip dependency check (assert_required_package_dependencies_exist) when
                  skipped_pkgs is non-empty and not (force or no_deps), and batch conflict check
                  (assert_no_cross_package_conflicts), collecting failures in global_errors
                * Per-package readiness & delivery planning: assert_packages_install_ready
                  (full_universe_deps=None, hook existence gated on --no-hooks via
                  resolve_options_hook_flags), PackageInstallContext.from_package, and
                  plan_package_install (with target_migrated_from)

    3. Preview Assembly, Optional GC Preview & Status Aggregation:
        assemble_package_deploy_preview(...) [Layer 3]
            - Combines reverse_sync_plan, render_plan, stage_plan, install_plan, first phase error,
              and host drift_warning (filter_display_actions) into PackageDeployPreview
        execute_plan_gc_phase(workspace_config, options, compiled_install_metadata) [Layer 3]
            - When options.gc is True, runs read-only run_primitive_9_purge_workspace_garbage
              (passing Phase 3 compiled_install_metadata as remaining_metadata_overrides) and maps
              orphan DriftDetectedError into drift_warnings and other errors into global_errors
        preview_deploy [Layer 4]
            - Aggregates package_previews, gc_preview (or disabled_installed_packages hint when
              not options.gc), drift_warnings, and global_errors into WorkspaceDeployPreview
              (status: "FAILED" | "DRIFT_DETECTED" | "SUCCESS")

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Inspection, Metadata Loading & Host Drift Audit
        check_midway_states
        load_source_package_metadata
        audit_host_drift
    Layer 2: Multi-Phase Planning Pipeline
        execute_plan_render_phase
        execute_plan_stage_phase
        execute_plan_install_phase
    Layer 3: Single Package Preview Assembly & GC Preview
        assemble_package_deploy_preview
        execute_plan_gc_phase
    Layer 4: Workspace Deploy Preview Orchestration
        preview_deploy
===============================================================================
"""

from __future__ import annotations

import logging
from dataclasses import replace
from itertools import starmap
from pathlib import Path
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from ..config.workspace_config import WorkspaceConfig
from ..config.package_config import PackageConfig
from ..config.package_loader import check_has_compiled_package_config
from ..core.constants import (
    DRIFT_INTERNAL_DIR_NAME,
    PACKAGE_CONFIG_FILE_NAME,
    STATE_REGISTRY_FILE_NAME,
)
from ..core.exceptions import DriftDetectedError
from ..core.file_action import filter_display_actions
from ..core.state_registry import load_state_registry, StateRegistry
from ..utils.func_utils import branch, choose, format_counted_items, pluralize, star_filter
from ..models import (
    GcOptions,
    GcResult,
    PackageDeployPreview,
    WorkspaceDeployPreview,
    PackageReverseSyncPlan,
    PackageRenderResult,
    PackageStagePlan,
    PackageInstallPlan,
)
from ..render.render_package import render_package, RenderOptions
from ..hooks.lifecycle_hooks import resolve_options_hook_flags
from .package_assertions import (
    assert_no_cross_package_conflicts,
    assert_required_package_dependencies_exist,
    assert_target_packages_enabled,
    resolve_target_package_order,
)
from .reverse_sync import prepare_reverse_sync
from .stage_repo import plan_package_stage
from .install_repo import (
    assert_packages_install_ready,
    PackageInstallContext,
    plan_package_install,
)
from .deploy_repo import DeployOptions, check_disabled_installed_packages
from .workspace_gc import run_primitive_9_purge_workspace_garbage

logger = logging.getLogger(__name__)


# =====================================================================
# Layer 1: Inspection, Metadata Loading & Host Drift Audit
# =====================================================================

def check_midway_states(
    discovered_pkgs: Sequence[str],
    state_registry: StateRegistry,
    force: bool,
) -> Dict[str, str]:
    """Inspects state registry and returns mapping of package name to error message for midway states."""
    if force:
        return {}

    # Note: 'staged' packages are intentionally NOT rejected here (unlike 'staging'/'installing')
    # so `drift plan` can preview pending updates after manual `drift render && drift stage`.
    midway_pkgs = state_registry.get_midway_packages(target_packages=discovered_pkgs)
    return dict(
        starmap(
            lambda pkg, state: (
                pkg,
                f"Package '{pkg}' is in midway transaction state '{state}'. "
                f"Run 'drift rollback {pkg}' or pass '--force'.",
            ),
            midway_pkgs,
        )
    )


def load_source_package_metadata(
    workspace_config: WorkspaceConfig,
    discovered_pkgs: Sequence[str],
) -> Dict[str, PackageConfig]:
    """Loads PackageConfig metadata from source directory with dry_run=True to isolate compilation from render/."""
    return {
        pkg: PackageConfig.from_source_dir(
            workspace_config.source_path / pkg,
            workspace_config=workspace_config,
            dry_run=True,
            silent=True,
        )
        for pkg in discovered_pkgs
    }


def audit_host_drift(
    workspace_config: WorkspaceConfig,
    package_names: Sequence[str],
) -> Dict[str, PackageReverseSyncPlan]:
    """Executes non-destructive host drift inspection (pure read-only) against install/ database."""
    rev_sync_plan = prepare_reverse_sync(
        workspace_config=workspace_config,
        package_names=package_names,
        missing_ok=True,
    )
    return {p.package: p for p in rev_sync_plan.plans}


# =====================================================================
# Layer 2: Multi-Phase Planning Pipeline
# =====================================================================

def execute_plan_render_phase(
    workspace_config: WorkspaceConfig,
    packages_install_order: Sequence[str],
    pkg_metadata: Dict[str, PackageConfig],
    options: DeployOptions,
    midway_errors: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, PackageRenderResult], Dict[str, str]]:
    """Compiles source packages directly into canonical `render/` (without committing `render/.git`).

    Returns:
        A tuple of (render_plans, render_errors) mapping package name to results.
    """
    render_plans: Dict[str, PackageRenderResult] = {}
    render_errors: Dict[str, str] = {}

    if midway_errors:
        render_errors.update(midway_errors)

    base_hook_flags = options.get_hook_flags(settings=workspace_config.settings)
    effective_no_hooks: bool = branch(
        options.no_hooks,
        lambda: True,
        options.with_hooks,
        lambda: False,
        options.flags is not None and "no_hooks" in options.flags.explicit_dict(),
        lambda: base_hook_flags.no_hooks,
        lambda: True,
    )

    for pkg in packages_install_order:
        if midway_errors and pkg in midway_errors:
            continue

        pkg_config = pkg_metadata.get(pkg)
        if pkg_config is not None:
            failed_deps = tuple(
                filter(render_errors.__contains__, pkg_config.package.dependencies.required_names)
            )
            if failed_deps:
                err_msg = branch(
                    len(failed_deps) == 1,
                    lambda: f"Prerequisite package '{failed_deps[0]}' failed to render.",
                    lambda: (
                        f"Prerequisite packages {', '.join(map(lambda d: repr(d), failed_deps))} "
                        "failed to render."
                    ),
                )
                render_errors[pkg] = err_msg
                continue

        pkg_dir = workspace_config.source_path / pkg
        scoped_render_opts = RenderOptions(
            no_cache=options.no_cache,
            dry_run=False,
            silent=True,
            flags=base_hook_flags.with_overrides(
                no_hooks=effective_no_hooks,
                no_cache=options.no_cache,
                dry_run=False,
            ),
        )
        try:
            render_res = render_package(
                workspace_config,
                pkg_dir,
                options=scoped_render_opts,
            )
            if render_res.status == "SKIPPED":
                render_plans[pkg] = render_res
            elif not render_res.is_success:
                render_plans[pkg] = render_res
                render_errors[pkg] = render_res.error_message or f"Package '{pkg}' rendering failed."
            elif not check_has_compiled_package_config(workspace_config.render_path / pkg):
                err_msg = (
                    f"Package '{pkg}' render failed to produce compiled configuration "
                    f"'{DRIFT_INTERNAL_DIR_NAME}/{PACKAGE_CONFIG_FILE_NAME}'."
                )
                render_errors[pkg] = err_msg
                render_plans[pkg] = replace(render_res, status="FAILED", error_message=err_msg)
            else:
                render_plans[pkg] = render_res
        except Exception as e:
            logger.debug(f"Render exception during plan for package '{pkg}':", exc_info=True)
            err_msg = str(e)
            render_errors[pkg] = err_msg
            render_plans[pkg] = PackageRenderResult(
                package=pkg,
                drift_root=workspace_config.drift_root,
                status="FAILED",
                error_message=err_msg,
            )

    return render_plans, render_errors


def execute_plan_stage_phase(
    workspace_config: WorkspaceConfig,
    packages_order: Sequence[str],
    pkg_metadata: Dict[str, PackageConfig],
    render_errors: Mapping[str, str],
    skipped_pkgs: FrozenSet[str] = frozenset(),
) -> Tuple[Dict[str, PackageStagePlan], Dict[str, str]]:
    """Diffs rendered packages in canonical `render/` against canonical `install/`."""
    eligible_pkgs: Tuple[str, ...] = tuple(
        filter(
            lambda pkg: (
                pkg not in render_errors
                and pkg not in skipped_pkgs
                and not (pkg in pkg_metadata and not pkg_metadata[pkg].package.enable_install)
            ),
            packages_order,
        )
    )

    def _plan_single_stage(pkg: str) -> Tuple[str, PackageStagePlan, Optional[str]]:
        try:
            stage_plan = plan_package_stage(
                pkg=pkg,
                install_base=workspace_config.install_path,
                render_base=workspace_config.render_path,
                drift_root=workspace_config.drift_root,
            )
            return pkg, stage_plan, None
        except Exception as e:
            logger.debug(f"Stage planning exception for package '{pkg}':", exc_info=True)
            err_msg = str(e) or f"Stage planning failed for package '{pkg}'."
            return pkg, PackageStagePlan(
                package=pkg,
                drift_root=workspace_config.drift_root,
                actions=[],
            ), err_msg

    outcomes = tuple(map(_plan_single_stage, eligible_pkgs))
    stage_plans = dict(starmap(lambda pkg, plan, _err: (pkg, plan), outcomes))
    stage_errors: Dict[str, str] = dict(
        starmap(
            lambda pkg, _plan, err: (pkg, err),  # type: ignore[misc]
            star_filter(lambda _pkg, _plan, err: err is not None, outcomes),
        )
    )
    return stage_plans, stage_errors


def execute_plan_install_phase(
    workspace_config: WorkspaceConfig,
    packages_order: Sequence[str],
    pkg_metadata: Dict[str, PackageConfig],
    options: DeployOptions,
    render_errors: Mapping[str, str],
    stage_errors: Mapping[str, str],
    state_registry: StateRegistry,
    stage_plans: Mapping[str, PackageStagePlan] = {},
    skipped_pkgs: FrozenSet[str] = frozenset(),
) -> Tuple[Dict[str, PackageInstallPlan], Dict[str, str], List[Exception], Dict[str, PackageConfig]]:
    """Executes host install planning package-by-package with batch cross-package conflict validation."""
    global_errors: List[Exception] = []

    eligible_pkgs: Tuple[str, ...] = tuple(
        filter(
            lambda pkg: (
                pkg not in render_errors
                and pkg not in stage_errors
                and pkg not in skipped_pkgs
                and pkg in pkg_metadata
                and pkg_metadata[pkg].package.enable_install
            ),
            packages_order,
        )
    )
    if not eligible_pkgs:
        return {}, {}, global_errors, {}

    # Point install_directory at canonical render/ while preserving install_path_mask
    # so host delivery planning inspects freshly rendered payloads without touching install/.
    install_workspace_config = workspace_config.with_install_sandbox(
        workspace_config.render_path
    )

    def _resolve_install_meta(pkg: str) -> Tuple[str, Optional[PackageConfig], Optional[str]]:
        try:
            resolved = PackageConfig.from_install_dir(
                install_workspace_config.install_path / pkg,
                install_workspace_config,
            )
            return pkg, resolved, None
        except Exception as e:
            logger.debug(f"Install metadata load exception for package '{pkg}':", exc_info=True)
            err = str(e) or f"Failed to load staged configuration for package '{pkg}'."
            return pkg, None, err

    meta_results = tuple(map(_resolve_install_meta, eligible_pkgs))
    install_metadata_map: Dict[str, PackageConfig] = dict(
        starmap(
            lambda pkg, resolved, _err: (pkg, resolved),  # type: ignore[misc]
            star_filter(lambda _pkg, resolved, _err: resolved is not None and resolved.package.enable_install, meta_results),
        )
    )
    meta_errors: Dict[str, str] = dict(
        starmap(
            lambda pkg, _resolved, err: (pkg, err),  # type: ignore[misc]
            star_filter(lambda _pkg, _resolved, err: err is not None, meta_results),
        )
    )
    ready_pkgs = list(filter(install_metadata_map.__contains__, eligible_pkgs))
    if not ready_pkgs:
        return {}, meta_errors, global_errors, {}

    # Gate hook existence validation strictly on --no-hooks (not --with-hooks) so default
    # `drift plan` catches missing hook scripts and binaries just like live `drift deploy`.
    hook_flags = resolve_options_hook_flags(
        options.flags,
        settings=workspace_config.settings,
        dry_run=True,
        no_cache=options.no_cache,
        fallback_no_hooks=options.no_hooks,
    )

    # 0. Post-skip required dependency verification (catches required dependencies skipped at Phase 1)
    if skipped_pkgs and not (options.force or options.no_deps):
        already_installed_names = {pkg for pkg, _ in state_registry.filter_by_states(["installed"])}
        post_skip_universe = set(ready_pkgs) | already_installed_names
        try:
            assert_required_package_dependencies_exist(
                {pkg: install_metadata_map[pkg].package.dependencies for pkg in ready_pkgs},
                universe_names=post_skip_universe,
            )
        except Exception as e:
            logger.debug("Required dependency skipped during install planning:", exc_info=True)
            global_errors.append(e)

    # 1. Batch Pre-flight Cross-Package Conflict Guard
    try:
        assert_no_cross_package_conflicts(
            workspace_config=install_workspace_config,
            discovered_packages=ready_pkgs,
            pkg_metadata_map=install_metadata_map,
            state_registry=state_registry,
        )
    except Exception as e:
        logger.debug("Cross-package collision detected during install planning:", exc_info=True)
        global_errors.append(e)

    # 2. Package-by-Package Installation Planning with dependency checks turned OFF
    def _plan_single_install(pkg: str) -> Tuple[str, Optional[PackageInstallPlan], Optional[str]]:
        meta = install_metadata_map[pkg]
        try:
            assert_packages_install_ready(
                workspace_config=install_workspace_config,
                discovered_packages=[pkg],
                pkg_metadata_map={pkg: meta},
                hook_flags=hook_flags,
                state_registry=state_registry,
                force=options.force,
                full_universe_deps=None,
                check_conflicts=False,
            )
            context = PackageInstallContext.from_package(
                workspace_config=install_workspace_config,
                state_registry=state_registry,
                metadata=meta,
                reinstall=options.reinstall,
                run_hooks_when_unchanged=(pkg in stage_plans and stage_plans[pkg].has_changes),
            )
            deployable_files = context.ignore_handler.filter_deployable_files(context.install_pkg_dir)
            deployed_files = state_registry.get_package_deployed_files(pkg)
            target_migrated_from = state_registry.get_target_migrated_from(pkg, context.target_dir)
            plan = plan_package_install(
                context=context,
                deployable_files=deployable_files,
                deployed_files=deployed_files,
                target_migrated_from=target_migrated_from,
            )
            return pkg, plan, None
        except Exception as e:
            logger.debug(f"Install planning exception for package '{pkg}':", exc_info=True)
            return pkg, None, str(e) or f"Install planning failed for package '{pkg}'."

    install_outcomes = tuple(map(_plan_single_install, ready_pkgs))
    install_plans: Dict[str, PackageInstallPlan] = dict(
        starmap(
            lambda pkg, plan, _err: (pkg, plan),  # type: ignore[misc]
            star_filter(lambda _pkg, plan, _err: plan is not None, install_outcomes),
        )
    )
    plan_errors: Dict[str, str] = dict(
        starmap(
            lambda pkg, _plan, err: (pkg, err),  # type: ignore[misc]
            star_filter(lambda _pkg, _plan, err: err is not None, install_outcomes),
        )
    )
    return install_plans, {**meta_errors, **plan_errors}, global_errors, install_metadata_map


# =====================================================================
# Layer 3: Single Package Preview Assembly
# =====================================================================

def assemble_package_deploy_preview(
    pkg: str,
    drift_root: Path,
    reverse_sync_plan: Optional[PackageReverseSyncPlan] = None,
    render_plan: Optional[PackageRenderResult] = None,
    stage_plan: Optional[PackageStagePlan] = None,
    install_plan: Optional[PackageInstallPlan] = None,
    midway_error: Optional[str] = None,
    render_error: Optional[str] = None,
    stage_error: Optional[str] = None,
    install_error: Optional[str] = None,
) -> PackageDeployPreview:
    """Assembles a PackageDeployPreview for a single package from Phase 0 audit and Phase 1-3 results."""
    error_msg = midway_error or render_error or stage_error or install_error
    if not error_msg and reverse_sync_plan is not None and reverse_sync_plan.status == "FAILED":
        error_msg = reverse_sync_plan.error_message or "Reverse sync inspection failed."

    error_obj: Optional[Exception] = RuntimeError(error_msg) if error_msg else None

    drift_warning: Optional[str] = None
    if reverse_sync_plan is not None and reverse_sync_plan.has_changes:
        mutating_actions = filter_display_actions(reverse_sync_plan.actions, verbose=False)
        mutations_count = len(mutating_actions)
        file_word = pluralize(mutations_count, "file")
        drift_warning = (
            f"Host drift detected in '{pkg}' ({mutations_count} {file_word} modified on host). "
            "Live 'drift deploy' will halt unless '--force' or 'drift adopt' is used."
        )

    return PackageDeployPreview(
        package=pkg,
        drift_root=drift_root,
        reverse_sync_plan=reverse_sync_plan,
        render_plan=render_plan,
        stage_plan=stage_plan,
        install_plan=install_plan,
        drift_warning=drift_warning,
        error=error_obj,
    )


def execute_plan_gc_phase(
    workspace_config: WorkspaceConfig,
    options: DeployOptions,
    compiled_install_metadata: Mapping[str, PackageConfig],
) -> Tuple[Optional[GcResult], Dict[str, str], List[Exception]]:
    """Previews optional Stage 3 garbage collection without mutating host files or databases."""
    if not options.gc:
        return None, {}, []

    # Gate orphan uninstall hook existence validation strictly on --no-hooks (matching
    # execute_plan_install_phase), while keeping dry_run=True so hooks never execute.
    gc_hook_flags = resolve_options_hook_flags(
        options.flags,
        settings=workspace_config.settings,
        dry_run=True,
        no_cache=options.no_cache,
        fallback_no_hooks=options.no_hooks,
    )
    gc_options = GcOptions(
        dry_run=True,
        force=options.force,
        no_deps=options.no_deps,
        flags=gc_hook_flags,
    )
    try:
        gc_res = run_primitive_9_purge_workspace_garbage(
            workspace_config,
            options=gc_options,
            command_name="deploy --gc",
            remaining_metadata_overrides=compiled_install_metadata,
        )
        return gc_res, {}, []
    except DriftDetectedError as e:
        affected: Tuple[str, ...] = tuple(e.packages or ())
        drift_key = branch(len(affected) == 1, lambda: affected[0], lambda: "gc")
        return None, {drift_key: str(e)}, []
    except Exception as e:
        return None, {}, [e]


# =====================================================================
# Layer 4: Workspace Deploy Preview Orchestration
# =====================================================================

def preview_deploy(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str] = (),
    options: Optional[DeployOptions] = None,
    command_name: str = "plan",
) -> WorkspaceDeployPreview:
    """Simulates deployment planning and compiles a full-cycle WorkspaceDeployPreview.

    Runs pre-flight topological dependency ordering, executes Phase 0 host drift inspection,
    compiles source templates directly into the workspace's `render/` working tree (Phase 1,
    without committing `render/.git`), and builds declarative Stage/Install previews without
    mutating `install/`, `state.toml`, or the host filesystem.

    Args:
        workspace_config: The workspace configuration instance.
        target_pkgs: Specific package name(s) to plan, or empty sequence for all active packages.
        options: Execution flags and options controlling the plan.
        command_name: Label identifying the invoking command ("plan" or "deploy").

    Returns:
        WorkspaceDeployPreview containing ordered package previews and status.
    """
    opts = options or DeployOptions()

    # 1. Discover target active packages from source directory and enforce disabled-package safeguard
    discovered_pkgs = workspace_config.filter_source_packages_by_target(
        target_packages=target_pkgs or None
    )
    # check the packages are enabled if the list is manually specified (target_pkgs) and not empty
    if target_pkgs:
        try:
            assert_target_packages_enabled(
                workspace_config=workspace_config,
                target_packages=discovered_pkgs,
                adhoc=opts.adhoc,
                force=opts.force,
                command_name=command_name,
            )
        except Exception as e:
            return WorkspaceDeployPreview(
                command=command_name,
                status="FAILED",
                packages_install_order=discovered_pkgs,
                package_previews={},
                global_errors=[e],
            )

    if not discovered_pkgs:
        logger.info("No active packages selected or enabled for deployment planning.")
        gc_preview, gc_drifts, gc_errors = execute_plan_gc_phase(
            workspace_config=workspace_config,
            options=opts,
            compiled_install_metadata={},
        )
        disabled_installed = branch(
            opts.gc,
            lambda: [],
            lambda: check_disabled_installed_packages(workspace_config),
        )
        empty_status = choose(
            bool(gc_errors),
            "FAILED",
            bool(gc_drifts) and not opts.force,
            "DRIFT_DETECTED",
            "SUCCESS",
        )
        return WorkspaceDeployPreview(
            command=command_name,
            status=empty_status,
            packages_install_order=[],
            package_previews={},
            global_errors=gc_errors,
            drift_warnings=gc_drifts,
            gc_preview=gc_preview,
            disabled_installed_packages=disabled_installed,
        )

    install_base = workspace_config.install_path
    state_registry: StateRegistry = load_state_registry(install_base / STATE_REGISTRY_FILE_NAME)

    # 2. Check for midway transaction states if not force
    midway_errors = check_midway_states(discovered_pkgs, state_registry, force=opts.force)

    # 3. Load package configurations from source (dry_run=True isolates compilation from render/)
    pkg_metadata = load_source_package_metadata(workspace_config, discovered_pkgs)

    # 4. Resolve topological order over universe, filtered to targeted packages
    try:
        packages_install_order = resolve_target_package_order(
            target_metadata=pkg_metadata,
            state_registry=state_registry,
            workspace_config=workspace_config,
            no_deps=(opts.force or opts.no_deps),
        )
    except Exception as e:
        logger.debug("Dependency ordering error:", exc_info=True)
        return WorkspaceDeployPreview(
            command=command_name,
            status="FAILED",
            packages_install_order=list(pkg_metadata.keys()),
            package_previews={},
            global_errors=[e],
        )

    # 5. Phase 0 Audit: Non-destructive host drift inspection (pure read-only)
    logger.info(f"📋 Planning deployment for {format_counted_items(packages_install_order, 'package')}")
    rev_sync_map = audit_host_drift(workspace_config, discovered_pkgs)

    # 6. Multi-Phase Planning (Phase 1 Render -> Phase 2 Stage -> Phase 3 Install)
    # Phase 1: Render directly into canonical render/ (no git commit)
    render_plans, render_errors = execute_plan_render_phase(
        workspace_config=workspace_config,
        packages_install_order=packages_install_order,
        pkg_metadata=pkg_metadata,
        options=opts,
        midway_errors=midway_errors,
    )

    skipped_render_pkgs: FrozenSet[str] = frozenset(
        starmap(
            lambda pkg, r_plan: pkg,
            star_filter(lambda _pkg, r_plan: r_plan.status == "SKIPPED", render_plans.items()),
        )
    )

    # Phase 2: Staging Planning (canonical render/ -> canonical install/)
    try:
        stage_plans, stage_errors = execute_plan_stage_phase(
            workspace_config=workspace_config,
            packages_order=packages_install_order,
            pkg_metadata=pkg_metadata,
            render_errors=render_errors,
            skipped_pkgs=skipped_render_pkgs,
        )
    except Exception as e:
        return WorkspaceDeployPreview(
            command=command_name,
            status="FAILED",
            packages_install_order=packages_install_order,
            package_previews={},
            global_errors=[e],
        )

    # Phase 3: Physical Install Planning (via install_path_mask pointing at canonical render/)
    install_plans, install_errors, install_global_errors, compiled_install_metadata = execute_plan_install_phase(
        workspace_config=workspace_config,
        packages_order=packages_install_order,
        pkg_metadata=pkg_metadata,
        options=opts,
        render_errors=render_errors,
        stage_errors=stage_errors,
        state_registry=state_registry,
        stage_plans=stage_plans,
        skipped_pkgs=skipped_render_pkgs,
    )

    # 7. Assemble per-package previews
    package_previews: Dict[str, PackageDeployPreview] = {
        pkg: assemble_package_deploy_preview(
            pkg=pkg,
            reverse_sync_plan=rev_sync_map.get(pkg),
            render_plan=render_plans.get(pkg),
            stage_plan=stage_plans.get(pkg),
            install_plan=install_plans.get(pkg),
            midway_error=midway_errors.get(pkg),
            render_error=render_errors.get(pkg),
            stage_error=stage_errors.get(pkg),
            install_error=install_errors.get(pkg),
            drift_root=workspace_config.drift_root,
        )
        for pkg in packages_install_order
    }

    drift_warnings: Dict[str, str] = {
        pkg: preview.drift_warning
        for pkg, preview in package_previews.items()
        if preview.drift_warning is not None
    }

    global_errors = list(install_global_errors)

    # Phase 4 (Optional): Garbage Collection Preview (--gc)
    gc_preview, gc_drifts, gc_errors = execute_plan_gc_phase(
        workspace_config=workspace_config,
        options=opts,
        compiled_install_metadata=compiled_install_metadata,
    )
    drift_warnings = {
        **drift_warnings,
        **dict(star_filter(lambda pkg, _warn: pkg not in drift_warnings, gc_drifts.items())),
    }
    global_errors: List[Exception] = [*install_global_errors, *gc_errors]

    disabled_installed = branch(
        opts.gc,
        lambda: [],
        lambda: list(filter(lambda p: p not in discovered_pkgs, check_disabled_installed_packages(workspace_config))),
    )

    # 8. Determine overall preview status
    has_errors = any(p.error is not None for p in package_previews.values()) or bool(global_errors)
    status = choose(
        has_errors,
        "FAILED",
        bool(drift_warnings) and not opts.force,
        "DRIFT_DETECTED",
        "SUCCESS",
    )

    return WorkspaceDeployPreview(
        command=command_name,
        status=status,
        packages_install_order=packages_install_order,
        package_previews=package_previews,
        global_errors=global_errors,
        drift_warnings=drift_warnings,
        gc_preview=gc_preview,
        disabled_installed_packages=disabled_installed,
    )
