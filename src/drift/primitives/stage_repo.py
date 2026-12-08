"""Primitive 4: Sandbox Staging (render/ -> install/ state database).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Pre-flight Preparation & Assertion (Read-Only):
        prepare_stage_packages(workspace_config, target_pkgs=(), options=None) [Layer 4]
            - Package Discovery & Selection (filter_render_packages_by_target)
            - Metadata Resolution (PackageConfig.from_render_dir)
            - Filtering (meta.package.enable_install and meta.requirements.check_requirements()[0])
            - Pre-flight Readiness (assert_packages_stage_ready [Layer 1])
                * If not no_hooks: assert_packages_hooks_exist(pkg_metadata, will_install_payload=True) [from package_assertions]
                * If full_universe_deps is not None: assert_no_cyclic_package_dependencies(full_universe_deps) [from package_assertions]
                * If force: return (bypasses midway transaction and cleanliness checks below)
                * assert_packages_not_in_midway_state [from package_assertions]
                * assert_install_pkg_dirs_clean [from package_assertions]
            - Staging Ordering (resolve_target_package_order)
            - Declarative Plan Compilation (plan_package_stage for each package in action_order)
            - Change Partitioning (partition splits packages_stage_order and unchanged_packages via plan.has_changes)
            -> Returns StagePlan(pkg_metadata, state_registry, packages_stage_order, package_plans, unchanged_packages, options)

    2. Diff Computation & Planning (Read-Only):
        plan_package_stage(pkg, install_base, render_base, drift_root) [Layer 2]
            - Runs single-pass compare_folders without ignore_handler (1:1 structural fidelity)
            - Compiles FolderDiff to actions via plan_actions_from_folder_diff
            -> Returns PackageStagePlan(package, drift_root, actions)

    3. Single Package Physical Staging (State-Mutating):
        execute_package_stage(context, plan) [Layer 3]
            - Applies planned actions via execute_delivery_actions

    4. Staging Transaction & Orchestration:
        stage_modified_packages(packages_to_stage, pkg_metadata, state_registry) [Layer 4]
            * assert_can_escalate (if sudo required)
            * state_registry.set_package_state("staging") & save
            * execute_package_stage for each modified package in packages_stage_order
            * state_registry.set_package_state("staged") & save
        execute_stage_packages(workspace_config, plan: StagePlan) [Layer 4]
            -> Returns StageResult

    5. Public Composite Primitive Entry Point:
        run_primitive_4_stage_render_to_install(workspace_config, target_pkgs=(), options=None) [Layer 5]
            = prepare_stage_packages >> execute_stage_packages

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Pre-flight Verification & File Operations
        assert_packages_stage_ready
    Layer 2: Diff Computation & Planning
        plan_package_stage
    Layer 3: Single Package Physical Staging
        execute_package_stage
    Layer 4: Staging Transaction & State Management
        stage_modified_packages
        prepare_stage_packages
        execute_stage_packages
    Layer 5: Public Primitive Entry Point
        run_primitive_4_stage_render_to_install
===============================================================================
"""

import logging
from pathlib import Path
from typing import Optional, Sequence, Dict, Mapping, Tuple

from ..config.workspace_config import WorkspaceConfig
from ..config.package_config import PackageConfig, PackageDependencies
from ..core.file_action import (
    FileActionExecutionContext,
    execute_delivery_actions,
    format_action_summary,
)
from ..core.folder_delivery import (
    plan_actions_from_folder_diff,
)
from ..models import PackageStagePlan, StageOptions, StagePlan, StageResult
from ..utils.func_utils import partition
from ..utils.process_utils import assert_can_escalate
from ..core.folder_diff import compare_folders
from ..core.state_registry import load_state_registry, StateRegistry
from .package_assertions import (
    assert_packages_hooks_exist,
    assert_install_pkg_dirs_clean,
    assert_packages_not_in_midway_state,
    assert_no_cyclic_package_dependencies,
    resolve_target_package_order,
)

logger = logging.getLogger(__name__)


# =====================================================================
# Layer 1: Pre-flight Verification & File Operations
# =====================================================================

def assert_packages_stage_ready(
    pkg_metadata: Mapping[str, PackageConfig],
    render_base: Path,
    install_base: Path,
    state_registry: StateRegistry,
    force: bool = False,
    no_hooks: bool = False,
    full_universe_deps: Optional[Mapping[str, PackageDependencies]] = None,
) -> None:
    """Validates that packages in render/ are ready for staging into install/.

    Pre-flight safety assertions:
    1. Hook file existence in render/ sandbox for each enabled package (unless no_hooks is True).
    2. Package dependency DAG validation on full universe (if full_universe_deps is provided).
    3. When force is False, validates that no package is in a midway transaction state
       ('staging' or 'installing') in the state registry.
    4. When force is False, validates that no package directory in install/ has uncommitted
       local git modifications.

    Raises:
        HookMissingError: If configured hook files do not exist or are invalid.
        ConfigError: If a dependency cycle is detected.
        MidwayTransactionError: If any package is in a midway transaction state.
        DriftDetectedError: If install package directories have uncommitted modifications.
    """
    # 1. Collect all package hook assertion errors before raising (skipped when --no-hooks is active)
    if not no_hooks:
        assert_packages_hooks_exist(pkg_metadata, will_install_payload=True)

    # 2. Package dependency DAG validation on full universe (skipped if None)
    if full_universe_deps is not None:
        assert_no_cyclic_package_dependencies(full_universe_deps)

    if force:
        return

    # 3. Collect all midway transaction state packages before raising
    assert_packages_not_in_midway_state(pkg_metadata.keys(), state_registry)

    # 4. Collect all unclean package directories before raising
    assert_install_pkg_dirs_clean(install_base, pkg_metadata.keys())


