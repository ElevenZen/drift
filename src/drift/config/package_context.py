"""Package-level directory, render engine, and environment resolution context.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    PackageContext.create(package_name, workspace_config, ...) resolves tier paths,
    render engines, env_resolve, payload subdir, and `enable_render` -> validated in
    `__post_init__` via `validate()` using the Layer 1 path-validation helpers.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Path Validation Helpers
        _validate_workspace_tier_path_field, _validate_target_dir_field,
        _validate_source_payload_subdir

    Layer 2: Package Shared Context Specification
        PackageContext
            - Resolved paths, render_engines, env_resolve, source_payload_subdir, enable_render
            - validate(), create(), source_payload_dir, override_env_keys, package_envs()
            - tier_dir(tier), hooks_dir(tier), with_source_dir(), with_render_dir(), with_install_dir()
===============================================================================
"""

from __future__ import annotations

import dataclasses
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Any, FrozenSet, Iterator, Optional, Tuple, TYPE_CHECKING

from ..core.constants import (
    DRIFT_HOOKS_DIR_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_INTERNAL_HOOKS_DIR_NAME,
    PackageTier,
)
from ..core.exceptions import ConfigError
from ..utils.config_utils import check_field_types
from ..utils.env_utils import EnvResolve
from ..utils.func_utils import branch, when_none
from ..utils.path_utils import (
    check_is_absolute_path,
    check_is_confined_relative_path,
    check_is_partially_anchored_path,
    check_is_relative_path,
)
from .render_engine_config import RenderEngineRegistry

if TYPE_CHECKING:
    from .workspace_config import WorkspaceConfig


def _validate_workspace_tier_path_field(pkg_name: str, field_name: str, val: Any) -> Optional[str]:
    """Validates that a workspace-owned PackageContext path field is a strictly absolute Path."""
    if not isinstance(val, Path):
        return f"{field_name} must be a Path for package '{pkg_name}', got {type(val).__name__}."
    if not check_is_absolute_path(val):
        return f"{field_name} '{val.as_posix()}' must be an absolute path for package '{pkg_name}'."
    return None


def _validate_target_dir_field(pkg_name: str, val: Any) -> Optional[str]:
    """Validates PackageContext.target_dir (Path and not partially anchored; install-time absoluteness checked by assert_packages_target_dirs_valid)."""
    if not isinstance(val, Path):
        return f"target_dir must be a Path for package '{pkg_name}', got {type(val).__name__}."
    if check_is_partially_anchored_path(val):
        return f"target_dir '{val.as_posix()}' must be a relative or valid absolute path for package '{pkg_name}'."
    return None


def _validate_source_payload_subdir(pkg_name: str, subdir: Any) -> Optional[str]:
    """Validates that source_payload_subdir is a relative Path inside source_dir."""
    if not isinstance(subdir, Path):
        return f"source_payload_subdir must be a Path for package '{pkg_name}', got {type(subdir).__name__}."
    if not check_is_relative_path(subdir):
        return f"source_payload_subdir '{subdir.as_posix()}' must be a relative path for package '{pkg_name}'."
    if not check_is_confined_relative_path(subdir, allow_dot=True):
        return f"source_payload_subdir '{subdir.as_posix()}' escapes package source_dir for package '{pkg_name}'."
    return None


