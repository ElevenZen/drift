"""Feature implementation for repairing a damaged or partially-initialized drift workspace.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Workspace Repair Orchestration:
        repair_drift_workspace(drift_root, dry_run=False) -> List[str] [Layer 3]
            - Step 1: Workspace Config (Fail-Fast Foundation) [Layer 1]
                * repair_workspace_config(drift_root, dry_run=False) -> Tuple[List[str], WorkspaceConfig]
                    - Migrates legacy filenames (drift.toml -> drift_workspace.toml)
                    - Generates default configuration and local override template if missing
                    - Validates & loads WorkspaceConfig (raises ConfigError immediately if broken)
            - Step 2: Component Repair Steps (Require WorkspaceConfig) [Layer 2]
                * repair_core_directories(drift_root, workspace_config, dry_run=False)
                * repair_gitignore(drift_root, workspace_config, dry_run=False)
                * repair_render_repo(drift_root, workspace_config, dry_run=False)
                * repair_install_repo(drift_root, workspace_config, dry_run=False)
                * repair_internal_gitignores(drift_root, workspace_config, dry_run=False)
                * repair_state_registry(drift_root, workspace_config, dry_run=False)
                * repair_secrets_env(drift_root, workspace_config, dry_run=False)
                * repair_engine_inputs(drift_root, workspace_config, dry_run=False)
                * repair_package_metadata_structure(drift_root, workspace_config, dry_run=False)
                    - repair_repo_package_metadata(repo_dir, dry_run=False) [Layer 2] (for render/ and install/; commits migrated packages when tracked and not dry_run)
                        * migrate_one_package_metadata(repo_dir, pkg_dir, dry_run=False) -> Tuple[List[str], bool] [Layer 2]

    2. Result Formatting & Public Primitive Entry Point:
        build_repair_result(report, actions=(), dry_run=False, drift_root=None) -> RepairResult [Layer 3]
        run_primitive_14_repair_workspace(drift_root, dry_run=False) -> RepairResult [Layer 3]
            - Inspects health via check_existing_workspace_status(resolved_root, quiet=True)
            - Short-circuits via build_repair_result if already healthy
            - Executes repair_drift_workspace, re-checks health when not dry_run, and builds final RepairResult

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Foundation Config Repair (Step 1 - Fail Fast)
        repair_workspace_config
    Layer 2: Downstream Component Repair Handlers (Step 2 - Require WorkspaceConfig)
        repair_core_directories
        repair_gitignore
        repair_render_repo
        repair_install_repo
        repair_internal_gitignores
        repair_state_registry
        repair_secrets_env
        repair_engine_inputs
        migrate_one_package_metadata
        repair_repo_package_metadata
        repair_package_metadata_structure
    Layer 3: Pipeline Orchestration & Reporting
        repair_drift_workspace
        build_repair_result
        run_primitive_14_repair_workspace
===============================================================================
"""

import logging
from pathlib import Path
from typing import List, Iterable, Optional, Tuple

from ..core.exceptions import ConfigError
from ..models import RepairResult
from ..utils.func_utils import branch
from ..core.constants import (
    add_envst_path,
    add_envst_filename,
    CONFIG_DIR_NAME,
    WORKSPACE_CONFIG_FILE_NAME,
    WORKSPACE_CONFIG_LOCAL_FILE_NAME,
    SECRETS_ENV_FILE_NAME,
    STATE_REGISTRY_FILE_NAME,
    PACKAGE_CONFIG_FILE_NAME,
    PACKAGE_CONFIG_LOCAL_FILE_NAME,
    DRIFT_IGNORE_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    get_default_drift_workspace_toml_content,
    DEFAULT_DRIFT_WORKSPACE_LOCAL_TOML_CONTENT,
    get_default_secrets_env_content,
    get_default_mustache_content,
    get_default_jinja2_content,
    get_default_internal_gitignore_content,
    get_default_state_registry_content,
    DEFAULT_ROOT_GITIGNORE_ENTRIES,
    DEFAULT_INTERNAL_GITIGNORE_ENTRIES,
)
from .workspace_check import (
    ComponentStatus,
    WorkspaceHealthReport,
    check_existing_workspace_status,
    check_root_gitignore,
    check_render_repo,
    check_install_repo,
    check_render_gitignore,
    check_install_gitignore,
    check_state_registry,
    check_workspace_config,
)
from ..utils.git_utils import (
    git_init_repo,
    append_to_gitignore,
    commit_repo_changes,
    configure_repo_git_user,
    is_git_tracked,
    is_bare_repository,
)
from ..config.workspace_config import WorkspaceConfig
from ..utils.toml_utils import parse_toml

