import logging
from pathlib import Path
from typing import Iterator, Optional, Tuple, Union

from ..config.package_loader import find_source_package_config_files
from ..config.workspace_config import WorkspaceConfig
from ..core.constants import (
    DEFAULT_PACKAGE_HOOK_FILE_NAME,
    DRIFT_IGNORE_FILE_NAME,
    DRIFT_IGNORE_LEGACY_FILE_NAME,
    FORBIDDEN_PACKAGE_NAMES,
    InstallMethod,
    PACKAGE_CONFIG_FILE_NAME,
    get_default_drift_ignore_content,
    get_default_package_config_content,
    get_default_package_hook_content,
)
from ..core.exceptions import ConfigError
from ..models import NewPackageResult
from ..utils.func_utils import choose, when_not_none
from ..utils.path_utils import as_posix, check_has_path_separator

logger = logging.getLogger(__name__)


def assert_valid_new_package_name(package_name: str) -> None:
    """Validates that a new package name is a legal, non-reserved single directory identifier."""
    if not isinstance(package_name, str) or not package_name.strip():
        raise ConfigError("Package name must be a non-empty string.")
    if package_name != package_name.strip():
        raise ConfigError(f"Invalid package name '{package_name}': leading or trailing whitespace is not allowed.")
    if check_has_path_separator(package_name) or package_name in (".", ".."):
        raise ConfigError(
            f"Invalid package name '{package_name}': package name must be a single directory name without path separators."
        )
    if package_name.startswith("."):
        raise ConfigError(f"Invalid package name '{package_name}': hidden leading-dot package names are not allowed.")
    if package_name in FORBIDDEN_PACKAGE_NAMES:
        raise ConfigError(
            f"Invalid package name '{package_name}': '{package_name}' is a reserved Drift workspace directory name."
        )


def run_primitive_10_create_new_package(
    workspace_config: WorkspaceConfig,
    package_name: str,
    force: bool = False,
    target_directory: Optional[Union[Path, str]] = None,
    install_method: Optional[Union[InstallMethod, str]] = None,
) -> NewPackageResult:
    """Scaffolds a new package directory and a default package configuration file (Primitive 10).

    Args:
        workspace_config: The workspace configuration instance.
        package_name: The name of the new package to scaffold.
        force: If True, overwrites any existing base package configuration file (and removes
            colliding templated `drift_package.<suffix>.toml` variants) without raising FileExistsError.
        target_directory: Optional custom target directory override.
        install_method: Optional install method override ('symlink' or 'copy').

    Returns:
        NewPackageResult containing details of the created package.
    """
    assert_valid_new_package_name(package_name)
    if install_method is not None:
        try:
            final_install_method: InstallMethod = InstallMethod.from_str(install_method)
        except ValueError as e:
            raise ValueError(f"install_method must be 'symlink' or 'copy', got '{install_method}'") from e
    else:
        final_install_method = workspace_config.workspace.default_install_method

    package_dir = workspace_config.source_path / package_name
    engines = workspace_config.render_engine_configs
    existing_files: Tuple[Path, ...] = find_source_package_config_files(package_dir, engines)
    if existing_files and not force:
        existing_str = ", ".join(map(as_posix, existing_files))
        noun = choose(
            len(existing_files) == 1,
            "Configuration file already exists",
            "Configuration files already exist",
        )
        raise FileExistsError(f"{noun}: {existing_str}. Use --force to overwrite.")

    package_dir.mkdir(parents=True, exist_ok=True)
    final_config_name = PACKAGE_CONFIG_FILE_NAME
    config_file = package_dir / final_config_name

    if force:
        colliding_base_templates: Iterator[Path] = filter(
            lambda p: p != config_file,
            engines.find_source_paths_for_rendered_names(package_dir, (final_config_name,)),
        )
        tuple(map(lambda p: p.unlink(), colliding_base_templates))

    target_dir_path: Optional[Path] = when_not_none(target_directory, Path)
    config_content = get_default_package_config_content(
        package_name=package_name,
        install_method=final_install_method,
        target_directory=target_dir_path,
        config_filename=final_config_name,
    )
    config_file.write_text(config_content, encoding="utf-8")

    logger.info(f"✨ Package '{package_name}' created successfully!")
    logger.info(f"📝 Generated {final_config_name} at {config_file.as_posix()}")

    # Generate default .drift_ignore if it doesn't already exist
    ignore_file = package_dir / DRIFT_IGNORE_FILE_NAME
    if not ignore_file.exists() and not (package_dir / DRIFT_IGNORE_LEGACY_FILE_NAME).exists():
        ignore_file.write_text(get_default_drift_ignore_content(), encoding="utf-8")
        logger.info(f"📝 Generated {DRIFT_IGNORE_FILE_NAME} at {ignore_file.as_posix()}")

    # Generate default drift_package.py hook template if it doesn't already exist
    hook_file = package_dir / DEFAULT_PACKAGE_HOOK_FILE_NAME
    if not hook_file.exists():
        hook_file.write_text(get_default_package_hook_content(package_name), encoding="utf-8")
        logger.info(f"📝 Generated {DEFAULT_PACKAGE_HOOK_FILE_NAME} at {hook_file.as_posix()}")

    eff_target_dir = choose(
        target_dir_path is not None,
        when_not_none(target_dir_path, as_posix),
        workspace_config.default_target_path.as_posix(),
    )
    return NewPackageResult(
        command="new",
        status="SUCCESS",
        package=package_name,
        source_directory=package_dir.as_posix(),
        config_file=config_file.as_posix(),
        target_directory=eff_target_dir or workspace_config.default_target_path.as_posix(),
        install_method=final_install_method,
    )
