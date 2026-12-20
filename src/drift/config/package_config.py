"""Package-specific configuration data models and execution context.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Package Section & Dependency Parsing (PackageDependency -> PackageDependencies -> PackageSectionConfig)
       ├─ PackageDependency.parse_raw / from_dict & PackageDependencies.from_list:
       │    parse shorthand strings or tables and guard against duplicates / self-deps.
       └─ PackageSectionConfig.from_dict -> create -> validate: validates [package]
            options (including cross-OS `target_directory_windows` PureWindowsPath checks,
            selecting it on Windows), resolves `hook_file`, and demotes `install_method`
            from `symlink` to `copy` on Windows when `enable_symlink_on_windows` is False.

    2. 4-Stage Package Configuration Assembly (PackageConfig.from_dict / create / default)
       ├─ Stage 1: Parse `[package.requirements]` (`PackageRequirements.from_dict`) so
       │    cross-OS applicability is known before host `Path` binding, then parse
       │    `[package]` via `PackageSectionConfig.from_dict`.
       ├─ Stage 2: Parse `[render.*]` overrides and overlay onto workspace engines.
       ├─ Stage 3: Resolve `[env]` with package facts (`EnvResolve`).
       └─ Stage 4: Build `PackageContext`, parse `[hooks]` via `PackageHooks.from_dict`
            (always syntax-validating cross-OS, binding host `HookCommand`s only when OS-compatible),
            and validate canonical invariants in `__post_init__` via `validate()`.

    3. Tier Loading, Immutable Rebinding & Runtime Helpers (PackageConfig)
       ├─ Tier loaders: `from_tier()`, `compile_from_source_dir()`, `from_source_dir()`,
       │    `from_render_dir()`, `from_install_dir()`.
       ├─ Immutable rebinding: `with_context()`.
       └─ Runtime queries: `get_install_method()` (Windows symlink privilege check),
            `get_drift_package_facts()`, `evaluate_requirements()`.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Package Metadata & Section Specifications
        PackageDependency
            - validate(), from_dict(), parse_raw()
        PackageDependencies
            - validate(), create(), with_package_name(), from_list()
            - required_names, optional_names, all_names
        PackageSectionConfig
            - [package] section options (`name`, `install_method`, `target_directory`,
              `target_directory_windows`, `source_directory`, `hook_file`, `sudo`,
              `auto_rollback`, `fully_controlled_dirs`, `enable_render`, `enable_install`,
              `dependencies`)
            - create(), validate(), from_dict()

    Layer 2: Top-Level Package Model Container
        PackageConfig
            - validate(), create(), default(), from_dict()
            - from_tier(), compile_from_source_dir(), from_source_dir(),
              from_render_dir(), from_install_dir()
            - with_context()
            - get_install_method(), get_target_directory(), get_source_directory_to_render(),
              get_render_engines(), is_package_config_file(), get_drift_package_facts(),
              evaluate_requirements()
===============================================================================
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field, replace
from itertools import starmap
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import (
    Any,
    ClassVar,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
    TYPE_CHECKING,
)

from ..core.constants import (
    CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION,
    SYNTAX_VERSION_KEY,
    InstallMethod,
    PackageTier,
)
from ..core.exceptions import ConfigError
from ..core.mixins import AlwaysTruthy
from ..utils.env_utils import (
    EnvResolve,
    parse_env_dict,
    resolve_env_configs,
)
from ..utils.file_inspect import check_can_symlink
from ..utils.func_utils import (
    branch,
    choose,
    star_filter,
    when_none,
)
from ..utils.config_utils import (
    capture_config_error,
    check_bool_fields,
    check_duplicate_keys,
    check_field_types,
    parse_bool_value,
    parse_config_path,
    parse_optional_config_path,
    parse_syntax_version,
    partition_config_outcomes,
    validate_known_keys,
)
from ..utils.path_utils import (
    as_posix,
    check_is_absolute_path,
    check_is_confined_relative_path,
    check_is_partially_anchored_path,
    check_is_relative_path,
    expand_path,
)
from .package_context import PackageContext
from .package_hooks import PackageHooks
from .package_requirements import PackageRequirements
from .render_engine_config import (
    RenderEngineOverride,
    RenderEngineRegistry,
    parse_render_engine_overrides,
)

if TYPE_CHECKING:
    from ..hooks.lifecycle_hooks import HookExecFlags
    from ..render.render_cache import RenderCache
    from .workspace_config import WorkspaceConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PackageDependency(AlwaysTruthy):
    """Declares a dependency on another package for install ordering and prerequisite validation."""

    KNOWN_KEYS: ClassVar[Tuple[str, ...]] = ("name", "optional")

    name: str
    optional: bool = False

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates PackageDependency invariants: `name` must be a non-empty trimmed `str`
        and `optional` must be a strict `bool` instance.
        """
        errors = tuple(filter(None, (
                    choose(
                        not isinstance(self.name, str)
                        or not self.name.strip()
                        or self.name != self.name.strip(),
                        "PackageDependency.name must be a non-empty trimmed string.",
                        None,
                    ),
                    *check_bool_fields(self, ("optional",), prefix="PackageDependency."),
                )))
        if errors:
            raise ConfigError("\n".join(errors))

    @classmethod
    def from_dict(
        cls,
        data: Any,
        package_name: str,
        index: Optional[int] = None,
    ) -> "PackageDependency":
        """Parses and validates a dependency table (`{ name = '...', optional = ... }`)."""
        label = choose(index is not None, f"dependencies[{index}]", "dependency")
        if not isinstance(data, Mapping):
            raise ConfigError(f"{label} must be a table for package '{package_name}'.")

        _, unknown_err = capture_config_error(
            lambda: validate_known_keys(
                data,
                cls.KNOWN_KEYS,
                message_prefix=f"Unknown key(s) in {label}",
                suffix=f" for package '{package_name}'",
            )
        )

        raw_name = data.get("name")
        has_valid_name = isinstance(raw_name, str) and bool(raw_name.strip())
        name_err = choose(
            not has_valid_name,
            f"{label} must have a non-empty string 'name' key for package '{package_name}'.",
            None,
        )

        raw_opt = data.get("optional")
        parsed_opt, opt_err = branch(
            raw_opt is None,
            lambda: (False, None),
            not isinstance(raw_opt, (bool, str)),
            lambda: (
                False,
                f"'optional' in {label} must be a boolean or boolean string for package '{package_name}', "
                f"got {type(raw_opt).__name__}.",
            ),
            lambda: capture_config_error(
                lambda: parse_bool_value(
                    raw_opt,
                    default=False,
                    strict=True,
                    context=f"{label}.optional for package '{package_name}'",
                )
            ),
        )

        errors = tuple(filter(None, (name_err, opt_err, unknown_err)))
        if errors or parsed_opt is None or not isinstance(raw_name, str):
            raise ConfigError("\n".join(errors))
        return cls(name=raw_name.strip(), optional=parsed_opt)

    @classmethod
    def parse_raw(
        cls,
        raw_item: Any,
        package_name: str,
        index: Optional[int] = None,
    ) -> "PackageDependency":
        """Parses either a dependency shorthand string or a dependency table (`from_dict`)."""
        label = choose(index is not None, f"dependencies[{index}]", "dependency")
        if isinstance(raw_item, str):
            dep_name = raw_item.strip()
            if not dep_name:
                raise ConfigError(f"{label} cannot be empty for package '{package_name}'.")
            return cls(name=dep_name, optional=False)
        if isinstance(raw_item, Mapping):
            return cls.from_dict(raw_item, package_name=package_name, index=index)
        raise ConfigError(f"{label} must be a string or table for package '{package_name}'.")