logger = logging.getLogger(__name__)


# =====================================================================
# Layer 1: Foundation Config Repair (Step 1 - Fail Fast)
# =====================================================================

def repair_workspace_config(
    drift_root: Path,
    dry_run: bool = False,
) -> Tuple[List[str], WorkspaceConfig]:
    """Repairs workspace configuration, renaming legacy config files or generating default if missing.

    Returns:
        A tuple of (actions_list, loaded_workspace_config).

    Raises:
        ConfigError: If workspace configuration is invalid and cannot be repaired/loaded.
    """
    actions: List[str] = []
    config_dir = drift_root / CONFIG_DIR_NAME
    config_file = config_dir / WORKSPACE_CONFIG_FILE_NAME
    local_config_file = config_dir / WORKSPACE_CONFIG_LOCAL_FILE_NAME

    # 1. Detect and rename legacy workspace configuration files in config/
    legacy_mappings = [
        ("drift.toml", WORKSPACE_CONFIG_FILE_NAME),
        ("drift.local.toml", WORKSPACE_CONFIG_LOCAL_FILE_NAME),
        ("drift.envst.toml", add_envst_filename(WORKSPACE_CONFIG_FILE_NAME)),
        ("drift.local.envst.toml", add_envst_filename(WORKSPACE_CONFIG_LOCAL_FILE_NAME)),
    ]

    # in dry-run mode, we cannot rename file, so we need to load legacy config files if they exist.
    use_legacy_main = False
    use_legacy_local = False

    for old_name, new_name in legacy_mappings:
        old_path = config_dir / old_name
        if not old_path.is_file():
            continue
        target_path = config_dir / new_name
        if target_path.exists():
            raise ConfigError(
                f"Cannot migrate legacy file '{CONFIG_DIR_NAME}/{old_name}': "
                f"Target configuration file '{CONFIG_DIR_NAME}/{new_name}' already exists. "
                f"Please manually inspect, merge, and remove '{CONFIG_DIR_NAME}/{old_name}'."
            )
        actions.append(f"Renamed legacy workspace configuration file '{CONFIG_DIR_NAME}/{old_name}' to '{CONFIG_DIR_NAME}/{new_name}'.")
        if not dry_run:
            config_dir.mkdir(parents=True, exist_ok=True)
            old_path.rename(target_path)
        else:
            if old_name in ('drift.toml', add_envst_filename('drift.toml')):
                use_legacy_main = True
            else:
                use_legacy_local = True

    # 2. Check if main workspace configuration needs to be generated or inspected
    config_res = check_workspace_config(drift_root, quiet=True, check_legacy=False)
    if config_res.status == ComponentStatus.NOT_FOUND:
        # check_workspace_config will return BROKEN if legacy main exists.
        actions.append(f"Generated default '{CONFIG_DIR_NAME}/{WORKSPACE_CONFIG_FILE_NAME}'.")
        if not dry_run:
            config_dir.mkdir(parents=True, exist_ok=True)
            config_file.write_text(get_default_drift_workspace_toml_content(), encoding="utf-8")
    elif config_res.status == ComponentStatus.BROKEN:
        raise ConfigError(
            f"Workspace configuration at '{CONFIG_DIR_NAME}/{WORKSPACE_CONFIG_FILE_NAME}' is invalid ({config_res.details}). "
            f"Manual inspection required."
        )

    # 3. Check and restore drift_workspace.local.toml template if missing
    local_config_files = [
        local_config_file,
        config_dir / add_envst_filename(WORKSPACE_CONFIG_LOCAL_FILE_NAME),
    ]
    local_config_occupied = any(f.exists() for f in local_config_files)
    if not local_config_occupied and not use_legacy_local:
        if not dry_run:
            config_dir.mkdir(parents=True, exist_ok=True)
            local_config_file.write_text(DEFAULT_DRIFT_WORKSPACE_LOCAL_TOML_CONTENT, encoding="utf-8")
        actions.append(f"Generated '{CONFIG_DIR_NAME}/{WORKSPACE_CONFIG_LOCAL_FILE_NAME}' template.")

    # 4. Load and validate WorkspaceConfig (quiet=True to suppress non-enabled package warning during repair)
    load_config_from = [
            config_dir / ('drift.toml' if use_legacy_main else WORKSPACE_CONFIG_FILE_NAME),
            config_dir / ('drift.local.toml' if use_legacy_local else WORKSPACE_CONFIG_LOCAL_FILE_NAME),
    ]
    try:
        if dry_run and not any(p.exists() or add_envst_path(p).exists() for p in load_config_from):
            ws_config = WorkspaceConfig.from_dict(
                parse_toml(get_default_drift_workspace_toml_content()),
                drift_root=drift_root,
                quiet=True,
            )
        else:
            ws_config = WorkspaceConfig.from_workspace_dir(
                drift_root,
                check_legacy=False,
                config_files_override=load_config_from,
                quiet=True,
            )
    except ConfigError:
        raise
    except Exception as e:
        raise ConfigError(f"Failed to load workspace configuration during repair: {e}") from e

    return actions, ws_config


