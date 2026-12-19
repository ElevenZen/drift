"""Package lifecycle and custom hook direct trigger primitive (drift hook).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Flags Resolution & Tier Validation (run_primitive_trigger_hook)
       ├─ Validates optional `from_tier` is a `PackageTier` instance.
       └─ Merges caller `HookExecFlags` with `workspace_config.settings` via
            `HookExecFlags.resolve(flags, settings=workspace_config.settings)`.

    2. Strict Tier Target Resolution (_resolve_trigger_target, zero cross-tier fallback)
       ├─ Picks initial `config_tier`: explicit `from_tier` (`--from`), else
       │    `LIFECYCLE_HOOK_DEFAULT_TIERS[hook_name]` for lifecycle hooks, else
       │    `PackageTier.INSTALL` for custom hooks.
       ├─ Loads `PackageConfig` fail-fast via `_load_tier_package_config_for_trigger`
       │    (`assert_package_tier_has_config` -> `PackageConfig.from_tier`).
       ├─ Verifies `hook_name` exists (raising `_build_missing_hook_error` if absent).
       └─ Resolves `target_tier` (`from_tier` or `spec.default_tier`); when a custom
            hook declares `SOURCE` or `RENDER`, reloads and verifies `hook_name` in
            `target_tier` before returning `(pkg_config, target_tier)`.

    3. Execution Dispatch (run_primitive_trigger_hook)
       └─ Delegates to `pkg_config.hooks.trigger(hook_name, cwd=cwd, flags=resolved_flags,
            tier=target_tier, render_cache=workspace_config.render_cache)`.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Tier Config Loading & Target Resolution
        _load_tier_package_config_for_trigger, _build_missing_hook_error,
        _resolve_trigger_target

    Layer 2: Direct Hook Trigger Primitive
        run_primitive_trigger_hook
===============================================================================
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from ..config.workspace_config import WorkspaceConfig

from ..config.package_config import PackageConfig
from ..config.package_loader import assert_package_tier_has_config
from ..core.constants import (
    LIFECYCLE_HOOK_DEFAULT_TIERS,
    PackageTier,
)
from ..core.exceptions import ConfigError
from ..models import HookResult
from ..utils.func_utils import branch, when_none
from .lifecycle_hooks import HookExecFlags

logger = logging.getLogger(__name__)


def _load_tier_package_config_for_trigger(
    workspace_config: "WorkspaceConfig",
    package_name: str,
    target_tier: PackageTier,
    dry_run: bool = False,
) -> PackageConfig:
    """Loads PackageConfig from `target_tier` after verifying tier directory and configuration existence."""
    assert_package_tier_has_config(
        workspace_config=workspace_config,
        package_name=package_name,
        tier=target_tier,
    )
    return PackageConfig.from_tier(
        workspace_config=workspace_config,
        package_name=package_name,
        tier=target_tier,
        dry_run=dry_run,
        silent=True,
    )


def _build_missing_hook_error(
    package_name: str,
    hook_name: str,
    pkg_config: PackageConfig,
) -> ConfigError:
    """Constructs a descriptive ConfigError listing configured hooks when `hook_name` is absent."""
    configured_hook_names = tuple(pkg_config.hooks.specs.keys())
    hint = branch(
        bool(configured_hook_names),
        lambda: f"Configured hooks for '{package_name}': {', '.join(configured_hook_names)}",
        lambda: f"No hooks are configured for '{package_name}'.",
    )
    return ConfigError(f"No '{hook_name}' hook configured for package '{package_name}'. {hint}")


def _resolve_trigger_target(
    workspace_config: WorkspaceConfig,
    package_name: str,
    hook_name: str,
    from_tier: Optional[PackageTier],
    dry_run: bool,
) -> Tuple[PackageConfig, PackageTier]:
    """Resolves `(pkg_config, target_tier)` for `drift hook` without cross-tier fallback.

    When `from_tier` is omitted:
    - Lifecycle hooks load from `LIFECYCLE_HOOK_DEFAULT_TIERS[hook_name]`.
    - Custom hooks load from `PackageTier.INSTALL` (matching the default custom hook tier),
      and then re-load `spec.default_tier` if the installed custom hook declared `tier = "source"`
      or `tier = "render"`.
    """
    config_tier: PackageTier = branch(
        from_tier is not None,
        lambda: from_tier,  # type: ignore[return-value]
        hook_name in LIFECYCLE_HOOK_DEFAULT_TIERS,
        lambda: LIFECYCLE_HOOK_DEFAULT_TIERS[hook_name],
        lambda: PackageTier.INSTALL,
    )
    pkg_config = _load_tier_package_config_for_trigger(
        workspace_config=workspace_config,
        package_name=package_name,
        target_tier=config_tier,
        dry_run=dry_run,
    )
    pkg_config.assert_host_os_compatible(f"run hook '{hook_name}'")
    spec = pkg_config.hooks.get(hook_name)
    if spec is None:
        raise _build_missing_hook_error(package_name, hook_name, pkg_config)

    target_tier: PackageTier = when_none(from_tier, lambda: spec.default_tier)
    if target_tier == config_tier:
        return pkg_config, target_tier

    target_cfg = _load_tier_package_config_for_trigger(
        workspace_config=workspace_config,
        package_name=package_name,
        target_tier=target_tier,
        dry_run=dry_run,
    )
    if target_cfg.hooks.get(hook_name) is None:
        raise ConfigError(
            f"Custom hook '{hook_name}' for package '{package_name}' targets tier '{target_tier.value}', "
            f"but is not defined in '{target_cfg.pkg_tier_dir.as_posix()}'. "
            f"Please synchronize '{package_name}' across tiers or pass '--from {config_tier.value}'."
        )
    return target_cfg, target_tier


def run_primitive_trigger_hook(
    workspace_config: WorkspaceConfig,
    package_name: str,
    hook_name: str,
    from_tier: Optional[PackageTier] = None,
    flags: Optional[HookExecFlags] = None,
    cwd: Optional[Path] = None,
) -> HookResult:
    """Loads PackageConfig from the target tier and executes a lifecycle or custom hook.

    Args:
        workspace_config: The active Drift workspace configuration.
        package_name: Target package name.
        hook_name: Lifecycle hook name or custom hook name under [hooks.custom].
        from_tier: Optional PackageTier selector (SOURCE, RENDER, or INSTALL). If omitted:
            - Lifecycle hooks dispatch via `LIFECYCLE_HOOK_DEFAULT_TIERS` (`probe` & `prepare_source` -> SOURCE,
              `post_render` -> RENDER, all others -> INSTALL).
            - Custom hooks inspect the installed package configuration (`PackageTier.INSTALL`) and dispatch
              to `spec.default_tier` (defaulting to `PackageTier.INSTALL`).
        flags: Optional HookExecFlags controlling execution options.
        cwd: Optional working directory override.

    Returns:
        HookResult detailing execution status, duration, steps, and exit status.
    """
    if from_tier is not None and not isinstance(from_tier, PackageTier):
        raise ConfigError(f"from_tier must be a PackageTier instance, got {type(from_tier).__name__}")
    resolved_flags = HookExecFlags.resolve(flags, settings=workspace_config.settings)
    pkg_config, target_tier = _resolve_trigger_target(
        workspace_config=workspace_config,
        package_name=package_name,
        hook_name=hook_name,
        from_tier=from_tier,
        dry_run=resolved_flags.dry_run,
    )
    return pkg_config.hooks.trigger(
        hook_name,
        cwd=cwd,
        flags=resolved_flags,
        tier=target_tier,
        render_cache=workspace_config.render_cache,
    )
