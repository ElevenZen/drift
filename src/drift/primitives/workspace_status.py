"""Primitive for auditing and aggregating configuration status across active packages (`drift status`).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Public Status Primitive Dispatch:
        run_primitive_status(workspace_config, target_pkgs=(), list_only=False) [Layer 3]
            - list_only=True  -> build_list_only_status [Layer 2] (fast metadata path)
            - list_only=False -> build_full_status [Layer 2] (full 3-axis audit)
            -> Returns StatusResult

    2. Fast Metadata Listing Path (No Reverse-Sync, Render, or Diff):
        build_list_only_status(workspace_config, target_pkgs=()) [Layer 2]
            - Loads install/state.toml via load_state_registry
            - Selects explicit target_pkgs or all sorted packages with state == "installed"
            - Populates PackageStatus with "UNKNOWN" across all 3 axes and registry metadata
            -> Returns StatusResult(overall_status="UNKNOWN", list_only=True, packages=...)

    3. Full 3-Axis Status Audit:
        build_full_status(workspace_config, target_pkgs=()) [Layer 2]
            - Discovers union of install/ and src/ packages and filters via
              workspace_config.filter_given_packages_by_target
            - Transient Pre-Audit Refresh:
                * run_primitive_1_reverse_sync on packages present in install/ (feeds System axis)
                * run_primitive_2_render_packages on packages present in src/ (feeds Template axis)
            - Loads install/state.toml via load_state_registry for deployment metadata
            - Per-Package 3-Axis Inspection:
                * Axis A (Template): audit_repo_package_status(render_path, pkg, dirty_label="MODIFIED") [Layer 1]
                    - Runs 'git ls-files <pkg>/' filtered by check_is_trackable -> "EMPTY" | "NEW"
                    - Parses porcelain status via parse_git_status_porcelain -> "CLEAN" | "MODIFIED"
                * Axis B (System): audit_repo_package_status(install_path, pkg, dirty_label="DRIFTED") [Layer 1]
                    - Same check_is_trackable + porcelain audit -> "EMPTY" | "NEW" | "CLEAN" | "DRIFTED"
                * Axis Delta (Pending): calculate_pending_delta(render_pkg_dir, install_pkg_dir) [Layer 1]
                    - Runs compare_folders(dir_mode=DirMode.NO_DIR) filtered by check_is_trackable
                    - Returns "CLEAN" | "STAGED" | "NEW" | "ORPHAN" | "EMPTY"
            - Overall Status Precedence:
                * "DRIFTED" (system_status == "DRIFTED") overrides any prior overall status
                * Otherwise transitions from "CLEAN" to "PENDING" (pending_status not in
                  CLEAN/EMPTY/NEW/ORPHAN) or "MODIFIED" (template_status == "MODIFIED"),
                  evaluated per package in order DRIFTED > PENDING > MODIFIED > CLEAN
            -> Returns StatusResult(overall_status=..., list_only=False, packages=...)

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Repository & Pending Delta Auditors
        audit_repo_package_status
        calculate_pending_delta
    Layer 2: Status Builders (Fast Metadata vs Full 3-Axis Audit)
        build_list_only_status
        build_full_status
    Layer 3: Public Status Primitive Entry Point
        run_primitive_status
===============================================================================
"""

import logging
from pathlib import Path
from typing import List, Optional, Tuple, Sequence

from ..config.workspace_config import WorkspaceConfig
from .render_repo import run_primitive_2_render_packages
from .reverse_sync import run_primitive_1_reverse_sync
from ..core.constants import DirMode
from ..core.folder_diff import compare_folders, FolderDiff
from ..utils.file_inspect import check_is_trackable
from ..utils.git_utils import parse_git_status_porcelain, GitStatusChanges
from ..utils.process_utils import run_command
from ..core.state_registry import load_state_registry
from ..models import PackageStatus, StatusResult

logger = logging.getLogger(__name__)


