"""Composite Deployment Pipeline Orchestrator (`drift deploy`).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Pre-flight Guards & Pipeline Dispatch:
        execute_deploy_pipeline(workspace_config, packages_to_deploy=(), options=None) [Layer 3]
            - Verifies render/ and install/ Git commit readiness (assert_repo_can_commit)
            - Discovers source targets (workspace_config.filter_source_packages_by_target)
              and enforces disabled-package guard when targets are explicit
              (assert_target_packages_enabled)
            - If targets are non-empty:
                * Pre-flight midway transaction check (assert_no_midway_deploy_state [Layer 1])
                * Purges redundant WAL backups (purge_redundant_wal_folders)
                * Runs interleaved 5-step deployment (execute_sequential_compile_and_apply [Layer 3])
            - Optional Garbage Collection (when options.gc):
                * execute_gc_step [Layer 2] -> run_primitive_9_purge_workspace_garbage
            - Otherwise inspects remaining disabled-but-installed packages
              (check_disabled_installed_packages [Layer 1]) and logs hint
              (deploy_models.format_disabled_installed_packages_hint)
            - Logs summary (format_deploy_summary [Layer 1])
            -> Returns DeployResult(status="SUCCESS", ...)

    2. Interleaved 5-Step Compile, Sentinel Audit, Pre-flight & Apply:
        execute_sequential_compile_and_apply(workspace_config, target_pkgs, options=None) [Layer 3]
            - Step 1 (Render): execute_render_step [Layer 2]
                * Compiles source templates (run_primitive_2_render_packages)
                * Filters out requirement-skipped packages (status == "SKIPPED");
                  exits early if no active targets remain
            - Step 2 (Render-Commit): execute_render_commit_step [Layer 2]
                * Commits sandbox output to render/ (run_primitive_3_commit_render_repo)
            - Drift Sentinel (after Render so convergent host edits auto-resolve against render/):
                check_and_prevent_system_drifts [Layer 2]
                * Midway state check (assert_no_midway_deploy_state [Layer 1])
                * Silent reverse-sync (run_primitive_1_reverse_sync)
                * Auto-resolves convergent drifts (resolve_and_commit_converged_drifts)
                * Inspects remaining divergent drift via get_git_status_porcelain:
                  raises DriftDetectedError when force=False, or commits a drift snapshot
                  via run_primitive_6_commit_install_repo when force=True
            - Step 3a (Stage Pre-flight, Read-Only): prepare_staging_step [Layer 2]
                * Runs prepare_stage_packages; exits early if no packages are install-enabled
            - Target Selection: resolve_packages_to_install [Layer 1]
                * Selects enabled targets matching reinstall=True, stage deltas, or non-'installed' state
            - Step 4a (Install Pre-flight, Read-Only against render/ sandbox):
                prepare_physical_install_step [Layer 2]
                * Runs prepare_install against workspace_config.with_install_sandbox(render_path)
                  with run_hooks_when_unchanged=True before any install/ mutation
                * Rebases InstallPlan back to canonical install/ (raw_plan.rebase_install_dir)
            - Step 3b (Physical Stage, State-Mutating): execute_staging_step [Layer 2]
                * Mirrors render/ -> install/ (execute_stage_packages)
                * On failure: prints print_emergency_recovery_card [Layer 1] and raises MidwayCrashError
            - Step 4b (Physical Install, State-Mutating): execute_physical_install_step [Layer 2]
                * Delivers install/ -> host (execute_install)
                * Error routing:
                    - Non-fatal HookExecutionError (not e.is_fatal): commits deployed state via
                      run_primitive_6_commit_install_repo and raises RuntimeError
                    - Auto-rolled-back exception (e.auto_rolled_back): logs completion and raises RuntimeError
                    - All other failures: prints print_emergency_recovery_card [Layer 1]
                      and raises MidwayCrashError
            - Step 5 (Install-Commit): execute_install_commit_step [Layer 2]
                * Commits deployed state to install/ (run_primitive_6_commit_install_repo)
            -> Returns (installed_packages, completed_steps)

    3. Public Primitive Entry Point & Structured Failure Classification:
        run_primitive_deploy_pipeline(workspace_config, packages_to_deploy=(), options=None) [Layer 4]
            - Executes execute_deploy_pipeline [Layer 3]
            - Catches exceptions, unwraps underlying DriftError cause (preserving MidwayCrashError),
              and maps DriftDetectedError, MidwayCrashError/MidwayTransactionError (requires_rollback=True),
              PackageDisabledError, MissingDependencyError, SafeguardError, and generic errors
              into DeployFailure with NextActionType, recommended_command, and exit_code
            -> Returns DeployResult(status="SUCCESS" | "ABORTED_DRIFT" | "FAILED", ...)

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Safety Guards, Diagnostics & Formatting Helpers
        assert_no_midway_deploy_state
        print_emergency_recovery_card
        resolve_packages_to_install
        check_disabled_installed_packages
        format_deploy_summary
    Layer 2: Sentinel Audit & Atomic Pipeline Step Executors
        check_and_prevent_system_drifts
        execute_render_step
        execute_render_commit_step
        prepare_staging_step
        execute_staging_step
        prepare_physical_install_step
        execute_physical_install_step
        execute_install_commit_step
        execute_gc_step
    Layer 3: Interleaved Compile-and-Apply & Pipeline Orchestration
        execute_sequential_compile_and_apply
        execute_deploy_pipeline
    Layer 4: Public Primitive Entry Point & Error Routing
        run_primitive_deploy_pipeline
===============================================================================
"""

