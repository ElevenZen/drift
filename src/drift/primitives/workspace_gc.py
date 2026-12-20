"""Primitive 9: Workspace Garbage Collection (Orphan Cleanup and Database Purge).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    run_primitive_9_purge_workspace_garbage(workspace_config, dry_run=False, flags=None) -> GcResult [Layer 3]
        1. Stage 1: Orphan Package Uninstallation:
            - run_primitive_7_uninstall_packages(workspace_config, package_names=(), options=UninstallOptions(force=True, dry_run=dry_run, flags=flags))
              (Uninstalls orphaned installed packages: disabled in workspace config, deleted from src/, or configured with enable_install=false)
        2. Stage 1b: Ghost Package Cleanup in State Registry:
            - Loads state_registry from install/state.toml and identifies ghost_packages (registered entries whose install/<pkg> directory is missing)
            - Removes ghost_packages via state_registry.remove_package and persists via state_registry.save() when not dry_run
        3. Stage 2: Database Purge (render/, install/, and backup/ WAL):
            - purge_render_folders(workspace_config, dry_run=False) -> List[str] [Layer 2]
                * filter_candidate_package_dirs [Layer 1]
                * filter (name in FORBIDDEN_PACKAGE_NAMES OR is_zombie_package_dir [Layer 1] OR disabled OR missing from src/)
                * remove_purged_folders [Layer 1]
            - purge_install_folders(workspace_config, state_registry=None, dry_run=False) -> List[str] [Layer 2]
                * filter_candidate_package_dirs [Layer 1]
                * filter (name in FORBIDDEN_PACKAGE_NAMES OR is_zombie_package_dir [Layer 1] OR (unregistered AND (disabled OR missing from src/)))
                * remove_purged_folders [Layer 1]
            - purge_redundant_wal_folders(workspace_config, state_registry=None, target_pkgs=(), dry_run=False, log_level=logging.INFO) -> List[str] [Layer 2]
                * filter_candidate_package_dirs [Layer 1]
                * filter (optional target_pkgs membership AND check_has_package_wal_dir [Layer 1] AND not in rollback_eligible_pkgs)
                * clear_package_wal [core.file_action] (when not dry_run)
        4. Stage 3: Scoped Database Git Commits (if not dry_run):
            - commit_repo_changes on render/ (scoped to render_zombies)
            - commit_repo_changes on install/ (scoped to install_zombies + ghost_packages)
        5. Return GcResult

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Functional Filtering & Deletion Helpers
        filter_candidate_package_dirs
        is_zombie_package_dir
        check_has_package_wal_dir
        remove_purged_folders
    Layer 2: Database Purge Handlers
        purge_render_folders
        purge_install_folders
        purge_redundant_wal_folders
    Layer 3: Public Primitive Entry Point
        run_primitive_9_purge_workspace_garbage
===============================================================================
"""

import logging
import shutil
from pathlib import Path
from typing import List, Optional, Sequence, Iterator, Iterable

from ..config.workspace_config import WorkspaceConfig
from ..core.state_registry import StateRegistry, load_state_registry
from ..core.file_action import clear_package_wal
from .uninstall_repo import run_primitive_7_uninstall_packages, UninstallOptions
from ..core.constants import (
    PACKAGE_CONFIG_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    FORBIDDEN_PACKAGE_NAMES,
    BackupSubfolder,
)
from ..utils.git_utils import commit_repo_changes
from ..hooks.lifecycle_hooks import HookExecFlags
from ..models import GcResult

logger = logging.getLogger(__name__)


def filter_candidate_package_dirs(base_path: Path, ignore_names: Iterable[str] = ()) -> Iterator[Path]:
    """Filters base_path entries for visible subdirectories not in ignore_names."""
    if not base_path.exists():
        return iter(())
    ignore_set = set(ignore_names)
    from ..utils.file_inspect import is_concrete_dir
    items = filter(is_concrete_dir, sorted(base_path.iterdir()))
    items = filter(lambda item: not item.name.startswith(".") and item.name not in ignore_set, items)
    return items


def is_zombie_package_dir(item: Path) -> bool:
    """Returns True if the directory lacks any valid package config file in .drift/ (or legacy root)."""
    if (item / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME).exists():
        return False
    if (item / PACKAGE_CONFIG_FILE_NAME).exists():
        logger.warning(
            f"⚠️ [DEPRECATION] Package directory '{item}' contains legacy root '{PACKAGE_CONFIG_FILE_NAME}'. "
            f"Please run 'drift repair' to migrate metadata into '{DRIFT_INTERNAL_DIR_NAME}/'."
        )
        return False
    return True


