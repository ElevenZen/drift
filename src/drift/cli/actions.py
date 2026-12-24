"""Core action implementations for drift CLI backend triggers using pathlib.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

This module is the shared action layer invoked from both CLI backends
(`src/drift/cli/typer_backend.py` and `src/drift/cli/argparse_backend.py`) via
the unified handler table (`src/drift/cli/cli_handlers.py` `CLI_HANDLERS`).

Pipeline Architecture:
    typer_backend.py / argparse_backend.py
      -> cli_handlers.py (CLI_HANDLERS)
      -> actions.py (execute_*)
           1. Prepares CLI environment via prepare_cli_environment(drift_root)
              (check_sudo_and_root + init_system_facts; skipped by static/stub commands).
           2. Optionally validates workspace health via assert_workspace_healthy().
           3. Loads WorkspaceConfig via load_workspace_config_default()
              (execute_packages_enable calls WorkspaceConfig.from_workspace_dir(..., quiet=True)
              to suppress noisy "no packages enabled" warnings while enabling packages).
           4. Delegates to the corresponding primitive entry point (P1-P17).
           5. Formats JSON, text, or unified-diff output (print_unified_diff) and
              translates failure/drift statuses into exit codes (build_deploy_failure_error).

Layers (ordered bottom-up by dependency):
    Layer 1: Environment Guards, Diff Formatting & Failure Builders
        - is_directory_owned_by_root(path) -> bool:
          True if path (or nearest existing ancestor) is owned by UID 0
        - check_sudo_and_root(drift_root) -> None:
          Blocks sudo/root misuse on user-owned workspaces (uses is_directory_owned_by_root)
        - prepare_cli_environment(drift_root) -> None:
          Runs check_sudo_and_root(drift_root) and init_system_facts()
        - load_workspace_config_default(drift_root) -> WorkspaceConfig:
          Loads WorkspaceConfig.from_workspace_dir(drift_root)
        - assert_workspace_healthy(drift_root, command_name) -> None:
          Raises ConfigError on uninitialized (NOT_FOUND) or BROKEN workspaces
        - _style_unified_diff_line(line, escape) -> str:
          Applies Rich prefix styles (`+++`/`---`, `+`, `-`, `@@`) to a diff line
        - print_unified_diff(diff, use_rich) -> None:
          Prints Rich-colored unified diffs with plain-text fallback
        - build_deploy_failure_error(res) -> DriftError:
          Converts a failed DeployResult into a DriftError preserving failure.exit_code

    Layer 2: Action Executors (25 execute_* functions)
        Requires a healthy workspace (calls prepare_cli_environment + assert_workspace_healthy):
            - execute_render          -> P2  run_primitive_2_render_packages
            - execute_render_commit   -> P3  run_primitive_3_commit_render_repo
            - execute_stage           -> P4  run_primitive_4_stage_render_to_install
            - execute_apply           -> P5  run_primitive_5_install
            - execute_install_commit  -> P6  run_primitive_6_commit_install_repo
            - execute_uninstall       -> P7  run_primitive_7_uninstall_packages
            - execute_rollback        -> P8  run_primitive_8_rollback_recovery
            - execute_gc              -> P9  run_primitive_9_purge_workspace_garbage
            - execute_new_package     -> P10 run_primitive_10_create_new_package
            - execute_add             -> P11 run_primitive_11_add_resources
            - execute_packages_enable ->     run_primitive_packages_enable
                                             (loads WorkspaceConfig.from_workspace_dir(..., quiet=True);
                                             renders --dry-run diffs via print_unified_diff)
            - execute_deploy          ->     run_primitive_deploy_pipeline
                                             (raises build_deploy_failure_error on non-JSON failure)
            - execute_plan            -> P17 preview_deploy
            - execute_adopt           ->     run_primitive_adopt_drifts
            - execute_diff            -> P15 run_primitive_15_workspace_diff
            - execute_status          -> P16 run_primitive_status
            - execute_reverse_sync    -> P1  run_primitive_1_reverse_sync
            - execute_hook            ->     run_primitive_trigger_hook (dispatches across source/render/install)

        Bypasses assert_workspace_healthy:
            - execute_init            ->     init_drift_workspace (creates workspace; calls prepare_cli_environment)
            - execute_repair          -> P14 run_primitive_14_repair_workspace (fixes broken workspace; calls prepare_cli_environment)
            - execute_clone           ->     run_primitive_clone (no local workspace yet; calls prepare_cli_environment)
            - execute_health          -> P12 run_primitive_health_checks (reports runtime & package health; calls prepare_cli_environment)
            - execute_help            ->     print_help_document (static docs, no workspace)
            - execute_complete        ->     render_completion_script / install_completion_scripts (no workspace)
            - execute_install_stub    ->     didactic 404 guidance stub (no workspace)
===============================================================================
"""

