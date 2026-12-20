"""Workspace Python preprocessor hook loading and execution.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Layer 2: High-Level Preprocessor Orchestration
    - apply_workspace_hook(): Resolves hook file path, constructs WorkspaceHookContext,
      and executes dynamic configuration transformation before variable stitching.

Layer 1: Low-Level Hook Loading & In-Memory Execution
    - execute_workspace_hook(): Invokes configure_workspace(context) via python_hook_utils.
    - WorkspaceHookContext: Strongly-typed, inspectable context passed to configure_workspace().
===============================================================================
"""

from __future__ import annotations

import os
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Any, Mapping, Optional

from ..core.constants import (
    CONFIG_DIR_NAME,
    DEFAULT_WORKSPACE_HOOK_FILE_NAME,
    WORKSPACE_HOOK_FUNCTION_NAME,
)
from ..core.exceptions import ConfigError
from ..utils.python_hook_utils import execute_python_hook
from ..utils.config_utils import get_nested_from, parse_config_path
from ..utils.env_utils import get_env_value, merge_env_dicts
from ..utils.func_utils import when_none
from ..utils.path_utils import as_posix, resolve_hybrid_path

logger = logging.getLogger(__name__)


@dataclass
class WorkspaceHookContext:
    """In-memory execution context passed to the dynamic workspace Python preprocessor hook.

    This context is supplied as the sole argument to ``configure_workspace(context)``
    defined in ``config/drift_workspace.py`` (or a custom hook file declared via
    ``workspace.hook_file``).

    Execution Lifecycle & Pipeline Stage:
        1. Discovery & Merging: ``drift_workspace.toml`` + ``drift_workspace.local.toml`` -> ``config_dict``.
        2. Workspace Hook (HERE): ``configure_workspace(context)`` executes in-memory.
           The hook can inspect host facts, environment snapshots, and discovered
           packages to dynamically mutate ``context.config`` (e.g., inject ``[env.default]``,
           ``[env.secrets]``, toggle ``[packages.enable]``, or rewrite paths).
        3. Kahn's Topological Sort & Variable Resolution: Evaluates ``${VAR}`` references.
        4. Cross-Section Interpolation: Replaces variables across all non-env sections.
        5. Schema Construction & Validation: Builds the strongly-typed ``WorkspaceConfig``.

    Attributes:
        config (Dict[str, Any]):
            The raw, mutable configuration dictionary merged from ``drift_workspace.toml``
            and ``drift_workspace.local.toml``. Modifications made to this dictionary directly
            shape the resulting ``WorkspaceConfig``.
        drift_root (Path):
            The canonical absolute ``Path`` to the root of the active Drift workspace repository.
        env (Dict[str, str]):
            A composite snapshot of environment variables resolved through Drift's 6-tier
            precedence hierarchy (Tier 1 overrides > Tier 2 system facts > Tier 3 ambient
            ``os.environ`` > Tier 4 secrets). Reading this dictionary provides accurate environment
            data with zero side effects or pollution of global ``os.environ``.
        discovered_packages (List[str]):
            A pre-scanned, sorted list of package directory names located under the package
            source directory (e.g. ``src/``). Scanned via ``WorkspaceConfig.get_package_names_from_dir()``,
            this list automatically filters out hidden directories (starting with ``.``) and
            reserved system directories (``FORBIDDEN_PACKAGE_NAMES``). Provided so the preprocessor
            hook can inspect existing package assets on disk before ``WorkspaceConfig`` is built.

    Properties:
        facts (Dict[str, str]):
            Auto-detected host system facts filtered from ``env`` (keys matching ``get_cached_system_facts()``,
            such as ``drift_os``, ``drift_arch``, ``drift_distro``, ``drift_hostname``, ``drift_user``,
            ``drift_ip_addresses``).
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
        def configure_workspace(context: WorkspaceHookContext) -> Dict[str, Any]:
            cfg = context.config
            enable = cfg.setdefault("packages", {}).setdefault("enable", {})

            # Conditionally enable packages based on OS and discovered directories
            if context.os == "darwin":
                enable["macos_tools"] = True
            elif context.os == "linux" and "cuda_toolkit" in context.discovered_packages:
                enable["cuda_toolkit"] = True

            return cfg
        ```
    """
    config: Dict[str, Any]
    drift_root: Path
    env: Dict[str, str] = field(default_factory=dict)
    discovered_packages: List[str] = field(default_factory=list)

    @property
    def facts(self) -> Dict[str, str]:
        """Convenience accessor for auto-detected drift_* system facts."""
        from ..utils.host_facts import get_cached_system_facts
        cached_keys = get_cached_system_facts().keys()
        return {k: v for k, v in self.env.items() if k in cached_keys}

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


