"""Dynamic Python package preprocessor hook loading and execution.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Layer 2: High-Level Preprocessor Orchestration
    - apply_package_hook(): Resolves package hook file path, resolves composite
      environment and package facts, builds PackageHookContext, and executes
      dynamic configuration transformation before variable stitching.

Layer 1: Low-Level Hook Loading, Path Resolution & Execution
    - resolve_package_hook_path(): Discovers hook file path from config or default convention.
    - execute_package_hook(): Invokes configure_package(context) via python_hook_utils.
    - PackageHookContext: Strongly-typed, inspectable context passed to configure_package().
===============================================================================
"""

import os
import logging
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Dict, Any, Optional, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from ..config.workspace_config import WorkspaceConfig

from ..core.constants import (
    DEFAULT_PACKAGE_HOOK_FILE_NAME,
    DRIFT_PACKAGE_FACT_KEYS,
    PACKAGE_HOOK_FUNCTION_NAME,
)
from ..core.exceptions import ConfigError
from ..utils.env_utils import get_env_value
from ..utils.func_utils import choose, star_filter
from ..utils.path_utils import as_posix, resolve_hybrid_path
from ..utils.python_hook_utils import execute_python_hook
from ..utils.config_utils import get_nested_from, parse_config_path

logger = logging.getLogger(__name__)