import shlex
import sys
import logging
from typing import FrozenSet, List, Optional, Tuple, Sequence

from ..config.workspace_config import WorkspaceConfig
from ..utils.git_utils import get_git_status_porcelain, assert_repo_can_commit
from .reverse_sync import run_primitive_1_reverse_sync
from .adopt_repo import resolve_and_commit_converged_drifts
from .render_repo import (
    run_primitive_2_render_packages,
    run_primitive_3_commit_render_repo,
    RenderOptions,
)
from .stage_repo import (
    prepare_stage_packages,
    execute_stage_packages,
    StageOptions,
    StageResult,
    StagePlan,
)
from .install_repo import (
    prepare_install,
    execute_install,
    InstallPlan,
    run_primitive_6_commit_install_repo,
    InstallOptions,
)
from .workspace_gc import run_primitive_9_purge_workspace_garbage, purge_redundant_wal_folders
from .package_assertions import assert_target_packages_enabled, check_dirty_staged_pkgs
from ..hooks.lifecycle_hooks import HookExecFlags
from ..core.exceptions import (
    DriftDetectedError,
    DriftError,
    HookExecutionError,
    MidwayCrashError,
    MidwayTransactionError,
    MissingDependencyError,
    PackageDisabledError,
    SafeguardError,
    is_logged,
    mark_logged,
)
from ..core.constants import STATE_REGISTRY_FILE_NAME, ExitCode
from ..core.state_registry import load_state_registry
from ..utils.func_utils import branch, choose, when_none, when_not_none
from ..models import (
    NextActionType,
    DeployOptions,
    CompletedStep,
    DeployFailure,
    DeployResult,
    PackageInstallResult,
    GcOptions,
    GcResult,
)
from ..models.deploy_models import format_disabled_installed_packages_hint

logger = logging.getLogger(__name__)


def assert_no_midway_deploy_state(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str],
    force: bool = False,
) -> None:
    """Verifies that no targeted package is in a midway transaction state from a previous interrupted operation."""
    state_file = workspace_config.install_path / STATE_REGISTRY_FILE_NAME
    if not state_file.exists() or force:
        return

    state_registry = load_state_registry(state_file)
    midway_pkgs = state_registry.get_midway_packages(list(target_pkgs))
    if not midway_pkgs:
        return

    pkg_names = [p[0] for p in midway_pkgs]
    pkg_cmd_str = shlex.join(pkg_names)
    details = ", ".join(f"'{p}' ({st})" for p, st in midway_pkgs)
    err_msg = (
        f"❌ [DEPLOY ABORTED] Package(s) in midway transaction state: {details}!\n"
        "A previous operation failed midway, leaving uncommitted state in the install repository.\n\n"
        f"👉 Run 'drift rollback {pkg_cmd_str}' to safely restore your system to the last known good configuration.\n"
        f"👉 Run 'drift deploy {pkg_cmd_str} --force' to bypass this safeguard and proceed anyway."
    )
    raise MidwayTransactionError(err_msg, packages=pkg_names)


