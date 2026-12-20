"""Package configuration loading, Phase 1 DAG compilation, and tier readiness guards.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Tier Discovery & Readiness Guards
       ├─ find_source_package_config_files / check_has_source_package_config:
       │    locates static or templated `drift_package[.local].toml` in `src/<pkg>/`.
       ├─ compiled_package_config_path / check_has_compiled_package_config:
       │    resolves and checks readable `.drift/drift_package.toml` in `render/` or `install/`.
       └─ assert_package_tier_has_config: fail-fast guard verifying directory and
            config presence for `SOURCE`, `RENDER`, or `INSTALL`.

    2. Source-Tier Phase 1 DAG Compilation
       ├─ load_package_config_from_source_dir -> wraps compile_package_config_from_source_dir
       │    and returns the resolved `PackageConfig`.
       ├─ compile_package_config_from_source_dir: when `dry_run=True`, pre-seeds an
       │    ephemeral temp dir with existing `render/<pkg>/.drift/` baseline, runs
       │    `_execute_load_package_config_dag` with an isolated `RenderCache`, and
       │    rebases emitted `DigestionResult` actions back to canonical `render/<pkg>/`.
       └─ _execute_load_package_config_dag: builds `PackageConfigNode` over source
            config candidates, expands dependencies, and digests `RenderBucket.CONFIG`
            (which invokes `resolve_and_interpolate_package_config` during compilation).

    3. Compiled-Tier Loaders (RENDER / INSTALL)
       └─ load_package_config_from_render_dir / load_package_config_for_install ->
            reads `<pkg>/.drift/drift_package.toml` via `compiled_package_config_path`
            and parses it via `load_package_config_rendered` with strict tier binding.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Interpolation, Rendered TOML Parsing & Path Discovery Helpers
        CANDIDATE_SOURCE_PACKAGE_CONFIG_NAMES,
        resolve_and_interpolate_package_config, load_package_config_rendered,
        find_source_package_config_files, compiled_package_config_path,
        check_has_source_package_config, check_has_compiled_package_config

    Layer 2: Readiness Guards, Phase 1 DAG Compiler & Tier Loaders
        assert_package_tier_has_config, _execute_load_package_config_dag,
        compile_package_config_from_source_dir, load_package_config_from_source_dir,
        load_package_config_from_render_dir, load_package_config_for_install
===============================================================================
"""

from contextlib import nullcontext
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import (
    Any,
    Dict,
    List,
    Tuple,
    TYPE_CHECKING,
)

from ..core.constants import (
    CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION,
    PACKAGE_CONFIG_FILE_NAME,
    PACKAGE_CONFIG_LOCAL_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_INTERNAL_RENDER_DIR_NAME,
    DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME,
    SYNTAX_VERSION_KEY,
    PackageTier,
)
from ..core.exceptions import ConfigError
from ..utils.env_utils import (
    EnvResolve,
    interpolate_config_dict,
    parse_env_dict,
    resolve_env_configs,
)
from ..utils.config_utils import parse_config_toml, parse_syntax_version
from ..utils.func_utils import branch, star_filter
from .package_config import PackageConfig

if TYPE_CHECKING:
    from .render_engine_config import RenderEngineRegistry
    from .workspace_config import WorkspaceConfig
    from ..render.render_cache import RenderCache
    from ..render.render_digester import DigestionResult

CANDIDATE_SOURCE_PACKAGE_CONFIG_NAMES: Tuple[str, ...] = (
    PACKAGE_CONFIG_FILE_NAME,
    PACKAGE_CONFIG_LOCAL_FILE_NAME,
)

logger = logging.getLogger(__name__)


