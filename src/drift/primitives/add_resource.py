"""Primitive 11: Resource Import (Add files/folders to package).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Pre-flight Preparation & Planning (Read-Only except prepare_source hook):
        prepare_add_resources(workspace_config, package_name, import_paths, dry_run=False, flags=None) [Layer 4]
            - Package Source & Path Existence Validation (assert_package_source_exists,
              assert_import_paths_exist [Layer 1])
            - Package Import Context Resolution (_resolve_and_reload_import_context [Layer 1]):
                * Resolves HookExecFlags (applying dry_run=True override when dry_run is active)
                * Loads PackageConfig.from_source_dir when check_has_source_package_config is True
                * Triggers PackageHooks.trigger_prepare_source and reloads PackageConfig if dynamic
            - Ignore Rules Resolution (DriftIgnore.load_from_dir)
            - Worklist Resolution (generate_import_worklist [Layer 2])
            - Global Conflict Assertion (assert_no_import_conflicts [Layer 2])
            - Plan Compilation (plan_add_resources [Layer 3])
            -> Returns AddResourcePlan(package, drift_root, source_directory, target_directory, actions, dry_run)

    2. Resource Import Execution (State-Mutating / Simulated):
        execute_add_resources(workspace_config, plan: AddResourcePlan) [Layer 4]
            - If no actions -> returns empty AddResourceResult
            - If dry_run -> simulates imports, logs operations, performs zero filesystem mutations
            - If live -> executes execute_delivery_actions with FileActionExecutionContext
            -> Returns AddResourceResult(command="add", status="SUCCESS", package=plan.package, imported_files=..., dry_run=plan.dry_run, plan=plan)

    3. Public Composite Primitive Entry Point:
        run_primitive_11_add_resources(workspace_config, package_name, import_paths, dry_run=False, flags=None) [Layer 5]
            = prepare_add_resources >> execute_add_resources

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Pre-flight Verification & Context Resolution
        assert_package_source_exists
        assert_import_paths_exist
        _resolve_and_reload_import_context
    Layer 2: Worklist Resolution & Conflict Detection
        ScopedPackageIgnore
        resolve_single_import_worklist
        generate_import_worklist
        check_import_conflict
        assert_no_import_conflicts
    Layer 3: Plan Compilation & Action Mapping
        plan_resource_import
        plan_add_resources
    Layer 4: Pipeline Sub-stages (Preparation & Execution)
        prepare_add_resources
        execute_add_resources
    Layer 5: Public Composite Primitive Entry Point
        run_primitive_11_add_resources
===============================================================================
"""

from itertools import chain, starmap
import logging
from pathlib import Path
from typing import List, Optional, Tuple, Sequence

from ..config.workspace_config import WorkspaceConfig
from ..config.package_config import PackageConfig
from ..config.render_engine_config import RenderEngineRegistry
from ..core.file_action import (
    FileActionExecutionContext,
    FileActionType,
    FileAction,
    NormalFileAction,
    execute_delivery_actions,
)
from ..models import (
    AddResourceResult,
    AddResourcePlan,
)
from ..utils.func_utils import branch, when_not_none
from ..utils.path_utils import (
    decode_dot_prefix,
    is_relative_to,
    to_relative_posix,
)
from ..core.ignore import DriftIgnore, IgnoreHandler
from ..core.constants import DirMode
from ..core.folder_diff import list_folder_paths
from ..hooks.lifecycle_hooks import HookExecFlags
from ..config.package_loader import check_has_source_package_config

logger = logging.getLogger(__name__)


# =============================================================================
# Layer 1: Pre-flight Verification & Context Resolution
# =============================================================================

def assert_package_source_exists(workspace_config: WorkspaceConfig, package_name: str) -> Path:
    """Validates that the source directory for a package exists, raising FileNotFoundError otherwise."""
    src_pkg_dir = workspace_config.source_path / package_name
    if not src_pkg_dir.exists():
        raise FileNotFoundError(f"Package '{package_name}' source directory not found: {src_pkg_dir.as_posix()}")
    return src_pkg_dir