import sys
import os
import getpass
import logging
from pathlib import Path
from typing import Optional, Any, Sequence

from ..core.constants import ExitCode, InstallMethod, PackageTier, RollbackPolicy
from ..core.exceptions import DriftError, ConfigError
from ..utils.func_utils import branch
from ..utils.host_facts import init_system_facts
from ..config.workspace_config import WorkspaceConfig
from ..primitives.workspace_init import init_drift_workspace
from ..models import (
    WorkspaceDiffType,
    PackageEnableResult,
    RenderResult,
    ReverseSyncResult,
)

logger = logging.getLogger(__name__)


def is_directory_owned_by_root(path: Path) -> bool:
    """Returns True if path (or its nearest existing ancestor) is owned by root (UID 0)."""
    try:
        cur = path.resolve()
        while not cur.exists() and cur.parent != cur:
            cur = cur.parent
        if cur.exists():
            return cur.stat().st_uid == 0
    except (OSError, AttributeError):
        pass
    return False


def check_sudo_and_root(drift_root: Path) -> None:
    """Ensures that the user does not run Drift under sudo or root privileges on a user-owned workspace.

    Allowed scenarios:
    1. The user is actual root (logged in as root, os.getuid() == 0 without sudo).
    2. The drift workspace (drift_root) is owned by root (UID 0), meaning root file creation
       will not corrupt regular user workspace file ownership.
    """
    if sys.platform == "win32":
        # On Windows, elevated Administrator shell is allowed and sudo/root checks do not apply.
        return

    # 1. Check if running under sudo (SUDO_USER or SUDO_UID environment variables exist)
    is_sudo = "SUDO_USER" in os.environ or "SUDO_UID" in os.environ

    # 2. Check if running with root privilege (UID 0)
    has_root_privilege = False
    try:
        has_root_privilege = (os.getuid() == 0)
    except AttributeError:
        # Non-POSIX platforms
        pass

    if not is_sudo and not has_root_privilege:
        # Regular non-root user running without sudo
        return

    # Check Scenario 1: Actual root user without sudo
    if has_root_privilege and not is_sudo:
        try:
            current_user = getpass.getuser()
        except Exception:
            current_user = os.environ.get("USER", "root")
        if current_user == "root":
            return

    # Check Scenario 2: drift_root is owned by root (UID 0)
    if is_directory_owned_by_root(drift_root):
        return

    # Neither scenario is satisfied: running under sudo / root on a user-owned workspace.
    root_display = drift_root.as_posix()
    print(
        f"❌ [ERROR] Running Drift under 'sudo' on a user-owned workspace is prohibited.\n\n"
        f"Why this is prevented:\n"
        f"  1. Target Path Mismatch: Running under sudo changes $HOME and '~' to expand to '/root' instead of\n"
        f"     your user home directory, causing dotfiles to be deployed to the wrong target location.\n"
        f"  2. File Permission Pollution: Running under sudo creates internal repository and staging files\n"
        f"     (in render/, install/, backup/, and state.toml) with root ownership (root:root), breaking\n"
        f"     file permissions when you later run Drift as a regular user.\n\n"
        f"How to resolve:\n"
        f"  1. [Recommended] Run Drift as your normal user without 'sudo'. If a specific package requires root\n"
        f"     privileges to deploy files, set 'sudo = true' in that package's 'drift_package.toml'. Drift will\n"
        f"     elevate only the file deployment step via sudo while keeping workspace databases user-owned.\n"
        f"  2. If managing system-wide dotfiles for the root user, move the Drift workspace into root's home\n"
        f"     directory (e.g. /root/drift) and run Drift as the actual 'root' user.\n"
        f"  3. If you explicitly want to run this workspace under sudo, change the workspace ownership to root:\n"
        f"     sudo chown -R root:root {root_display}",
        file=sys.stderr,
    )
    sys.exit(1)


def prepare_cli_environment(drift_root: Path) -> None:
    """Prepares CLI execution context: verifies sudo/root safety and initializes system facts."""
    check_sudo_and_root(drift_root)
    init_system_facts()


