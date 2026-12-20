"""Single-Package Drift Adoption Execution and Status Derivation (Layer 4).

Architecture & Call Chain Overview:
===================================
Executes a `PackageAdoptPlan` for a single package, staging converged and adopted
paths in the `install/` repository index and deriving the 5-state `AdoptStatus`:

1. Status Derivation:
   - `_derive_package_adopt_status`: Maps `(has_drifts, has_adopted_changes, has_unresolved_files)`
     to `AdoptStatus`.
   - `_derive_adopt_result_status`: Aggregates `PackageAdoptResult` statuses into a
     workspace-wide `AdoptStatus`.
2. Exact Index Leaf Resolution & Converged Staging:
   - `_check_is_git_index_tracked`: Verifies exact leaf membership in `install/`'s Git index.
   - `_resolve_stage_path_for_entry`: Maps empty-dir / deleted-`.drift_keep` paths to their exact index leaf.
   - `_stage_resolved_paths`: Stages exact leaf paths via literal-pathspec `git add` / non-recursive `git rm --cached`.
   - `stage_converged_package_drifts`: Stages `plan.converged_files` in `install/<pkg>/`.
   - `_dry_run_package_adopt`: Produces a simulated `PackageAdoptResult` without mutations.
3. Single-Package Execution:
   - `execute_package_adopt`: Triggers `prepare_source` hook (if not already run during pre-render),
     dispatches additions, deletions, renames, and modifications through Layer 3 handlers,
     and stages resolved paths in `install/`.
   - `adopt_one_package_drifts`: Plans and executes (or dry-runs) adoption for a single package.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import List, Optional, Sequence

from ..config.package_config import PackageConfig
from ..config.workspace_config import WorkspaceConfig
from ..core.constants import DRIFT_KEEP_FILE_NAME
from ..core.exceptions import SafeguardError
from ..models.adopt_models import (
    AdoptOptions,
    AdoptStatus,
    ItemAdoptOutcome,
    PackageAdoptPlan,
    PackageAdoptResult,
    get_rename_patch_key,
)
from ..utils.file_inspect import is_concrete_dir
from ..utils.func_utils import branch, partition
from ..utils.process_utils import run_command
from .adopt_handlers import (
    handle_single_addition,
    handle_single_deletion,
    handle_single_modification,
    handle_single_rename,
)
from .adopt_plan import load_source_package_config, plan_package_adopt

logger = logging.getLogger(__name__)


def _derive_package_adopt_status(
    has_drifts: bool,
    has_adopted_changes: bool,
    has_unresolved_files: bool,
) -> AdoptStatus:
    """Derives the 5-state AdoptStatus for a single package."""
    if not has_drifts:
        return AdoptStatus.UP_TO_DATE
    if has_adopted_changes and not has_unresolved_files:
        return AdoptStatus.SUCCESS
    if has_adopted_changes and has_unresolved_files:
        return AdoptStatus.PARTIAL
    return AdoptStatus.SKIPPED


def _derive_adopt_result_status(package_results: Sequence[PackageAdoptResult]) -> AdoptStatus:
    """Derives the aggregate 5-state AdoptStatus across all packages."""
    if any(p.status == AdoptStatus.FAILED for p in package_results):
        return AdoptStatus.FAILED
    if not package_results or all(p.status == AdoptStatus.UP_TO_DATE for p in package_results):
        return AdoptStatus.UP_TO_DATE
    any_adopted = any(p.has_adopted_changes for p in package_results)
    any_unresolved = any(p.has_unresolved_files for p in package_results)
    if any_adopted and not any_unresolved:
        return AdoptStatus.SUCCESS
    if any_adopted and any_unresolved:
        return AdoptStatus.PARTIAL
    return AdoptStatus.SKIPPED


def _check_is_git_index_tracked(install_base: Path, rel_repo_path: Path) -> bool:
    """Returns True when `rel_repo_path` is tracked as an exact file entry in `install_base`'s Git index."""
    target = rel_repo_path.as_posix()
    res = run_command(
        [
            "git",
            "--literal-pathspecs",
            "-C",
            install_base.as_posix(),
            "ls-files",
            "--",
            target,
        ],
        text=True,
        check=False,
        suppress_output=True,
    )
    if res.returncode != 0:
        return False
    return target in res.stdout.splitlines()