def check_and_prevent_system_drifts(
    workspace_config: WorkspaceConfig,
    target_pkgs: List[str],
    force: bool = False
) -> Tuple[List[str], List[str]]:
    """Stage 1: Safety Guard (Sentinel)
    Runs pre-flight state checks, silent reverse-sync, and convergent drift auto-resolution
    to verify if any targeted package has unresolved host drift.
    If a midway state or divergent drift is detected and force is False, aborts execution instantly with instructions.
    If divergent drift is detected and force is True, captures and commits a drift snapshot into install/ repo
    to ensure live system modifications are preserved in history and overwritten backups are accurate.
    Returns (drifted_packages, drifted_files).
    """
    # 0. Check if any targeted package is in a midway transaction state from a previous crash/failure
    assert_no_midway_deploy_state(workspace_config, target_pkgs, force=force)

    state_file = workspace_config.install_path / STATE_REGISTRY_FILE_NAME
    state_registry = load_state_registry(state_file) if state_file.exists() else None

    # Guard previously-installed packages that currently hold uncommitted staged changes in install/:
    # reverse-sync skips them so staged updates are not clobbered, and without --force we must not
    # overwrite host files before the user either applies, rolls back, or forces deployment.
    if not force and state_registry is not None:
        dirty_staged_pkgs: Tuple[str, ...] = check_dirty_staged_pkgs(workspace_config, target_pkgs, state_registry)
        if dirty_staged_pkgs:
            pkg_cmd_str = shlex.join(dirty_staged_pkgs)
            details = ", ".join(f"'{p}'" for p in dirty_staged_pkgs)
            err_msg = (
                f"❌ [DEPLOY ABORTED] Previously installed package(s) {details} have uncommitted staged changes in install/!\n"
                "Because install/ currently holds staged updates rather than the deployed baseline, live host drift cannot be audited safely.\n\n"
                f"👉 Run 'drift apply {pkg_cmd_str} && drift install-commit' to finish applying the staged changes.\n"
                f"👉 Run 'drift rollback {pkg_cmd_str}' to discard uncommitted staged changes and restore the last committed baseline.\n"
                f"👉 Run 'drift deploy {pkg_cmd_str} --force' to bypass this safeguard and redeploy from src/."
            )
            raise MidwayTransactionError(err_msg, packages=list(dirty_staged_pkgs))

    logger.info("🔍 [STAGE 1] Triggering silent reverse synchronization audit...")

    sync_res = run_primitive_1_reverse_sync(
        workspace_config, package_names=target_pkgs, missing_ok=True
    )
    
    if any(p.status == "FAILED" for p in (sync_res.packages or ())):
        failed_pkgs = [p.package for p in (sync_res.packages or ()) if p.status == "FAILED"]
        raise DriftDetectedError(
            f"❌ [DEPLOY ABORTED] Reverse sync failed for packages: {', '.join(failed_pkgs)}.\n"
            f"Please check the log for underlying reverse-sync errors (e.g., corrupt configuration files) before retrying.",
            packages=failed_pkgs
        )

    syncable_pkgs: List[str] = [
        p.package for p in (sync_res.packages or ()) if p.status != "SKIPPED"
    ]

    if syncable_pkgs:
        resolve_and_commit_converged_drifts(
            workspace_config,
            package_names=syncable_pkgs,
            dry_run=False,
        )

    drifted_packages = []
    drifted_files = []
    for pkg in syncable_pkgs:
        pkg_rel_path = f"{pkg}/"
        git_status = get_git_status_porcelain(workspace_config.install_path, pkg_rel_path)
        if git_status:
            drifted_packages.append(pkg)
            logger.warning(f"🛡️  System drift detected for package '{pkg}'!")
            for line in git_status:
                logger.debug(f"   Drift: {line}")
                drifted_files.append(line)

    if drifted_packages:
        if not force:
            pkg_cmd_str = shlex.join(drifted_packages)
            err_msg = (
                f"❌ [DEPLOY ABORTED] System drift detected in packages: {', '.join(drifted_packages)}!\n"
                "Host configurations have drifted from the state database.\n\n"
                f"👉 Run 'drift diff -s {pkg_cmd_str}' to view the active system modifications.\n"
                f"👉 Run 'drift adopt {pkg_cmd_str}' to incorporate these modifications into your template.\n"
                f"👉 Run 'drift deploy {pkg_cmd_str} --force' to discard system drifts and overwrite."
            )
            raise DriftDetectedError(err_msg, packages=drifted_packages)

        logger.info(f"💾 Capturing host drift snapshot in install/ repository for: {', '.join(drifted_packages)}")
        run_primitive_6_commit_install_repo(
            workspace_config,
            commit_message=f"Drift Snapshot: Capture host modifications for {', '.join(drifted_packages)} before forced deployment",
            target_pkgs=drifted_packages
        )

    return drifted_packages, drifted_files


def print_emergency_recovery_card(failed_step: str, error_msg: str, package_names: List[str]) -> None:
    """Prints a highly visible emergency recovery instruction block to stderr."""
    pkgs_str = shlex.join(package_names) if package_names else "<packages>"
    card = f"""
\033[1;31m💥 [CRITICAL FAILURE] deployment failed during {failed_step}!\033[0m
   \033[1;31mError:\033[0m {error_msg}

================================================================================
                           \033[1;33mEMERGENCY RECOVERY REQUIRED\033[0m                          
================================================================================
The deployment has failed midway, leaving your host system in an inconsistent 
and half-written state.

👉 Step 1 (Recover State): Run \033[1;32m'drift rollback {pkgs_str}'\033[0m to restore
   the state database, delete any half-written files, and execute a fallback
   deployment to your last successfully committed configurations.

👉 Step 2 (Fix & Retry): Inspect the error details above, resolve the underlying
   issue in your source template or hook, then run 'drift deploy'.

💡 \033[1;36mINFO:\033[0m Only run rollback when recovering from a failed deployment or
   explicitly restoring previous state. Rollback bypasses system drift checking
   and will discard uncommitted local system adjustments.
================================================================================
"""
    print(card, file=sys.stderr)


def execute_render_step(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str],
    hook_flags: HookExecFlags,
) -> Tuple[CompletedStep, FrozenSet[str]]:
    """Executes Step 1: Compiles declarative source templates into the render/ sandbox.

    Returns `(CompletedStep, skipped_pkgs)` where `skipped_pkgs` holds packages skipped due to unmet requirements.
    """
    failed_step = "Step 1 (Template Rendering)"
    try:
        logger.info("   [1/5] Compiling source templates to sandbox render/ ...")
        render_res = run_primitive_2_render_packages(
            workspace_config,
            target_pkgs=list(target_pkgs),
            options=RenderOptions.resolve(hook_flags),
        )
        if render_res.status == "FAILED":
            raise mark_logged(RuntimeError(render_res.error_message or f"{failed_step} failed."))
        skipped_pkgs: FrozenSet[str] = frozenset(
            map(
                lambda r_res: r_res.package,
                filter(lambda r_res: r_res.status == "SKIPPED", render_res.packages),
            )
        )
        return CompletedStep(1, "template_rendering"), skipped_pkgs
    except Exception as e:
        if is_logged(e):
            logger.error(f"❌ [CRITICAL] {failed_step} failed.")
        else:
            logger.error(f"❌ [CRITICAL] {failed_step} failed. Error: {e}")
            mark_logged(e)
        logger.info("👉 You can resolve the template issues and simply try 'drift deploy' again.")
        raise mark_logged(RuntimeError(f"{failed_step} failed.")) from e