def load_workspace_config_default(drift_root: Path) -> WorkspaceConfig:
    return WorkspaceConfig.from_workspace_dir(drift_root)


def assert_workspace_healthy(
    drift_root: Path,
    command_name: str = "diff",
) -> None:
    """Ensures workspace structure is present and up to date before executing commands.

    Raises ConfigError with a user-friendly hint if:
    - The workspace is uninitialized (no drift artifacts detected at drift_root).
    - The workspace is BROKEN (outdated or missing components).
    """
    from ..primitives.workspace_check import check_existing_workspace_status, ComponentStatus

    report = check_existing_workspace_status(drift_root, quiet=True)
    if report.is_uninitialized():
        raise ConfigError(
            f"No Drift workspace found at '{drift_root.as_posix()}'.\n\n"
            f"To create a new workspace here, run:  drift init\n"
            f"To clone an existing workspace, run:  drift clone <url>"
        )
    if report.is_broken():
        broken_checks = [c for c in report.checks if c.status != ComponentStatus.GOOD]
        details = "\n".join(f"  - {c.name}: {c.details}" for c in broken_checks)
        raise ConfigError(
            f"Cannot run 'drift {command_name}' because the workspace structure is outdated or broken:\n"
            f"{details}\n\n"
            f"Please run 'drift repair' to resolve workspace issues and migrate legacy metadata."
        )


def execute_init(drift_root: Path, force: bool = False, json_mode: bool = False) -> WorkspaceConfig:
    """Core function to initialize a drift workspace, shared by both CLI backends."""
    from ..models import InitResult

    prepare_cli_environment(drift_root)
    ws_cfg = init_drift_workspace(drift_root, force=force)
    if json_mode:
        print(InitResult(drift_root=ws_cfg.drift_root).to_json())
    return ws_cfg


def execute_render(
    drift_root: Path,
    package_names: Sequence[str] = (),
    json_mode: bool = False,
    no_hooks: bool = False,
    no_cache: bool = False,
    dry_run: bool = False,
    with_hooks: bool = False,
    verbose: bool = False,
) -> RenderResult:
    """Core function to execute template rendering (for specific packages, or all enabled packages when package_names is empty), shared by both CLI backends."""
    from ..primitives.render_repo import run_primitive_2_render_packages, RenderOptions
    from ..hooks.lifecycle_hooks import HookExecFlags

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="render")
    workspace_config = load_workspace_config_default(drift_root)
    effective_no_hooks = no_hooks if not dry_run else (not with_hooks)
    flags = HookExecFlags(no_hooks=effective_no_hooks, streaming=not json_mode)
    options = RenderOptions(no_cache=no_cache, dry_run=dry_run, flags=flags)
    res = run_primitive_2_render_packages(
        workspace_config, target_pkgs=package_names, options=options
    )
    if json_mode:
        print(res.to_json())
    elif dry_run:
        text = res.format_text(verbose=verbose)
        if text:
            print(text)
    if res.status != "SUCCESS":
        raise RuntimeError(res.error_message or "Template rendering failed.")
    return res


def execute_stage(
    drift_root: Path,
    package_names: Sequence[str] = (),
    force: bool = False,
    json_mode: bool = False,
    no_deps: bool = False,
    dry_run: bool = False,
    no_hooks: bool = False,
    verbose: bool = False,
) -> None:
    """Core function to execute staging from render to install (for specific packages, or all active packages when package_names is empty), shared by both CLI backends."""
    from ..primitives.stage_repo import run_primitive_4_stage_render_to_install, StageOptions
    from ..hooks.lifecycle_hooks import HookExecFlags

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="stage")
    workspace_config = load_workspace_config_default(drift_root)
    flags = HookExecFlags(no_hooks=no_hooks, streaming=not json_mode)
    res = run_primitive_4_stage_render_to_install(
        workspace_config,
        target_pkgs=package_names,
        options=StageOptions(
            force=force,
            no_deps=no_deps,
            dry_run=dry_run,
            flags=flags,
        ),
    )
    if json_mode:
        print(res.to_json())
        return

    if dry_run:
        text = res.format_text(verbose=verbose)
        if text:
            print(text)
        return

    if not res:
        logger.info("No changes staged. All files are up-to-date.")
    else:
        for plan in res.packages:
            logger.info(f"✨ Package '{plan.package}' staged successfully.")


