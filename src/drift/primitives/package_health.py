"""Package runtime health check and probe execution engine (`drift health`).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Multi-Package 3-Tier Target Discovery & Aggregation:
        run_primitive_health_checks(workspace_config, package_names=(), timeout_override=None,
                                    from_tier=PackageTier.INSTALL, flags=None) [Layer 3]
            - Validates from_tier is a PackageTier instance (else raises ConfigError)
            - Target Discovery (when package_names is empty):
                * PackageTier.SOURCE  -> workspace_config.filter_source_packages_by_target()
                * PackageTier.RENDER  -> workspace_config.filter_render_packages_by_target()
                * PackageTier.INSTALL -> list(load_state_registry(state_file).packages.keys())
                * Non-empty package_names -> explicit list(package_names)
            - Probes each target via run_one_package_health_probe [Layer 2]
            - Aggregates healthy_count, unhealthy_count (UNHEALTHY, TIMEOUT, MISSING_HOOK, ERROR),
              skipped_count, total_duration_ms, and overall status ("SUCCESS" if unhealthy_count == 0
              else "FAILED")
            -> Returns HealthResult

    2. Single-Package Tier Config Guard & Hook Execution:
        run_one_package_health_probe(workspace_config, pkg, timeout_override=None,
                                     from_tier=PackageTier.INSTALL, flags=None) [Layer 2]
            - Validates PackageTier and resolves HookExecFlags (streaming=False fallback,
              raise_on_error=False override)
            - Fail-Fast Tier Config & Legacy-Root Check (assert_package_tier_has_config):
                * On FileNotFoundError: detects legacy root drift_package.toml in RENDER/INSTALL
                  -> PackageHealthStatus.ERROR (prompting 'drift repair'); otherwise maps
                  SOURCE -> NO_HOOK and RENDER/INSTALL -> NOT_INSTALLED
            - Loads PackageConfig.from_tier (parse failure -> PackageHealthStatus.ERROR)
            - Returns PackageHealthStatus.SKIPPED when [package.requirements] os excludes host OS
            - Returns PackageHealthStatus.NO_HOOK when pkg_config.hooks.health is None
            - Applies timeout_override via parse_hook_timeout + spec.with_timeout and dispatches execution:
                * PackageTier.SOURCE  -> execute_source_hook_spec (renders on-the-fly with render_cache)
                * RENDER / INSTALL    -> execute_hook_spec (runs compiled/static hook directly)
            - Wraps invocation in _catch_health_probe_errors [Layer 1]
            -> Returns PackageHealthResult

    3. Error Normalization & HookResult Mapping:
        _catch_health_probe_errors(trigger_fn, pkg) [Layer 1]
            - Catches HookBinaryMissingError / HookMissingError -> PackageHealthStatus.MISSING_HOOK
            - Catches generic Exception -> PackageHealthStatus.ERROR
            - Delegates returned HookResult to _map_hook_result_to_health_result [Layer 1]:
                * "SKIPPED" -> PackageHealthStatus.NO_HOOK
                * "SUCCESS" -> PackageHealthStatus.HEALTHY
                * timed_out / exit_code == 124 / "timed out" message -> PackageHealthStatus.TIMEOUT
                * Other failure -> PackageHealthStatus.UNHEALTHY

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Hook Result & Error Normalization
        _map_hook_result_to_health_result
        _catch_health_probe_errors
    Layer 2: Single-Package Tier Probe Execution
        run_one_package_health_probe
    Layer 3: Multi-Package Health Check Orchestrator
        run_primitive_health_checks
===============================================================================
"""

import logging
from typing import Callable, List, Optional, Sequence

from ..config.package_config import PackageConfig
from ..config.package_loader import assert_package_tier_has_config
from ..config.workspace_config import WorkspaceConfig
from ..core.constants import DRIFT_INTERNAL_DIR_NAME, PACKAGE_CONFIG_FILE_NAME, PackageTier
from ..core.exceptions import ConfigError, HookBinaryMissingError, HookMissingError
from ..core.state_registry import load_state_registry
from ..hooks.lifecycle_hooks import (
    HookExecFlags,
    execute_hook_spec,
    execute_source_hook_spec,
)
from ..models import (
    HealthResult,
    HookResult,
    PackageHealthResult,
    PackageHealthStatus,
)
from ..utils.config_utils import parse_hook_timeout
from ..utils.func_utils import branch, choose, when_none, when_not_none
from ..utils.path_utils import as_posix