def execute_render_commit_step(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str],
) -> CompletedStep:
    """Executes Step 2: Commits compiled sandbox changes to the render/ Git repository."""
    failed_step = "Step 2 (Sandbox History Committing)"
    pkgs_label = ", ".join(target_pkgs)
    try:
        logger.info("   [2/5] Committing sandbox changes in render/ repository ...")
        run_primitive_3_commit_render_repo(
            workspace_config,
            commit_message=f"Deploy Render: Automatically compile templates for {pkgs_label}",
            target_pkgs=list(target_pkgs),
        )
        return CompletedStep(2, "render_commit")
    except Exception as e:
        if is_logged(e):
            logger.error(f"❌ [CRITICAL] {failed_step} failed.")
        else:
            logger.error(f"❌ [CRITICAL] {failed_step} failed. Error: {e}")
            mark_logged(e)
        logger.info("👉 Please resolve any render sandbox repository Git issues and try 'drift deploy' again.")
        raise mark_logged(RuntimeError(f"{failed_step} failed.")) from e


def prepare_staging_step(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str],
    force: bool = False,
    no_deps: bool = False,
    flags: Optional[HookExecFlags] = None,
) -> Optional[StagePlan]:
    """Executes Step 3a: Read-only pre-flight validation and delta resolution for sandbox staging.

    Returns None if no active packages are enabled for staging/deployment.
    """
    failed_step = "Step 3 (Sandbox Staging Pre-flight)"
    try:
        stage_plan = prepare_stage_packages(
            workspace_config,
            target_pkgs=list(target_pkgs),
            options=StageOptions(force=force, no_deps=no_deps, flags=flags),
        )
    except Exception as e:
        if is_logged(e):
            logger.error(f"❌ [CRITICAL] {failed_step} failed.")
        else:
            logger.error(f"❌ [CRITICAL] {failed_step} failed. Error: {e}")
            mark_logged(e)
        causing_pkgs = getattr(e, "packages", None)
        if causing_pkgs:
            pkgs_str = ", ".join(f"'{p}'" for p in causing_pkgs)
            logger.info(f"👉 Problematic package(s): {pkgs_str}. Please resolve pre-flight issues and try 'drift deploy' again.")
        else:
            logger.info("👉 Please resolve any staging pre-flight issues and try 'drift deploy' again.")
        raise mark_logged(RuntimeError(f"{failed_step} failed.")) from e

    if not stage_plan.pkg_metadata:
        return None
    return stage_plan


def execute_staging_step(
    workspace_config: WorkspaceConfig,
    stage_plan: StagePlan,
    target_pkgs: Sequence[str],
) -> Tuple[StageResult, CompletedStep]:
    """Executes Step 3b: Physical staging from render/ to install/ (State-Mutating)."""
    failed_step = "Step 3 (Sandbox Staging)"
    try:
        logger.info("   [3/5] Staging rendered changes from render/ to install/ state database ...")
        stage_result = execute_stage_packages(
            workspace_config,
            plan=stage_plan,
        )
        return stage_result, CompletedStep(3, "sandbox_staging")
    except Exception as e:
        print_emergency_recovery_card(failed_step, str(e), list(stage_plan.packages_stage_order))
        raise mark_logged(MidwayCrashError(f"Midway crash: {failed_step} failed.", packages=list(stage_plan.packages_stage_order))) from e


def resolve_packages_to_install(
    stage_plan: StagePlan,
    target_pkgs: Sequence[str],
    reinstall: bool = False,
) -> List[str]:
    """Resolves the ordered list of packages requiring physical deployment to the host.

    A package is selected for deployment if:
    1. Reinstallation is requested (reinstall=True), OR
    2. Staging plan detected physical differences (stage_plan.packages_stage_order), OR
    3. The package is marked as 'staged' (or not yet 'installed') in the state registry.

    Only packages enabled for installation (in stage_plan.pkg_metadata) are considered.
    """
    enabled_packages = set(stage_plan.pkg_metadata.keys())
    if reinstall:
        return [p for p in target_pkgs if p in enabled_packages]

    changed_pkgs = set(stage_plan.packages_stage_order)
    state_registry = stage_plan.state_registry
    staged_pkgs = {
        pkg for pkg in enabled_packages
        if state_registry.get_package_state(pkg) != "installed"
    }

    return [
        p for p in target_pkgs
        if p in enabled_packages and (p in changed_pkgs or p in staged_pkgs)
    ]