def execute_apply(
    drift_root: Path,
    package_names: Sequence[str] = (),
    force: bool = False,
    reinstall: bool = False,
    json_mode: bool = False,
    no_hooks: bool = False,
    no_deps: bool = False,
    dry_run: bool = False,
    verbose: bool = False,
    rollback: Optional[RollbackPolicy] = None,
) -> None:
    """Core function to execute state application (for specific packages, or all active staged packages when package_names is empty), shared by both CLI backends."""
    from ..primitives.install_repo import run_primitive_5_install, InstallOptions
    from ..hooks.lifecycle_hooks import HookExecFlags

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="apply")
    workspace_config = load_workspace_config_default(drift_root)
    flags = HookExecFlags(no_hooks=no_hooks, streaming=not json_mode)
    res = run_primitive_5_install(
        workspace_config=workspace_config,
        target_pkgs=package_names,
        options=InstallOptions(
            resolve_symlinks=True,
            force=force,
            reinstall=reinstall,
            flags=flags,
            no_deps=no_deps,
            dry_run=dry_run,
            rollback=rollback,
        ),
    )
    if json_mode:
        print(res.to_json())
    elif dry_run:
        text = res.format_text(verbose=verbose)
        if text:
            print(text)


def execute_render_commit(drift_root: Path, message: str, package_names: Sequence[str] = (), json_mode: bool = False) -> None:
    """Core function to execute committing render repository changes (for specific packages, or all render/ changes when package_names is empty), shared by both CLI backends."""
    from ..models import CommitResult
    from ..primitives.render_repo import run_primitive_3_commit_render_repo

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="render-commit")
    workspace_config = load_workspace_config_default(drift_root)
    committed = run_primitive_3_commit_render_repo(
        workspace_config,
        commit_message=message,
        target_pkgs=package_names,
    )
    if json_mode:
        print(
            CommitResult(
                command="render-commit",
                committed=committed,
                message=message,
                packages=tuple(package_names),
            ).to_json()
        )


def execute_install_commit(drift_root: Path, message: str, package_names: Sequence[str] = (), json_mode: bool = False) -> None:
    """Core function to execute committing install repository changes (for specific packages, or all install/ changes when package_names is empty), shared by both CLI backends."""
    from ..models import CommitResult
    from ..primitives.install_repo import run_primitive_6_commit_install_repo

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="install-commit")
    workspace_config = load_workspace_config_default(drift_root)
    committed = run_primitive_6_commit_install_repo(
        workspace_config,
        commit_message=message,
        target_pkgs=package_names,
    )
    if json_mode:
        print(
            CommitResult(
                command="install-commit",
                committed=committed,
                message=message,
                packages=tuple(package_names),
            ).to_json()
        )


def execute_reverse_sync(drift_root: Path, package_names: Sequence[str] = (), json_mode: bool = False) -> ReverseSyncResult:
    """Core function to execute reverse sync from host to install/ (for specific packages, or all installed packages when package_names is empty), shared by both CLI backends."""
    from ..primitives.reverse_sync import run_primitive_1_reverse_sync

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="reverse-sync")
    workspace_config = load_workspace_config_default(drift_root)
    res = run_primitive_1_reverse_sync(workspace_config, package_names=package_names)
    if json_mode:
        print(res.to_json())
    if res.status != "SUCCESS":
        raise RuntimeError(res.error_message or "Reverse sync failed.")
    return res


def execute_new_package(
    drift_root: Path,
    package_name: str,
    force: bool = False,
    target_directory: Optional[Path] = None,
    install_method: Optional[InstallMethod] = None,
    json_mode: bool = False
) -> None:
    """Core function to create a new package, shared by both CLI backends."""
    from ..primitives.new_package import run_primitive_10_create_new_package

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="new")
    workspace_config = load_workspace_config_default(drift_root)
    res = run_primitive_10_create_new_package(
        workspace_config,
        package_name,
        force=force,
        target_directory=target_directory,
        install_method=install_method
    )
    if json_mode:
        print(res.to_json())


_DIFF_LINE_STYLES = (
    (("+++", "---"), "bold"),
    (("+",), "green"),
    (("-",), "red"),
    (("@@",), "cyan"),
)


def _style_unified_diff_line(line: str, escape: Any) -> str:
    """Wraps one unified-diff line in Rich markup based on its prefix (headers first)."""
    style = next((s for prefixes, s in _DIFF_LINE_STYLES if line.startswith(prefixes)), None)
    escaped = escape(line)
    if style is None:
        return escaped
    return f"[{style}]{escaped}[/{style}]"