def execute_workspace_hook(hook_path: Path, context: WorkspaceHookContext) -> Dict[str, Any]:
    """Executes the configure_workspace() function from the hook module."""
    return execute_python_hook(
        module_path=hook_path,
        function_name=WORKSPACE_HOOK_FUNCTION_NAME,
        context=context,
        hook_desc="Workspace hook",
        module_name="drift_workspace_hook",
    )


def apply_workspace_hook(
    drift_root: Path,
    config_dict: Dict[str, Any],
    secrets_file_dict: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Resolves and applies the workspace Python hook if configured or present."""
    custom_hook = get_nested_from(config_dict, "workspace.hook_file")

    if custom_hook is None:
        # Check standard default location (config/drift_workspace.py)
        hook_path = drift_root / CONFIG_DIR_NAME / DEFAULT_WORKSPACE_HOOK_FILE_NAME
        if not hook_path.is_file():
            return config_dict
    else:
        parsed_hook = parse_config_path(
            custom_hook,
            "hook_file",
            allow_dot=False,
            context="under [workspace]",
        )
        hook_path = resolve_hybrid_path(
            parsed_hook,
            drift_root / CONFIG_DIR_NAME,
            field_desc="Configured workspace hook_file",
            error_cls=ConfigError,
        )
        if not hook_path.is_file():
            raise ConfigError(
                f"Configured workspace hook_file '{as_posix(custom_hook)}' not found at '{hook_path.as_posix()}'."
            )

    # hook_path is a valid file; execute the hook with context
    from ..config.secrets_config import SecretsConfig, fetch_workspace_secrets
    from ..config.workspace_config import WorkspaceConfig
    from ..utils.host_facts import get_cached_system_facts

    system_facts = get_cached_system_facts()
    resolved_secrets = when_none(
        secrets_file_dict,
        lambda: fetch_workspace_secrets(
            drift_root,
            SecretsConfig.from_dict(config_dict.get("secrets", {})),
        ),
    )
    raw_secrets = get_nested_from(config_dict, "env.secrets", default={}, is_table=True)
    raw_overrides = get_nested_from(config_dict, "env.override", default={}, is_table=True)
    # 6-Tier Precedence: Tier 1 overrides > Tier 2 facts > Tier 3 ambient os.environ > Tier 4 secrets
    real_env = merge_env_dicts(resolved_secrets, raw_secrets, os.environ, system_facts, raw_overrides)

    from ..utils.path_utils import check_is_relative_path
    from pathlib import PureWindowsPath
    source_dir_rel = parse_config_path(
        get_nested_from(config_dict, "workspace.source_directory"),
        "source_directory",
        default=Path("src"),
        allow_dot=False,
        context="under [workspace]",
    )
    if not check_is_relative_path(source_dir_rel) or not check_is_relative_path(PureWindowsPath(as_posix(source_dir_rel))):
        raise ConfigError(f"source_directory '{source_dir_rel.as_posix()}' under [workspace] must be a relative path.")
    source_path = drift_root / source_dir_rel

    context = WorkspaceHookContext(
        config=config_dict,
        drift_root=drift_root,
        env=real_env,
        discovered_packages=WorkspaceConfig.get_package_names_from_dir(source_path),
    )
    return execute_workspace_hook(hook_path, context)