# =====================================================================
# Layer 2: Downstream Component Repair Handlers (Step 2 - Require WorkspaceConfig)
# =====================================================================

def repair_core_directories(
    drift_root: Path,
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
) -> List[str]:
    """Repairs core workspace directories (src/ and config/)."""
    actions: List[str] = []
    src_dir = workspace_config.source_path
    config_dir = drift_root / CONFIG_DIR_NAME

    if not src_dir.exists():
        actions.append("Created missing 'src/' directory." if src_dir == drift_root / "src" else f"Created missing '{src_dir.name}/' directory.")
        if not dry_run:
            src_dir.mkdir(parents=True, exist_ok=True)

    if not config_dir.exists():
        actions.append(f"Created missing '{CONFIG_DIR_NAME}/' directory.")
        if not dry_run:
            config_dir.mkdir(parents=True, exist_ok=True)

    return actions


def repair_gitignore(
    drift_root: Path,
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
) -> List[str]:
    """Repairs root .gitignore rules."""
    actions: List[str] = []
    gitignore_res = check_root_gitignore(drift_root, workspace_config=workspace_config)
    if gitignore_res.status != ComponentStatus.GOOD:
        actions.append("Updated '.gitignore' with required workspace isolation entries.")
        if not dry_run:
            from ..utils.path_utils import to_relative_posix
            rules = [
                f"{to_relative_posix(workspace_config.render_path, drift_root)}/",
                f"{to_relative_posix(workspace_config.install_path, drift_root)}/",
            ]
            for entry in DEFAULT_ROOT_GITIGNORE_ENTRIES:
                if entry not in ("render/", "install/"):
                    rules.append(entry)
            append_to_gitignore(drift_root, rules)
    return actions


def repair_render_repo(
    drift_root: Path,
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
) -> List[str]:
    """Repairs the render/ sandbox Git repository."""
    actions: List[str] = []
    render_res = check_render_repo(drift_root, workspace_config=workspace_config)
    render_dir = workspace_config.render_path

    if render_res.status == ComponentStatus.GOOD:
        return actions

    if render_dir.exists() and not render_dir.is_dir():
        actions.append(f"⚠️ Error: '{render_dir.name}' exists as a regular file. Expected a directory.")
        return actions

    git_dir = render_dir / ".git"
    if not git_dir.exists():
        actions.append(f"Initialized '{render_dir.name}/' sandbox Git repository.")
        if not dry_run:
            git_init_repo(render_dir, "render")
            configure_repo_git_user(
                render_dir,
                user_name=workspace_config.git_user_name,
                user_email=workspace_config.git_user_email,
            )
    elif (workspace_config.git_user_name or workspace_config.git_user_email) and is_git_tracked(render_dir) and not is_bare_repository(render_dir):
        from ..utils.path_utils import to_relative_posix
        actions.append(f"Configured git user in '{to_relative_posix(render_dir, drift_root)}/' repository.")
        if not dry_run:
            configure_repo_git_user(
                render_dir,
                user_name=workspace_config.git_user_name,
                user_email=workspace_config.git_user_email,
            )
    else:
        actions.append(f"⚠️ Error in '{render_dir.name}/' Git repository: {render_res.details}. Manual resolution required.")

    return actions