def assert_import_paths_exist(import_paths: Sequence[Path]) -> None:
    """Validates that every requested import path exists on disk (or is a symlink) before hooks run."""
    first_missing = next(filter(lambda p: not (p.exists() or p.is_symlink()), import_paths), None)
    if first_missing is not None:
        raise FileNotFoundError(f"Import path does not exist: '{first_missing.as_posix()}'")


def _resolve_and_reload_import_context(
    workspace_config: WorkspaceConfig,
    src_pkg_dir: Path,
    flags: Optional[HookExecFlags] = None,
    dry_run: bool = False,
) -> Tuple[Path, Path, RenderEngineRegistry]:
    """Resolves target context and optionally triggers prepare_source and reloads the PackageConfig."""
    resolved_flags = HookExecFlags.resolve(
        flags,
        settings=workspace_config.settings,
        override=branch(dry_run, lambda: HookExecFlags(dry_run=True), lambda: None),
    )
    pkg_config: Optional[PackageConfig] = None
    
    if check_has_source_package_config(workspace_config, src_pkg_dir):
        pkg_config = PackageConfig.from_source_dir(
            package_dir=src_pkg_dir,
            workspace_config=workspace_config,
            dry_run=resolved_flags.dry_run,
            silent=True,
        )
        
    if pkg_config is not None:
        pkg_config.hooks.trigger_prepare_source(
            render_cache=workspace_config.render_cache,
            flags=resolved_flags,
        )
        # Reload to capture any mutations made by prepare_source
        pkg_config = PackageConfig.from_source_dir(
            package_dir=src_pkg_dir,
            workspace_config=workspace_config,
            dry_run=resolved_flags.dry_run,
            silent=True,
        )
        return (
            pkg_config.get_source_directory_to_render(),
            pkg_config.get_target_directory().resolve(),
            pkg_config.get_render_engines(),
        )

    return (
        src_pkg_dir,
        workspace_config.default_target_path.resolve(),
        workspace_config.render_engine_configs,
    )


# =============================================================================
# Layer 2: Worklist Resolution & Conflict Detection
# =============================================================================

class ScopedPackageIgnore(IgnoreHandler):
    """Scoped ignore handler that offsets paths by repository prefix to match package-root rules."""

    def __init__(self, base_ignore: IgnoreHandler, repo_prefix: Path) -> None:
        self._base_ignore = base_ignore
        self._repo_prefix = repo_prefix

    def match_path(self, rel_path: Path, is_dir: bool = False) -> bool:
        return self._base_ignore.match_path(self._repo_prefix / rel_path, is_dir=is_dir)


def resolve_single_import_worklist(
    target_directory: Path,
    import_path: Path,
    ignore_handler: IgnoreHandler,
) -> List[Tuple[Path, Path]]:
    """Resolves a single import path (file or folder) into concrete (system_abs, rel_target) pairs."""
    abs_import = import_path.resolve()
    if not abs_import.exists():
        raise FileNotFoundError(f"Import path does not exist: {import_path.as_posix()}")

    if not is_relative_to(abs_import, target_directory):
        raise ValueError(
            f"Import path '{abs_import.as_posix()}' is not inside package target directory '{target_directory.as_posix()}'"
        )

    rel_root_target = abs_import.relative_to(target_directory)
    repo_prefix = decode_dot_prefix(rel_root_target)
    scoped_ignore = ScopedPackageIgnore(ignore_handler, repo_prefix)

    file_paths = list_folder_paths(
        abs_import,
        ignore_handler=scoped_ignore,
        resolve_symlinks=True,
        translate_mode="reverse",
        dir_mode=DirMode.NO_DIR,
    )

    return list(map(
            lambda rel_path: (
                abs_import / rel_path,
                rel_root_target / rel_path,
            ),
            file_paths,
        ))