# =====================================================================
# Layer 2: Diff Computation & Planning
# =====================================================================

def plan_package_stage(
    pkg: str,
    install_base: Path,
    render_base: Path,
    drift_root: Path,
) -> PackageStagePlan:
    """Computes physical file diff between render/ and install/ and compiles a PackageStagePlan.

    Evaluates 1:1 structural fidelity differences without ignore filtering, compiling
    discrete CREATE_COPY, UPDATE_COPY, UPDATE_PERMISSION, ENSURE_DIR, and DELETE_ITEM actions.
    """
    install_pkg_dir = install_base / pkg
    render_pkg_dir = render_base / pkg

    if not render_pkg_dir.exists():
        raise RuntimeError(f"Render sandbox directory for package '{pkg}' does not exist. Please render first.")

    diff = compare_folders(
        src_dir=render_pkg_dir,
        dst_dir=install_pkg_dir,
        ignore_handler=None,
        resolve_symlinks=False,
    )

    actions = plan_actions_from_folder_diff(
        diff=diff,
        source_dir=render_pkg_dir,
        target_dir=install_pkg_dir,
    )

    return PackageStagePlan(
        package=pkg,
        drift_root=drift_root,
        actions=actions,
    )


# =====================================================================
# Layer 3: Single Package Physical Staging
# =====================================================================

def execute_package_stage(
    context: FileActionExecutionContext,
    plan: PackageStagePlan,
) -> None:
    """Executes all planned staging actions on the install/ package directory."""
    execute_delivery_actions(context, plan.actions)


# =====================================================================
# Layer 4: Staging Transaction & State Management
# =====================================================================

def stage_modified_packages(
    packages_to_stage: Sequence[PackageStagePlan],
    pkg_metadata: Mapping[str, PackageConfig],
    state_registry: StateRegistry,
) -> None:
    """Applies physical changes and manages staging state transitions for packages with changes."""
    if not packages_to_stage:
        return

    # 1. Check sudo privilege ONLY if any package with actual changes requires sudo
    sudo_pkgs: Tuple[str, ...] = tuple(
        map(lambda p: p.package, filter(lambda p: pkg_metadata[p.package].package.sudo, packages_to_stage))
    )
    if sudo_pkgs:
        assert_can_escalate(sudo_pkgs, operation="staging")

    # 2. Set state of packages with changes to "staging" before staging to prevent partial staging issues
    for p in packages_to_stage:
        state_registry.set_package_state(p.package, "staging")
    state_registry.save()

    # 3. Apply stage actions to install/ directory for each package with changes
    for p in packages_to_stage:
        context = FileActionExecutionContext(
            sudo=False,
            resolve_symlinks=False,
        )
        execute_package_stage(context, p)

    # 4. Set state of packages with changes to "staged" after successful staging
    for p in packages_to_stage:
        state_registry.set_package_state(p.package, "staged")
    state_registry.save()