def check_has_package_wal_dir(pkg_backup_dir: Path) -> bool:
    """Returns True if backup/<pkg>/wal exists on disk (as directory, file, or symlink)."""
    wal_dir = pkg_backup_dir / BackupSubfolder.WAL
    return wal_dir.exists() or wal_dir.is_symlink()


def remove_purged_folders(
    base_path: Path,
    folder_names: Sequence[str],
    db_name: str,
    dry_run: bool = False,
) -> None:
    """Logs and removes purged folder names from base_path unless dry_run is True."""
    if not folder_names:
        return
    if dry_run:
        logger.info(f"🔍 [DRY RUN] Would purge folder(s) from {db_name}: {', '.join(folder_names)}")
    else:
        from ..utils.file_ops import remove_tree
        logger.info(f"🗑️  [PURGE] Removing folder(s) from {db_name}: {', '.join(folder_names)}")
        for name in folder_names:
            remove_tree(base_path / name)


def purge_render_folders(
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
) -> List[str]:
    """
    Purges obsolete, disabled, or zombie folders from render/ database:
    1. Stray forbidden-name directories (e.g. 'config/', 'backup/' leftover from old versions).
    2. Folders without any valid package config file (zombies).
    3. Package folders that are disabled in the workspace configuration.
    4. Package folders whose source directory in src/ has been removed.
    """
    render_path = workspace_config.render_path
    items = filter_candidate_package_dirs(render_path)
    purged_items = filter(
        lambda item: (
            item.name in FORBIDDEN_PACKAGE_NAMES
            or is_zombie_package_dir(item)
            or not workspace_config.is_package_enabled(item.name)
            or not (workspace_config.source_path / item.name).is_dir()
        ),
        items,
    )
    purged = [item.name for item in purged_items]
    remove_purged_folders(render_path, purged, "render database", dry_run=dry_run)
    return purged


def purge_install_folders(
    workspace_config: WorkspaceConfig,
    state_registry: Optional[StateRegistry] = None,
    dry_run: bool = False,
) -> List[str]:
    """
    Purges obsolete or zombie folders from install/ database:
    1. Stray forbidden-name directories (e.g. leftover from old versions).
    2. Folders without any valid package config file (zombies).
    3. Folders not registered in state.toml and disabled in workspace or missing from src/.
    """
    install_path = workspace_config.install_path
    registry_path = install_path / "state.toml"
    registry = state_registry if state_registry is not None else load_state_registry(registry_path)
    if not registry.packages:
        logger.warning(
            f"⚠️  State registry at '{registry_path}' is empty or missing. "
            f"Proceeding with folder-based purge only."
        )
    registered_pkgs = set(registry.packages.keys())

    items = filter_candidate_package_dirs(install_path)
    purged_items = filter(
        lambda item: (
            item.name in FORBIDDEN_PACKAGE_NAMES
            or is_zombie_package_dir(item)
            or (
                item.name not in registered_pkgs
                and (
                    not workspace_config.is_package_enabled(item.name)
                    or not (workspace_config.source_path / item.name).is_dir()
                )
            )
        ),
        items,
    )
    purged = [item.name for item in purged_items]
    remove_purged_folders(install_path, purged, "install database", dry_run=dry_run)
    return purged


def purge_redundant_wal_folders(
    workspace_config: WorkspaceConfig,
    state_registry: Optional[StateRegistry] = None,
    target_pkgs: Iterable[str] = (),
    dry_run: bool = False,
    log_level: int = logging.INFO,
) -> List[str]:
    """
    Purges redundant backup/<pkg>/wal/ folders for packages not in an uncommitted/rollback-eligible state:
    1. Packages registered in state.toml with state 'installed' and committed in install/.
    2. Packages not registered in state.toml or missing their install/<pkg>/ directory (uninstalled or ghost packages).
    Packages currently in a rollback-eligible state ('staging', 'staged', 'installing', or
    'installed' with uncommitted install/ changes) keep their WAL.
    If target_pkgs is non-empty, only evaluates candidate packages in target_pkgs.
    """
    backup_path = workspace_config.backup_path
    target_set = set(target_pkgs)
    wal_items = [
        item
        for item in filter_candidate_package_dirs(backup_path)
        if (not target_set or item.name in target_set) and check_has_package_wal_dir(item)
    ]
    if not wal_items:
        return []

    install_path = workspace_config.install_path
    registry_path = install_path / "state.toml"
    registry = state_registry if state_registry is not None else load_state_registry(registry_path)
    if not registry.packages:
        logger.warning(
            f"⚠️  State registry at '{registry_path}' is empty or missing. "
            f"Proceeding with empty state registry for WAL purge."
        )

    rollback_eligible_pkgs = {
        pkg for pkg, _ in registry.get_rollback_eligible_packages(install_base=install_path)
    }

    purged_pkgs = [
        item.name for item in wal_items
        if item.name not in rollback_eligible_pkgs
    ]
    if not purged_pkgs:
        return []

    if dry_run:
        logger.log(
            log_level,
            f"🔍 [DRY RUN] Would purge redundant WAL folder(s) from backup database: {', '.join(purged_pkgs)}",
        )
    else:
        logger.log(
            log_level,
            f"🗑️  [PURGE] Removing redundant WAL folder(s) from backup database: {', '.join(purged_pkgs)}",
        )
        for pkg in purged_pkgs:
            pkg_sudo = registry.packages[pkg].sudo if pkg in registry.packages else False
            clear_package_wal(backup_path / pkg, sudo=pkg_sudo)

    return purged_pkgs