def generate_import_worklist(
    target_directory: Path,
    import_paths: Sequence[Path],
    ignore_handler: IgnoreHandler,
) -> List[Tuple[Path, Path]]:
    """Generates a combined list of (absolute_source_path, target_relative_path) across all import paths."""
    return list(chain.from_iterable(
            map(lambda path: resolve_single_import_worklist(target_directory, path, ignore_handler),
                import_paths)
        ))


def check_import_conflict(
    render_engines: RenderEngineRegistry,
    src_dir_to_render: Path,
    src_on_system: Path,
    rel_target: Path,
) -> Optional[Tuple[Path, Path]]:
    """
    Checks if a single import path conflicts with existing source templates/files.
    returns Tuple[absolute_source_path, conflicting_template_path] if conflict exists, else None.
    """
    match = render_engines.find_conflict_in_source_dir(src_dir_to_render, rel_target)
    return when_not_none(match, lambda m: (src_on_system, m.path))


def assert_no_import_conflicts(
    drift_root: Path,
    render_engines: RenderEngineRegistry,
    src_dir_to_render: Path,
    worklist: Sequence[Tuple[Path, Path]],
) -> None:
    """Validates that no imported resource conflicts with an existing template or blocking file."""
    conflicts: List[Tuple[Path, Path]] = list(filter(None, starmap(
                lambda src, rel_tgt: check_import_conflict(render_engines, src_dir_to_render, src, rel_tgt),
                worklist,
            )))
    if conflicts:
        conflict_msgs: Tuple[str, ...] = tuple(starmap(
                lambda src_on_system, conflict_path: (
                    f"Conflict detected: '{src_on_system.as_posix()}' would overwrite existing source "
                    f"'{to_relative_posix(conflict_path, drift_root)}'"
                ),
                conflicts,
            ))
        raise RuntimeError("\n".join(conflict_msgs))


# =============================================================================
# Layer 3: Plan Compilation & Action Mapping
# =============================================================================

def plan_resource_import(
    src_dir_to_render: Path,
    src_on_system: Path,
    rel_target: Path,
) -> NormalFileAction:
    """Compiles a single planned resource import action."""
    rel_src = decode_dot_prefix(rel_target)
    dest_path = src_dir_to_render / rel_src
    return NormalFileAction(
        action_type=FileActionType.CREATE_COPY,
        src_path=src_on_system,
        dst_path=dest_path,
        reason="Resource import",
    )


def plan_add_resources(
    package_name: str,
    drift_root: Path,
    source_directory: Path,
    target_directory: Path,
    worklist: Sequence[Tuple[Path, Path]],
    dry_run: bool = False,
) -> AddResourcePlan:
    """Compiles the declarative import plan containing all planned resource import actions."""
    planned_actions: List[FileAction] = list(
        starmap(
            lambda src, rel_tgt: plan_resource_import(source_directory, src, rel_tgt),
            worklist,
        )
    )
    return AddResourcePlan(
        package=package_name,
        drift_root=drift_root,
        source_directory=source_directory,
        target_directory=target_directory,
        actions=planned_actions,
        dry_run=dry_run,
    )


# =============================================================================
# Layer 4: Pipeline Sub-stages (Preparation & Execution)
# =============================================================================