def audit_repo_package_status(
    repo_path: Path,
    pkg: str,
    dirty_label: str,
) -> Tuple[str, Optional[GitStatusChanges]]:
    """Audits a package's git repository status in render/ or install/."""
    pkg_dir = repo_path / pkg
    if not pkg_dir.exists():
        return "EMPTY", None

    # check=False is intentional: exit code indicates untracked directory or missing files.
    # Note: Negative pathspecs (e.g. `:(exclude)*.swp`) cannot be passed directly to `git ls-files`
    # because Git's pathspec engine prunes directory descent, returning empty output even for tracked
    # packages. Instead, we run `ls-files` on the package dir and filter candidate files using
    # `check_is_trackable` in Python.
    res_tracked = run_command(
        ["git", "-C", repo_path.as_posix(), "ls-files", f"{pkg}/"],
        text=True,
        check=False,
        suppress_output=True,
    )
    if res_tracked.returncode != 0 or not res_tracked.stdout or not res_tracked.stdout.strip():
        return "NEW", None

    has_tracked_candidates = any(
        check_is_trackable(Path(line))
        for line in res_tracked.stdout.splitlines()
    )
    if not has_tracked_candidates:
        return "NEW", None

    git_status = parse_git_status_porcelain(repo_path, pkg)
    if not git_status.has_changes:
        return "CLEAN", None
    return dirty_label, git_status


def calculate_pending_delta(
    render_pkg_dir: Path,
    install_pkg_dir: Path
) -> Tuple[str, Optional[FolderDiff]]:
    """Calculates the pending delta between render/ and install/ for a package."""
    if render_pkg_dir.exists() and install_pkg_dir.exists():
        diff = compare_folders(render_pkg_dir, install_pkg_dir, dir_mode=DirMode.NO_DIR)
        # Filter out internally generated synthetic files from the pending delta view
        diff.added = [p for p in diff.added if check_is_trackable(render_pkg_dir / p)]
        diff.modified = [p for p in diff.modified if check_is_trackable(render_pkg_dir / p) and check_is_trackable(install_pkg_dir / p)]
        diff.deleted = [p for p in diff.deleted if check_is_trackable(install_pkg_dir / p)]
        diff.permissions_differ = [p for p in diff.permissions_differ if p in diff.modified]

        if not diff.added and not diff.modified and not diff.deleted:
            return "CLEAN", None
        else:
            return "STAGED", diff

    elif render_pkg_dir.exists() and not install_pkg_dir.exists():
        return "NEW", None

    elif not render_pkg_dir.exists() and install_pkg_dir.exists():
        return "ORPHAN", None

    else:
        return "EMPTY", None


def build_list_only_status(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str] = ()
) -> StatusResult:
    """Builds fast status result querying only StateRegistry metadata without render/diff (listing all installed packages when target_pkgs is empty)."""
    state_file = workspace_config.install_path / "state.toml"
    state_registry = load_state_registry(state_file)

    if target_pkgs:
        selected_pkgs = list(target_pkgs)
    else:
        selected_pkgs = sorted([
            pkg for pkg, s in state_registry.packages.items()
            if s.state == "installed"
        ])

    results: List[PackageStatus] = []
    for pkg in selected_pkgs:
        status = PackageStatus(
            package=pkg,
            template_status="UNKNOWN",
            system_status="UNKNOWN",
            pending_status="UNKNOWN",
        )
        pkg_state = state_registry.packages.get(pkg)
        if pkg_state:
            status.state = pkg_state.state
            status.target_directory = pkg_state.target_directory.as_posix() if pkg_state.target_directory else None
            status.install_method = pkg_state.install_method.value if pkg_state.install_method else None
            status.last_deployed = pkg_state.last_deployed
            status.deployed_files_count = len(pkg_state.deployed_files)
        results.append(status)

    return StatusResult(
        command="status",
        overall_status="UNKNOWN",
        list_only=True,
        packages=results
    )


