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
            - Pre-flight Transaction & Cleanliness Guard (assert_packages_stage_ready [Layer 1])
                * If force: return (bypasses midway transaction and cleanliness checks below)
                * assert_packages_not_in_midway_state [from package_assertions]
                * assert_install_pkg_dirs_clean [from package_assertions]
            - Staging Ordering (resolve_target_package_order)
            - Declarative Plan Compilation (plan_package_stage for each package in action_order)
            - Change Partitioning (partition splits packages_stage_order and unchanged_packages via plan.has_changes)
            - Hook Validation (when not no_hooks and packages_stage_order is non-empty):
                * assert_packages_hooks_exist on changed packages only (will_install_payload=True)
            -> Returns StagePlan(pkg_metadata, state_registry, packages_stage_order, package_plans, unchanged_packages, options)

    2. Diff Computation & Planning (Read-Only):
        plan_package_stage(pkg, install_base, render_base, drift_root) [Layer 2]
            - Runs single-pass compare_folders with _STAGE_IGNORE_HANDLER
              (1:1 structural fidelity across payload and deployment control-plane metadata
              .drift/drift_package.toml, .drift/.drift_ignore, .drift/hooks/, while excluding
              render-only cache/intermediate artifacts .drift/render_lock.json and .drift/render/)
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

from functools import partial
import logging
from operator import attrgetter
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..config.workspace_config import WorkspaceConfig
from ..config.package_config import PackageConfig
from ..core.file_action import (
    FileActionExecutionContext,
    execute_delivery_actions,
    format_action_summary,
)
from ..core.folder_delivery import (
    plan_actions_from_folder_diff,
)
from ..models import PackageStagePlan, StageOptions, StagePlan, StageResult
from ..utils.file_inspect import is_render_only_control_path
from ..utils.func_utils import format_counted_items, partition, star_filter
from ..utils.process_utils import assert_can_escalate
from ..core.folder_diff import compare_folders
from ..core.ignore import IgnoreHandler
from ..core.state_registry import load_state_registry, StateRegistry
from .package_assertions import (
    assert_packages_hooks_exist,
    assert_install_pkg_dirs_clean,
    assert_packages_not_in_midway_state,
    resolve_target_package_order,
)

logger = logging.getLogger(__name__)


# =====================================================================
# Layer 1: Pre-flight Verification & File Operations
# =====================================================================

def assert_packages_stage_ready(
    packages: Iterable[str],
    install_base: Path,
    state_registry: StateRegistry,
    force: bool = False,
) -> None:
    """Validates that packages in render/ are ready for staging into install/.

    Pre-flight safety assertions (skipped when force is True):
    1. Validates that no package is in a midway transaction state
       ('staging' or 'installing') in the state registry.
    2. Validates that no package directory in install/ has uncommitted
       local git modifications.

    Raises:
        MidwayTransactionError: If any package is in a midway transaction state.
        DriftDetectedError: If install package directories have uncommitted modifications.
    """
    if force:
        return

    pkg_names: Tuple[str, ...] = tuple(packages)

    # 1. Collect all midway transaction state packages before raising
    assert_packages_not_in_midway_state(pkg_names, state_registry)

    # 2. Collect all unclean package directories before raising.
    # Never-installed 'staged' packages (from a prior `drift stage` on a fresh machine)
    # naturally hold untracked staged files in install/<pkg>/ with no deployed host baseline.
    pkgs_requiring_clean_install: Tuple[str, ...] = tuple(
        filter(lambda p: not state_registry.check_is_never_installed_staged(p), pkg_names)
    )
    assert_install_pkg_dirs_clean(install_base, pkgs_requiring_clean_install)


# =====================================================================
# Layer 2: Diff Computation & Planning
# =====================================================================

class _StageRenderOnlyIgnoreHandler(IgnoreHandler):
    """Read-only ignore filter excluding render-only cache/intermediate artifacts from staging.

    Excludes `.drift/render_lock.json` and `.drift/render/` on both `render/<pkg>/` and
    `install/<pkg>/` sides while mirroring payload files, `.drift_keep` stubs, and deployment
    control-plane files (`.drift/drift_package.toml`, `.drift/.drift_ignore`, `.drift/hooks/`).
    """

    def match_path(self, rel_path: Path, is_dir: bool = False) -> bool:
        return is_render_only_control_path(rel_path)


_STAGE_IGNORE_HANDLER = _StageRenderOnlyIgnoreHandler()