def repair_install_repo(
    drift_root: Path,
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
) -> List[str]:
    """Repairs the install/ local state Git repository."""
    actions: List[str] = []
    install_res = check_install_repo(drift_root, workspace_config=workspace_config)
    install_dir = workspace_config.install_path

    if install_res.status == ComponentStatus.GOOD:
        return actions

    if install_dir.exists() and not install_dir.is_dir():
        actions.append(f"⚠️ Error: '{install_dir.name}' exists as a regular file. Expected a directory.")
        return actions

    git_dir = install_dir / ".git"
    if not git_dir.exists():
        actions.append(f"Initialized '{install_dir.name}/' local state Git repository.")
        if not dry_run:
            git_init_repo(install_dir, "install")
            configure_repo_git_user(
                install_dir,
                user_name=workspace_config.git_user_name,
                user_email=workspace_config.git_user_email,
            )
    elif (workspace_config.git_user_name or workspace_config.git_user_email) and is_git_tracked(install_dir) and not is_bare_repository(install_dir):
        from ..utils.path_utils import to_relative_posix
        actions.append(f"Configured git user in '{to_relative_posix(install_dir, drift_root)}/' repository.")
        if not dry_run:
            configure_repo_git_user(
                install_dir,
                user_name=workspace_config.git_user_name,
                user_email=workspace_config.git_user_email,
            )
    else:
        actions.append(f"⚠️ Error in '{install_dir.name}/' Git repository: {install_res.details}. Manual resolution required.")

    return actions


def repair_internal_gitignores(
    drift_root: Path,
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
) -> List[str]:
    """Repairs .gitignore files inside render/ and install/ internal repositories."""
    actions: List[str] = []
    render_dir = workspace_config.render_path
    install_dir = workspace_config.install_path

    render_check = check_render_gitignore(drift_root, workspace_config=workspace_config)
    if render_check.status != ComponentStatus.GOOD and render_dir.exists() and render_dir.is_dir():
        if render_check.status == ComponentStatus.NOT_FOUND:
            actions.append(f"Restored '{render_dir.name}/.gitignore'.")
            if not dry_run:
                (render_dir / ".gitignore").write_text(get_default_internal_gitignore_content(), encoding="utf-8")
        else:
            actions.append(f"Updated '{render_dir.name}/.gitignore' with missing ignore rules.")
            if not dry_run:
                append_to_gitignore(render_dir, list(DEFAULT_INTERNAL_GITIGNORE_ENTRIES))

    install_check = check_install_gitignore(drift_root, workspace_config=workspace_config)
    if install_check.status != ComponentStatus.GOOD and install_dir.exists() and install_dir.is_dir():
        if install_check.status == ComponentStatus.NOT_FOUND:
            actions.append(f"Restored '{install_dir.name}/.gitignore'.")
            if not dry_run:
                (install_dir / ".gitignore").write_text(get_default_internal_gitignore_content(), encoding="utf-8")
        else:
            actions.append(f"Updated '{install_dir.name}/.gitignore' with missing ignore rules.")
            if not dry_run:
                append_to_gitignore(install_dir, list(DEFAULT_INTERNAL_GITIGNORE_ENTRIES))

    return actions


def repair_state_registry(
    drift_root: Path,
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
) -> List[str]:
    """Repairs install/state.toml registry database."""
    actions: List[str] = []
    state_res = check_state_registry(drift_root, workspace_config=workspace_config)
    install_dir = workspace_config.install_path
    state_file = install_dir / STATE_REGISTRY_FILE_NAME

    if state_res.status != ComponentStatus.GOOD:
        actions.append(f"Restored '{install_dir.name}/{STATE_REGISTRY_FILE_NAME}' registry database.")
        if not dry_run:
            install_dir.mkdir(parents=True, exist_ok=True)
            state_file.write_text(get_default_state_registry_content(), encoding="utf-8")
    return actions


def repair_secrets_env(
    drift_root: Path,
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
) -> List[str]:
    """Repairs config/secrets.env template if missing."""
    actions: List[str] = []
    config_dir = drift_root / CONFIG_DIR_NAME
    secrets_file = config_dir / SECRETS_ENV_FILE_NAME

    if not secrets_file.exists():
        actions.append(f"Generated '{CONFIG_DIR_NAME}/{SECRETS_ENV_FILE_NAME}' template.")
        if not dry_run:
            config_dir.mkdir(parents=True, exist_ok=True)
            secrets_file.write_text(get_default_secrets_env_content(), encoding="utf-8")
    return actions