def print_unified_diff(diff: str, use_rich: bool = True) -> None:
    """Prints a unified diff, colored via Rich when available (plain text otherwise).

    Rich strips styles automatically when stdout is not a terminal.
    """
    if use_rich:
        try:
            from rich.console import Console
            from rich.markup import escape
        except ImportError:
            pass
        else:
            console = Console(highlight=False, soft_wrap=True)
            for line in diff.splitlines():
                console.print(_style_unified_diff_line(line, escape))
            return
    print(diff)


def execute_packages_enable(
    drift_root: Path,
    packages: Sequence[str],
    enabled: bool,
    local: bool = False,
    dry_run: bool = False,
    json_mode: bool = False,
    use_rich: bool = True,
) -> PackageEnableResult:
    """Core function to enable/disable packages in drift_workspace.toml, shared by both CLI backends."""
    from ..primitives.workspace_enable import PackageEnableOptions, run_primitive_packages_enable

    options = PackageEnableOptions(enabled=enabled, local=local, dry_run=dry_run)
    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name=options.command_name)
    # quiet=True: the "no packages enabled" warning is noise when the user is enabling one.
    workspace_config = WorkspaceConfig.from_workspace_dir(drift_root, quiet=True)
    res = run_primitive_packages_enable(workspace_config, packages, options)
    if json_mode:
        print(res.to_json())
    elif res.dry_run and res.diff:
        print_unified_diff(res.diff, use_rich=use_rich)
    else:
        text = res.format_text()
        if text:
            print(text)
    return res


def execute_uninstall(
    drift_root: Path,
    package_names: Sequence[str] = (),
    force: bool = False,
    adhoc: bool = False,
    dry_run: bool = False,
    detach: bool = False,
    json_mode: bool = False,
    no_hooks: bool = False,
    no_deps: bool = False,
    keep_modified: bool = False,
    remove_modified: bool = False,
    verbose: bool = False,
) -> None:
    """Core function to uninstall or detach packages (targeting all orphaned disabled packages when package_names is empty), shared by both CLI backends."""
    from ..primitives.uninstall_repo import run_primitive_7_uninstall_packages, UninstallOptions
    from ..hooks.lifecycle_hooks import HookExecFlags

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="uninstall")
    workspace_config = load_workspace_config_default(drift_root)
    flags = HookExecFlags(no_hooks=no_hooks, streaming=not json_mode)
    options = UninstallOptions(
        force=force,
        adhoc=adhoc,
        dry_run=dry_run,
        detach=detach,
        flags=flags,
        no_deps=no_deps,
        keep_modified=keep_modified,
        remove_modified=remove_modified,
    )
    res = run_primitive_7_uninstall_packages(
        workspace_config,
        package_names=package_names,
        options=options,
    )
    if json_mode:
        print(res.to_json())
    elif dry_run:
        text = res.format_text(verbose=verbose)
        if text:
            print(text)


def execute_status(
    drift_root: Path,
    package_names: Sequence[str] = (),
    list_only: bool = False,
    json_mode: bool = False
) -> None:
    """Core function to audit workspace status (across all active/installed packages when package_names is empty), shared by both CLI backends."""
    from ..primitives.workspace_status import run_primitive_status
    
    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="status")
    workspace_config = load_workspace_config_default(drift_root)
    status_result = run_primitive_status(
        workspace_config, target_pkgs=package_names, list_only=list_only
    )
    
    if json_mode:
        print(status_result.to_json())
    else:
        text = status_result.format_text()
        if text:
            print(text)

    if not list_only and status_result.overall_status == "DRIFTED":
        sys.exit(ExitCode.DRIFT_DETECTED)


def execute_gc(
    drift_root: Path,
    dry_run: bool = False,
    force: bool = False,
    keep_modified: bool = False,
    remove_modified: bool = False,
    no_deps: bool = False,
    json_mode: bool = False,
    no_hooks: bool = False,
    verbose: bool = False,
) -> None:
    """Core function to garbage collect orphans and purge databases, shared by both CLI backends."""
    from ..models import GcOptions
    from ..primitives.workspace_gc import run_primitive_9_purge_workspace_garbage
    from ..hooks.lifecycle_hooks import HookExecFlags

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="gc")
    workspace_config = load_workspace_config_default(drift_root)
    flags = HookExecFlags(no_hooks=no_hooks, streaming=not json_mode)
    options = GcOptions(
        dry_run=dry_run,
        force=force,
        no_deps=no_deps,
        keep_modified=keep_modified,
        remove_modified=remove_modified,
        flags=flags,
    )
    res = run_primitive_9_purge_workspace_garbage(
        workspace_config,
        options=options,
        command_name="gc",
    )
    if json_mode:
        print(res.to_json())
    elif dry_run:
        text = res.format_text(verbose=verbose)
        if text:
            print(text)