@dataclass(frozen=True)
class PackageContext:
    """Self-contained directory, engine, and environment resolution context for a package.

    All resolved path fields (`source_dir`, `render_dir`, `install_dir`, `target_dir`, `drift_root`)
    are strictly required absolute Paths resolved from WorkspaceConfig plus package-level overrides
    via PackageContext.create().
    """
    package_name: str
    source_dir: Path
    render_dir: Path
    install_dir: Path
    target_dir: Path
    drift_root: Path
    render_engines: RenderEngineRegistry = field(default_factory=RenderEngineRegistry)
    env_resolve: EnvResolve = field(default_factory=EnvResolve)
    source_payload_subdir: Path = Path(".")
    enable_render: bool = True

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates canonical PackageContext invariants:
        - `package_name` must be a non-empty `str`.
        - `source_dir`, `render_dir`, `install_dir`, and `drift_root` must be strictly absolute `Path` instances.
        - `target_dir` must be a non-`.` non-partially-anchored `Path`.
        - `render_engines`, `env_resolve`, and `enable_render` must match `RenderEngineRegistry`, `EnvResolve`, and `bool`.
        - `source_payload_subdir` must be a strictly relative `Path` that does not escape `source_dir` via `..`.
        Collects all independent violations and raises ConfigError.
        """
        if not self.package_name or not isinstance(self.package_name, str):
            raise ConfigError("PackageContext requires a non-empty string 'package_name'.")
        pkg_name = self.package_name
        abs_path_fields: Tuple[str, ...] = (
            "source_dir",
            "render_dir",
            "install_dir",
            "drift_root",
        )
        path_errors: Iterator[str] = filter(None, chain(
                map(lambda f: _validate_workspace_tier_path_field(pkg_name, f, getattr(self, f)), abs_path_fields),
                (_validate_target_dir_field(pkg_name, self.target_dir),),
            ))
        typed_fields: Tuple[Tuple[str, type], ...] = (
            ("render_engines", RenderEngineRegistry),
            ("env_resolve", EnvResolve),
            ("enable_render", bool),
        )
        type_errors = check_field_types(self, typed_fields, context=f"for package '{pkg_name}'")
        subdir_err = _validate_source_payload_subdir(pkg_name, self.source_payload_subdir)
        errors: Tuple[str, ...] = tuple(filter(None, chain(path_errors, type_errors, (subdir_err,))))
        if errors:
            raise ConfigError("\n".join(errors))

    @property
    def override_env_keys(self) -> FrozenSet[str]:
        """Returns the set of environment variable keys declared under [env.override]."""
        return frozenset(self.env_resolve.effective.override.keys())

    @property
    def source_payload_dir(self) -> Path:
        """Returns the package's resolved source payload directory (source_dir / source_payload_subdir)."""
        return self.source_dir / self.source_payload_subdir

    @contextmanager
    def package_envs(self) -> Iterator[None]:
        """Context manager to activate package-specific environment variables and secrets in os.environ."""
        with self.env_resolve.impact.scope():
            yield

    def with_source_dir(self, source_dir: Path) -> "PackageContext":
        """Returns a cloned PackageContext with source_dir rebound to source_dir (or self when unchanged)."""
        if source_dir == self.source_dir:
            return self
        return dataclasses.replace(self, source_dir=source_dir)

    def with_render_dir(self, render_dir: Path) -> "PackageContext":
        """Returns a cloned PackageContext with render_dir rebound to render_dir (or self when unchanged)."""
        if render_dir == self.render_dir:
            return self
        return dataclasses.replace(self, render_dir=render_dir)

    def with_install_dir(self, install_dir: Path) -> "PackageContext":
        """Returns a cloned PackageContext with install_dir rebound to install_dir (or self when unchanged)."""
        if install_dir == self.install_dir:
            return self
        return dataclasses.replace(self, install_dir=install_dir)

    def tier_dir(self, tier: PackageTier) -> Path:
        """Returns the package root directory for the requested tier."""
        if not isinstance(tier, PackageTier):
            raise ConfigError(f"tier must be a PackageTier instance, got {type(tier).__name__}")
        if tier == PackageTier.SOURCE:
            return self.source_dir
        if tier == PackageTier.RENDER:
            return self.render_dir
        if tier == PackageTier.INSTALL:
            return self.install_dir
        raise ConfigError(f"Unsupported PackageTier: {tier!r}")

    def hooks_dir(self, tier: PackageTier) -> Path:
        """Returns the control-plane hooks directory for the requested tier."""
        tier_root = self.tier_dir(tier)
        return branch(
            tier == PackageTier.SOURCE,
            lambda: tier_root / DRIFT_HOOKS_DIR_NAME,
            lambda: tier_root / DRIFT_INTERNAL_DIR_NAME / DRIFT_INTERNAL_HOOKS_DIR_NAME,
        )

    @classmethod
    def create(
        cls,
        package_name: str,
        workspace_config: "WorkspaceConfig",
        target_dir_override: Optional[Path] = None,
        render_engines_override: Optional[RenderEngineRegistry] = None,
        env_resolve: Optional[EnvResolve] = None,
        source_payload_subdir: Path = Path("."),
        enable_render: bool = True,
    ) -> "PackageContext":
        """Builds a resolved PackageContext from workspace_config and optional package overrides."""
        if not package_name or not isinstance(package_name, str):
            raise ConfigError("package_name must be provided when constructing PackageContext.")
        if workspace_config is None:
            raise ConfigError(
                f"workspace_config must be provided when constructing PackageContext for package '{package_name}'."
            )
        return cls(
            package_name=package_name,
            source_dir=workspace_config.source_path / package_name,
            render_dir=workspace_config.render_path / package_name,
            install_dir=workspace_config.install_path / package_name,
            target_dir=when_none(target_dir_override, lambda: workspace_config.default_target_path),
            render_engines=when_none(render_engines_override, lambda: workspace_config.render_engine_configs),
            env_resolve=when_none(env_resolve, EnvResolve),
            source_payload_subdir=source_payload_subdir,
            enable_render=enable_render,
            drift_root=workspace_config.drift_root,
        )