def _resolve_stage_path_for_entry(
    install_base: Path,
    pkg: str,
    install_pkg_dir: Path,
    rel_path: Path,
) -> Path:
    """Maps a planned addition/deletion path back to its exact Git index leaf (preserving `.drift_keep`)."""
    candidate = install_pkg_dir / rel_path
    if is_concrete_dir(candidate):
        return rel_path / DRIFT_KEEP_FILE_NAME
    # Non-recursive `git rm --cached` requires the exact index leaf path, so map deleted
    # empty-dir stubs back to `<rel>/.drift_keep` when the directory itself is not a tracked file.
    if not candidate.exists() and not candidate.is_symlink():
        keep_rel = rel_path / DRIFT_KEEP_FILE_NAME
        if not _check_is_git_index_tracked(install_base, Path(pkg) / rel_path) and _check_is_git_index_tracked(
            install_base, Path(pkg) / keep_rel
        ):
            return keep_rel
    return rel_path


def _stage_resolved_paths(install_base: Path, pkg: str, paths: Sequence[Path]) -> bool:
    """Stages exact leaf paths via literal-pathspec git add / non-recursive git rm --cached."""
    if not paths:
        return True

    pkg_dir = install_base / pkg
    existing_paths, missing_paths = partition(
        lambda p: (pkg_dir / p).exists() or (pkg_dir / p).is_symlink(),
        paths,
    )

    def _run_stage_cmd(git_args: Sequence[str], group: Sequence[Path], label: str) -> bool:
        if not group:
            return True
        stage_args = [(Path(pkg) / p).as_posix() for p in group]
        res = run_command(
            ["git", "--literal-pathspecs", "-C", install_base.as_posix(), *git_args, "--", *stage_args],
            text=True,
            check=False,
            suppress_output=True,
        )
        if res.returncode != 0:
            logger.warning(f"Staging {label} for '{pkg}' failed: {res.stderr.strip()}")
            return False
        return True

    add_ok = _run_stage_cmd(("add",), existing_paths, "adopted additions/modifications")
    rm_ok = _run_stage_cmd(("rm", "--cached", "--ignore-unmatch", "-q"), missing_paths, "adopted deletions")
    return add_ok and rm_ok


def stage_converged_package_drifts(
    workspace_config: WorkspaceConfig,
    plan: PackageAdoptPlan,
) -> List[Path]:
    """Stages planned converged_files for a single package in install/<pkg>/."""
    if not plan.converged_files:
        return []

    if not _stage_resolved_paths(workspace_config.install_path, plan.package, plan.converged_files):
        return []

    logger.info(
        f"✨ Auto-resolved {len(plan.converged_files)} converged file(s) in '{plan.package}': "
        f"{', '.join(p.as_posix() for p in plan.converged_files)}"
    )
    return list(plan.converged_files)


def _dry_run_package_adopt(pkg_plan: PackageAdoptPlan) -> PackageAdoptResult:
    """Builds a pure simulated PackageAdoptResult for a single package in dry-run mode."""
    if not pkg_plan.has_drifts:
        return PackageAdoptResult(
            package=pkg_plan.package,
            status=AdoptStatus.UP_TO_DATE,
            dry_run=True,
            plan=pkg_plan,
        )
    return PackageAdoptResult(
        package=pkg_plan.package,
        adopted_additions=[p.as_posix() for p in pkg_plan.additions],
        adopted_deletions=[p.as_posix() for p in pkg_plan.deletions],
        adopted_modifications=[p.as_posix() for p in pkg_plan.modifications],
        adopted_renames=[f"{old.as_posix()} -> {new.as_posix()}" for old, new in pkg_plan.renames],
        adopted_converged=[p.as_posix() for p in pkg_plan.converged_files],
        status=AdoptStatus.SUCCESS,
        dry_run=True,
        plan=pkg_plan,
    )