def build_full_status(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str] = (),
) -> StatusResult:
    """Runs complete status audit across targeted packages (or all active packages when target_pkgs is empty) with reverse-sync and render."""
    discovered_in_install = workspace_config.get_package_names_from_dir(workspace_config.install_path)
    discovered_in_src = workspace_config.get_package_names_from_source_dir()
    all_discovered = sorted(list(set(discovered_in_install) | set(discovered_in_src)))

    packages = workspace_config.filter_given_packages_by_target(
        available_packages=all_discovered,
        target_packages=target_pkgs or None,
    )
    if not packages:
        logger.info("No active packages selected for status audit.")
        return StatusResult(packages=[])

    logger.info("🔍 Auditing configuration status across active packages...")

    # 1. For Status B: Reverse Sync System Drift
    syncable_pkgs = [
        pkg for pkg in packages
        if (workspace_config.install_path / pkg).is_dir()
    ]
    if syncable_pkgs:
        run_primitive_1_reverse_sync(workspace_config, package_names=syncable_pkgs)

    # 2. For Status A: Render Template Changes
    renderable_pkgs = [
        pkg for pkg in packages
        if (workspace_config.source_path / pkg).is_dir()
    ]
    if renderable_pkgs:
        render_res = run_primitive_2_render_packages(workspace_config, target_pkgs=renderable_pkgs)
        if render_res.status == "FAILED":
            from ..core.exceptions import mark_logged
            raise mark_logged(RuntimeError(render_res.error_message or "Template rendering failed."))

    # 3. Query State Registry
    state_file = workspace_config.install_path / "state.toml"
    state_registry = load_state_registry(state_file)

    # 4. Collect and Aggregate Status for Each Package
    results: List[PackageStatus] = []
    overall = "CLEAN"
    for pkg in packages:
        status = PackageStatus(package=pkg)
        results.append(status)

        pkg_state = state_registry.packages.get(pkg)
        if pkg_state:
            status.state = pkg_state.state
            status.target_directory = pkg_state.target_directory.as_posix() if pkg_state.target_directory else None
            status.install_method = pkg_state.install_method.value if pkg_state.install_method else None
            status.last_deployed = pkg_state.last_deployed
            status.deployed_files_count = len(pkg_state.deployed_files)

        # Status A: Template Status
        status.template_status, status.template_changes = audit_repo_package_status(
            workspace_config.render_path, pkg, dirty_label="MODIFIED"
        )

        # Status B: System Status
        status.system_status, status.system_changes = audit_repo_package_status(
            workspace_config.install_path, pkg, dirty_label="DRIFTED"
        )

        # Status Δ: Pending Delta
        render_pkg_dir = workspace_config.render_path / pkg
        install_pkg_dir = workspace_config.install_path / pkg
        status.pending_status, status.pending_changes = calculate_pending_delta(
            render_pkg_dir, install_pkg_dir
        )

        # Compute overall status
        if status.system_status == "DRIFTED":
            overall = "DRIFTED"
        elif status.pending_status not in ("CLEAN", "EMPTY", "NEW", "ORPHAN") and overall == "CLEAN":
            overall = "PENDING"
        elif status.template_status == "MODIFIED" and overall == "CLEAN":
            overall = "MODIFIED"

    return StatusResult(
        command="status",
        overall_status=overall,
        list_only=False,
        packages=results
    )


def run_primitive_status(
    workspace_config: WorkspaceConfig,
    target_pkgs: Sequence[str] = (),
    list_only: bool = False,
) -> StatusResult:
    """Orchestrates configuration status audit or fast metadata listing (targeting all active/installed packages when target_pkgs is empty)."""
    if list_only:
        return build_list_only_status(workspace_config, target_pkgs=target_pkgs)
    return build_full_status(workspace_config, target_pkgs=target_pkgs)