def plan_package_stage(
    pkg: str,
    install_base: Path,
    render_base: Path,
    drift_root: Path,
) -> PackageStagePlan:
    """Computes physical file diff between render/ and install/ and compiles a PackageStagePlan.

    Mirrors all payload files, `.drift_keep` stubs, and deployment control-plane metadata
    (`.drift/drift_package.toml`, `.drift/.drift_ignore`, `.drift/hooks/`) with 1:1 structural
    fidelity while excluding render-only cache/intermediate artifacts (`.drift/render_lock.json`
    and `.drift/render/`), compiling discrete CREATE_COPY, UPDATE_COPY, UPDATE_PERMISSION,
    ENSURE_DIR, and DELETE_ITEM actions.
    """
    install_pkg_dir = install_base / pkg
    render_pkg_dir = render_base / pkg

    if not render_pkg_dir.exists():
        raise RuntimeError(f"Render sandbox directory for package '{pkg}' does not exist. Please render first.")

    diff = compare_folders(
        src_dir=render_pkg_dir,
        dst_dir=install_pkg_dir,
        ignore_handler=_STAGE_IGNORE_HANDLER,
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
    all_metadata: Dict[str, PackageConfig] = dict(zip(active_packages, map(
                lambda pkg: PackageConfig.from_render_dir(render_base / pkg, workspace_config),
                active_packages,
            )))

    # 2. Filter: Retain only packages enabled for installation and meeting declarative host requirements
    pkg_metadata: Dict[str, PackageConfig] = dict(star_filter(
            lambda _pkg, meta: meta.package.enable_install and meta.requirements.check_requirements()[0],
            all_metadata.items(),
        ))
    if not pkg_metadata:
        logger.info("No active packages are enabled for installation/deployment. Skipping.")
        return StagePlan(pkg_metadata={}, state_registry=state_registry, packages_stage_order=[], options=opts)

    # 3. Assert: Verify transaction state and install directory cleanliness across targets
    hook_flags = opts.get_hook_flags(settings=workspace_config.settings)
    assert_packages_stage_ready(
        packages=pkg_metadata.keys(),
        install_base=install_base,
        state_registry=state_registry,
        force=opts.force,
    )

    # 4. Resolve topological order over universe, filtered to targeted packages
    action_order: List[str] = resolve_target_package_order(
        target_metadata=pkg_metadata,
        state_registry=state_registry,
        workspace_config=workspace_config,
        no_deps=(opts.force or opts.no_deps),
    )

    # 5. Compile declarative per-package stage plans (excluding render-only cache/intermediate artifacts)
    plan_for_pkg = partial(
        plan_package_stage,
        install_base=install_base,
        render_base=render_base,
        drift_root=workspace_config.drift_root,
    )
    package_plans: Dict[str, PackageStagePlan] = dict(
        zip(action_order, map(plan_for_pkg, action_order))
    )

    packages_stage_order, unchanged_packages = partition(
        lambda pkg: package_plans[pkg].has_changes,
        action_order,
    )

    # 6. Assert hook existence strictly for packages with substantive changes to stage
    if not hook_flags.no_hooks and packages_stage_order:
        changed_metadata: Dict[str, PackageConfig] = dict(
            zip(packages_stage_order, map(pkg_metadata.__getitem__, packages_stage_order))
        )
        assert_packages_hooks_exist(changed_metadata, will_install_payload=True)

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
        return StageResult(command="stage", status="SUCCESS", packages_changed=[], packages=[], dry_run=dry_run)

    package_order = plan.packages_stage_order
    target_packages: List[str] = list(plan.package_plans.keys()) or list(plan.pkg_metadata.keys())
    batch_summary = format_counted_items(target_packages, "package")

    if dry_run:
        logger.info(f"🔍 [DRY-RUN] Simulating staging for {batch_summary}")
    else:
        logger.info(f"🔍 Staging {batch_summary}")

    # Packages with physical changes in topological order
    packages_to_stage: List[PackageStagePlan] = list(map(plan.package_plans.__getitem__, package_order))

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
        packages_changed=list(map(attrgetter("package"), packages_to_stage)),
        packages=packages_to_stage,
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
        return StageResult(command="stage", status="SUCCESS", packages_changed=[], packages=[], dry_run=plan.options.dry_run)
    return execute_stage_packages(
        workspace_config,
        plan=plan,
    )


