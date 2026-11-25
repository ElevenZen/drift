"""Package runtime health check and probe execution engine."""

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
        )
    except Exception as e:
        logger.warning(f"Failed to load package config for '{pkg}': {e}")
        return PackageHealthResult(
            package=pkg,
            status=PackageHealthStatus.ERROR,
            error_message=f"Failed to parse package configuration: {e}",
        )

    spec = pkg_config.hooks.health
    if spec is None:
        return PackageHealthResult(
            package=pkg,
            status=PackageHealthStatus.NO_HOOK,
        )

    active_spec = spec.with_overrides(timeout=timeout_override)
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