def prepare_add_resources(
    workspace_config: WorkspaceConfig,
    package_name: str,
    import_paths: Sequence[Path],
    dry_run: bool = False,
    flags: Optional[HookExecFlags] = None,
) -> AddResourcePlan:
    """
    Pre-flight preparation and planning sub-stage for resource imports (Read-Only).

    1. Validates that the package source directory exists.
    2. Triggers prepare_source lifecycle hook.
    3. Resolves source render directory, target directory, render engines, and ignore rules.
    4. Compiles the global worklist of files to import.
    5. Asserts that no imported file conflicts with existing templates or blocking paths.
    6. Returns an AddResourcePlan.
    """
    effective_dry_run = dry_run or bool(when_not_none(flags, lambda f: f.dry_run))
    src_pkg_dir = assert_package_source_exists(workspace_config, package_name)

    # Validate hook-independent path existence before running prepare_source so typos fail fast
    # without mutating src/<pkg>/, then compile worklist against the post-hook target_directory.
    assert_import_paths_exist(import_paths)

    src_dir_to_render, target_directory, render_engines = _resolve_and_reload_import_context(
        workspace_config, src_pkg_dir, flags=flags, dry_run=effective_dry_run
    )
    ignore_handler = DriftIgnore.load_from_dir(src_pkg_dir, is_source=True)
    worklist = generate_import_worklist(target_directory, import_paths, ignore_handler)

    assert_no_import_conflicts(
        drift_root=workspace_config.drift_root,
        render_engines=render_engines,
        src_dir_to_render=src_dir_to_render,
        worklist=worklist,
    )

    return plan_add_resources(
        package_name=package_name,
        drift_root=workspace_config.drift_root,
        source_directory=src_dir_to_render,
        target_directory=target_directory,
        worklist=worklist,
        dry_run=effective_dry_run,
    )


def execute_add_resources(
    workspace_config: WorkspaceConfig,
    plan: AddResourcePlan,
) -> AddResourceResult:
    """
    Physical execution and state synchronization sub-stage for resource imports.

    If plan.dry_run is True, logs simulation details and performs zero filesystem mutations.
    Otherwise, executes planned actions using execute_delivery_actions.
    """
    if not plan.actions:
        logger.info(f"No resources to import into '{plan.package}'.")
        return AddResourceResult(
            command="add",
            status="SUCCESS",
            package=plan.package,
            imported_files=[],
            dry_run=plan.dry_run,
            plan=plan,
        )

    imported_files: List[str] = list(map(
            lambda action: action.src_path.as_posix(),  # type: ignore[union-attr]
            filter(lambda action: action.src_path is not None, plan.actions),
        ))

    if plan.dry_run:
        tuple(map(
                lambda action: logger.info(
                    f"🔍 [DRY RUN] Would import '{when_not_none(action.src_path, lambda p: p.as_posix())}' "
                    f"to '{when_not_none(action.dst_path, lambda p: to_relative_posix(p, workspace_config.drift_root))}'"
                ),
                plan.actions,
            ))
        return AddResourceResult(
            command="add",
            status="SUCCESS",
            package=plan.package,
            imported_files=imported_files,
            dry_run=True,
            plan=plan,
        )

    def _log_live_import(action: FileAction) -> None:
        rel_dest = when_not_none(action.dst_path, lambda p: to_relative_posix(p, workspace_config.drift_root))
        logger.info(f"📥 Importing: {when_not_none(action.src_path, lambda p: p.as_posix())}")
        logger.debug(f"   -> {rel_dest}")

    tuple(map(_log_live_import, plan.actions))

    context = FileActionExecutionContext(
        sudo=False,
        resolve_symlinks=False,
    )
    execute_delivery_actions(context, plan.actions)

    logger.info(f"✨ Successfully imported {len(plan.actions)} file(s) into package '{plan.package}'.")
    return AddResourceResult(
        command="add",
        status="SUCCESS",
        package=plan.package,
        imported_files=imported_files,
        dry_run=False,
        plan=plan,
    )


# =============================================================================
# Layer 5: Public Composite Primitive Entry Point
# =============================================================================

def run_primitive_11_add_resources(
    workspace_config: WorkspaceConfig,
    package_name: str,
    import_paths: Sequence[Path],
    dry_run: bool = False,
    flags: Optional[HookExecFlags] = None,
) -> AddResourceResult:
    """
    Public composite primitive entry point for importing resources into a package.
    Decomposed into: prepare_add_resources >> execute_add_resources.
    """
    plan = prepare_add_resources(
        workspace_config=workspace_config,
        package_name=package_name,
        import_paths=import_paths,
        dry_run=dry_run,
        flags=flags,
    )
    return execute_add_resources(workspace_config, plan)