def resolve_and_interpolate_package_config(
    raw: dict,
    package_name: str,
    workspace_config: "WorkspaceConfig",
) -> Tuple[Dict[str, Any], EnvResolve]:
    """Resolves environment variables and interpolates references across a package config dictionary.

    Args:
        raw: Parsed TOML dictionary of the package configuration.
        package_name: Name of the package.
        workspace_config: Workspace configuration for deriving directory facts and workspace envs.

    Returns:
        A tuple of (stitched_config_dict, resolved_env_resolve).
    """
    syntax_version = parse_syntax_version(
        raw,
        supported_version=CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION,
        context=f"package '{package_name}' configuration",
        default_when_missing=CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION,
    )

    pkg_facts = workspace_config.get_drift_package_facts(package_name)

    env_config = parse_env_dict(raw.get("env", {}), context_desc=f"package '{package_name}'")
    resolved_env = resolve_env_configs(
        env_config,
        lower_layer=workspace_config.env_resolve.effective,
        package_facts=pkg_facts,
    )

    # excluded keys are kept as-is and not interpolated.
    interpolated_data = interpolate_config_dict(
        raw,
        env=resolved_env.impact.full_env(),
        exclude_keys={"env", SYNTAX_VERSION_KEY},
        error_cls=ConfigError
    )

    env_dict = resolved_env.current.to_env_dict()
    stitched_data = {
        SYNTAX_VERSION_KEY: syntax_version,
        **dict(star_filter(lambda k, _v: k not in ("env", SYNTAX_VERSION_KEY), interpolated_data.items())),
        **branch(bool(env_dict), lambda: {"env": env_dict}, dict),
    }
    return stitched_data, resolved_env


def load_package_config_rendered(
    package_toml_path: Path,
    package_name: str,
    workspace_config: "WorkspaceConfig",
    tier: PackageTier = PackageTier.RENDER,
) -> PackageConfig:
    """Loads and parses a package configuration from drift_package.toml.

    Args:
        package_toml_path: Absolute path to the rendered drift_package.toml file.
        package_name: Required canonical name of the package.
        workspace_config: Active WorkspaceConfig providing workspace layout and environment for effective resolution.
        tier: Workspace tier from which the rendered configuration is loaded (RENDER or INSTALL).
    """
    if not package_toml_path.exists():
        raise FileNotFoundError(f"Package configuration file not found: {package_toml_path.as_posix()}")
    content = package_toml_path.read_text(encoding="utf-8")
    data = parse_config_toml(content, source_path=package_toml_path)
    try:
        config = PackageConfig.from_dict(
            data,
            package_name=package_name,
            workspace_config=workspace_config,
            source_files=[package_toml_path],
            tier=tier,
            interpolate_env=False,
        )
    except ConfigError:
        raise
    except (TypeError, ValueError) as e:
        raise ConfigError(
            f"Invalid package configuration for '{package_name}' in '{package_toml_path.as_posix()}': {e}"
        ) from e
    return config


def find_source_package_config_files(
    package_dir: Path,
    engines: "RenderEngineRegistry",
) -> Tuple[Path, ...]:
    """Resolves all existing source package configuration files (static and templated base + local) in package_dir."""
    return engines.find_source_paths_for_rendered_names(
        package_dir,
        CANDIDATE_SOURCE_PACKAGE_CONFIG_NAMES,
    )


def check_has_source_package_config(
    workspace_config: "WorkspaceConfig",
    package_dir: Path,
) -> bool:
    """Checks whether a source package directory contains drift_package.toml/local.toml or a template."""
    return bool(find_source_package_config_files(package_dir, workspace_config.render_engine_configs))


def compiled_package_config_path(pkg_tier_dir: Path) -> Path:
    """Returns the canonical `.drift/drift_package.toml` path inside a `render/` or `install/` package directory."""
    return pkg_tier_dir / DRIFT_INTERNAL_DIR_NAME / PACKAGE_CONFIG_FILE_NAME


def check_has_compiled_package_config(pkg_tier_dir: Path) -> bool:
    """Checks whether a render/ or install/ package directory contains a readable .drift/drift_package.toml."""
    cfg_path = compiled_package_config_path(pkg_tier_dir)
    return cfg_path.is_file() and os.access(cfg_path, os.R_OK)