logger = logging.getLogger(__name__)


def _map_hook_result_to_health_result(
    hook_res: HookResult,
    pkg: str,
) -> PackageHealthResult:
    """Converts a lifecycle HookResult into a PackageHealthResult."""
    if hook_res.status == "SKIPPED":
        return PackageHealthResult(
            package=pkg,
            status=PackageHealthStatus.NO_HOOK,
        )
    if hook_res.status == "SUCCESS":
        return PackageHealthResult(
            package=pkg,
            status=PackageHealthStatus.HEALTHY,
            exit_code=hook_res.exit_code,
            stdout=hook_res.stdout or "",
            stderr=hook_res.stderr or "",
            duration_ms=hook_res.duration_ms,
            hook_path=hook_res.hook_path,
        )
    is_timeout = (
        hook_res.timed_out
        or (hook_res.exit_code == 124)
        or ("timed out" in (hook_res.error_message or "").lower())
    )
    status = choose(
        is_timeout,
        PackageHealthStatus.TIMEOUT,
        PackageHealthStatus.UNHEALTHY,
    )
    return PackageHealthResult(
        package=pkg,
        status=status,
        exit_code=hook_res.exit_code,
        stdout=hook_res.stdout or "",
        stderr=hook_res.stderr or "",
        duration_ms=hook_res.duration_ms,
        hook_path=hook_res.hook_path,
        error_message=hook_res.error_message or "",
    )


def _catch_health_probe_errors(
    trigger_fn: Callable[[], HookResult],
    pkg: str,
) -> PackageHealthResult:
    """Safely executes a health hook trigger function, catching errors and mapping to PackageHealthResult."""
    try:
        hook_res = trigger_fn()
    except HookBinaryMissingError as e:
        return PackageHealthResult(
            package=pkg,
            status=PackageHealthStatus.MISSING_HOOK,
            hook_path=e.binary_name or e.hook_name or str(e),
            error_message=str(e),
        )
    except HookMissingError as e:
        return PackageHealthResult(
            package=pkg,
            status=PackageHealthStatus.MISSING_HOOK,
            hook_path=when_none(when_not_none(e.hook_file, as_posix), lambda: e.hook_name or str(e)),
            error_message=str(e),
        )
    except Exception as e:
        return PackageHealthResult(
            package=pkg,
            status=PackageHealthStatus.ERROR,
            error_message=str(e),
        )

    return _map_hook_result_to_health_result(hook_res, pkg)


def run_one_package_health_probe(
    workspace_config: WorkspaceConfig,
    pkg: str,
    timeout_override: Optional[float] = None,
    from_tier: PackageTier = PackageTier.INSTALL,
    flags: Optional[HookExecFlags] = None,
) -> PackageHealthResult:
    """Executes the health probe hook for a single package from source, render, or install tier.

    If from_tier == PackageTier.INSTALL (default) or PackageTier.RENDER:
        Executes the static/rendered hook script directly from install/<pkg>/ or render/<pkg>/ without re-rendering.
    If from_tier == PackageTier.SOURCE:
        Finds the hook script in src/<pkg>/, renders templates on-the-fly into render/<pkg>/,
        and executes the compiled script.
    """
    if not isinstance(from_tier, PackageTier):
        raise ConfigError(f"from_tier must be a PackageTier instance, got {type(from_tier).__name__}")
    tier = from_tier
    hook_flags = HookExecFlags.resolve(
        flags,
        settings=workspace_config.settings,
        fallback=HookExecFlags(streaming=False),
        override=HookExecFlags(raise_on_error=False),
    )

    try:
        assert_package_tier_has_config(workspace_config, pkg, tier)
    except FileNotFoundError as err:
        tier_base = branch(
            tier == PackageTier.RENDER,
            lambda: workspace_config.render_path,
            tier == PackageTier.INSTALL,
            lambda: workspace_config.install_path,
            lambda: None,
        )
        if tier_base is not None and (tier_base / pkg / PACKAGE_CONFIG_FILE_NAME).is_file():
            return PackageHealthResult(
                package=pkg,
                status=PackageHealthStatus.ERROR,
                error_message=(
                    f"Package '{pkg}' in '{tier_base.name}/' contains legacy root '{PACKAGE_CONFIG_FILE_NAME}'. "
                    f"Please run 'drift repair' to migrate metadata into '{DRIFT_INTERNAL_DIR_NAME}/'."
                ),
            )
        missing_status = choose(
            tier == PackageTier.SOURCE, PackageHealthStatus.NO_HOOK,
            PackageHealthStatus.NOT_INSTALLED,
        )
        return PackageHealthResult(
            package=pkg,
            status=missing_status,
            error_message=str(err),
        )

    try:
        pkg_config = PackageConfig.from_tier(
            workspace_config,
            pkg,
            tier,
            dry_run=hook_flags.dry_run,
            silent=True,
        )
    except Exception as e:
        logger.warning(f"Failed to load package config for '{pkg}': {e}")
        return PackageHealthResult(
            package=pkg,
            status=PackageHealthStatus.ERROR,
            error_message=f"Failed to parse package configuration: {e}",
        )

    mismatch_reason = pkg_config.requirements.format_os_mismatch_reason()
    if mismatch_reason is not None:
        return PackageHealthResult(
            package=pkg,
            status=PackageHealthStatus.SKIPPED,
            error_message=mismatch_reason,
        )

    spec = pkg_config.hooks.health
    if spec is None:
        return PackageHealthResult(
            package=pkg,
            status=PackageHealthStatus.NO_HOOK,
        )

    active_spec = branch(
        timeout_override is None,
        lambda: spec,
        lambda: spec.with_timeout(parse_hook_timeout(timeout_override, "Hook timeout", f"for package '{pkg}'")),
    )
    trigger_fn = choose(
        tier == PackageTier.SOURCE,
        lambda: execute_source_hook_spec(
            hooks=pkg_config.hooks,
            spec=active_spec,
            render_cache=workspace_config.render_cache,
            flags=hook_flags,
        ),
        lambda: execute_hook_spec(active_spec, flags=hook_flags),
    )
    return _catch_health_probe_errors(trigger_fn, pkg=pkg)