@dataclass
class PackageHookContext:
    """In-memory execution context passed to the dynamic package Python preprocessor hook.

    This context is supplied as the sole argument to ``configure_package(context)``
    defined in ``src/<package_name>/drift_package.py`` (or a custom hook file declared
    via ``package.hook_file``).

    Execution Lifecycle & Pipeline Stage:
        1. Layered Discovery & Merging: ``drift_package.toml`` + ``drift_package.local.toml``
           (or ``.envst.toml`` templates) -> ``config_dict``.
        2. Package Preprocessor Hook (HERE): ``configure_package(context)`` executes in-memory.
           The hook can inspect host facts, package metadata, workspace configuration, and
           environment snapshots to dynamically mutate ``context.config`` (e.g., inject
           ``[env.default]``, alter ``install_method``, inject dependencies ``[dependencies]``,
           or override ``target_directory``).
        3. 6-Tier Environment Evaluation & Variable Stitching: Resolves package-level variables.
        4. Cross-Section Interpolation: Replaces ``${VAR}`` across package configuration fields.
        5. Schema Construction & Validation: Builds the strongly-typed ``PackageConfig``.

    Attributes:
        config (Dict[str, Any]):
            The raw, mutable configuration dictionary merged from ``drift_package.toml``
            and ``drift_package.local.toml``. Modifications made to this dictionary directly
            shape the resulting ``PackageConfig``.
        package_name (str):
            Canonical name of the package being configured (e.g. ``"nvim"``, ``"tmux"``).
        package_dir (Path):
            Canonical absolute ``Path`` to the package source directory (e.g. ``src/<pkg>/``).
        drift_root (Optional[Path]):
            Canonical absolute ``Path`` to the root of the active Drift workspace repository,
            or ``None`` if operating in standalone/isolated package mode.
        workspace_config (Optional[WorkspaceConfig]):
            The fully resolved and validated ``WorkspaceConfig`` instance of the enclosing
            workspace (if available), providing access to workspace-wide settings, render cache,
            environment definitions, and sibling package states.
        env (Dict[str, str]):
            A composite snapshot of environment variables resolved through Drift's 6-tier
            precedence hierarchy, including system facts, workspace environment, and
            package-specific facts (``drift_package_*``). Reading this dictionary provides
            accurate environment data with zero mutation on global ``os.environ``.

    Properties:
        facts (Dict[str, str]):
            Auto-detected host system facts filtered from ``env`` (keys matching ``get_cached_system_facts()``,
            such as ``drift_os``, ``drift_arch``, ``drift_distro``, ``drift_hostname``, ``drift_user``,
            ``drift_ip_addresses``).
        package_facts (Dict[str, str]):
            Package-specific contextual variables filtered from ``env`` (keys matching ``DRIFT_PACKAGE_FACT_KEYS``,
            such as ``drift_package_name``, ``drift_package_source_dir``, ``drift_package_src_dir``,
            ``drift_package_render_dir``, ``drift_package_install_dir``, ``drift_package_install_method``,
            ``drift_package_target_dir``).
        os (str):
            Convenience shorthand for ``facts.get("drift_os", "")`` (e.g. ``"linux"``, ``"darwin"``).
        arch (str):
            Convenience shorthand for ``facts.get("drift_arch", "")`` (e.g. ``"x86_64"``, ``"aarch64"``).
        distro (str):
            Convenience shorthand for ``facts.get("drift_distro", "")`` (e.g. ``"ubuntu"``, ``"arch"``, ``"macos"``).
        hostname (str):
            Convenience shorthand for ``facts.get("drift_hostname", "")``.
        user (str):
            Convenience shorthand for ``facts.get("drift_user", "")``.

    Example:
        ```python
        def configure_package(context: PackageHookContext) -> Dict[str, Any]:
            cfg = context.config
            package = cfg.setdefault("package", {})

            # Adjust install strategy and dependencies based on host environment
            if context.os == "darwin":
                package["install_method"] = "symlink"
            elif context.distro == "nixos":
                package["install_method"] = "copy"

            return cfg
        ```
    """
    config: Dict[str, Any]
    package_name: str
    package_dir: Path
    drift_root: Optional[Path] = None
    workspace_config: Optional["WorkspaceConfig"] = None
    env: Dict[str, str] = field(default_factory=dict)

    @property
    def facts(self) -> Dict[str, str]:
        """Convenience accessor for auto-detected drift_* system facts."""
        from ..utils.host_facts import get_cached_system_facts
        cached_keys = get_cached_system_facts().keys()
        return dict(star_filter(lambda k, _v: k in cached_keys, self.env.items()))

    @property
    def package_facts(self) -> Dict[str, str]:
        """Convenience accessor for package-specific facts (e.g. drift_package_*)."""
        return dict(star_filter(lambda k, _v: k in DRIFT_PACKAGE_FACT_KEYS, self.env.items()))

    @property
    def os(self) -> str:
        """Standardized operating system identifier ('linux', 'darwin', 'windows')."""
        return self.facts.get("drift_os", "")

    @property
    def arch(self) -> str:
        """Standardized processor architecture ('x86_64', 'aarch64', etc.)."""
        return self.facts.get("drift_arch", "")

    @property
    def distro(self) -> str:
        """Standardized OS distribution name ('ubuntu', 'debian', 'arch', 'macos', etc.)."""
        return self.facts.get("drift_distro", "")

    @property
    def hostname(self) -> str:
        """Network hostname of the current machine."""
        return self.facts.get("drift_hostname", "")

    @property
    def user(self) -> str:
        """Current login user name."""
        return self.facts.get("drift_user", "")

    def get_env(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """Retrieves an environment variable from `context.env` with platform-aware key matching."""
        return get_env_value(self.env, key, default)


def execute_package_hook(hook_path: Path, context: PackageHookContext) -> Dict[str, Any]:
    """Executes the configure_package() function from the hook module."""
    module_name = f"drift_package_hook_{context.package_name}"
    desc = f"Package hook for '{context.package_name}'"
    return execute_python_hook(
        module_path=hook_path,
        function_name=PACKAGE_HOOK_FUNCTION_NAME,
        context=context,
        hook_desc=desc,
        module_name=module_name,
    )


def resolve_package_hook_path(
    package_dir: Path,
    config_dict: Dict[str, Any],
) -> Optional[Path]:
    """Resolves the package Python hook file path from config or default convention.

    Returns:
        The resolved Path to the hook file, or None if no hook is configured and
        no default hook file exists. Raises ConfigError if a custom hook_file is
        explicitly configured but does not exist on disk.
    """
    pkg_name = package_dir.name
    custom_hook = get_nested_from(config_dict, "package.hook_file")

    if custom_hook is None:
        # Check standard default location (src/<pkg>/drift_package.py)
        hook_path = package_dir / DEFAULT_PACKAGE_HOOK_FILE_NAME
        return choose(hook_path.is_file(), hook_path, None)

    if not isinstance(custom_hook, (str, Path)):
        raise ConfigError(
            f"hook_file for package '{pkg_name}' must be a Path or str, got {type(custom_hook).__name__}."
        )
    hook_text = as_posix(custom_hook).strip()
    if not hook_text or PurePosixPath(hook_text) == PurePosixPath(".") or Path(hook_text) == Path("."):
        raise ConfigError(f"hook_file for package '{pkg_name}' cannot be empty or '.'.")

    raw_reqs = get_nested_from(config_dict, "package.requirements")
    if isinstance(raw_reqs, dict):
        from ..config.package_requirements import PackageRequirements

        reqs = PackageRequirements.from_dict(raw_reqs, package_name=pkg_name)
        if reqs.check_foreign_os_path_is_inactive_absolute(
            hook_text,
            field_desc=f"Configured package hook_file for package '{pkg_name}'",
        ):
            return None

    parsed_hook = parse_config_path(
        custom_hook,
        "hook_file",
        allow_dot=False,
        context=f"for package '{pkg_name}'",
    )
    hook_path = resolve_hybrid_path(
        parsed_hook,
        package_dir,
        field_desc=f"Configured package hook_file for package '{pkg_name}'",
        error_cls=ConfigError,
    )
    if not hook_path.is_file():
        raise ConfigError(
            f"Configured package hook_file '{hook_text}' not found at '{hook_path.as_posix()}' for package '{pkg_name}'."
        )
    return hook_path


def apply_package_hook(
    package_dir: Path,
    config_dict: Dict[str, Any],
    workspace_config: "WorkspaceConfig",
) -> Tuple[Dict[str, Any], Optional[Path]]:
    """Resolves and applies the package Python hook if configured or present.

    Returns:
        A tuple of (transformed_config_dict, resolved_hook_path_or_None).
    """
    pkg_name = package_dir.name
    hook_path = resolve_package_hook_path(package_dir, config_dict)
    if hook_path is None:
        return config_dict, None

    from ..utils.env_utils import resolve_env_configs
    env_res = resolve_env_configs(
        current_layer=workspace_config.env_resolve.raw,
        lower_layer=workspace_config.env_resolve.raw_lower,
        package_facts=workspace_config.get_drift_package_facts(pkg_name),
    )

    real_env = env_res.impact.full_env(os.environ)
    context = PackageHookContext(
        config=config_dict,
        package_name=pkg_name,
        package_dir=package_dir,
        drift_root=workspace_config.drift_root,
        workspace_config=workspace_config,
        env=real_env,
    )
    transformed = execute_package_hook(hook_path, context)
    return transformed, hook_path