def assert_package_tier_has_config(
    workspace_config: "WorkspaceConfig",
    package_name: str,
    tier: PackageTier,
) -> None:
    """Asserts that `package_name` has both a package directory and a package configuration file in `tier`.

    Args:
        workspace_config: Active workspace configuration providing tier base directories and render engines.
        package_name: Canonical name of the target package.
        tier: Target tier (`SOURCE`, `RENDER`, or `INSTALL`).

    Raises:
        ConfigError: If `tier` is not a `PackageTier` instance.
        FileNotFoundError: If the tier directory or its package configuration file is missing.
    """
    if not isinstance(tier, PackageTier):
        raise ConfigError(f"tier must be a PackageTier instance, got {type(tier).__name__}")
    if tier == PackageTier.SOURCE:
        src_pkg_dir = workspace_config.source_path / package_name
        if not src_pkg_dir.is_dir():
            raise FileNotFoundError(
                f"Package '{package_name}' source directory not found: '{src_pkg_dir.as_posix()}'"
            )
        if not check_has_source_package_config(workspace_config, src_pkg_dir):
            raise FileNotFoundError(
                f"Package configuration file not found in [{', '.join(CANDIDATE_SOURCE_PACKAGE_CONFIG_NAMES)}] "
                f"or their templates in '{src_pkg_dir.as_posix()}'."
            )
        return

    if tier == PackageTier.RENDER:
        render_pkg_dir = workspace_config.render_path / package_name
        if not render_pkg_dir.is_dir() or not check_has_compiled_package_config(render_pkg_dir):
            raise FileNotFoundError(
                f"Package '{package_name}' is not rendered in the render sandbox. "
                f"Compiled configuration not found under '{render_pkg_dir.as_posix()}'. "
                f"Please run 'drift render {package_name}' first."
            )
        return

    if tier == PackageTier.INSTALL:
        install_pkg_dir = workspace_config.install_path / package_name
        if not install_pkg_dir.is_dir() or not check_has_compiled_package_config(install_pkg_dir):
            raise FileNotFoundError(
                f"Package '{package_name}' is not installed in the state database. "
                f"Compiled configuration not found under '{install_pkg_dir.as_posix()}'. "
                f"Please run 'drift deploy {package_name}' or 'drift apply {package_name}' first."
            )
        return

    raise ConfigError(f"Unsupported PackageTier: {tier!r}")


def compile_package_config_from_source_dir(
    package_dir: Path,
    workspace_config: "WorkspaceConfig",
    dry_run: bool = False,
    silent: bool = False,
    no_cache: bool = False,
) -> Tuple[PackageConfig, "DigestionResult"]:
    """Compiles the Phase 1 package configuration DAG and returns (PackageConfig, DigestionResult).

    When dry_run is True, pre-seeds an ephemeral directory with any existing .drift/ control-plane
    baseline from render/<pkg>/ so cache hits and config diffs match canonical render/ without
    writing to disk, rebasing all emitted FileAction paths back to canonical render/<pkg>/.
    """
    if workspace_config is None:
        raise ConfigError(
            f"workspace_config must be provided when loading package configuration from '{package_dir.as_posix()}'."
        )
    from ..core.file_action import format_action_line, is_mutating_action
    from ..render.render_cache import RenderCache

    real_pkg_render_dir = workspace_config.render_path / package_dir.name
    dry_run_ctx = branch(
        dry_run,
        lambda: tempfile.TemporaryDirectory(prefix=f"{package_dir.name}_cfg_dry_"),
        nullcontext,
    )
    with dry_run_ctx as tmp_dir:
        dag_render_dir = branch(
            tmp_dir is not None,
            lambda: Path(tmp_dir).resolve() / package_dir.name,  # type: ignore[arg-type]
            lambda: real_pkg_render_dir,
        )
        if tmp_dir is not None:
            real_internal_dir = real_pkg_render_dir / DRIFT_INTERNAL_DIR_NAME
            if real_internal_dir.is_dir():
                shutil.copytree(
                    real_internal_dir,
                    dag_render_dir / DRIFT_INTERNAL_DIR_NAME,
                    symlinks=True,
                )
        dag_cache = branch(
            tmp_dir is not None or no_cache,
            RenderCache,
            lambda: workspace_config.render_cache,
        )
        pkg_config, dig_res = _execute_load_package_config_dag(
            package_dir=package_dir,
            workspace_config=workspace_config,
            pkg_render_dir=dag_render_dir,
            render_cache=dag_cache,
            silent=silent or (tmp_dir is not None),
            no_cache=no_cache,
        )
        if tmp_dir is not None:
            rebased_res = dig_res.rebase(dag_render_dir, real_pkg_render_dir)
            if not silent:
                tuple(map(
                        lambda a: logger.info(format_action_line(a, drift_root=workspace_config.drift_root)),
                        filter(is_mutating_action, rebased_res.actions),
                    ))
            return pkg_config, rebased_res
        return pkg_config, dig_res