def run_primitive_9_purge_workspace_garbage(
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
    flags: Optional[HookExecFlags] = None,
) -> GcResult:
    """
    Identifies and removes garbage from the drift workspace databases.
    1. Uninstalls orphan packages (present in state but disabled in config).
    2. Removes package folders in render/ and install/ that are disabled, missing from source, or lack config.
    3. Removes redundant backup/<pkg>/wal/ folders for packages not in an uncommitted/rollback-eligible state.
    """
    # --- Part 1: Orphan Package Uninstallation ---
    # We let run_primitive_7_uninstall_packages handle orphan identification if package_names is empty
    uninstalled_orphans = run_primitive_7_uninstall_packages(
        workspace_config, 
        package_names=(), 
        options=UninstallOptions(force=True, dry_run=dry_run, flags=flags),
    )
    if uninstalled_orphans.status != "SUCCESS":
        raise RuntimeError(uninstalled_orphans.error_message or "Garbage collection orphan uninstallation failed.")

    # --- Part 1b: Purge Ghost Packages from State Registry ---
    # Registered packages whose directory in install/ is missing
    state_file = workspace_config.install_path / "state.toml"
    state_registry = load_state_registry(state_file)
    ghost_packages = [
        pkg for pkg in state_registry.packages
        if not (workspace_config.install_path / pkg).is_dir()
    ]
    if ghost_packages:
        for pkg in ghost_packages:
            logger.warning(
                f"⚠️  [GC] Package directory missing in install repo for '{pkg}'. "
                f"Removing ghost entry from state registry."
            )
            state_registry.remove_package(pkg)
        if not dry_run:
            state_registry.save()

    # --- Part 2: Database Folder Purge (Disabled packages, zombie folders, redundant WALs) ---
    # Purge render/
    render_zombies = purge_render_folders(
        workspace_config, 
        dry_run=dry_run
    )
    
    # Purge install/
    install_zombies = purge_install_folders(
        workspace_config,
        state_registry=state_registry,
        dry_run=dry_run,
    )

    # Purge redundant backup/<pkg>/wal/ folders
    purged_wal_pkgs = purge_redundant_wal_folders(
        workspace_config,
        state_registry=state_registry,
        dry_run=dry_run,
    )

    render_commit_msg: Optional[str] = None
    install_commit_msg: Optional[str] = None

    # --- Part 3: Commit Database Changes ---
    if not dry_run:
        if render_zombies:
            fld_word = "folder" if len(render_zombies) == 1 else "folders"
            render_commit_msg = f"GC Purge: Removed {fld_word} {', '.join(render_zombies)}"
            commit_repo_changes(
                workspace_config.render_path,
                render_commit_msg,
                target_pkgs=render_zombies,
                repo_name="render repo"
            )
        if install_zombies or ghost_packages:
            purge_descs = []
            if install_zombies:
                fld_word = "folder" if len(install_zombies) == 1 else "folders"
                purge_descs.append(f"{fld_word} {', '.join(install_zombies)}")
            if ghost_packages:
                pkg_word = "package" if len(ghost_packages) == 1 else "packages"
                purge_descs.append(f"ghost {pkg_word} {', '.join(ghost_packages)}")
            install_commit_msg = f"GC Purge: Removed {'; '.join(purge_descs)}"
            targets = list(install_zombies) + list(ghost_packages)
            commit_repo_changes(
                workspace_config.install_path,
                install_commit_msg,
                target_pkgs=targets,
                repo_name="install repo"
            )
    
    if (
        not uninstalled_orphans
        and not render_zombies
        and not install_zombies
        and not ghost_packages
        and not purged_wal_pkgs
    ):
        logger.info("✨ Workspace is clean. No garbage detected.")

    return GcResult(
        command="gc",
        status="SUCCESS",
        dry_run=dry_run,
        uninstalled_orphans=list(uninstalled_orphans),
        purged_render_zombies=render_zombies,
        purged_install_zombies=install_zombies,
        purged_wal_packages=purged_wal_pkgs,
        render_commit_message=render_commit_msg,
        install_commit_message=install_commit_msg
    )