def execute_adopt(
    drift_root: Path,
    package_names: Sequence[str] = (),
    interactive: bool = False,
    accept_conflicts: bool = False,
    force: bool = False,
    dry_run: bool = False,
    json_mode: bool = False,
    no_hooks: bool = False,
    no_render: bool = False,
    with_render: bool = False,
    no_reverse_sync: bool = False,
    verbose: bool = False,
) -> None:
    """Core function to adopt system drifts back to source templates (discovering all drifted packages when package_names is empty), shared by both CLI backends."""
    from ..models import AdoptStatus
    from ..primitives.adopt_repo import run_primitive_adopt_drifts, AdoptOptions
    from ..hooks.lifecycle_hooks import HookExecFlags

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="adopt")
    workspace_config = load_workspace_config_default(drift_root)
    flags = HookExecFlags(no_hooks=no_hooks, streaming=not json_mode)
    options = AdoptOptions(
        interactive=interactive,
        accept_conflicts=accept_conflicts,
        force=force,
        dry_run=dry_run,
        no_render=no_render,
        with_render=with_render,
        no_reverse_sync=no_reverse_sync,
        flags=flags,
    )
    res = run_primitive_adopt_drifts(
        workspace_config=workspace_config,
        package_names=package_names,
        options=options,
    )
    if json_mode:
        print(res.to_json())
    elif dry_run:
        text = res.format_text(verbose=verbose)
        if text:
            print(text)
    if res.status == AdoptStatus.FAILED:
        raise RuntimeError(res.error_message or "Drift adoption failed.")


def execute_diff(
    drift_root: Path,
    package_names: Sequence[str] = (),
    diff_type: WorkspaceDiffType = WorkspaceDiffType.PENDING,
    side_by_side: bool = False,
    stat: bool = False,
    json_mode: bool = False
) -> None:
    """Core function to visualize changes (across all discovered packages when package_names is empty), shared by both CLI backends."""
    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="diff")
    workspace_config = load_workspace_config_default(drift_root)
    from ..primitives.workspace_diff import run_primitive_15_workspace_diff
    diff_result = run_primitive_15_workspace_diff(
        workspace_config,
        package_names=package_names,
        diff_type=diff_type,
        side_by_side=side_by_side,
        stat=stat,
        quiet=json_mode,
    )
    if json_mode:
        print(diff_result.to_json())


def execute_add(
    drift_root: Path,
    package_name: str,
    import_paths: Sequence[Path],
    dry_run: bool = False,
    json_mode: bool = False,
    no_hooks: bool = False,
    verbose: bool = False,
) -> None:
    """Core function to import resources into a package, shared by both CLI backends."""
    from ..primitives.add_resource import run_primitive_11_add_resources
    from ..hooks.lifecycle_hooks import HookExecFlags
    
    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="add")
    workspace_config = load_workspace_config_default(drift_root)
    flags = HookExecFlags(no_hooks=no_hooks, streaming=not json_mode)
    res = run_primitive_11_add_resources(
        workspace_config, package_name, list(import_paths), dry_run=dry_run, flags=flags
    )
    if json_mode:
        print(res.to_json())
    elif dry_run:
        text = res.format_text(verbose=verbose)
        if text:
            print(text)


def execute_rollback(
    drift_root: Path,
    package_names: Sequence[str] = (),
    force: bool = False,
    json_mode: bool = False,
    no_hooks: bool = False
) -> None:
    """Core function to rollback failed deployments (targeting all eligible packages when package_names is empty), shared by both CLI backends."""
    from ..primitives.rollback_repo import run_primitive_8_rollback_recovery
    from ..hooks.lifecycle_hooks import HookExecFlags
    
    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="rollback")
    workspace_config = load_workspace_config_default(drift_root)
    flags = HookExecFlags(no_hooks=no_hooks, streaming=not json_mode)
    res = run_primitive_8_rollback_recovery(
        workspace_config=workspace_config,
        package_names=package_names,
        force=force,
        flags=flags,
    )
    if json_mode:
        print(res.to_json())