def load_package_config_from_source_dir(
    package_dir: Path,
    workspace_config: "WorkspaceConfig",
    dry_run: bool = False,
    silent: bool = False,
    no_cache: bool = False,
) -> PackageConfig:
    """Loads, transforms, and validates the package configuration from its source directory."""
    pkg_config, _ = compile_package_config_from_source_dir(
        package_dir=package_dir,
        workspace_config=workspace_config,
        dry_run=dry_run,
        silent=silent,
        no_cache=no_cache,
    )
    return pkg_config


def _execute_load_package_config_dag(
    package_dir: Path,
    workspace_config: "WorkspaceConfig",
    pkg_render_dir: Path,
    render_cache: "RenderCache",
    silent: bool = False,
    no_cache: bool = False,
) -> Tuple[PackageConfig, "DigestionResult"]:
    """Executes the Phase 1 Merkle DAG compilation pipeline into pkg_render_dir while binding PackageConfig to workspace_config.

    Args:
        package_dir: Path to the package source directory (e.g. src/<package>/).
        workspace_config: Validated WorkspaceConfig instance bound to the resulting PackageConfig.
        pkg_render_dir: Destination package render directory for DAG digestion (canonical render/<pkg> or ephemeral dry-run dir).
        render_cache: RenderCache used during DAG digestion.
        silent: If True, suppresses digestion progress messages.
        no_cache: If True, forces re-digestion bypassing cached lockfile entries.

    Returns:
        Tuple of the parsed and validated PackageConfig instance and Phase 1 DigestionResult.
    """
    pkg_name = package_dir.name
    candidate_source_files = list(
        find_source_package_config_files(package_dir, workspace_config.render_engine_configs)
    )

    if not candidate_source_files:
        raise FileNotFoundError(
            f"Package configuration file not found in [{', '.join(CANDIDATE_SOURCE_PACKAGE_CONFIG_NAMES)}] "
            "or their templates."
        )

    from ..render.render_dag import PackageConfigNode, UnknownPathNode, JsonNode, Node
    from ..render.render_expansion import ExpansionContext, expand_node_dependencies
    from ..render.render_digester import DigestionContext, digest_render_dag
    from ..render.render_lock import RenderLockfile, RenderBucket

    src_prefix = package_dir
    dst_prefix = (
        pkg_render_dir
        / DRIFT_INTERNAL_DIR_NAME
        / DRIFT_INTERNAL_RENDER_DIR_NAME
        / DRIFT_INTERNAL_PACKAGE_INPUT_DIR_NAME
    )
    translation_map = {
        src_prefix / PACKAGE_CONFIG_FILE_NAME: dst_prefix / PACKAGE_CONFIG_FILE_NAME,
        src_prefix / PACKAGE_CONFIG_LOCAL_FILE_NAME: dst_prefix / PACKAGE_CONFIG_LOCAL_FILE_NAME,
    }

    pkg_facts = workspace_config.get_drift_package_facts(pkg_name)
    env_res = resolve_env_configs(
        workspace_config.env_resolve.raw,
        workspace_config.env_resolve.raw_lower,
        package_facts=pkg_facts,
    )
    env_node = JsonNode(env_res.impact.restricted_env())
    exp_ctx = ExpansionContext(
        package_name=pkg_name,
        enable_render=True,
        env_node=env_node,
        render_engines=workspace_config.render_engine_configs,
        cache=render_cache,
        env_impact=env_res.impact,
        path_translation=translation_map,
        drift_root=workspace_config.drift_root,
        package_render_dir=pkg_render_dir,
        package_src_dir=package_dir,
    )

    cand_nodes: List[Node] = list(map(UnknownPathNode, candidate_source_files))

    dst_path = compiled_package_config_path(pkg_render_dir)
    cfg_node = PackageConfigNode(
        dst_path=dst_path,
        sources=cand_nodes,
        package_dir=package_dir,
        workspace_config=workspace_config,
    )

    expand_node_dependencies(cfg_node, exp_ctx)

    lockfile = RenderLockfile.load_from_dir(pkg_render_dir)
    ctx = DigestionContext(
        drift_root=workspace_config.drift_root,
        package_name=pkg_name,
        package_render_dir=pkg_render_dir,
        lockfile=lockfile,
        bucket=RenderBucket.CONFIG,
        cache=render_cache,
        force=no_cache,
        silent=silent,
        env_impact=env_res.impact,
    )

    digest_render_dag(cfg_node, ctx)

    assert cfg_node.package_config is not None, "PackageConfigNode failed to instantiate PackageConfig"
    return cfg_node.package_config, ctx.result