def prepare_physical_install_step(
    workspace_config: WorkspaceConfig,
    stage_plan: StagePlan,
    pkgs_to_install: Sequence[str],
    install_options: InstallOptions,
) -> InstallPlan:
    """Executes Step 4a: Pre-flight validation and conflict audit for physical deployment (Read-Only).

    Runs against a patched WorkspaceConfig pointing install_directory to render_path
    (since stage_repo mirrors render/ -> install/ 1:1) before any mutation of install/
    or state.toml occurs, then rebases the resulting InstallPlan to canonical install/.
    """
    failed_step = "Step 4 (Deployment Pre-flight)"
    patched_ws = workspace_config.with_install_sandbox(workspace_config.render_path)
    try:
        raw_plan = prepare_install(
            patched_ws,
            target_pkgs=list(pkgs_to_install),
            options=install_options,
        )
        return raw_plan.rebase_install_dir(
            workspace_config.install_path,
            state_registry=stage_plan.state_registry,
        )
    except Exception as e:
        if is_logged(e):
            logger.error(f"❌ [CRITICAL] {failed_step} failed.")
        else:
            logger.error(f"❌ [CRITICAL] {failed_step} failed. Error: {e}")
            mark_logged(e)
        causing_pkgs = getattr(e, "packages", None)
        if causing_pkgs:
            pkgs_str = ", ".join(f"'{p}'" for p in causing_pkgs)
            logger.info(f"👉 Problematic package(s): {pkgs_str}. Please resolve deployment pre-flight issues and try 'drift deploy' again.")
        else:
            logger.info("👉 Please resolve any deployment pre-flight issues and try 'drift deploy' again.")
        raise mark_logged(RuntimeError(f"{failed_step} failed.")) from e


def execute_physical_install_step(
    workspace_config: WorkspaceConfig,
    install_plan: InstallPlan,
    pkgs_to_install: Sequence[str],
    target_pkgs: Sequence[str],
) -> Tuple[List[PackageInstallResult], CompletedStep]:
    """Executes Step 4b: Physical deployment of files to host paths (State-Mutating)."""
    failed_step = "Step 4 (Physical Deploy/Install)"
    pkgs_install_label = ", ".join(pkgs_to_install)
    try:
        logger.info(f"   [4/5] Deploying and copying/linking configurations to active host paths for: {pkgs_install_label} ...")
        install_res = execute_install(
            workspace_config,
            plan=install_plan,
        )
        return install_res.packages, CompletedStep(4, "physical_install")
    except Exception as e:
        if isinstance(e, HookExecutionError) and not e.is_fatal:
            # No rollback needed: commit ONLY packages that actually completed delivery in this run.
            # Packages after `e.package` were never attempted; `e.package` itself is committable
            # only if its post-delivery state reached 'installed' (i.e. post-hook failure, not a
            # pre-hook failure whose state was restored to 'staged'/None/midway).
            install_order: Tuple[str, ...] = tuple(install_plan.packages_install_order)
            attempted_pkgs: Tuple[str, ...] = branch(
                e.package in install_order,
                lambda: install_order[: install_order.index(e.package) + 1],
                lambda: (),
            )
            committable_pkgs: List[str] = list(
                filter(lambda p: install_plan.state_registry.get_package_state(p) == "installed", attempted_pkgs)
            )
            try:
                if committable_pkgs:
                    run_primitive_6_commit_install_repo(
                        workspace_config,
                        commit_message=f"Deploy Install: Automatically commit deployed changes for {', '.join(committable_pkgs)}",
                        target_pkgs=committable_pkgs,
                    )
            except Exception as commit_err:
                logger.error(f"Failed to commit install/ repository changes following non-rollback hook failure: {commit_err}")
            logger.error(f"❌ [DEPLOY ABORTED] {failed_step} stopped due to hook failure in '{e.package}'.")
            raise mark_logged(RuntimeError(f"{failed_step} stopped due to hook failure in '{e.package}': {e.message}")) from e

        if getattr(e, "auto_rolled_back", False):
            pkg_suffix = f" in '{e.package}'" if isinstance(e, HookExecutionError) else ""
            detail = e.message if isinstance(e, HookExecutionError) else str(e)
            logger.error(
                f"❌ [DEPLOY ABORTED] {failed_step} failed{pkg_suffix}. "
                "Batch packages were automatically rolled back to their last committed clean state."
            )
            raise mark_logged(
                RuntimeError(f"Auto-rollback completed after {failed_step} failed{pkg_suffix}: {detail}")
            ) from e

        print_emergency_recovery_card(failed_step, str(e), list(pkgs_to_install))
        raise mark_logged(MidwayCrashError(f"Midway crash: {failed_step} failed.", packages=list(pkgs_to_install))) from e


