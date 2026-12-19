"""Workspace and global configuration data models.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Section Parsing & Normalization (SettingsConfig & WorkspaceSectionConfig)
       ├─ SettingsConfig.from_dict / create -> validate: parses `[settings]`
       │    (`hook_inject_non_interactive_envs`, `ensure_hooks_executable_in_src`,
       │    `enable_symlink_on_windows`, `hook_output_encoding`, `hook_timeout`,
       │    `git_user_name`, `git_user_email`, `rollback`) using
       │    `_normalize_hook_output_encoding`, `parse_hook_timeout`,
       │    `_normalize_settings_rollback`, and `_parse_optional_settings_str`.
       └─ WorkspaceSectionConfig.from_dict / create -> validate: parses `[workspace]`
            (`source_directory`, `render_directory`, `install_directory`,
            `backup_directory`, `default_target_directory`, `default_install_method`,
            `hook_file`), enforcing strictly relative tier directories in TOML while
            allowing absolute sandbox overrides at runtime.

    2. Workspace Assembly & Sandboxing (WorkspaceConfig)
       ├─ from_dict / from_workspace_dir: composes `[workspace]`, `[packages.enable]`,
       │    `[render.*]`, `[secrets]`, `[env]`, and `[settings]`, validated via
       │    `validate()` on construction.
       └─ with_install_sandbox: redirects `install_directory` to `render/` during
            pre-stage / plan host delivery checks while preserving canonical
            `install_path_mask` for `get_drift_package_facts()`, `state.toml`, and
            symlink target resolution.

    3. Package Discovery, Enablement & Fact Projection (WorkspaceConfig)
       ├─ get_package_names_from_dir / get_package_names_with_config_file_from_dir /
       │    get_package_names_from_source_dir + is_package_enabled ->
       │    filter_{source,render,install,given}_packages_by_target.
       └─ get_default_install_method() (Windows symlink demotion / privilege guard)
            and `get_drift_package_facts()`.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Settings Normalization Helpers
        _normalize_hook_output_encoding, _normalize_settings_rollback,
        _parse_optional_settings_str

    Layer 2: Workspace Section & Settings Models
        SettingsConfig
            - Fields: hook_inject_non_interactive_envs, ensure_hooks_executable_in_src,
              enable_symlink_on_windows, hook_output_encoding, hook_timeout,
              git_user_name, git_user_email, rollback
            - create(), validate(), from_dict()
        WorkspaceSectionConfig
            - Fields: source_directory, render_directory, install_directory,
              backup_directory, default_target_directory, default_install_method,
              hook_file
            - create(), validate(), from_dict()

    Layer 3: Top-Level Workspace Model Container
        WorkspaceConfig
            - validate(), from_dict(), from_workspace_dir()
            - Properties: source_path, render_path, install_path, backup_path,
              default_target_path, git_user_name, git_user_email
            - Method & sandbox helpers: get_default_install_method(),
              with_install_sandbox(), get_drift_package_facts()
            - Discovery & filtering: get_package_names_from_dir(),
              check_dir_has_package_config(), get_package_names_with_config_file_from_dir(),
              get_package_names_from_source_dir(), is_package_enabled(),
              filter_source_packages_by_target(), filter_render_packages_by_target(),
              filter_install_packages_by_target(), filter_given_packages_by_target()
===============================================================================
"""

from __future__ import annotations