def run_primitive_health_checks(
    workspace_config: WorkspaceConfig,
    package_names: Sequence[str] = (),
    timeout_override: Optional[float] = None,
    from_tier: PackageTier = PackageTier.INSTALL,
    flags: Optional[HookExecFlags] = None,
) -> HealthResult:
    """Runs health check probes across specific packages (or all packages in from_tier when package_names is empty)."""
    if not isinstance(from_tier, PackageTier):
        raise ConfigError(f"from_tier must be a PackageTier instance, got {type(from_tier).__name__}")
    tier = from_tier
    state_file = workspace_config.install_path / "state.toml"

    def _raise_unsupported_tier() -> list[str]:
        raise ConfigError(f"Unsupported PackageTier: {tier!r}")

    targets = branch(
        bool(package_names),
        lambda: list(package_names),
        tier == PackageTier.SOURCE,
        workspace_config.filter_source_packages_by_target,
        tier == PackageTier.RENDER,
        workspace_config.filter_render_packages_by_target,
        tier == PackageTier.INSTALL,
        lambda: list(load_state_registry(state_file).packages.keys()),
        _raise_unsupported_tier,
    )

    if not targets:
        return HealthResult(
            command="health",
            status="SUCCESS",
            packages=[],
            healthy_count=0,
            unhealthy_count=0,
            skipped_count=0,
            total_duration_ms=0.0,
        )

    results: List[PackageHealthResult] = list(
        map(
            lambda pkg: run_one_package_health_probe(
                workspace_config=workspace_config,
                pkg=pkg,
                timeout_override=timeout_override,
                from_tier=tier,
                flags=flags,
            ),
            targets,
        )
    )
    unhealthy_statuses = (
        PackageHealthStatus.UNHEALTHY,
        PackageHealthStatus.TIMEOUT,
        PackageHealthStatus.MISSING_HOOK,
        PackageHealthStatus.ERROR,
    )
    healthy_count = sum(1 for _ in filter(lambda r: r.status == PackageHealthStatus.HEALTHY, results))
    unhealthy_count = sum(1 for _ in filter(lambda r: r.status in unhealthy_statuses, results))
    skipped_count = len(results) - healthy_count - unhealthy_count
    total_duration = sum(map(lambda r: r.duration_ms, results))
    overall_status = choose(unhealthy_count == 0, "SUCCESS", "FAILED")

    return HealthResult(
        command="health",
        status=overall_status,
        packages=results,
        healthy_count=healthy_count,
        unhealthy_count=unhealthy_count,
        skipped_count=skipped_count,
        total_duration_ms=total_duration,
    )