def execute_install_commit_step(
    workspace_config: WorkspaceConfig,
    pkgs_to_install: Sequence[str],
) -> CompletedStep:
    """Executes Step 5: Commits deployed configurations into the install/ state database."""
    failed_step = "Step 5 (State Database Committing)"
    pkgs_install_label = ", ".join(pkgs_to_install)
    try:
        logger.info("   [5/5] Committing deployment changes in install/ repository ...")
        run_primitive_6_commit_install_repo(
            workspace_config,
            commit_message=f"Deploy Install: Automatically commit deployed changes for {pkgs_install_label}",
            target_pkgs=list(pkgs_to_install),
        )
        return CompletedStep(5, "install_commit")
    except Exception as e:
        if is_logged(e):
            logger.error(f"❌ [CRITICAL] {failed_step} failed.")
        else:
            logger.error(f"❌ [CRITICAL] {failed_step} failed. Error: {e}")
            mark_logged(e)
        msg = (
            f"The deployment succeeded on your host, but committing to the state database failed.\n"
            f"👉 Please resolve the Git state manually by running:\n"
            f"    drift install-commit -m \"Deploy Install: Automatically commit deployed changes for {pkgs_install_label}\""
        )
        print(msg, file=sys.stderr)
        raise mark_logged(RuntimeError(f"{failed_step} failed.")) from e


def execute_sequential_compile_and_apply(
    workspace_config: WorkspaceConfig,
    target_pkgs: List[str],
    options: Optional[DeployOptions] = None,
) -> Tuple[List[PackageInstallResult], List[CompletedStep]]:
    """Sequential Compile, Sentinel Audit, Pre-flight Planning, and Physical Apply pipeline."""
    logger.info("🚀 Starting sequential compilation and apply pipeline...")
    opts = options or DeployOptions()
    completed_steps: List[CompletedStep] = []
    hook_flags = opts.get_hook_flags(settings=workspace_config.settings)

    # 1. Render raw templates to sandbox
    render_step, skipped_pkgs = execute_render_step(workspace_config, target_pkgs, hook_flags)
    completed_steps.append(render_step)

    active_target_pkgs: List[str] = list(filter(lambda p: p not in skipped_pkgs, target_pkgs))
    if not active_target_pkgs:
        logger.info("✨ All targeted packages were skipped due to unmet host requirements. Skipping physical deployment.")
        return [], completed_steps

    # 2. Commit sandbox changes
    completed_steps.append(
        execute_render_commit_step(workspace_config, active_target_pkgs)
    )

    # Sentinel Drift Auditing (after render so convergent host changes can be auto-resolved against render/)
    check_and_prevent_system_drifts(workspace_config, active_target_pkgs, force=opts.force)

    # 3a. Sandbox staging pre-flight validation and delta resolution (Read-Only)
    stage_plan = prepare_staging_step(
        workspace_config,
        active_target_pkgs,
        force=opts.force,
        no_deps=opts.no_deps,
        flags=hook_flags,
    )
    if stage_plan is None:
        logger.info("✨ No active packages are enabled for staging/deployment. Skipping physical deployment.")
        return [], completed_steps

    # Resolve packages requiring physical deployment (staging modifications or 'staged' registry status)
    pkgs_to_install = resolve_packages_to_install(
        stage_plan=stage_plan,
        target_pkgs=active_target_pkgs,
        reinstall=opts.reinstall,
    )

    # NOTE [Stage Delta Filter & Unchanged Host Hook Bridge]:
    # Stage 3 (stage_repo) tracks modifications across ALL files in render/<pkg>/ vs install/<pkg>/,
    # including non-deployable control plane files (.drift/hooks/*, .drift/drift_package.toml).
    # Consequently, changed_pkgs accurately reflects whether anything in the package was updated.
    # However, Primitive 5's internal change-detection (plan_package_install) only inspects physical
    # deployable files against host state. If a staging change only affected non-deployable files (e.g.
    # an updated lifecycle hook script or altered hook flags), Primitive 5 would see 0 host mutations
    # and skip the package unless run_hooks_when_unchanged=True (or reinstall=True).
    # Therefore, we pass reinstall=opts.reinstall and run_hooks_when_unchanged=True so file delivery remains
    # strictly incremental (unless --reinstall was explicitly requested), while ensuring that all packages
    # selected for deployment execute their lifecycle hooks and update state.toml.
    install_plan: Optional[InstallPlan] = None
    if pkgs_to_install:
        install_options = InstallOptions(
            resolve_symlinks=True,
            force=opts.force,
            reinstall=opts.reinstall,
            run_hooks_when_unchanged=True,
            flags=hook_flags,
            no_deps=opts.no_deps,
            rollback=opts.rollback,
        )
        # 4a. Deployment pre-flight validation against render/ before mutating install/ or state.toml
        install_plan = prepare_physical_install_step(
            workspace_config,
            stage_plan=stage_plan,
            pkgs_to_install=pkgs_to_install,
            install_options=install_options,
        )

    # 3b. Physical sandbox staging from render/ to install/ (State-Mutating)
    _, stage_step = execute_staging_step(
        workspace_config,
        stage_plan=stage_plan,
        target_pkgs=active_target_pkgs,
    )
    completed_steps.append(stage_step)

    if not pkgs_to_install or install_plan is None:
        logger.info("✨ No package changes detected during staging. Skipping physical deployment.")
        return [], completed_steps

    # 4b. Physical Deployment of configurations to host system target paths (State-Mutating)
    installed_packages, install_step = execute_physical_install_step(
        workspace_config,
        install_plan=install_plan,
        pkgs_to_install=pkgs_to_install,
        target_pkgs=active_target_pkgs,
    )
    completed_steps.append(install_step)

    # 5. Commit state database configurations
    completed_steps.append(
        execute_install_commit_step(workspace_config, pkgs_to_install)
    )

    return installed_packages, completed_steps