def repair_engine_inputs(
    drift_root: Path,
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
) -> List[str]:
    """Repairs configured render engine input files."""
    actions: List[str] = []
    config_dir = drift_root / CONFIG_DIR_NAME

    configured_engines = list(workspace_config.render_engine_configs.values())
    for engine in configured_engines:
        if engine.is_internal or (not engine.requires_input_file and engine.input_file is None):
            continue
        if engine.input_file is None:
            actions.append(f"⚠️ Warning: Render engine '{engine.name}' has no input file configured. Manual creation required.")
            continue
            
        from ..utils.path_utils import resolve_hybrid_path
        input_path = resolve_hybrid_path(engine.input_file, config_dir)

        if input_path.exists():
            continue

        filename = input_path.name
        if filename == "mustache.envst.json":
            actions.append(f"Created default '{CONFIG_DIR_NAME}/mustache.envst.json'.")
            if not dry_run:
                input_path.parent.mkdir(parents=True, exist_ok=True)
                input_path.write_text(get_default_mustache_content(), encoding="utf-8")
        elif filename == "jinja2.mustache.json":
            actions.append(f"Created default '{CONFIG_DIR_NAME}/jinja2.mustache.json'.")
            if not dry_run:
                input_path.parent.mkdir(parents=True, exist_ok=True)
                input_path.write_text(get_default_jinja2_content(), encoding="utf-8")
        else:
            actions.append(f"⚠️ Warning: Missing custom engine input file '{engine.input_file}'. Manual creation required.")

    return actions


def migrate_one_package_metadata(
    repo_dir: Path,
    pkg_dir: Path,
    dry_run: bool = False,
) -> Tuple[List[str], bool]:
    """Migrates legacy metadata files for a single package into its .drift/ subdirectory.

    Returns:
        A tuple of (actions_list, was_migrated_bool).
    """
    actions: List[str] = []
    migrated = False

    # Check for forbidden local override file
    local_config_root = pkg_dir / PACKAGE_CONFIG_LOCAL_FILE_NAME
    local_config_internal = pkg_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_LOCAL_FILE_NAME
    if local_config_root.exists() or local_config_internal.exists():
        found_file = local_config_root if local_config_root.exists() else local_config_internal
        raise ConfigError(
            f"Forbidden local configuration file '{found_file.name}' detected in '{repo_dir.name}/{pkg_dir.name}'. "
            f"Local package overrides are only allowed in source packages ('src/')."
        )

    legacy_files = (
        PACKAGE_CONFIG_FILE_NAME,
        DRIFT_IGNORE_FILE_NAME,
    )
    dot_drift_dir = pkg_dir / DRIFT_INTERNAL_DIR_NAME

    for filename in legacy_files:
        legacy_file = pkg_dir / filename
        if not legacy_file.is_file():
            continue
        target_file = dot_drift_dir / filename
        if target_file.exists():
            raise ConfigError(
                f"Cannot migrate legacy file '{repo_dir.name}/{pkg_dir.name}/{filename}': "
                f"Target '{repo_dir.name}/{pkg_dir.name}/{DRIFT_INTERNAL_DIR_NAME}/{filename}' already exists. "
                f"Please manually inspect and merge."
            )
        actions.append(
            f"Migrated legacy metadata '{repo_dir.name}/{pkg_dir.name}/{filename}' to "
            f"'{repo_dir.name}/{pkg_dir.name}/{DRIFT_INTERNAL_DIR_NAME}/{filename}'."
        )
        if not dry_run:
            dot_drift_dir.mkdir(parents=True, exist_ok=True)
            legacy_file.rename(target_file)
            migrated = True

    return actions, migrated


def repair_repo_package_metadata(
    repo_dir: Path,
    dry_run: bool = False,
) -> List[str]:
    """Migrates legacy package metadata across all packages in a repo directory (render/ or install/)."""
    if not repo_dir.exists() or not repo_dir.is_dir():
        return []

    actions: List[str] = []
    migrated_pkgs: List[str] = []

    for pkg_dir in sorted(repo_dir.iterdir()):
        if not pkg_dir.is_dir() or pkg_dir.name.startswith("."):
            continue
        pkg_actions, was_migrated = migrate_one_package_metadata(repo_dir, pkg_dir, dry_run=dry_run)
        actions.extend(pkg_actions)
        if was_migrated:
            migrated_pkgs.append(pkg_dir.name)

    if not dry_run and migrated_pkgs and is_git_tracked(repo_dir):
        try:
            commit_repo_changes(
                repo_dir,
                f"refactor(drift): migrate package metadata into {DRIFT_INTERNAL_DIR_NAME}/ for {', '.join(sorted(migrated_pkgs))}",
                target_pkgs=migrated_pkgs,
                repo_name=repo_dir.name,
            )
        except Exception as e:
            logger.warning(f"Failed to commit metadata migration in {repo_dir.name}: {e}")

    return actions