def build_deploy_failure_error(res: Any) -> DriftError:
    """Converts a failed DeployResult into a DriftError carrying the original exception's exit code."""
    failure = res.failure
    err = DriftError(failure.error_message if failure else "Deployment failed.", packages=res.target_packages)
    err.exit_code = failure.exit_code if failure else ExitCode.GENERAL_ERROR
    return err


def execute_deploy(
    drift_root: Path,
    package_names: Sequence[str] = (),
    force: bool = False,
    adhoc: bool = False,
    gc: bool = False,
    json_mode: bool = False,
    no_hooks: bool = False,
    reinstall: bool = False,
    no_deps: bool = False,
    no_cache: bool = False,
    rollback: Optional[RollbackPolicy] = None,
) -> None:
    """Core function to execute transactional deploy workflow (targeting all active packages when package_names is empty), shared by both CLI backends."""
    from ..primitives.deploy_repo import run_primitive_deploy_pipeline, DeployOptions
    from ..hooks.lifecycle_hooks import HookExecFlags

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="deploy")
    workspace_config = load_workspace_config_default(drift_root)
    flags = HookExecFlags(no_hooks=no_hooks, streaming=not json_mode, no_cache=no_cache)
    options = DeployOptions(
        force=force,
        adhoc=adhoc,
        gc=gc,
        reinstall=reinstall,
        no_deps=no_deps,
        no_hooks=no_hooks,
        no_cache=no_cache,
        rollback=rollback,
        flags=flags,
    )
    res = run_primitive_deploy_pipeline(
        workspace_config=workspace_config,
        packages_to_deploy=package_names,
        options=options,
    )
    if json_mode:
        print(res.to_json())
        if res.status != "SUCCESS":
            sys.exit(res.failure.exit_code if res.failure else ExitCode.GENERAL_ERROR)
    elif res.status != "SUCCESS":
        raise build_deploy_failure_error(res)


def execute_plan(
    drift_root: Path,
    packages: Sequence[str] = (),
    options: Optional[Any] = None,
    json_mode: bool = False,
    verbose: bool = False,
    command_name: str = "plan",
) -> None:
    """Core function to execute deployment planning and preview workflow (targeting all active packages when packages is empty), shared by both CLI backends."""
    from dataclasses import replace
    from ..hooks.lifecycle_hooks import HookExecFlags
    from ..primitives.plan_repo import preview_deploy
    from ..primitives.deploy_repo import DeployOptions

    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name=command_name)
    workspace_config = load_workspace_config_default(drift_root)

    base_opts = options or DeployOptions(verbose=verbose)
    opts = branch(
        json_mode,
        lambda: replace(
            base_opts,
            flags=HookExecFlags.resolve(base_opts.flags, override=HookExecFlags(streaming=False)),
        ),
        lambda: base_opts,
    )

    preview = preview_deploy(
        workspace_config=workspace_config,
        target_pkgs=packages,
        options=opts,
        command_name=command_name,
    )

    if json_mode:
        print(preview.to_json())
    else:
        text = preview.format_text(
            verbose=opts.verbose,
            show_all=opts.show_all,
        )
        if text:
            print(text)

    if preview.global_errors or preview.packages_with_errors:
        sys.exit(ExitCode.GENERAL_ERROR)

    if preview.status == "DRIFT_DETECTED":
        sys.exit(ExitCode.DRIFT_DETECTED)


def execute_repair(drift_root: Path, dry_run: bool = False, json_mode: bool = False) -> None:
    """Core function to repair a damaged or partially-initialized drift workspace."""
    prepare_cli_environment(drift_root)
    from ..primitives.workspace_repair import run_primitive_14_repair_workspace

    res = run_primitive_14_repair_workspace(drift_root, dry_run=dry_run)
    print(branch(json_mode, res.to_json, res.format_text))


def execute_health(
    drift_root: Path,
    package_names: Sequence[str] = (),
    json_mode: bool = False,
    verbose: bool = False,
    timeout: Optional[float] = None,
    from_tier: PackageTier = PackageTier.INSTALL,
) -> None:
    """Core function to run package health check probes (across all packages in from_tier when package_names is empty), shared by both CLI backends."""
    prepare_cli_environment(drift_root)
    from ..primitives.package_health import run_primitive_health_checks

    workspace_config = load_workspace_config_default(drift_root)
    health_result = run_primitive_health_checks(
        workspace_config=workspace_config,
        package_names=package_names,
        timeout_override=timeout,
        from_tier=from_tier
    )

    if json_mode:
        print(health_result.to_json())
    else:
        text = health_result.format_text(verbose=verbose)
        if text:
            print(text)

    if health_result.status != "SUCCESS":
        sys.exit(ExitCode.HEALTH_CHECK_FAILED)