import codecs
import locale
import sys
import logging
from dataclasses import dataclass, field, replace
from itertools import chain, starmap
from pathlib import Path, PureWindowsPath
from typing import (
    Any,
    ClassVar,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from ..core.constants import (
    CONFIG_DIR_NAME,
    CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION,
    FORBIDDEN_PACKAGE_NAMES,
    SYNTAX_VERSION_KEY,
    InstallMethod,
    RollbackPolicy,
)
from ..core.exceptions import ConfigError
from ..core.mixins import AlwaysTruthy
from ..utils.env_utils import (
    EnvConfig,
    EnvResolve,
    parse_env_dict,
    resolve_env_configs,
)
from ..utils.path_utils import (
    as_posix,
    check_is_absolute_path,
    check_is_partially_anchored_path,
    check_is_relative_path,
    expand_path,
)
from ..utils.file_inspect import check_can_symlink
from ..utils.func_utils import (
    branch,
    choose,
    partition,
    star_filter,
    when_none,
    when_not_none,
)
from ..utils.config_utils import (
    capture_config_error,
    check_bool_fields,
    check_field_types,
    check_is_valid_hook_timeout,
    get_nested_from,
    load_known_table_fields,
    parse_bool_value,
    parse_config_path,
    parse_hook_timeout,
    parse_optional_config_path,
    parse_syntax_version,
    partition_config_outcomes,
    validate_known_keys,
)
from .render_engine_config import RenderEngineRegistry
from .secrets_config import (
    SecretsConfig,
    fetch_workspace_secrets,
)
from ..render.render_cache import RenderCache

logger = logging.getLogger(__name__)


def _normalize_hook_output_encoding(raw_encoding: Any) -> str:
    """Normalizes `hook_output_encoding` (`'system'` -> locale encoding, stripped) and validates codec lookup."""
    if not isinstance(raw_encoding, str) or not raw_encoding.strip():
        raise ConfigError(
            f"hook_output_encoding under [settings] must be a non-empty string, got {raw_encoding!r}."
        )
    cleaned = raw_encoding.strip()
    resolved = branch(
        cleaned.lower() == "system",
        lambda: locale.getpreferredencoding(False) or "utf-8",
        lambda: cleaned,
    )
    try:
        codecs.lookup(resolved)
    except LookupError as exc:
        raise ConfigError(
            f"Unknown encoding '{resolved}' for hook_output_encoding under [settings]. "
            "Specify a valid Python codec (e.g. 'utf-8', 'gbk', 'cp1252') or 'system'."
        ) from exc
    return resolved


def _normalize_settings_rollback(raw_rollback: Any) -> RollbackPolicy:
    """Normalizes `rollback` under `[settings]` into a canonical `RollbackPolicy` enum."""
    try:
        return branch(
            isinstance(raw_rollback, RollbackPolicy),
            lambda: raw_rollback,
            lambda: RollbackPolicy.from_val(raw_rollback),
        )
    except ValueError as exc:
        raise ConfigError(f"Invalid rollback policy under [settings]: {exc}") from exc


def _parse_optional_settings_str(raw_val: Any, field_name: str) -> Optional[str]:
    """Validates an optional string field under `[settings]`."""
    if raw_val is None or isinstance(raw_val, str):
        return raw_val
    raise ConfigError(f"{field_name} under [settings] must be a string, got {type(raw_val).__name__}.")


@dataclass(frozen=True)
class SettingsConfig(AlwaysTruthy):
    """Workspace-level settings defined in [settings] in drift_workspace.toml."""

    KNOWN_KEYS: ClassVar[Tuple[str, ...]] = (
        "hook_inject_non_interactive_envs",
        "ensure_hooks_executable_in_src",
        "enable_symlink_on_windows",
        "hook_output_encoding",
        "hook_timeout",
        "git_user_name",
        "git_user_email",
        "rollback",
    )

    hook_inject_non_interactive_envs: bool = True
    ensure_hooks_executable_in_src: bool = True
    enable_symlink_on_windows: bool = False
    hook_output_encoding: str = field(default_factory=lambda: locale.getpreferredencoding(False) or "utf-8")
    hook_timeout: Optional[float] = None
    git_user_name: Optional[str] = None
    git_user_email: Optional[str] = None
    rollback: RollbackPolicy = RollbackPolicy.AUTO

    def __post_init__(self) -> None:
        """Validates canonical [settings] fields without mutating the instance."""
        self.validate()

    @classmethod
    def create(
        cls,
        hook_inject_non_interactive_envs: bool = True,
        ensure_hooks_executable_in_src: bool = True,
        enable_symlink_on_windows: bool = False,
        hook_output_encoding: Any = "system",
        hook_timeout: Any = None,
        git_user_name: Optional[str] = None,
        git_user_email: Optional[str] = None,
        rollback: Any = RollbackPolicy.AUTO,
    ) -> "SettingsConfig":
        """Normalizes raw encoding, timeout, and rollback values, then constructs a validated SettingsConfig."""
        return cls(
            hook_inject_non_interactive_envs=hook_inject_non_interactive_envs,
            ensure_hooks_executable_in_src=ensure_hooks_executable_in_src,
            enable_symlink_on_windows=enable_symlink_on_windows,
            hook_output_encoding=_normalize_hook_output_encoding(hook_output_encoding),
            hook_timeout=parse_hook_timeout(hook_timeout, "hook_timeout", "under [settings]", allow_none=True),
            git_user_name=git_user_name,
            git_user_email=git_user_email,
            rollback=_normalize_settings_rollback(rollback),
        )

    def validate(self) -> None:
        """Validates canonical SettingsConfig invariants:
        - `hook_inject_non_interactive_envs`, `ensure_hooks_executable_in_src`, and `enable_symlink_on_windows`
          must be strict `bool` instances.
        - `hook_output_encoding` must be a non-empty, trimmed, valid Python codec name (not raw `'system'`).
        - `hook_timeout` must be `None` or a positive finite `float`.
        - `git_user_name` and `git_user_email` must each be `None` or a `str`.
        - `rollback` must be a `RollbackPolicy` enum instance.
        Collects all independent errors and raises ConfigError.
        """

        bool_errs = check_bool_fields(
            self,
            (
                "hook_inject_non_interactive_envs",
                "ensure_hooks_executable_in_src",
                "enable_symlink_on_windows",
            ),
            context="under [settings]",
        )

        def _check_encoding() -> Optional[str]:
            if not isinstance(self.hook_output_encoding, str) or not self.hook_output_encoding.strip():
                return f"hook_output_encoding under [settings] must be a non-empty string, got {self.hook_output_encoding!r}."
            if (
                self.hook_output_encoding != self.hook_output_encoding.strip()
                or self.hook_output_encoding.lower() == "system"
            ):
                return (
                    f"hook_output_encoding under [settings] must be a normalized codec name, got {self.hook_output_encoding!r}."
                )
            try:
                codecs.lookup(self.hook_output_encoding)
            except LookupError:
                return (
                    f"Unknown encoding '{self.hook_output_encoding}' for hook_output_encoding under [settings]. "
                    "Specify a valid Python codec (e.g. 'utf-8', 'gbk', 'cp1252') or 'system'."
                )
            return None

        timeout_err = branch(
            check_is_valid_hook_timeout(self.hook_timeout),
            lambda: None,
            lambda: (
                "hook_timeout under [settings] must be a positive finite float or None, "
                f"got {self.hook_timeout!r}."
            ),
        )
        opt_str_errs = map(
            lambda f: branch(
                getattr(self, f) is None or isinstance(getattr(self, f), str),
                lambda: None,
                lambda: f"{f} under [settings] must be a string, got {type(getattr(self, f)).__name__}.",
            ),
            ("git_user_name", "git_user_email"),
        )
        rollback_err = branch(
            isinstance(self.rollback, RollbackPolicy),
            lambda: None,
            lambda: f"rollback under [settings] must be a RollbackPolicy enum instance, got {type(self.rollback).__name__}.",
        )
        errors = tuple(filter(None, chain(bool_errs, (_check_encoding(), timeout_err), opt_str_errs, (rollback_err,))))
        if errors:
            raise ConfigError("\n".join(errors))

    @classmethod
    def from_dict(cls, data: Any) -> "SettingsConfig":
        """Builds a SettingsConfig instance from a parsed TOML dictionary (aggregating all independent errors)."""
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise ConfigError("[settings] must be a TOML table.")

        parsed = load_known_table_fields(
            data,
            {
                "hook_inject_non_interactive_envs": lambda v: parse_bool_value(
                    v,
                    default=True,
                    strict=True,
                    context="[settings] hook_inject_non_interactive_envs",
                ),
                "ensure_hooks_executable_in_src": lambda v: parse_bool_value(
                    v,
                    default=True,
                    strict=True,
                    context="[settings] ensure_hooks_executable_in_src",
                ),
                "enable_symlink_on_windows": lambda v: parse_bool_value(
                    v,
                    default=False,
                    strict=True,
                    context="[settings] enable_symlink_on_windows",
                ),
                "hook_output_encoding": lambda v: _normalize_hook_output_encoding(when_none(v, "system")),
                "hook_timeout": lambda v: parse_hook_timeout(v, "'hook_timeout' in [settings]", allow_none=True),
                "git_user_name": lambda v: _parse_optional_settings_str(v, "git_user_name"),
                "git_user_email": lambda v: _parse_optional_settings_str(v, "git_user_email"),
                "rollback": lambda v: _normalize_settings_rollback(when_none(v, RollbackPolicy.AUTO)),
            },
            known_keys=cls.KNOWN_KEYS,
            context="[settings]",
        )
        settings = cls(**parsed)
        if bool(settings.git_user_name) != bool(settings.git_user_email):
            provided = choose(bool(settings.git_user_name), "git_user_name", "git_user_email")
            missing = choose(bool(settings.git_user_name), "git_user_email", "git_user_name")
            logger.warning(
                f"⚠️  [settings] '{provided}' is set but '{missing}' is not. "
                f"Consider setting both for complete Git identity configuration."
            )
        return settings


@dataclass(frozen=True)
class WorkspaceSectionConfig(AlwaysTruthy):
    """Represents options defined under the [workspace] section in drift_workspace.toml."""
    KNOWN_KEYS: ClassVar[Tuple[str, ...]] = (
        "source_directory",
        "render_directory",
        "install_directory",
        "backup_directory",
        "default_target_directory",
        "default_install_method",
        "hook_file",
    )
    # Workspace tier directories: strictly relative in drift_workspace.toml (enforced in from_dict),
    # but may be absolute at runtime when redirected via `with_install_sandbox`.
    DIRECTORY_FIELDS: ClassVar[Tuple[str, ...]] = (
        "source_directory",
        "render_directory",
        "install_directory",
        "backup_directory",
    )

    source_directory: Path = Path("src")
    render_directory: Path = Path("render")
    install_directory: Path = Path("install")
    backup_directory: Path = Path("backup")
    default_target_directory: Path = field(default_factory=lambda: expand_path(Path("~")))
    default_install_method: InstallMethod = InstallMethod.DEFAULT
    hook_file: Optional[Path] = None

    def __post_init__(self) -> None:
        self.validate()

    @classmethod
    def create(
        cls,
        source_directory: Optional[Union[Path, str]] = None,
        render_directory: Optional[Union[Path, str]] = None,
        install_directory: Optional[Union[Path, str]] = None,
        backup_directory: Optional[Union[Path, str]] = None,
        default_target_directory: Optional[Union[Path, str]] = None,
        default_install_method: InstallMethod = InstallMethod.DEFAULT,
        hook_file: Optional[Union[Path, str]] = None,
    ) -> "WorkspaceSectionConfig":
        """Normalizes raw path inputs and constructs a validated WorkspaceSectionConfig."""
        if not isinstance(default_install_method, InstallMethod):
            raise ConfigError(
                f"default_install_method must be an InstallMethod instance, got {type(default_install_method).__name__}"
            )
        return cls(
            source_directory=parse_config_path(source_directory, "source_directory", default=Path("src")),
            render_directory=parse_config_path(render_directory, "render_directory", default=Path("render")),
            install_directory=parse_config_path(install_directory, "install_directory", default=Path("install")),
            backup_directory=parse_config_path(backup_directory, "backup_directory", default=Path("backup")),
            default_target_directory=parse_config_path(
                default_target_directory,
                "default_target_directory",
                default=Path("~"),
                expand=True,
            ),
            default_install_method=default_install_method,
            hook_file=parse_optional_config_path(
                hook_file,
                "hook_file",
                empty_as_none=False,
                allow_dot=False,
            ),
        )

    def validate(self) -> None:
        """Validates canonical WorkspaceSectionConfig invariants:
        - `source_directory`, `render_directory`, `install_directory`, and `backup_directory` must be
          non-empty, non-`.` `Path` instances that are either strictly relative or strictly absolute (sandboxed).
        - `default_target_directory` must be a non-`.` strictly absolute `Path`.
        - `default_install_method` must be an `InstallMethod` enum instance.
        - `hook_file` must be `None` or a non-`.` non-partially-anchored `Path`.
        Collects all independent errors and raises ConfigError.
        """
        def _check_dir_field(field_name: str) -> Optional[str]:
            value = getattr(self, field_name)
            if not isinstance(value, Path) or value == Path("."):
                return f"{field_name} must be a non-empty path."
            if check_is_partially_anchored_path(value):
                return f"{field_name} '{value.as_posix()}' must be a relative or valid absolute path."
            return None

        def _check_default_target() -> Optional[str]:
            if not isinstance(self.default_target_directory, Path) or self.default_target_directory == Path("."):
                return "default_target_directory must be a non-empty path."
            if not check_is_absolute_path(self.default_target_directory):
                return f"default_target_directory must be an absolute path, got: '{self.default_target_directory.as_posix()}'"
            return None

        def _check_hook_file() -> Optional[str]:
            if self.hook_file is None:
                return None
            if not isinstance(self.hook_file, Path):
                return f"hook_file must be a Path, got {type(self.hook_file).__name__}"
            if self.hook_file == Path("."):
                return "hook_file cannot be '.' or empty."
            if check_is_partially_anchored_path(self.hook_file):
                return f"hook_file '{self.hook_file.as_posix()}' must be a relative or valid absolute path."
            return None

        method_err = choose(
            not isinstance(self.default_install_method, InstallMethod),
            f"default_install_method must be 'symlink' or 'copy', got '{self.default_install_method}'",
            None,
        )
        errors = tuple(filter(None, chain(
                    map(_check_dir_field, self.DIRECTORY_FIELDS),
                    (_check_default_target(), method_err, _check_hook_file()),
                )))
        if errors:
            raise ConfigError("\n".join(errors))

    @classmethod
    def from_dict(cls, data: Any) -> "WorkspaceSectionConfig":
        """Builds a WorkspaceSectionConfig instance from a parsed TOML dictionary."""
        if not isinstance(data, dict):
            raise ConfigError("[workspace] must be a TOML table.")
        validate_known_keys(
            data,
            cls.KNOWN_KEYS,
            message_prefix="Unknown workspace option",
        )

        raw_install_method = data.get("default_install_method", InstallMethod.DEFAULT)
        try:
            default_install_method = InstallMethod.from_str(raw_install_method)
        except ValueError as e:
            raise ConfigError(f"default_install_method must be 'symlink' or 'copy', got '{raw_install_method}'") from e

        # TOML input rule: tier directories in drift_workspace.toml must be strictly relative on both POSIX and Windows
        def _is_anchored_tier_dir(field_name: str) -> bool:
            raw_val = data.get(field_name)
            if not isinstance(raw_val, (str, Path)):
                return False
            raw_text = as_posix(raw_val).strip()
            return not check_is_relative_path(Path(raw_text)) or not check_is_relative_path(PureWindowsPath(raw_text))

        anchored_fields = tuple(filter(_is_anchored_tier_dir, cls.DIRECTORY_FIELDS))
        if anchored_fields:
            anchored_msgs = tuple(map(
                    lambda field_name: (
                        f"{field_name} '{Path(as_posix(data[field_name]).strip()).as_posix()}' "
                        "under [workspace] must be a relative path."
                    ),
                    anchored_fields))
            raise ConfigError("\n".join(anchored_msgs))

        return cls.create(
            source_directory=data.get("source_directory"),
            render_directory=data.get("render_directory"),
            install_directory=data.get("install_directory"),
            backup_directory=data.get("backup_directory"),
            default_target_directory=data.get("default_target_directory"),
            default_install_method=default_install_method,
            hook_file=data.get("hook_file"),
        )


@dataclass
class WorkspaceConfig(AlwaysTruthy):
    """Represents the global workspace configurations inside config/drift_workspace.toml."""
    PACKAGES_ENABLE_DEFAULT_KEY: ClassVar[str] = "DEFAULT"
    WORKSPACE_PACKAGES_DEFAULT_KEY: ClassVar[str] = PACKAGES_ENABLE_DEFAULT_KEY
    KNOWN_TOP_SECTIONS: ClassVar[Tuple[str, ...]] = (
        SYNTAX_VERSION_KEY,
        "workspace",
        "packages",
        "render",
        "secrets",
        "env",
        "settings",
    )

    drift_root: Path
    workspace: WorkspaceSectionConfig = field(default_factory=WorkspaceSectionConfig)
    packages_enable: Dict[str, bool] = field(default_factory=dict)
    packages_enable_default: bool = False
    render_engine_configs: RenderEngineRegistry = field(default_factory=RenderEngineRegistry)
    secrets: SecretsConfig = field(default_factory=SecretsConfig)
    env_resolve: EnvResolve = field(default_factory=EnvResolve)
    settings: SettingsConfig = field(default_factory=SettingsConfig)
    render_cache: RenderCache = field(default_factory=RenderCache)
    # Canonical path mask used when `workspace.install_directory` is redirected to `render/`
    # during pre-stage install planning (`drift deploy` Step 4a) and `drift plan`. While
    # physical reads inspect the redirected `install_path`, this mask preserves the canonical
    # `install/` path for:
    #   1. Built-in template facts (`drift_package_install_dir` in `get_drift_package_facts`).
    #   2. Symlink destination comparison against existing host symlinks (`source_dir_mask` in `plan_package_install`).
    #   3. Canonical `state.toml` lookup (`prepare_install`).
    #   4. Reading `drift_package.toml` of already-installed dependency packages not rendered in the current
    #      pipeline (`resolve_target_package_order`).
    install_path_mask: Optional[Path] = None
    syntax_version: int = CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION

    def __init__(
        self,
        drift_root: Union[Path, str],
        workspace: Optional[WorkspaceSectionConfig] = None,
        packages_enable: Mapping[str, bool] = {},
        packages_enable_default: bool = False,
        render_engine_configs: Optional[RenderEngineRegistry] = None,
        secrets: Optional[SecretsConfig] = None,
        env_resolve: Optional[EnvResolve] = None,
        settings: Optional[SettingsConfig] = None,
        render_cache: Optional[RenderCache] = None,
        install_path_mask: Optional[Union[Path, str]] = None,
        syntax_version: int = CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION,
    ) -> None:
        if not isinstance(packages_enable, (dict, Mapping)):
            raise ConfigError("packages_enable must be a dictionary.")

        parsed_root = parse_config_path(drift_root, "drift_root")
        self.drift_root = branch(
            check_is_absolute_path(parsed_root),
            parsed_root.resolve,
            lambda: parsed_root,
        )
        self.workspace = when_none(workspace, WorkspaceSectionConfig)
        self.packages_enable = dict(packages_enable)
        self.packages_enable_default = packages_enable_default
        self.render_engine_configs = when_none(render_engine_configs, RenderEngineRegistry)
        self.secrets = when_none(secrets, SecretsConfig)
        self.env_resolve = when_none(env_resolve, EnvResolve)
        self.settings = when_none(settings, SettingsConfig)
        self.render_cache = when_none(render_cache, RenderCache)
        self.install_path_mask = parse_optional_config_path(
            install_path_mask,
            "install_path_mask",
            empty_as_none=False,
            allow_dot=False,
        )
        self.syntax_version = syntax_version
        self.validate()

    def validate(self) -> None:
        """Validates top-level WorkspaceConfig invariants:
        - `drift_root` must be a strictly absolute `Path`.
        - `syntax_version` must be an integer matching `CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION` (rejecting `bool`).
        - `workspace`, `packages_enable`, `packages_enable_default`, `render_engine_configs`, `secrets`,
          `env_resolve`, `settings`, and `render_cache` must match their canonical field types.
        - `install_path_mask` must be `None` or a strictly absolute `Path`.
        Collects all independent errors and raises ConfigError.
        """
        expected_types: Tuple[Tuple[str, type], ...] = (
            ("drift_root", Path),
            ("workspace", WorkspaceSectionConfig),
            ("packages_enable", dict),
            ("packages_enable_default", bool),
            ("render_engine_configs", RenderEngineRegistry),
            ("secrets", SecretsConfig),
            ("env_resolve", EnvResolve),
            ("settings", SettingsConfig),
            ("render_cache", RenderCache),
        )
        root_abs_err = choose(
            isinstance(self.drift_root, Path) and not check_is_absolute_path(self.drift_root),
            "drift_root must be an absolute Path.",
            None,
        )
        syntax_ver_err = choose(
            isinstance(self.syntax_version, bool)
            or not isinstance(self.syntax_version, int)
            or self.syntax_version != CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION,
            f"syntax_version must be integer {CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION}, got {self.syntax_version!r}.",
            None,
        )
        required_messages = filter(None, (root_abs_err, syntax_ver_err, *check_field_types(self, expected_types)))

        install_mask_err = branch(
            self.install_path_mask is None,
            lambda: None,
            not isinstance(self.install_path_mask, Path),
            lambda: f"install_path_mask must be a Path or None, got {type(self.install_path_mask).__name__}.",
            isinstance(self.install_path_mask, Path) and not check_is_absolute_path(self.install_path_mask),
            lambda: "install_path_mask must be an absolute Path when set.",
            lambda: None,
        )
        errors = tuple(filter(None, (*required_messages, install_mask_err)))
        if errors:
            raise ConfigError("\n".join(errors))

    @property
    def source_path(self) -> Path:
        """Returns the absolute path to source directory."""
        return self.drift_root / self.workspace.source_directory

    @property
    def render_path(self) -> Path:
        """Returns the absolute path to render directory."""
        return self.drift_root / self.workspace.render_directory

    @property
    def install_path(self) -> Path:
        """Returns the absolute path to install directory."""
        return self.drift_root / self.workspace.install_directory

    @property
    def backup_path(self) -> Path:
        """Returns the absolute path to backup directory."""
        return self.drift_root / self.workspace.backup_directory

    @property
    def default_target_path(self) -> Path:
        """Returns the resolved path to default target directory."""
        return self.workspace.default_target_directory

    @property
    def git_user_name(self) -> Optional[str]:
        """Returns configured git user.name for render/install repos, or None."""
        return self.settings.git_user_name

    @property
    def git_user_email(self) -> Optional[str]:
        """Returns configured git user.email for render/install repos, or None."""
        return self.settings.git_user_email

    @classmethod
    def get_package_names_from_dir(cls, custom_dir: Path) -> List[str]:
        if not custom_dir.exists() or not custom_dir.is_dir():
            return []

        # Step 1: Find all subdirectories that are not hidden (.git, .cache, etc.)
        subdirs = {
            d.name for d in custom_dir.iterdir()
            if d.is_dir() and not d.name.startswith(".")
        }

        # Step 2: Check for forbidden directory names and warn
        forbidden_found = subdirs & FORBIDDEN_PACKAGE_NAMES
        if forbidden_found:
            for name in sorted(forbidden_found):
                logger.warning(f"⚠️  Ignoring directory with reserved package name '{name}' in '{custom_dir.name}/'.")

        valid_packages = subdirs - FORBIDDEN_PACKAGE_NAMES
        return sorted(list(valid_packages))

    @staticmethod
    def check_dir_has_package_config(pkg_dir: Path) -> bool:
        """Checks if a package directory contains a readable literal drift_package.toml in .drift/."""
        from .package_loader import check_has_compiled_package_config
        return check_has_compiled_package_config(pkg_dir)

    @classmethod
    def get_package_names_with_config_file_from_dir(cls, custom_dir: Path) -> List[str]:
        all_pkgs = cls.get_package_names_from_dir(custom_dir)
        valid_packages, missing_packages = partition(
            lambda pkg: cls.check_dir_has_package_config(custom_dir / pkg),
            all_pkgs,
        )
        for pkg in missing_packages:
            logger.warning(
                f"⚠️  Package '{pkg}' in '{custom_dir.name}/' is missing its package configuration file. "
                "Skipping package."
            )
        return sorted(valid_packages)

    def get_default_install_method(self, check_symlink: bool = True) -> InstallMethod:
        method = self.workspace.default_install_method
        if sys.platform == "win32":
            if not self.settings.enable_symlink_on_windows:
                if method == InstallMethod.SYMLINK:
                    return InstallMethod.COPY
            elif check_symlink and method == InstallMethod.SYMLINK and not check_can_symlink():
                raise ConfigError(
                    "Symlink installation on Windows is enabled ('enable_symlink_on_windows = true'), "
                    "but the current process lacks privileges to create symbolic links. "
                    "Please enable Windows Developer Mode or run with Administrator privileges."
                )
        return method

    def with_install_sandbox(self, sandbox_install_dir: Path) -> "WorkspaceConfig":
        """Returns a shallow copy of WorkspaceConfig redirecting install_path to sandbox_install_dir
        while preserving canonical install_path_mask.
        """
        assert check_is_absolute_path(sandbox_install_dir), (
            f"sandbox_install_dir must be an absolute path, got: '{sandbox_install_dir.as_posix()}'."
        )
        return replace(
            self,
            workspace=replace(
                self.workspace,
                install_directory=sandbox_install_dir,
            ),
            install_path_mask=when_none(self.install_path_mask, lambda: self.install_path),
        )

    def get_drift_package_facts(
        self,
        pkg_name: str,
        check_symlink: bool = False,
    ) -> Dict[str, str]:
        install_base = when_none(self.install_path_mask, lambda: self.install_path)
        return {
            'drift_package_name': pkg_name,
            'drift_package_source_dir': (self.source_path / pkg_name).as_posix(),
            'drift_package_src_dir': (self.source_path / pkg_name).as_posix(),
            'drift_package_render_dir': (self.render_path / pkg_name).as_posix(),
            'drift_package_install_dir': (install_base / pkg_name).as_posix(),
            'drift_package_install_method': str(self.get_default_install_method(check_symlink=check_symlink)),
            'drift_package_target_dir': self.workspace.default_target_directory.as_posix(),
        }

    def get_package_names_from_source_dir(self) -> List[str]:
        """Finds all potential package subdirectory names within the source directory."""
        return WorkspaceConfig.get_package_names_from_dir(self.source_path)

    def is_package_enabled(self, package_name: str) -> bool:
        """Checks if a package is enabled based on WorkspaceConfig packages list or packages_enable_default."""
        if package_name in self.packages_enable:
            return self.packages_enable[package_name]
        return self.packages_enable_default

    def filter_source_packages_by_target(
        self,
        target_packages: Optional[Sequence[str]] = None,
        missing_ok: bool = False,
    ) -> List[str]:
        """Discovers and validates packages in the source directory (src/).

        Finds all package subdirectories in src/ (regardless of whether drift_package.toml is static,
        templated, or default), and filters by target_packages and enablement.
        """
        candidates = self.get_package_names_from_source_dir()
        return self.filter_given_packages_by_target(
            available_packages=candidates,
            target_packages=target_packages,
            error_context_dir=self.source_path,
            missing_ok=missing_ok,
        )

    def filter_render_packages_by_target(
        self,
        target_packages: Optional[Sequence[str]] = None,
        missing_ok: bool = False,
    ) -> List[str]:
        """Discovers and validates compiled packages in the render directory (render/).

        Packages in render/ are compiled and guaranteed to have a literal drift_package.toml.
        """
        discovered = self.get_package_names_with_config_file_from_dir(self.render_path)
        return self.filter_given_packages_by_target(
            available_packages=discovered,
            target_packages=target_packages,
            error_context_dir=self.render_path,
            missing_ok=missing_ok,
        )

    def filter_install_packages_by_target(
        self,
        target_packages: Optional[Sequence[str]] = None,
        missing_ok: bool = False,
    ) -> List[str]:
        """Discovers and validates staged/installed packages in the install directory (install/).

        Packages in install/ are staged and guaranteed to have a literal drift_package.toml.
        """
        discovered = self.get_package_names_with_config_file_from_dir(self.install_path)
        return self.filter_given_packages_by_target(
            available_packages=discovered,
            target_packages=target_packages,
            error_context_dir=self.install_path,
            missing_ok=missing_ok,
        )

    def filter_given_packages_by_target(
        self,
        available_packages: Sequence[str],
        target_packages: Optional[Sequence[str]] = None,
        error_context_dir: Optional[Path] = None,
        missing_ok: bool = False,
    ) -> List[str]:
        """Filters available packages by target_packages and workspace enablement.

        If target_packages is None, returns all available packages enabled in the workspace config.
        If target_packages is an empty sequence (), returns an empty list [].
        If target_packages contains package names:
            - If missing_ok is False (default), validates that all target packages exist in available_packages,
              raising a ValueError if any are missing.
            - If missing_ok is True, logs an info message for any missing package and returns the matching ones.
        """
        if target_packages is None:
            return [pkg for pkg in available_packages if self.is_package_enabled(pkg)]

        if not target_packages:
            return []

        matching_packages, remaining_packages = partition(
            lambda x: x in available_packages, target_packages
        )
        if remaining_packages:
            if not missing_ok:
                if error_context_dir:
                    raise ValueError(
                        f"Given target packages not found in directory '{error_context_dir.as_posix()}': {remaining_packages}"
                    )
                raise ValueError(f"Given target packages not found: {remaining_packages}")
            for pkg in remaining_packages:
                if error_context_dir:
                    logger.info(f"Package '{pkg}' not found in directory '{error_context_dir.as_posix()}'. Skipping.")
                else:
                    logger.info(f"Package '{pkg}' not found. Skipping.")

        return matching_packages

    @classmethod
    def from_dict(
        cls,
        data: dict,
        drift_root: Path,
        env_resolve: Optional[EnvResolve] = None,
        quiet: bool = False,
    ) -> "WorkspaceConfig":
        """Builds a WorkspaceConfig instance from a parsed TOML dictionary."""
        if not isinstance(data, dict):
            raise ConfigError("Workspace configuration data must be a dictionary.")

        if not isinstance(drift_root, Path) or not check_is_absolute_path(drift_root):
            raise ConfigError("drift_root must be an absolute Path.")
        resolved_root = drift_root.resolve()

        # Validate syntax_version FIRST before checking top-level keys so future schema versions
        # report an explicit version mismatch instead of unknown-section noise.
        syntax_version = parse_syntax_version(
            data,
            supported_version=CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION,
            context="workspace configuration",
            default_when_missing=CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION,
        )

        # Error for unknown top-level sections
        validate_known_keys(
            data,
            cls.KNOWN_TOP_SECTIONS,
            message_prefix="Unknown top-level config section",
        )

        if "workspace" not in data:
            raise ConfigError("Missing '[workspace]' section in workspace configuration.")

        workspace_section = WorkspaceSectionConfig.from_dict(data.get("workspace", {}))

        packages_enable_data = get_nested_from(
            data,
            "packages.enable",
            required=True,
            is_table=True,
            context="workspace configuration",
        )

        def _parse_enable_entry(pkg: str, val: Any) -> Tuple[Optional[Tuple[str, bool]], Optional[str]]:
            return capture_config_error(
                lambda: (pkg, parse_bool_value(val, strict=True, context=f"[packages.enable] '{pkg}'"))
            )

        enable_entries, enable_item_errs = partition_config_outcomes(
            starmap(
                _parse_enable_entry,
                star_filter(
                    lambda pkg, _val: pkg != cls.PACKAGES_ENABLE_DEFAULT_KEY,
                    packages_enable_data.items(),
                ),
            )
        )
        default_pair, default_err = _parse_enable_entry(
            cls.PACKAGES_ENABLE_DEFAULT_KEY,
            packages_enable_data.get(cls.PACKAGES_ENABLE_DEFAULT_KEY, False),
        )
        enable_errors: Tuple[str, ...] = tuple(filter(None, (*enable_item_errs, default_err)))
        if enable_errors:
            raise ConfigError("\n".join(enable_errors))

        packages: Dict[str, bool] = dict(enable_entries)
        packages_enable_default = bool(when_not_none(default_pair, lambda pair: pair[1]))
        if not quiet and not packages_enable_default and len(packages) == 0:
            logger.warning("No packages are enabled in the workspace configuration. "
                        + "Consider enabling packages or setting 'DEFAULT = true' under [packages.enable].")

        # Parse render engines configurations under [render.*]
        render_engine_configs = RenderEngineRegistry.from_dict(
            data.get("render", {}),
            base_dir=resolved_root / CONFIG_DIR_NAME,
        )

        # Parse [secrets]
        secrets = SecretsConfig.from_dict(data.get("secrets", {}))

        # Parse [env]
        if env_resolve is not None:
            env_res = env_resolve
        else:
            parsed_env = parse_env_dict(data.get("env", {}), context_desc="workspace configuration")
            secrets_file_dict = fetch_workspace_secrets(resolved_root, secrets)
            env_res = resolve_env_configs(
                parsed_env,
                lower_layer=branch(
                    bool(secrets_file_dict),
                    lambda: EnvConfig(secrets=dict(secrets_file_dict)),
                    lambda: None,
                ),
            )

        # Parse [settings]
        settings_data = data.get("settings", {})
        settings = SettingsConfig.from_dict(settings_data)

        return cls(
            drift_root=resolved_root,
            workspace=workspace_section,
            packages_enable=packages,
            packages_enable_default=packages_enable_default,
            render_engine_configs=render_engine_configs,
            secrets=secrets,
            env_resolve=env_res,
            settings=settings,
            syntax_version=syntax_version,
        )

    @classmethod
    def from_workspace_dir(
        cls,
        drift_root: Path,
        check_legacy: bool = True,
        config_files_override: Optional[Sequence[Path]] = None,
        quiet: bool = False,
    ) -> "WorkspaceConfig":
        """Loads, transforms, and validates the workspace configuration from a drift workspace directory."""
        from .workspace_loader import load_workspace_config
        return load_workspace_config(
            drift_root=Path(drift_root).resolve(),
            check_legacy=check_legacy,
            config_files_override=config_files_override,
            quiet=quiet,
        )