@dataclass(frozen=True)
class PackageDependencies:
    """Encapsulates package dependency declarations with inspection helpers."""

    items: Tuple[PackageDependency, ...] = ()
    package_name: str = ""

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates PackageDependencies invariants:
        - `package_name` must be a `str`.
        - `items` must be a `tuple` whose elements are all `PackageDependency` instances.
        - `items` must not contain duplicate dependency names, and when `package_name` is non-empty,
          no dependency may equal `package_name` (no self-dependency).
        Collects all independent errors and raises ConfigError.
        """
        pkg_name_ok = isinstance(self.package_name, str)
        pkg_name_err = choose(
            not pkg_name_ok,
            f"PackageDependencies.package_name must be a string, got {type(self.package_name).__name__}.",
            None,
        )
        if not isinstance(self.items, tuple):
            errors = tuple(filter(None,
                    (pkg_name_err, "PackageDependencies.items must be a tuple of PackageDependency instances."),
                ))
            raise ConfigError("\n".join(errors))

        all_deps = all(isinstance(d, PackageDependency) for d in self.items)
        items_type_err = choose(
            all_deps,
            None,
            "PackageDependencies.items must be a tuple of PackageDependency instances.",
        )
        valid_items: Tuple[PackageDependency, ...] = tuple(
            d for d in self.items if isinstance(d, PackageDependency)
        )
        has_owner_name = pkg_name_ok and bool(self.package_name)
        self_dep_err = choose(
            has_owner_name and any(dep.name == self.package_name for dep in valid_items),
            f"Package '{self.package_name}' cannot depend on itself.",
            None,
        )
        dup_suffix = choose(has_owner_name, f" in package '{self.package_name}'", "")
        dup_errs = check_duplicate_keys(
            valid_items,
            lambda dep: dep.name,
            lambda dep_name: f"Duplicate dependency '{dep_name}'{dup_suffix}.",
        )
        errors = tuple(filter(None, (pkg_name_err, items_type_err, self_dep_err, *dup_errs)))
        if errors:
            raise ConfigError("\n".join(errors))

    @classmethod
    def create(
        cls,
        items: Iterable[PackageDependency] = (),
        package_name: str = "",
    ) -> "PackageDependencies":
        """Normalizes a sequence of PackageDependency items into a validated PackageDependencies tuple."""
        if isinstance(items, (str, bytes, bytearray)) or not isinstance(items, Iterable):
            raise ConfigError("PackageDependencies.items must be a sequence of PackageDependency instances.")
        return cls(items=tuple(items), package_name=package_name)

    def with_package_name(self, package_name: str) -> "PackageDependencies":
        """Returns an identity-preserving copy bound to `package_name` (enforcing self-dependency checks)."""
        if self.package_name == package_name:
            return self
        return replace(self, package_name=package_name)

    @property
    def required_names(self) -> List[str]:
        """Names of all non-optional (required) dependencies."""
        return list(map(lambda dep: dep.name, filter(lambda dep: not dep.optional, self.items)))

    @property
    def optional_names(self) -> List[str]:
        """Names of all optional dependencies."""
        return list(map(lambda dep: dep.name, filter(lambda dep: dep.optional, self.items)))

    @property
    def all_names(self) -> List[str]:
        """Names of all declared dependencies."""
        return list(map(lambda dep: dep.name, self.items))

    def __iter__(self) -> Iterator[PackageDependency]:
        return iter(self.items)

    def __len__(self) -> int:
        return len(self.items)

    def __bool__(self) -> bool:
        return bool(self.items)

    @classmethod
    def from_list(cls, raw_deps: Any, package_name: str) -> "PackageDependencies":
        """Parses and validates a TOML list of dependency strings or tables, aggregating all errors."""
        if not isinstance(raw_deps, list):
            raise ConfigError(f"dependencies must be a list for package '{package_name}'.")

        outcomes: Tuple[Tuple[Optional[PackageDependency], Optional[str]], ...] = tuple(
            starmap(
                lambda idx, item: capture_config_error(
                    lambda: PackageDependency.parse_raw(item, package_name=package_name, index=idx)
                ),
                enumerate(raw_deps),
            )
        )
        parsed_deps, item_errs = partition_config_outcomes(outcomes)
        validated_deps, container_err = capture_config_error(
            lambda: cls(items=parsed_deps, package_name=package_name)
        )
        errors = tuple(filter(None, (*item_errs, container_err)))
        if errors or validated_deps is None:
            raise ConfigError("\n".join(errors))
        return validated_deps


def _resolve_package_target_directory(
    raw_target_dir: Any,
    raw_win_target: Any,
    package_name: str,
    workspace_config: "WorkspaceConfig",
    requirements: Optional[PackageRequirements] = None,
) -> Union[Path, str]:
    """Validates `target_directory` and `target_directory_windows` across platforms and selects the host target."""
    if raw_win_target is not None:
        if not isinstance(raw_win_target, (str, Path)):
            raise ConfigError(
                f"target_directory_windows for package '{package_name}' must be a Path or str, "
                f"got {type(raw_win_target).__name__}."
            )
        win_text = as_posix(raw_win_target).strip()
        win_path = PureWindowsPath(win_text)
        if not win_text or win_path == PureWindowsPath(".") or check_is_partially_anchored_path(win_path):
            raise ConfigError(
                f"Package '{package_name}' target_directory_windows '{win_text}' must be a non-empty, "
                "non-dot relative or valid Windows absolute path."
            )

    target_text = ""
    if raw_target_dir is not None:
        if not isinstance(raw_target_dir, (str, Path)):
            raise ConfigError(
                f"target_directory for package '{package_name}' must be a Path or str, "
                f"got {type(raw_target_dir).__name__}."
            )
        target_text = as_posix(raw_target_dir).strip()
        if not target_text or PurePosixPath(target_text) == PurePosixPath(".") or Path(target_text) == Path("."):
            raise ConfigError(
                f"target_directory for package '{package_name}' cannot be empty or '.'."
            )

    if sys.platform == "win32" and raw_win_target is not None:
        return raw_win_target
    if raw_target_dir is None:
        return workspace_config.default_target_path
    if requirements is not None and requirements.check_foreign_os_path_is_inactive_absolute(
        target_text,
        field_desc=f"Package '{package_name}' target_directory",
    ):
        return workspace_config.default_target_path
    return raw_target_dir


def _resolve_package_hook_file(
    raw_hook_file: Any,
    pkg_source_dir: Path,
    package_name: str,
    requirements: Optional[PackageRequirements] = None,
) -> Optional[Path]:
    """Validates `[package] hook_file` across platforms and resolves it against `pkg_source_dir` when active."""
    if raw_hook_file is None:
        return None
    if not isinstance(raw_hook_file, (str, Path)):
        raise ConfigError(
            f"hook_file for package '{package_name}' must be a Path or str, got {type(raw_hook_file).__name__}."
        )
    hook_text = as_posix(raw_hook_file).strip()
    if not hook_text or PurePosixPath(hook_text) == PurePosixPath(".") or Path(hook_text) == Path("."):
        raise ConfigError(f"hook_file for package '{package_name}' cannot be empty or '.'.")
    if requirements is not None and requirements.check_foreign_os_path_is_inactive_absolute(
        hook_text,
        field_desc=f"hook_file for package '{package_name}'",
    ):
        return None
    return parse_optional_config_path(
        raw_hook_file,
        "hook_file",
        empty_as_none=False,
        allow_dot=False,
        base_dir=pkg_source_dir,
        context=f"for package '{package_name}'",
    )


@dataclass(frozen=True)
class PackageSectionConfig(AlwaysTruthy):
    """Represents package-level metadata and behaviors configured inside the [package] section of drift_package.toml."""

    KNOWN_KEYS: ClassVar[Tuple[str, ...]] = (
        "name",
        "install_method",
        "target_directory",
        "target_directory_windows",
        "source_directory",
        "hook_file",
        "sudo",
        "auto_rollback",
        "fully_controlled_dirs",
        "enable_render",
        "enable_install",
        "dependencies",
        "requirements",
    )

    name: str
    install_method: InstallMethod = InstallMethod.DEFAULT
    target_directory: Path = field(default_factory=lambda: expand_path("~"))
    source_directory: Path = Path(".")
    hook_file: Optional[Path] = None
    sudo: bool = False
    auto_rollback: bool = False
    fully_controlled_dirs: Tuple[Path, ...] = ()
    enable_render: bool = True
    enable_install: bool = True
    dependencies: PackageDependencies = field(default_factory=PackageDependencies)

    def __post_init__(self) -> None:
        self.validate()

    @classmethod
    def create(
        cls,
        name: str,
        install_method: Optional[InstallMethod] = None,
        target_directory: Optional[Union[str, Path]] = None,
        source_directory: Optional[Union[str, Path]] = None,
        hook_file: Optional[Union[Path, str]] = None,
        sudo: bool = False,
        auto_rollback: bool = False,
        fully_controlled_dirs: Iterable[Path] = (),
        enable_render: bool = True,
        enable_install: bool = True,
        dependencies: Optional[PackageDependencies] = None,
    ) -> "PackageSectionConfig":
        """Normalizes optional/path/sequence inputs and constructs a validated PackageSectionConfig."""
        if not isinstance(name, str):
            raise ConfigError(f"Package name must be a string, got {type(name).__name__}")
        if install_method is not None and not isinstance(install_method, InstallMethod):
            raise ConfigError(f"install_method must be an InstallMethod instance, got {type(install_method).__name__}")
        if dependencies is not None and not isinstance(dependencies, PackageDependencies):
            raise ConfigError(f"dependencies must be a PackageDependencies instance, got {type(dependencies).__name__}")
        if isinstance(fully_controlled_dirs, (str, bytes, bytearray)) or not isinstance(fully_controlled_dirs, Iterable):
            raise ConfigError(f"fully_controlled_dirs must be a sequence for package '{name}'.")

        pkg_ctx = choose(bool(name), f"for package '{name}'", "")
        non_null_deps = when_none(dependencies, lambda: PackageDependencies(package_name=name))
        resolved_deps = branch(
            not non_null_deps.package_name,
            lambda: non_null_deps.with_package_name(name),
            lambda: non_null_deps,
        )
        return cls(
            name=name,
            install_method=when_none(install_method, InstallMethod.DEFAULT),
            target_directory=parse_config_path(
                target_directory,
                "target_directory",
                default=Path("~"),
                expand=True,
                allow_dot=False,
                context=pkg_ctx,
            ),
            source_directory=parse_config_path(
                source_directory,
                "source_directory",
                default=Path("."),
                allow_dot=True,
                context=pkg_ctx,
            ),
            hook_file=parse_optional_config_path(
                hook_file,
                "hook_file",
                empty_as_none=False,
                allow_dot=False,
                context=pkg_ctx,
            ),
            sudo=sudo,
            auto_rollback=auto_rollback,
            fully_controlled_dirs=tuple(fully_controlled_dirs),
            enable_render=enable_render,
            enable_install=enable_install,
            dependencies=resolved_deps,
        )

    def validate(self) -> None:
        """Validates canonical PackageSectionConfig invariants (ordered per drift_package_default.toml):
        - `name` must be a non-empty `str`.
        - `install_method` must be an `InstallMethod` enum instance.
        - `target_directory` must be a non-`.` non-partially-anchored `Path`.
        - `source_directory` must be a strictly relative `Path` that does not traverse outside the package root (`..`).
        - `hook_file` must be `None` or a strictly absolute `Path`.
        - `sudo`, `auto_rollback`, `enable_render`, and `enable_install` must be strict `bool` instances.
        - `fully_controlled_dirs` must be a `tuple` of non-`.`, non-`..`-escaping strictly relative `Path` instances.
        - `dependencies` must be a `PackageDependencies` instance with no self-dependency (`dep.name != self.name`)
          and `dependencies.package_name in ("", self.name)`.
        Collects all independent errors in a single pass and raises ConfigError.
        """
        name_ok = isinstance(self.name, str) and bool(self.name)
        pkg_label = choose(isinstance(self.name, str), self.name, repr(self.name))

        def _check_target_dir() -> Optional[str]:
            if not isinstance(self.target_directory, Path):
                return f"target_directory must be a Path for package '{pkg_label}'."
            if self.target_directory == Path("."):
                return f"Package '{pkg_label}' target_directory cannot be '.' or empty."
            if check_is_partially_anchored_path(self.target_directory):
                return (
                    f"Package '{pkg_label}' target_directory '{self.target_directory.as_posix()}' "
                    "must be a relative or valid absolute path."
                )
            return None

        def _check_source_dir() -> Optional[str]:
            if not isinstance(self.source_directory, Path):
                return f"source_directory must be a Path for package '{pkg_label}'."
            if not check_is_relative_path(self.source_directory):
                return f"Package '{pkg_label}' source_directory '{self.source_directory.as_posix()}' must be a relative path."
            if not check_is_confined_relative_path(self.source_directory, allow_dot=True):
                return f"Package '{pkg_label}' source_directory '{self.source_directory.as_posix()}' escapes package root."
            return None

        def _check_hook_file() -> Optional[str]:
            if self.hook_file is None:
                return None
            if not isinstance(self.hook_file, Path):
                return f"hook_file must be a Path for package '{pkg_label}'."
            if not check_is_absolute_path(self.hook_file):
                return f"hook_file must be an absolute Path for package '{pkg_label}'."
            return None

        def _check_fcd_entry(d: Any) -> Optional[str]:
            if not isinstance(d, Path):
                return f"fully_controlled_dirs entries must be Path objects for package '{pkg_label}'."
            if not check_is_relative_path(d):
                return f"fully_controlled_dirs entry '{d.as_posix()}' must be a relative path for package '{pkg_label}'."
            if not check_is_confined_relative_path(d, allow_dot=False):
                return (
                    f"fully_controlled_dirs entry '{d.as_posix()}' must be a non-dot relative subdirectory "
                    f"inside target_directory for package '{pkg_label}'."
                )
            return None

        def _check_dependencies() -> Tuple[Optional[str], ...]:
            if not isinstance(self.dependencies, PackageDependencies):
                return (f"dependencies must be a PackageDependencies instance for package '{pkg_label}'.",)
            owner_mismatch_err = choose(
                name_ok and bool(self.dependencies.package_name) and self.dependencies.package_name != self.name,
                (
                    f"dependencies.package_name '{self.dependencies.package_name}' must match "
                    f"package name '{self.name}'."
                ),
                None,
            )
            self_dep_err = choose(
                name_ok and any(dep.name == self.name for dep in self.dependencies.items),
                f"Package '{self.name}' cannot depend on itself.",
                None,
            )
            return (owner_mismatch_err, self_dep_err)

        bool_errs = check_bool_fields(
            self,
            ("sudo", "auto_rollback", "enable_render", "enable_install"),
            context=f"for package '{pkg_label}'",
        )
        fcd_errs = branch(
            isinstance(self.fully_controlled_dirs, tuple),
            lambda: tuple(map(_check_fcd_entry, self.fully_controlled_dirs)),
            lambda: (f"fully_controlled_dirs must be a tuple for package '{pkg_label}'.",),
        )
        errors = tuple(filter(None, (
                    choose(
                        not name_ok,
                        "Package config must have a non-empty 'name'.",
                        None,
                    ),
                    choose(
                        not isinstance(self.install_method, InstallMethod),
                        (
                            f"Invalid install_method '{self.install_method}' for package '{pkg_label}'. "
                            "Must be an InstallMethod instance."
                        ),
                        None,
                    ),
                    _check_target_dir(),
                    _check_source_dir(),
                    _check_hook_file(),
                    *bool_errs,
                    *fcd_errs,
                    *_check_dependencies(),
                )))
        if errors:
            raise ConfigError("\n".join(errors))

    @classmethod
    def from_dict(
        cls,
        data: Any,
        package_name: str,
        workspace_config: "WorkspaceConfig",
        requirements: Optional[PackageRequirements] = None,
    ) -> "PackageSectionConfig":
        """Builds a PackageSectionConfig instance from a parsed TOML [package] dictionary."""
        if not isinstance(data, dict):
            raise ConfigError(f"[package] must be a TOML table for package '{package_name}'.")
        if workspace_config is None:
            raise ConfigError(f"workspace_config must be provided when constructing PackageSectionConfig for package '{package_name}'.")

        name_str = choose(bool(package_name), f" for package '{package_name}'", "")
        validate_known_keys(
            data,
            cls.KNOWN_KEYS,
            message_prefix="Unknown package option",
            suffix=name_str,
        )

        raw_name = data.get("name")
        if raw_name is not None:
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise ConfigError(
                    f"[package] 'name' must be a non-empty string{name_str}, got {raw_name!r}."
                )
            if package_name and raw_name != package_name:
                raise ConfigError(
                    f"[package] name '{raw_name}' does not match package directory '{package_name}'."
                )
        name = str(raw_name or package_name)
        effective_requirements = when_none(
            requirements,
            lambda: PackageRequirements.from_dict(data.get("requirements"), package_name=name),
        )

        raw_deps = data.get("dependencies", [])
        deps = PackageDependencies.from_list(raw_deps, package_name=name)

        fcd = data.get("fully_controlled_dirs", [])
        if not isinstance(fcd, list):
            raise ConfigError(f"fully_controlled_dirs must be a list of strings for package '{name}'.")

        def _parse_fcd_item(idx: int, item: Any) -> Tuple[Optional[Path], Optional[str]]:
            if not isinstance(item, (str, Path)):
                return (
                    None,
                    f"fully_controlled_dirs[{idx}] must be a non-empty string for package '{name}', got {type(item).__name__}.",
                )
            text = as_posix(item).strip()
            if not text:
                return None, f"fully_controlled_dirs[{idx}] cannot be empty for package '{name}'."
            return Path(text), None

        fcd_list, fcd_item_errs = partition_config_outcomes(starmap(_parse_fcd_item, enumerate(fcd)))
        if fcd_item_errs:
            raise ConfigError("\n".join(fcd_item_errs))

        resolved_target_dir = _resolve_package_target_directory(
            raw_target_dir=data.get("target_directory"),
            raw_win_target=data.get("target_directory_windows"),
            package_name=name,
            workspace_config=workspace_config,
            requirements=effective_requirements,
        )
        pkg_source_dir = workspace_config.source_path / name
        resolved_hook_file = _resolve_package_hook_file(
            raw_hook_file=data.get("hook_file"),
            pkg_source_dir=pkg_source_dir,
            package_name=name,
            requirements=effective_requirements,
        )

        raw_install_method = data.get("install_method")
        if raw_install_method is not None:
            try:
                parsed_install_method = InstallMethod.from_str(raw_install_method)
            except ValueError as e:
                raise ConfigError(f"Invalid install_method '{raw_install_method}' for package '{name}'. Must be 'symlink' or 'copy'.") from e
        else:
            parsed_install_method = workspace_config.workspace.default_install_method

        if (
            sys.platform == "win32"
            and not workspace_config.settings.enable_symlink_on_windows
            and parsed_install_method == InstallMethod.SYMLINK
        ):
            logger.debug(
                f"Demoting install_method from 'symlink' to 'copy' for package '{name}' "
                "on Windows because enable_symlink_on_windows is false."
            )
            parsed_install_method = InstallMethod.COPY

        sec = cls.create(
            name=name,
            source_directory=data.get("source_directory"),
            enable_render=parse_bool_value(
                data.get("enable_render", True),
                default=True,
                strict=True,
                context=f"Package '{name}' [package] enable_render",
            ),
            enable_install=parse_bool_value(
                data.get("enable_install", True),
                default=True,
                strict=True,
                context=f"Package '{name}' [package] enable_install",
            ),
            install_method=parsed_install_method,
            target_directory=resolved_target_dir,
            sudo=parse_bool_value(
                data.get("sudo", False),
                default=False,
                strict=True,
                context=f"Package '{name}' [package] sudo",
            ),
            auto_rollback=parse_bool_value(
                data.get("auto_rollback", False),
                default=False,
                strict=True,
                context=f"Package '{name}' [package] auto_rollback",
            ),
            fully_controlled_dirs=fcd_list,
            hook_file=resolved_hook_file,
            dependencies=deps,
        )
        return sec


@dataclass(frozen=True)
class PackageConfig(AlwaysTruthy):
    """Represents the complete, immutable package configuration container."""
    KNOWN_TOP_SECTIONS: ClassVar[Tuple[str, ...]] = (
        SYNTAX_VERSION_KEY,
        "package",
        "hooks",
        "env",
        "render",
    )
    KNOWN_PACKAGE_KEYS: ClassVar[Tuple[str, ...]] = PackageSectionConfig.KNOWN_KEYS

    package: PackageSectionConfig
    ctx: PackageContext = field(repr=False)
    hooks: PackageHooks
    source_files: Tuple[Path, ...] = ()
    requirements: PackageRequirements = field(default_factory=PackageRequirements)
    render_engine_overrides: Tuple[RenderEngineOverride, ...] = ()
    tier: PackageTier = PackageTier.SOURCE
    syntax_version: int = CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION

    def __post_init__(self) -> None:
        self.validate()

    @property
    def name(self) -> str:
        """Canonical name of the package."""
        return self.package.name

    @property
    def env_resolve(self) -> EnvResolve:
        """Returns the resolved environment configuration from PackageContext."""
        return self.ctx.env_resolve

    @property
    def pkg_tier_dir(self) -> Path:
        """Returns the package root directory for the active tier from PackageContext."""
        return self.ctx.tier_dir(self.tier)

    @classmethod
    def create(
        cls,
        package: PackageSectionConfig,
        ctx: PackageContext,
        source_files: Iterable[Path] = (),
        hooks: Optional[PackageHooks] = None,
        requirements: Optional[PackageRequirements] = None,
        render_engine_overrides: Sequence[RenderEngineOverride] = (),
        tier: PackageTier = PackageTier.SOURCE,
        syntax_version: int = CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION,
    ) -> "PackageConfig":
        """Normalizes sequences, aligns PackageHooks to (ctx, tier), and constructs a validated PackageConfig."""
        if not isinstance(package, PackageSectionConfig):
            raise ConfigError(f"package must be a PackageSectionConfig instance, got {type(package).__name__}")
        if not isinstance(ctx, PackageContext):
            raise ConfigError(f"ctx must be a PackageContext instance, got {type(ctx).__name__}")
        if not isinstance(tier, PackageTier):
            raise ConfigError(f"tier must be a PackageTier instance, got {type(tier).__name__}")
        if hooks is not None and not isinstance(hooks, PackageHooks):
            raise ConfigError(f"hooks must be a PackageHooks instance, got {type(hooks).__name__}")
        if requirements is not None and not isinstance(requirements, PackageRequirements):
            raise ConfigError(f"requirements must be a PackageRequirements instance, got {type(requirements).__name__}")
        if isinstance(source_files, (str, bytes, bytearray)) or not isinstance(source_files, Iterable):
            raise ConfigError(f"source_files must be a sequence for package '{package.name}'.")
        if (
            not isinstance(render_engine_overrides, Sequence)
            or isinstance(render_engine_overrides, (str, bytes, bytearray, Mapping))
        ):
            raise ConfigError(
                "render_engine_overrides must be a Sequence of RenderEngineOverride instances, "
                f"got {type(render_engine_overrides).__name__}"
            )

        resolved_hooks = when_none(hooks, lambda: PackageHooks(ctx=ctx, tier=tier))
        aligned_hooks = branch(
            resolved_hooks.ctx != ctx or resolved_hooks.tier != tier,
            lambda: resolved_hooks.with_context(ctx, tier=tier),
            lambda: resolved_hooks,
        )
        return cls(
            package=package,
            ctx=ctx,
            hooks=aligned_hooks,
            source_files=tuple(source_files),
            requirements=when_none(requirements, PackageRequirements),
            render_engine_overrides=tuple(render_engine_overrides),
            tier=tier,
            syntax_version=syntax_version,
        )

    @classmethod
    def default(
        cls,
        package_name: str,
        workspace_config: "WorkspaceConfig",
        tier: PackageTier = PackageTier.SOURCE,
    ) -> "PackageConfig":
        """Constructs a minimal fallback PackageConfig resolved against workspace_config when no drift_package.toml is present."""
        return cls.from_dict(
            {},
            package_name=package_name,
            workspace_config=workspace_config,
            tier=tier,
        )

    def with_context(
        self,
        new_ctx: PackageContext,
        tier: Optional[PackageTier] = None,
    ) -> "PackageConfig":
        """Returns a cloned PackageConfig with its PackageContext, PackageHooks, and optional tier rebound (or self when unchanged)."""
        target_tier = when_none(tier, self.tier)
        if new_ctx == self.ctx and target_tier == self.tier:
            return self
        rebound_hooks = self.hooks.with_context(new_ctx, tier=target_tier)
        return replace(
            self,
            hooks=rebound_hooks,
            ctx=new_ctx,
            tier=target_tier,
        )

    def validate(self) -> None:
        """Validates canonical PackageConfig invariants:
        - `package`, `ctx`, `tier`, `hooks`, and `requirements` must match their canonical domain types.
        - `syntax_version` must be an integer matching `CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION` (rejecting `bool`).
        - `hooks.ctx` must equal `self.ctx` and `hooks.tier` must equal `self.tier`.
        - `source_files` must be a `tuple` of `Path` objects.
        - `render_engine_overrides` must be a `tuple` of `RenderEngineOverride` instances with unique engine names.
        Collects all independent violations and raises ConfigError.
        """
        pkg_label = self.package.name if isinstance(self.package, PackageSectionConfig) else "<unknown>"

        def _check_source_files() -> Optional[str]:
            if not isinstance(self.source_files, tuple):
                return f"source_files must be a tuple for package '{pkg_label}'."
            if any(map(lambda file: not isinstance(file, Path), self.source_files)):
                return f"source_files entries must be Path objects for package '{pkg_label}'."
            return None

        def _check_hooks_alignment() -> Tuple[Optional[str], ...]:
            if not isinstance(self.hooks, PackageHooks):
                return (f"hooks must be a PackageHooks instance for package '{pkg_label}'.",)
            return (
                choose(
                    isinstance(self.ctx, PackageContext) and self.hooks.ctx != self.ctx,
                    f"hooks.ctx must match PackageConfig.ctx for package '{pkg_label}'.",
                    None,
                ),
                choose(
                    isinstance(self.tier, PackageTier) and self.hooks.tier != self.tier,
                    f"hooks.tier '{self.hooks.tier}' must match PackageConfig.tier '{self.tier}' for package '{pkg_label}'.",
                    None,
                ),
            )

        def _check_overrides() -> Tuple[str, ...]:
            if not isinstance(self.render_engine_overrides, tuple):
                return (f"render_engine_overrides must be a tuple for package '{pkg_label}'.",)
            override_type_errs = tuple(starmap(
                    lambda idx, ov: (
                        f"render_engine_overrides[{idx}] must be a RenderEngineOverride for package '{pkg_label}', "
                        f"got {type(ov).__name__}."
                    ),
                    star_filter(
                        lambda _idx, ov: not isinstance(ov, RenderEngineOverride),
                        enumerate(self.render_engine_overrides),
                    )))
            valid_overrides = tuple(
                ov for ov in self.render_engine_overrides if isinstance(ov, RenderEngineOverride)
            )
            override_dup_errs = check_duplicate_keys(
                valid_overrides,
                lambda ov: ov.name,
                lambda name: (
                    f"Duplicate render engine override '{name}' in render_engine_overrides for package '{pkg_label}'."
                ),
            )
            return (*override_type_errs, *override_dup_errs)

        pkg_ctx = f"for package '{pkg_label}'"
        syntax_ver_err = choose(
            isinstance(self.syntax_version, bool)
            or not isinstance(self.syntax_version, int)
            or self.syntax_version != CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION,
            f"syntax_version must be integer {CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION} {pkg_ctx}, got {self.syntax_version!r}.",
            None,
        )
        errors = tuple(
            filter(
                None,
                (
                    syntax_ver_err,
                    *check_field_types(self, (("package", PackageSectionConfig),)),
                    *check_field_types(
                        self,
                        (("ctx", PackageContext), ("tier", PackageTier)),
                        context=pkg_ctx,
                    ),
                    _check_source_files(),
                    *check_field_types(
                        self,
                        (("requirements", PackageRequirements),),
                        context=pkg_ctx,
                    ),
                    *_check_hooks_alignment(),
                    *_check_overrides(),
                ),
            )
        )
        if errors:
            raise ConfigError("\n".join(errors))

    @staticmethod
    def _build_drift_package_facts(
        package_section: PackageSectionConfig,
        workspace_config: WorkspaceConfig,
        effective_method: InstallMethod,
    ) -> Dict[str, str]:
        ws_pkg_facts = workspace_config.get_drift_package_facts(
            package_section.name,
            check_symlink=False,
        )
        return {
            **ws_pkg_facts,
            "drift_package_name": package_section.name,
            "drift_package_install_method": effective_method.value,
            "drift_package_target_dir": package_section.target_directory.as_posix(),
        }

    def get_drift_package_facts(
        self,
        workspace_config: WorkspaceConfig,
        check_symlink: bool = True,
    ) -> Dict[str, str]:
        effective_method = self.get_install_method(check_symlink=check_symlink)
        return self._build_drift_package_facts(
            self.package,
            workspace_config,
            effective_method=effective_method,
        )

    def evaluate_requirements(
        self,
        render_cache: Optional["RenderCache"] = None,
        flags: Optional["HookExecFlags"] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Evaluates declarative requirements and dynamic probe hooks for this package.

        Returns:
            Tuple of (is_satisfied: bool, failure_reason: Optional[str]).
        """
        # 1. Declarative requirements check
        is_satisfied, reason = self.requirements.check_requirements()
        if not is_satisfied:
            return False, reason

        from ..hooks.lifecycle_hooks import HookExecFlags
        exec_flags = HookExecFlags.resolve(flags)

        # 2. Dynamic probe hook check (if configured and hooks enabled)
        if self.hooks.probe is not None and not exec_flags.no_hooks:
            res = self.hooks.trigger_probe(
                render_cache=render_cache,
                flags=exec_flags,
            )
            if res.status == "FAILED" or res.exit_code != 0:
                err_detail = (res.stderr or "").strip() or (res.stdout or "").strip() or f"exit code {res.exit_code}"
                return False, f"Probe hook failed ({err_detail})"

        return True, None

    def is_package_config_file(self, file_path: Path) -> bool:
        """Checks if the given file path is a package config file, its local override, or their template versions."""
        return file_path in self.source_files

    def get_source_directory_to_render(self) -> Path:
        """
        Returns the path of the subfolder to render within source_dir (self.ctx.source_payload_dir).
        The result is always a subdirectory of source_dir, and cannot escape it.

        Pure path join. We avoid Path.resolve() here to maintain lexical path identity
        and prevent macOS APFS firmlink mutation (e.g., /home -> /System/Volumes/Data/home).
        """
        return self.ctx.source_payload_dir

    def assert_host_os_compatible(self, operation: str = "") -> None:
        """Raises ConfigError if `[package.requirements] os` excludes the running host OS."""
        reason = self.requirements.format_os_mismatch_reason()
        if reason is not None:
            prefix = choose(
                bool(operation),
                f"Cannot {operation} for package '{self.name}'",
                f"Package '{self.name}' is not compatible with the running host OS",
            )
            raise ConfigError(f"{prefix}: {reason}.", packages=[self.name])

    def get_target_directory(self) -> Path:
        self.assert_host_os_compatible("resolve target_directory")
        return self.package.target_directory

    def get_install_method(self, check_symlink: bool = True) -> InstallMethod:
        method = self.package.install_method
        if sys.platform == "win32" and check_symlink and method == InstallMethod.SYMLINK and not check_can_symlink():
            raise ConfigError(
                f"Symlink installation on Windows is enabled ('enable_symlink_on_windows = true') for package '{self.name}', "
                "but the current process lacks privileges to create symbolic links. "
                "Please enable Windows Developer Mode or run with Administrator privileges.",
                packages=[self.name],
            )
        return method

    def get_render_engines(self) -> RenderEngineRegistry:
        """Returns effective render engines from PackageContext."""
        return self.ctx.render_engines

    @classmethod
    def from_dict(
        cls,
        data: dict,
        package_name: str,
        workspace_config: "WorkspaceConfig",
        source_files: Sequence[Path] = (),
        tier: PackageTier = PackageTier.SOURCE,
        interpolate_env: bool = True,
    ) -> "PackageConfig":
        """Builds a strongly-typed PackageConfig instance from a parsed TOML dictionary.

        Parses in 4 ordered stages so PackageContext and HookSpecs have full access to
        OS applicability, target_directory, effective render engines, and [env.override] keys:
            1. PackageRequirements ([package.requirements]) & PackageSectionConfig ([package])
            2. RenderEngineRegistry ([render.*] overlaid onto workspace engines)
            3. EnvResolve ([env] with package facts)
            4. PackageContext & PackageHooks ([hooks] & [hooks.custom])
        """
        if not package_name or not isinstance(package_name, str):
            raise ConfigError("Package name must be provided when constructing PackageConfig.")
        if not isinstance(data, dict):
            raise ConfigError(f"Package configuration data must be a dictionary for package '{package_name}'.")
        if workspace_config is None:
            raise ConfigError(f"workspace_config must be provided when constructing PackageConfig for package '{package_name}'.")
        if not isinstance(tier, PackageTier):
            raise ConfigError(f"tier must be a PackageTier instance, got {type(tier).__name__}")

        # Validate syntax_version FIRST before checking top-level keys so future schema versions
        # report an explicit version mismatch instead of unknown-section noise.
        syntax_version = parse_syntax_version(
            data,
            supported_version=CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION,
            context=f"package '{package_name}' configuration",
            default_when_missing=CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION,
        )

        # Error for unknown top-level sections
        validate_known_keys(
            data,
            cls.KNOWN_TOP_SECTIONS,
            message_prefix="Unknown top-level package config section",
            suffix=f" for package '{package_name}'",
        )

        package_data = data.get("package", {})
        hooks_data = data.get("hooks", {})
        env_data = data.get("env", {})
        render_data = data.get("render", {})

        if not isinstance(package_data, dict):
            raise ConfigError(f"[package] must be a TOML table for package '{package_name}'.")

        pkg_base = workspace_config.source_path / package_name

        # Step 1: Parse declarative [package.requirements] first so cross-OS applicability is
        # known before binding host paths in [package] and [hooks], then parse [package].
        requirements = PackageRequirements.from_dict(package_data.get("requirements"), package_name=package_name)
        os_mismatch_reason = requirements.format_os_mismatch_reason()
        package_section = PackageSectionConfig.from_dict(
            package_data,
            package_name=package_name,
            workspace_config=workspace_config,
            requirements=requirements,
        )

        # Step 2: Parse package-level [render.*] overrides and compute effective engines
        render_engine_overrides = parse_render_engine_overrides(
            render_data,
            base_dir=pkg_base,
        )
        effective_engines = workspace_config.render_engine_configs.overlay(render_engine_overrides)

        # Step 3: Compute effective environment resolution with package facts
        parsed_env = parse_env_dict(env_data, context_desc=f"package '{package_name}'")
        pkg_facts = cls._build_drift_package_facts(
            package_section,
            workspace_config,
            effective_method=package_section.install_method,
        )
        env_resolve = resolve_env_configs(
            current_layer=parsed_env,
            lower_layer=workspace_config.env_resolve.effective,
            package_facts=pkg_facts,
            interpolate_current=interpolate_env,
        )

        # Step 4: Build PackageContext, parse lifecycle & custom hooks, and construct PackageConfig
        ctx = PackageContext.create(
            package_name=package_name,
            workspace_config=workspace_config,
            target_dir_override=package_section.target_directory,
            render_engines_override=effective_engines,
            env_resolve=env_resolve,
            source_payload_subdir=package_section.source_directory,
            enable_render=package_section.enable_render,
        )
        hooks = PackageHooks.from_dict(
            hooks_data,
            ctx=ctx,
            tier=tier,
            default_timeout=workspace_config.settings.hook_timeout,
            host_os_mismatch_reason=os_mismatch_reason,
        )
        if isinstance(source_files, (str, bytes, bytearray)) or not isinstance(source_files, Sequence):
            raise ConfigError(f"source_files must be a sequence of Path objects for package '{package_name}'.")
        return cls(
            package=package_section,
            ctx=ctx,
            hooks=hooks,
            source_files=tuple(source_files),
            requirements=requirements,
            render_engine_overrides=render_engine_overrides,
            tier=tier,
            syntax_version=syntax_version,
        )

    @classmethod
    def from_tier(
        cls,
        workspace_config: "WorkspaceConfig",
        package_name: str,
        tier: PackageTier,
        dry_run: bool = False,
        silent: bool = False,
    ) -> "PackageConfig":
        """Loads and resolves package configuration from the specified workspace tier."""
        if not isinstance(tier, PackageTier):
            raise ConfigError(f"tier must be a PackageTier instance, got {type(tier).__name__}")
        if tier == PackageTier.SOURCE:
            return cls.from_source_dir(
                workspace_config.source_path / package_name,
                workspace_config=workspace_config,
                dry_run=dry_run,
                silent=silent,
            )
        if tier == PackageTier.RENDER:
            return cls.from_render_dir(
                workspace_config.render_path / package_name,
                workspace_config=workspace_config,
            )
        if tier == PackageTier.INSTALL:
            return cls.from_install_dir(
                workspace_config.install_path / package_name,
                workspace_config=workspace_config,
            )
        raise ConfigError(f"Unsupported PackageTier: {tier!r}")

    @classmethod
    def compile_from_source_dir(
        cls,
        package_dir: Path,
        workspace_config: "WorkspaceConfig",
        dry_run: bool = False,
        silent: bool = False,
        no_cache: bool = False,
    ) -> Tuple["PackageConfig", Any]:
        """Compiles Phase 1 package configuration from source directory, returning (PackageConfig, DigestionResult)."""
        from .package_loader import compile_package_config_from_source_dir
        return compile_package_config_from_source_dir(
            package_dir=package_dir,
            workspace_config=workspace_config,
            dry_run=dry_run,
            silent=silent,
            no_cache=no_cache,
        )

    @classmethod
    def from_source_dir(
        cls,
        package_dir: Path,
        workspace_config: "WorkspaceConfig",
        dry_run: bool = False,
        silent: bool = False,
        no_cache: bool = False,
    ) -> "PackageConfig":
        """Loads and resolves package configuration from a package source directory."""
        from .package_loader import load_package_config_from_source_dir
        return load_package_config_from_source_dir(
            package_dir=package_dir,
            workspace_config=workspace_config,
            dry_run=dry_run,
            silent=silent,
            no_cache=no_cache,
        )

    @classmethod
    def from_render_dir(
        cls,
        package_dir: Path,
        workspace_config: "WorkspaceConfig",
    ) -> "PackageConfig":
        """Loads package configuration strictly from the render/ sandbox package directory.
        The name of package_dir is treated as the package name.
        """
        from .package_loader import load_package_config_from_render_dir
        return load_package_config_from_render_dir(
            package_dir=package_dir,
            workspace_config=workspace_config,
        )

    @classmethod
    def from_install_dir(
        cls,
        package_dir: Path,
        workspace_config: "WorkspaceConfig",
    ) -> "PackageConfig":
        """Loads package configuration strictly from the install/ state database package directory.
        The name of package_dir is treated as the package name.
        """
        from .package_loader import load_package_config_for_install
        return load_package_config_for_install(
            package_dir=package_dir,
            workspace_config=workspace_config,
        )