def load_package_config_from_render_dir(
    package_dir: Path,
    workspace_config: "WorkspaceConfig",
) -> PackageConfig:
    """Loads package configuration strictly from `<package_dir>/.drift/drift_package.toml` in `render/`."""
    pkg_name = package_dir.name
    config_file = compiled_package_config_path(package_dir)
    if not config_file.is_file():
        raise RuntimeError(
            f"Failed to find {PACKAGE_CONFIG_FILE_NAME} in {DRIFT_INTERNAL_DIR_NAME}/ for '{pkg_name}' in render sandbox"
        )
    try:
        return load_package_config_rendered(
            package_toml_path=config_file,
            package_name=pkg_name,
            workspace_config=workspace_config,
            tier=PackageTier.RENDER,
        )
    except Exception as e:
        raise RuntimeError(f"Failed to load package configuration for '{pkg_name}' from render sandbox: {e}")


def load_package_config_for_install(
    package_dir: Path,
    workspace_config: "WorkspaceConfig",
) -> PackageConfig:
    """Loads package configuration strictly from `<package_dir>/.drift/drift_package.toml` in `install/`."""
    pkg_name = package_dir.name
    install_config_file = compiled_package_config_path(package_dir)
    if not install_config_file.is_file():
        raise FileNotFoundError(
            f"Missing required '{PACKAGE_CONFIG_FILE_NAME}' in {DRIFT_INTERNAL_DIR_NAME}/ of install base for '{pkg_name}'."
        )
    try:
        return load_package_config_rendered(
            package_toml_path=install_config_file,
            package_name=pkg_name,
            workspace_config=workspace_config,
            tier=PackageTier.INSTALL,
        )
    except Exception as e:
        src_str = branch(
            (workspace_config.source_path / pkg_name).exists(),
            lambda: f"'{(workspace_config.workspace.source_directory / pkg_name).as_posix()}/'",
            lambda: "the source directory",
        )
        raise RuntimeError(
            f"Failed to load package configuration for '{pkg_name}' from install base: {e}\n"
            f"👉 Hint: Update the package configuration in {src_str} and run 'drift deploy {pkg_name}' to refresh its staged configuration."
        ) from e