def execute_package_adopt(
    workspace_config: WorkspaceConfig,
    plan: PackageAdoptPlan,
    options: Optional[AdoptOptions] = None,
) -> PackageAdoptResult:
    """Executes adoption for a single PackageAdoptPlan, reconciling source files and staging adopted paths.

    Planned converged_files are staged directly without mutating src/, while divergent additions,
    deletions, renames, and modifications are reconciled into src/ and then staged.

    Note:
        This function stages resolved/adopted files ('git add -- <resolved_paths>') in the install/
        repository index, but does NOT commit them. Committing staged changes is performed at
        Layer 5 orchestration (e.g. execute_adopt) or via commit_staged_repo_changes.
    """
    opts = options or AdoptOptions()
    if not plan.has_drifts:
        logger.info(f"✨ Package '{plan.package}' has no drifts.")
        return PackageAdoptResult(
            package=plan.package,
            status=AdoptStatus.UP_TO_DATE,
            plan=plan,
        )

    adopted_converged: List[str] = [p.as_posix() for p in plan.converged_files]
    adopted_additions: List[str] = []
    adopted_deletions: List[str] = []
    adopted_renames: List[str] = []
    adopted_modifications: List[str] = []
    skipped_files: List[str] = []
    conflicted_files: List[str] = []
    resolved_paths: List[Path] = list(plan.converged_files)

    if plan.converged_files:
        logger.info(
            f"✨ Auto-resolved {len(plan.converged_files)} converged file(s) in '{plan.package}': "
            f"{', '.join(p.as_posix() for p in plan.converged_files)}"
        )

    if plan.has_divergent_drifts:
        if plan.src_pkg_dir is None or plan.src_dir_to_render is None or plan.install_pkg_dir is None:
            raise ValueError(
                f"PackageAdoptPlan for '{plan.package}' requires non-None src_pkg_dir, "
                "src_dir_to_render, and install_pkg_dir to execute divergent drifts."
            )
        src_pkg_dir = plan.src_pkg_dir
        src_dir_to_render = plan.src_dir_to_render
        install_pkg_dir = plan.install_pkg_dir

        if not plan.prepare_source_already_triggered:
            pkg_config = load_source_package_config(workspace_config, src_pkg_dir, dry_run=opts.dry_run)
            if pkg_config is not None:
                pkg_config.hooks.trigger_prepare_source(
                    render_cache=workspace_config.render_cache,
                    flags=opts.get_hook_flags(settings=workspace_config.settings),
                )
                # prepare_source may have dynamically generated source templates or hooks,
                # invalidating the pre-computed patches and render_engines.
                # However, re-planning a dirty repo interactively drops user out of the flow.
                # Since prepare_source is strictly for side-effects before render, and plan
                # already ran against the pre-hook state, we proceed with the existing plan.
                # (A full fix would decouple plan generation to occur strictly after hooks,
                # but deploy/render already triggers prepare_source before plan natively).

        for rel_path in plan.additions:
            outcome = handle_single_addition(
                plan.render_engines,
                src_pkg_dir,
                src_dir_to_render,
                install_pkg_dir,
                rel_path,
                opts.interactive,
            )
            if outcome == ItemAdoptOutcome.ADOPTED:
                adopted_additions.append(rel_path.as_posix())
                resolved_paths.append(
                    _resolve_stage_path_for_entry(workspace_config.install_path, plan.package, install_pkg_dir, rel_path)
                )
            elif outcome == ItemAdoptOutcome.CONFLICT:
                conflicted_files.append(rel_path.as_posix())
            else:
                skipped_files.append(rel_path.as_posix())

        for rel_path in plan.deletions:
            outcome = handle_single_deletion(
                plan.render_engines,
                src_dir_to_render,
                rel_path,
                opts.interactive,
            )
            if outcome == ItemAdoptOutcome.ADOPTED:
                adopted_deletions.append(rel_path.as_posix())
                resolved_paths.append(
                    _resolve_stage_path_for_entry(workspace_config.install_path, plan.package, install_pkg_dir, rel_path)
                )
            elif outcome == ItemAdoptOutcome.CONFLICT:
                conflicted_files.append(rel_path.as_posix())
            else:
                skipped_files.append(rel_path.as_posix())

        for old_rel_path, new_rel_path in plan.renames:
            rename_key = get_rename_patch_key(old_rel_path, new_rel_path)
            rename_patch = plan.mod_patches.get(rename_key)
            if rename_patch is None:
                raise SafeguardError(
                    f"Missing precomputed AdoptPatch for rename '{old_rel_path.as_posix()} -> {new_rel_path.as_posix()}' "
                    f"in package '{plan.package}'."
                )
            outcome = handle_single_rename(
                plan.render_engines,
                src_dir_to_render,
                old_rel_path,
                new_rel_path,
                rename_patch,
                opts.interactive,
                opts.accept_conflicts,
            )
            if outcome == ItemAdoptOutcome.ADOPTED:
                adopted_renames.append(f"{old_rel_path.as_posix()} -> {new_rel_path.as_posix()}")
                resolved_paths.append(old_rel_path)
                resolved_paths.append(new_rel_path)
            elif outcome == ItemAdoptOutcome.CONFLICT:
                conflicted_files.append(old_rel_path.as_posix())
                conflicted_files.append(new_rel_path.as_posix())
            else:
                skipped_files.append(old_rel_path.as_posix())
                skipped_files.append(new_rel_path.as_posix())

        for rel_path in plan.modifications:
            key = rel_path.as_posix()
            mod_patch = plan.mod_patches.get(key)
            if mod_patch is None:
                raise SafeguardError(
                    f"Missing precomputed AdoptPatch for modification '{rel_path.as_posix()}' "
                    f"in package '{plan.package}'."
                )
            outcome = handle_single_modification(
                plan.render_engines,
                src_dir_to_render,
                install_pkg_dir,
                rel_path,
                mod_patch,
                opts.interactive,
                opts.accept_conflicts,
            )
            if outcome == ItemAdoptOutcome.ADOPTED:
                adopted_modifications.append(rel_path.as_posix())
                resolved_paths.append(rel_path)
            elif outcome == ItemAdoptOutcome.CONFLICT:
                conflicted_files.append(rel_path.as_posix())
            else:
                skipped_files.append(rel_path.as_posix())

    staging_success = True
    if resolved_paths:
        staging_success = _stage_resolved_paths(workspace_config.install_path, plan.package, resolved_paths)

    has_adopted = bool(resolved_paths)
    has_unresolved = bool(skipped_files or conflicted_files)
    status = branch(
        staging_success,
        lambda: _derive_package_adopt_status(
            has_drifts=plan.has_drifts,
            has_adopted_changes=has_adopted,
            has_unresolved_files=has_unresolved,
        ),
        has_adopted,
        lambda: AdoptStatus.PARTIAL,
        lambda: AdoptStatus.FAILED,
    )
    return PackageAdoptResult(
        package=plan.package,
        adopted_additions=adopted_additions,
        adopted_modifications=adopted_modifications,
        adopted_deletions=adopted_deletions,
        adopted_renames=adopted_renames,
        adopted_converged=adopted_converged,
        skipped_files=skipped_files,
        conflicted_files=conflicted_files,
        status=status,
        plan=plan,
    )


def adopt_one_package_drifts(
    workspace_config: WorkspaceConfig,
    pkg: str,
    options: Optional[AdoptOptions] = None,
) -> PackageAdoptResult:
    """Adopts drifts for a single package using decoupled plan and execution phases.

    Note:
        adopt_one_package_drifts does NOT commit the install/ repo; it only reconciles source files
        and stages adopted paths in the install/ repository index. Committing staged changes is
        the responsibility of Layer 5 orchestration (execute_adopt / run_primitive_adopt_drifts)
        or explicit commit helpers (commit_staged_repo_changes).
    """
    opts = options or AdoptOptions()
    plan = plan_package_adopt(
        workspace_config,
        pkg,
        skip_patches=opts.skip_patches,
        force=opts.force,
    )
    return branch(
        opts.dry_run,
        lambda: _dry_run_package_adopt(plan),
        lambda: execute_package_adopt(
            workspace_config=workspace_config,
            plan=plan,
            options=opts,
        ),
    )