def prepare_stage_packages(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str] = (),
    options: Optional[StageOptions] = None,
) -> StagePlan:
    """Discovers, validates, and prepares packages for staging from render/ to install/.

    Runs pre-flight assertion guards (hook existence, midway transaction state, install repo cleanliness),
    computes topologically sorted staging order, and compiles per-package stage plans.
    Does NOT modify the filesystem or mutate state registry.

    Args:
        workspace_config: The workspace configuration instance.
        target_pkgs: Specific package name(s) to stage, or empty sequence for all active packages.
        options: Optional StageOptions controlling force, no_deps, no_hooks, and dry_run behavior.

    Returns:
        StagePlan containing validated package metadata map, state registry, packages_stage_order,
        package_plans, unchanged_packages, and stage options.
    """
    opts = options or StageOptions()
    if isinstance(target_pkgs, str):
        target_pkgs = [target_pkgs]

    render_base = workspace_config.render_path
    install_base = workspace_config.install_path
    state_file = install_base / "state.toml"
    state_registry = load_state_registry(state_file)

    # Load active packages from render directory
    active_packages = workspace_config.filter_render_packages_by_target(target_packages=target_pkgs or None)
    if not active_packages:
        logger.info("No active packages selected for staging. Skipping.")
        return StagePlan(pkg_metadata={}, state_registry=state_registry, packages_stage_order=[], options=opts)

    # 1. Collect: Load metadata for active packages from RENDER directory
    all_metadata: Dict[str, PackageConfig] = {
        pkg: PackageConfig.from_render_dir(render_base / pkg, workspace_config)
        for pkg in active_packages
    }

    # 2. Filter: Retain only packages enabled for installation and meeting declarative host requirements
    pkg_metadata = {
        pkg: meta
        for pkg, meta in all_metadata.items()
        if meta.package.enable_install and meta.requirements.check_requirements()[0]
    }
    if not pkg_metadata:
        logger.info("No active packages are enabled for installation/deployment. Skipping.")
        return StagePlan(pkg_metadata={}, state_registry=state_registry, packages_stage_order=[], options=opts)

    # 3. Assert: Verify hook files, transaction state, and install directory cleanliness
    # (full_universe_deps=None skips redundant DAG sort here as resolve_package_install_order validates it below)
    hook_flags = opts.get_hook_flags(settings=workspace_config.settings)
    assert_packages_stage_ready(
        pkg_metadata=pkg_metadata,
        render_base=render_base,
        install_base=install_base,
        state_registry=state_registry,
        force=opts.force,
        no_hooks=hook_flags.no_hooks,
        full_universe_deps=None,
    )

    # 4. Resolve topological order over universe, filtered to targeted packages
    action_order = resolve_target_package_order(
        target_metadata=pkg_metadata,
        state_registry=state_registry,
        workspace_config=workspace_config,
        no_deps=(opts.force or opts.no_deps),
    )

    # 5. Compile declarative per-package stage plans
    package_plans = {
        pkg: plan_package_stage(
            pkg=pkg,
            install_base=install_base,
            render_base=render_base,
            drift_root=workspace_config.drift_root,
        )
        for pkg in action_order
    }

    packages_stage_order, unchanged_packages = partition(
        lambda pkg: package_plans[pkg].has_changes,
        action_order,
    )

    return StagePlan(
        pkg_metadata=pkg_metadata,
        state_registry=state_registry,
        packages_stage_order=packages_stage_order,
        package_plans=package_plans,
        unchanged_packages=unchanged_packages,
        options=opts,
    )


def execute_stage_packages(
    workspace_config: WorkspaceConfig,
    plan: StagePlan,
) -> StageResult:
    """Applies pre-compiled stage plans and state transitions from render/ to install/.

    Args:
        workspace_config: The workspace configuration instance.
        plan: Pre-flight validated StagePlan containing package metadata, state registry,
              packages_stage_order, package_plans, unchanged_packages, and stage options.

    Returns:
        StageResult containing all changed package plans and execution status.
    """
    dry_run = plan.options.dry_run
    if not plan.pkg_metadata:
        return StageResult(command="stage", status="SUCCESS", packages_changed=[], plans=[], dry_run=dry_run)

    package_order = plan.packages_stage_order

    if dry_run:
        logger.info(f"🔍 [DRY-RUN] Simulating staging for {len(plan.pkg_metadata)} packages: {', '.join(package_order)}")
    else:
        logger.info(f"🔍 Staging {len(plan.pkg_metadata)} packages: {', '.join(package_order)}")

    # Packages with physical changes in topological order
    packages_to_stage = [ plan.package_plans[pkg] for pkg in package_order ]

    # Apply physical changes and state transitions for modified packages in order
    if not dry_run and packages_to_stage:
        stage_modified_packages(
            packages_to_stage=packages_to_stage,
            pkg_metadata=plan.pkg_metadata,
            state_registry=plan.state_registry,
        )

    # Prepare summary of changes for logging
    if not dry_run:
        if packages_to_stage:
            logger.info("✨ Staging completed. Summary of changes:")
            for pkg_plan in packages_to_stage:
                logger.info(f"   Package '{pkg_plan.package}': {format_action_summary(pkg_plan.actions)}")
        else:
            logger.info("✨ Staging completed. No changes detected.")

    return StageResult(
        command="stage",
        status="SUCCESS",
        packages_changed=[p.package for p in packages_to_stage],
        plans=packages_to_stage,
        dry_run=dry_run,
    )


# =====================================================================
# Layer 5: Public Primitive Entry Point
# =====================================================================

def run_primitive_4_stage_render_to_install(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str] = (),
    options: Optional[StageOptions] = None,
) -> StageResult:
    """Reconciles the sandbox render/ folder into the install/ database (Primitive 4).

    Args:
        workspace_config: The workspace configuration instance.
        target_pkgs: Specific package name(s) to stage, or empty sequence for all active packages.
        options: Optional StageOptions controlling force, no_deps, and dry_run behavior.
            Note: force does NOT bypass 'enable_install = false' package configurations.

    Returns:
        StageResult containing all changed package plans and execution status.
    """
    plan = prepare_stage_packages(
        workspace_config,
        target_pkgs=target_pkgs,
        options=options,
    )
    if not plan.pkg_metadata:
        return StageResult(command="stage", status="SUCCESS", packages_changed=[], plans=[], dry_run=plan.options.dry_run)
    return execute_stage_packages(
        workspace_config,
        plan=plan,
    )