def check_disabled_installed_packages(
    workspace_config: WorkspaceConfig,
) -> List[str]:
    """Read-only inspection returning packages marked 'installed' in state.toml that are disabled in workspace config."""
    state_file = workspace_config.install_path / STATE_REGISTRY_FILE_NAME
    if not state_file.is_file():
        return []
    state_registry = load_state_registry(state_file)
    installed_pkgs = [pkg for pkg, _ in state_registry.filter_by_states(["installed"])]
    return list(
        filter(
            lambda pkg: not workspace_config.is_package_enabled(pkg),
            installed_pkgs,
        )
    )


def format_deploy_summary(
    deployed_packages: Sequence[PackageInstallResult],
    gc_result: Optional[GcResult] = None,
) -> str:
    """Formats the final deployment summary line showing installed and (when --gc ran) uninstalled packages."""
    installed_pkgs = list(map(lambda p: p.package, deployed_packages))
    uninstalled_pkgs = when_none(
        when_not_none(gc_result, lambda res: list(res.uninstalled_orphans)),
        lambda: [],
    )
    parts = list(
        filter(
            bool,
            (
                choose(bool(installed_pkgs), f"installed: {', '.join(installed_pkgs)}", ""),
                choose(bool(uninstalled_pkgs), f"uninstalled (gc): {', '.join(uninstalled_pkgs)}", ""),
            ),
        )
    )
    return choose(
        bool(parts),
        f"✨ Deployment completed ({'; '.join(parts)}).",
        "✨ Deployment completed: all packages are already up-to-date (no changes detected).",
    )


def execute_gc_step(
    workspace_config: WorkspaceConfig,
    options: DeployOptions,
    deployed_packages: Sequence[PackageInstallResult],
    completed_steps: Sequence[CompletedStep],
) -> GcResult:
    """Executes optional Stage 3 garbage collection, preserving Stage 2 outcomes if GC aborts."""
    logger.info("🧹 Performing deployment garbage collection...")
    gc_options = GcOptions(
        dry_run=False,
        force=options.force,
        no_deps=options.no_deps,
        flags=options.get_hook_flags(settings=workspace_config.settings),
    )
    try:
        return run_primitive_9_purge_workspace_garbage(
            workspace_config,
            options=gc_options,
            command_name="deploy --gc",
        )
    except Exception as gc_err:
        if deployed_packages:
            logger.info(format_deploy_summary(deployed_packages))
            logger.error(
                "⚠️  Stage 2 package deployment succeeded and was committed, "
                "but Stage 3 (--gc) aborted."
            )
        setattr(gc_err, "_deploy_stage", "gc")
        setattr(gc_err, "_deployed_packages", list(deployed_packages))
        setattr(gc_err, "_completed_steps", list(completed_steps))
        raise


def execute_deploy_pipeline(
    workspace_config: WorkspaceConfig,
    packages_to_deploy: Sequence[str] = (),
    options: Optional[DeployOptions] = None,
) -> DeployResult:
    """Main deployment pipeline controller running pre-flight guards, compile, sentinel audit, and apply.

    Args:
        workspace_config: The workspace configuration instance.
        packages_to_deploy: Specific package name(s) to deploy, or empty/omitted for all active packages.
        options: Optional DeployOptions controlling force, adhoc, gc, reinstall, no_deps, rollback, and hook flags.

    Returns:
        DeployResult containing detailed status and deployed packages.
    """
    opts = when_none(options, lambda: DeployOptions())

    # 0. Pre-flight checks: Verify render/ and install/ repositories can commit successfully
    logger.info("🔍 Running pre-flight Git configuration checks...")
    assert_repo_can_commit(workspace_config.render_path)
    assert_repo_can_commit(workspace_config.install_path)

    # Discover target packages from source directory and enforce disabled-package safeguard
    target_pkgs = workspace_config.filter_source_packages_by_target(
        target_packages=branch(bool(packages_to_deploy), lambda: list(packages_to_deploy), lambda: None)
    )
    if packages_to_deploy:
        assert_target_packages_enabled(
            workspace_config=workspace_config,
            target_packages=target_pkgs,
            adhoc=opts.adhoc,
            force=opts.force,
            command_name="deploy",
        )

    if target_pkgs:
        # Pre-flight midway transaction state check before rendering templates
        assert_no_midway_deploy_state(workspace_config, target_pkgs, force=opts.force)
        purge_redundant_wal_folders(workspace_config, target_pkgs=target_pkgs, log_level=logging.DEBUG)

        # Deploy Pipeline Execution (Render -> Render-Commit -> Sentinel Audit -> Stage & Install Plan -> Stage & Install Execute)
        deployed_packages, completed_steps = execute_sequential_compile_and_apply(
            workspace_config,
            target_pkgs,
            options=opts,
        )
    else:
        logger.info("No active packages selected or enabled for deployment. Skipping.")
        deployed_packages, completed_steps = [], []

    # Optional Stage 3 Garbage Collection (only when --gc is explicitly requested)
    gc_res: Optional[GcResult] = branch(
        opts.gc,
        lambda: execute_gc_step(workspace_config, opts, deployed_packages, completed_steps),
        lambda: None,
    )

    disabled_installed = branch(
        opts.gc,
        lambda: [],
        lambda: list(filter(lambda p: p not in target_pkgs, check_disabled_installed_packages(workspace_config))),
    )

    if target_pkgs or opts.gc:
        logger.info(format_deploy_summary(deployed_packages, gc_res))

    hint_msg = format_disabled_installed_packages_hint(disabled_installed)
    if hint_msg is not None:
        logger.info(hint_msg)

    return DeployResult(
        command="deploy",
        status="SUCCESS",
        is_global_deploy=(not packages_to_deploy),
        target_packages=target_pkgs,
        deployed_packages=deployed_packages,
        disabled_installed_packages=disabled_installed,
        gc=gc_res,
        completed_steps=completed_steps,
    )