def repair_package_metadata_structure(
    drift_root: Path,
    workspace_config: WorkspaceConfig,
    dry_run: bool = False,
) -> List[str]:
    """Repairs package metadata structure by migrating root metadata files in render/ and install/ into .drift/."""
    actions: List[str] = []
    actions.extend(repair_repo_package_metadata(workspace_config.render_path, dry_run=dry_run))
    actions.extend(repair_repo_package_metadata(workspace_config.install_path, dry_run=dry_run))
    return actions


# =====================================================================
# Layer 3: Pipeline Orchestration & Reporting
# =====================================================================

def repair_drift_workspace(
    drift_root: Path,
    dry_run: bool = False,
) -> List[str]:
    """Repairs missing or broken components in a drift workspace non-destructively.

    Step 1 repairs and validates the workspace configuration. If it fails,
    ConfigError is raised immediately. Subsequent steps consume the validated
    WorkspaceConfig object as a required input.

    Args:
        drift_root: Absolute or resolved Path to workspace root.
        dry_run: If True, only returns list of actions without applying changes.

    Returns:
        List of repair actions taken (or planned in dry-run mode).

    Raises:
        ConfigError: If workspace configuration repair or loading fails.
    """
    drift_root = Path(drift_root).resolve()
    actions: List[str] = []

    # 1. Step 1: Repair workspace configuration FIRST and obtain validated WorkspaceConfig.
    # If this fails, an exception is raised immediately.
    cfg_actions, ws_config = repair_workspace_config(drift_root, dry_run=dry_run)
    actions.extend(cfg_actions)

    # 2. Later steps take validated workspace_config as a REQUIRED input
    actions.extend(repair_core_directories(drift_root, workspace_config=ws_config, dry_run=dry_run))
    actions.extend(repair_gitignore(drift_root, workspace_config=ws_config, dry_run=dry_run))
    actions.extend(repair_render_repo(drift_root, workspace_config=ws_config, dry_run=dry_run))
    actions.extend(repair_install_repo(drift_root, workspace_config=ws_config, dry_run=dry_run))
    actions.extend(repair_internal_gitignores(drift_root, workspace_config=ws_config, dry_run=dry_run))
    actions.extend(repair_state_registry(drift_root, workspace_config=ws_config, dry_run=dry_run))
    actions.extend(repair_secrets_env(drift_root, workspace_config=ws_config, dry_run=dry_run))
    actions.extend(repair_engine_inputs(drift_root, workspace_config=ws_config, dry_run=dry_run))
    actions.extend(repair_package_metadata_structure(drift_root, workspace_config=ws_config, dry_run=dry_run))

    return actions


def build_repair_result(
    report: "WorkspaceHealthReport",
    actions: Iterable[str] = (),
    dry_run: bool = False,
    drift_root: Optional[Path] = None,
) -> RepairResult:
    """Converts a WorkspaceHealthReport and performed actions into a RepairResult object."""
    return report.to_repair_result(actions=actions, dry_run=dry_run, drift_root=drift_root)


def run_primitive_14_repair_workspace(
    drift_root: Path,
    dry_run: bool = False,
) -> RepairResult:
    """Primitive 14 entry point: inspects workspace health, repairs broken components if needed, and returns RepairResult."""
    resolved_root = Path(drift_root).resolve()
    initial_report = check_existing_workspace_status(resolved_root, quiet=True)
    if initial_report.is_healthy():
        return build_repair_result(
            initial_report,
            actions=(),
            dry_run=dry_run,
            drift_root=resolved_root,
        )

    actions = repair_drift_workspace(resolved_root, dry_run=dry_run)
    final_report = branch(
        dry_run,
        lambda: initial_report,
        lambda: check_existing_workspace_status(resolved_root, quiet=True),
    )
    return build_repair_result(
        final_report,
        actions=actions,
        dry_run=dry_run,
        drift_root=resolved_root,
    )