def execute_clone(
    git_url: str,
    target_dir: Optional[Path] = None,
    branch: Optional[str] = None,
    depth: Optional[int] = None,
    no_repair: bool = False,
    json_mode: bool = False
) -> None:
    """Core function to clone a git repository and bootstrap/repair the drift workspace."""
    from ..primitives.workspace_clone import run_primitive_clone

    prepare_cli_environment(target_dir if target_dir is not None else Path.cwd().resolve())

    res = run_primitive_clone(
        git_url=git_url,
        target_dir=target_dir,
        branch=branch,
        depth=depth,
        no_repair=no_repair,
        streaming=not json_mode,
    )

    if json_mode:
        print(res.to_json())
    else:
        text = res.format_text()
        if text:
            print(text)

    if res.status != "SUCCESS":
        sys.exit(1)


def execute_help(
    topic: Optional[str] = None,
    raw: bool = False,
    list_topics: bool = False,
) -> None:
    """Core function to display help documentation pages with terminal Markdown rendering and paging fallback."""
    from .help_docs import print_help_document
    print_help_document(topic, raw=raw, list_topics=list_topics)


def execute_hook(
    drift_root: Path,
    package_name: str,
    hook_name: str,
    json_mode: bool = False,
    from_tier: Optional[PackageTier] = None,
) -> None:
    """Core function to trigger a single package lifecycle or custom hook, shared by both CLI backends."""
    prepare_cli_environment(drift_root)
    assert_workspace_healthy(drift_root, command_name="hook")
    from ..hooks.trigger_hook import run_primitive_trigger_hook
    from ..hooks.lifecycle_hooks import HookExecFlags

    workspace_config = load_workspace_config_default(drift_root)
    flags = HookExecFlags(no_hooks=False, streaming=not json_mode)
    res = run_primitive_trigger_hook(
        workspace_config=workspace_config,
        package_name=package_name,
        hook_name=hook_name,
        from_tier=from_tier,
        flags=flags,
    )

    if json_mode:
        print(res.to_json())
    else:
        text = res.format_text()
        if text:
            print(text)

    if res.status == "SKIPPED":
        sys.exit(ExitCode.HOOK_SKIPPED)
    elif res.status != "SUCCESS":
        sys.exit(ExitCode.GENERAL_ERROR)


def execute_complete(
    shell: Optional[str] = None,
    install: bool = False,
    json_mode: bool = False,
) -> None:
    """Core function to generate or install interactive shell tab-completion scripts."""
    from .completion import install_completion_scripts, render_completion_script

    res = branch(
        install,
        lambda: install_completion_scripts(shell),
        lambda: render_completion_script(shell),
    )
    print(branch(json_mode, res.to_json, res.format_text))


def execute_install_stub(packages: Sequence[str] = (), json_mode: bool = False) -> None:
    """Provides didactic guidance explaining that 'drift install' does not exist and suggests deploy vs. apply."""
    import json
    if json_mode:
        data = {
            "command": "install",
            "status": "FAILED",
            "error_message": "'drift install' is not a Drift command.",
            "hint": "Use 'drift deploy' for end-to-end deployment from source, or 'drift apply' to deploy already-staged files from install/.",
            "alternatives": {
                "deploy": "Compiles templates (render), stages deltas (stage), and deploys configurations to your host system.",
                "apply": "Deploys files that are already staged in the install/ state database to your host system without re-rendering.",
            },
        }
        print(json.dumps(data, indent=2), file=sys.stderr)
        sys.exit(1)

    message = (
        "\n"
        "ℹ️  'drift install' is not a Drift command.\n\n"
        "Depending on what you want to achieve, you probably want one of the following:\n\n"
        "  • drift deploy [pkgs]\n"
        "    End-to-end deployment: Compiles templates (render), stages deltas (stage),\n"
        "    and applies configurations to your host system. (This is usually what you want).\n\n"
        "  • drift apply [pkgs]\n"
        "    Low-level primitive: Deploys files that are already staged in the install/\n"
        "    state database to your host system without re-rendering.\n"
    )
    sys.stderr.write(message)
    sys.exit(1)