def run_primitive_deploy_pipeline(
    workspace_config: WorkspaceConfig,
    packages_to_deploy: Sequence[str] = (),
    options: Optional[DeployOptions] = None,
) -> DeployResult:
    """Executes the deployment pipeline, catching exceptions and returning a structured DeployResult.

    Args:
        workspace_config: The workspace configuration instance.
        packages_to_deploy: Specific package name(s) to deploy, or empty sequence for all active packages.
        options: Optional DeployOptions controlling force, adhoc, gc, reinstall, no_deps, rollback, and hook flags.

    Returns:
        DeployResult containing detailed status, deployed packages, or failure details.
    """
    try:
        return execute_deploy_pipeline(
            workspace_config=workspace_config,
            packages_to_deploy=packages_to_deploy,
            options=options,
        )
    except Exception as e:
        err_str = str(e)
        is_midway_crash = isinstance(e, MidwayCrashError)
        cause = e.__cause__ if (isinstance(e.__cause__, DriftError) and not is_midway_crash) else e
        is_drift = isinstance(cause, DriftDetectedError)
        is_midway = isinstance(cause, MidwayTransactionError)
        is_disabled_pkg = isinstance(cause, PackageDisabledError)
        is_missing_dep = isinstance(cause, MissingDependencyError)
        is_safeguard = isinstance(cause, SafeguardError)
        is_gc_stage = getattr(e, "_deploy_stage", None) == "gc"
        prior_deployed: List[PackageInstallResult] = list(getattr(e, "_deployed_packages", ()))
        prior_steps: List[CompletedStep] = list(getattr(e, "_completed_steps", ()))
        requires_rollback = is_midway_crash or is_midway
        affected_pkgs_arg = shlex.join(list(getattr(cause, "packages", None) or packages_to_deploy or ()))

        def _with_pkgs(prefix: str) -> str:
            return f"{prefix} {affected_pkgs_arg}".strip()

        next_action, rec_cmd, alt_cmd = branch(
            is_drift,
            lambda: (
                NextActionType.ADOPT_OR_FORCE,
                choose(is_gc_stage, "drift gc --keep-modified", "drift adopt"),
                choose(is_gc_stage, "drift gc --remove-modified", None),
            ),
            requires_rollback,
            lambda: (NextActionType.ROLLBACK, _with_pkgs("drift rollback"), None),
            is_disabled_pkg,
            lambda: (NextActionType.FIX_TEMPLATE, _with_pkgs("drift deploy --adhoc"), None),
            is_missing_dep,
            lambda: (
                NextActionType.FIX_TEMPLATE,
                branch(is_gc_stage, lambda: "drift gc --no-deps", lambda: _with_pkgs("drift deploy --no-deps")),
                None,
            ),
            is_safeguard,
            lambda: (
                NextActionType.FIX_TEMPLATE,
                branch(is_gc_stage, lambda: "drift gc --force", lambda: _with_pkgs("drift deploy --force")),
                None,
            ),
            lambda: (
                NextActionType.FIX_TEMPLATE,
                choose(is_gc_stage, "drift gc", "drift deploy"),
                None,
            ),
        )

        step_index = choose(is_gc_stage, 6, (is_drift or is_midway or is_disabled_pkg), 0, 1)
        step_name = choose(
            is_gc_stage,
            "gc",
            (is_drift or is_midway),
            "sentinel_drift_check",
            is_disabled_pkg,
            "disabled_package_check",
            "pipeline_execution",
        )
        fail_pkg: Optional[str] = branch(
            bool(packages_to_deploy) and len(packages_to_deploy) == 1 and not is_gc_stage,
            lambda: packages_to_deploy[0],
            lambda: None,
        )
        fail = DeployFailure(
            step_index=step_index,
            step_name=step_name,
            package=fail_pkg,
            error_message=err_str,
            error_type=type(cause).__name__,
            requires_rollback=requires_rollback,
            next_action_type=next_action,
            recommended_command=rec_cmd,
            alternative_command=alt_cmd,
            exit_code=getattr(cause, "exit_code", ExitCode.GENERAL_ERROR),
        )
        return DeployResult(
            command="deploy",
            status=choose(is_drift, "ABORTED_DRIFT", "FAILED"),
            is_global_deploy=(not packages_to_deploy),
            target_packages=list(packages_to_deploy or ()),
            deployed_packages=prior_deployed,
            completed_steps=prior_steps,
            failure=fail,
        )

