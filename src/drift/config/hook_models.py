"""Atomic hook command and specification domain models, tokenization, and self-validation.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Scalar & Tokenization Primitives
       ├─ _parse_single_timeout: parses positive finite numbers or disable sentinels
       │    (False, -1, '-1', '-1.0', 'false', 'none', 'disable') -> Optional[float].
       ├─ _split_hook_command_tokens: shlex tokenization with posix=True for
       │    [hooks] / [hooks.custom] and posix=False (with _strip_outer_quotes)
       │    for [hooks.windows] / [hooks.windows.custom].
       └─ _validate_raw_hook_value / _normalize_raw_hook_commands: validates raw
            command values (None, str, Path, or list/tuple of str | Path) and
            strips disabled keywords.

    2. Command Classification & Tier Binding
       ├─ HookCommand.from_tokens / HookCommand.parse: classifies pre-split or raw
       │    commands into HookCommandKind (INTERNAL_SCRIPT, EXTERNAL_SCRIPT,
       │    SYSTEM_BINARY) and binds PackageContext, PackageTier, and default cwd.
       └─ parse_hook_commands_from_tokens: maps pre-tokenized commands into
            HookCommands while aggregating all classification errors in one pass.

    3. Self-Validating Atomic Domain Models
       ├─ HookCommand: frozen dataclass validated in __post_init__ via validate().
       └─ HookSpec: frozen dataclass validated in __post_init__ via validate(),
            constructed via HookSpec.create or HookSpec.parse.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Scalar Parsers, Tokenization & Path Containment Helpers
        TokenizedRawCommand, _parse_single_timeout, _strip_outer_quotes,
        _split_hook_command_tokens, _format_drift_hooks_isolation_error,
        _check_is_invalid_internal_relpath, _raw_hook_item_to_str,
        _validate_raw_hook_value, _normalize_raw_hook_commands

    Layer 2: HookCommandKind & HookCommand
        HookCommandKind, HookCommand, _build_internal_hook_command,
        parse_hook_commands_from_tokens

    Layer 3: HookSpec
        HookSpec
===============================================================================
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from enum import Enum
from itertools import chain, starmap
import math
import os
from pathlib import Path
import shlex
from typing import Any, FrozenSet, Optional, Sequence, Tuple, Union

from ..core.constants import (
    DEFAULT_HOOK_TIMEOUT,
    DRIFT_HOOKS_DIR_NAME,
    INSTALLATION_HOOK_NAMES,
    LIFECYCLE_HOOK_DEFAULT_TIERS,
    LIFECYCLE_HOOK_NAMES,
    PackageTier,
)
from ..core.exceptions import ConfigError
from ..core.mixins import AlwaysTruthy
from ..utils.config_utils import (
    capture_config_error,
    check_bool_fields,
    partition_config_outcomes,
)
from ..utils.func_utils import branch, choose, when_none, when_not_none
from ..utils.path_utils import (
    as_posix,
    check_has_path_separator,
    check_is_absolute_path,
    check_is_confined_relative_path,
    check_is_partially_anchored_path,
    expand_path,
    is_relative_to,
)
from .package_context import PackageContext
from .render_engine_config import RenderSourceMatch

TokenizedRawCommand = Tuple[str, Tuple[str, ...]]

_LIFECYCLE_HOOK_NAME_SET: FrozenSet[str] = frozenset(LIFECYCLE_HOOK_NAMES)
_INSTALLATION_HOOK_NAME_SET: FrozenSet[str] = frozenset(INSTALLATION_HOOK_NAMES)
_DISABLED_HOOK_KEYWORDS: FrozenSet[str] = frozenset({"", "disable", "disabled"})
_DISABLED_TIMEOUT_STRINGS: FrozenSet[str] = frozenset({"false", "none", "disable"})
_INVALID_DIR_EXE_TOKENS: FrozenSet[str] = frozenset({"~", ".", ".."})


# =============================================================================
# Layer 1: Scalar Parsers, Tokenization & Path Containment Helpers
# =============================================================================

def _parse_single_timeout(
    raw_val: Any,
    label: str,
    package_name: str,
) -> Optional[float]:
    """Parses a hook timeout into a positive finite float, or None when explicitly disabled.

    Accepted disable values: `False`, `-1`, or case-insensitive `'false'`, `'none'`, `'disable'` (and `'-1'`, `'-1.0'`).
    All other booleans (`True`), zero, negative numbers (`!= -1`), non-finite floats, and unknown strings raise ConfigError.
    """
    invalid_msg = (
        f"{label} must be a positive number, false, -1, or one of 'false'/'none'/'disable' "
        f"for package '{package_name}', got {raw_val!r}."
    )
    if raw_val is False:
        return None
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float, str)):
        raise ConfigError(invalid_msg)
    if isinstance(raw_val, str):
        stripped = raw_val.strip().lower()
        if stripped in _DISABLED_TIMEOUT_STRINGS:
            return None
        if stripped in ("-1", "-1.0"):
            return None
    elif raw_val == -1:
        return None

    try:
        val = float(raw_val)
    except ValueError as e:
        raise ConfigError(invalid_msg) from e
    if not math.isfinite(val) or val <= 0:
        raise ConfigError(invalid_msg)
    return val


def _strip_outer_quotes(token: str) -> str:
    """Strips a matching pair of outer single or double quotes preserved by shlex(posix=False)."""
    return branch(
        len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"),
        lambda: token[1:-1],
        lambda: token,
    )


def _split_hook_command_tokens(
    raw_cmd: str,
    hook_name: str,
    package_name: str,
    use_posix: bool = True,
) -> Tuple[str, ...]:
    """Splits a raw hook command string into `(executable, *args)` tokens.

    Args:
        raw_cmd: Raw command string from configuration.
        hook_name: Name of the lifecycle or custom hook (for error reporting).
        package_name: Name of the package (for error reporting).
        use_posix: Whether to tokenize using POSIX shell rules (`True` for default
            `[hooks]` / `[hooks.custom]` tables so inline and escaped quotes work
            identically across platforms; `False` for `[hooks.windows]` /
            `[hooks.windows.custom]` tables so unquoted Windows backslashes `\\`
            are preserved as path separators while outer quotes are stripped).
    """
    try:
        raw_tokens = shlex.split(raw_cmd, posix=use_posix)
    except ValueError as e:
        raise ConfigError(
            f"Invalid command syntax in hook '{hook_name}' for package '{package_name}': {e}"
        ) from e

    tokens = branch(
        use_posix,
        lambda: tuple(raw_tokens),
        lambda: tuple(map(_strip_outer_quotes, raw_tokens)),
    )
    if not tokens or not tokens[0]:
        raise ConfigError(f"Empty command in hook '{hook_name}' for package '{package_name}'.")
    return tokens


def _format_drift_hooks_isolation_error(
    hook_name: str,
    raw_path: str,
    package_name: str,
    is_custom: bool = False,
) -> str:
    """Formats a descriptive error message when a package-internal hook script is outside drift_hooks/."""
    prefix = choose(is_custom, "Custom hook", "Lifecycle hook")
    return (
        f"{prefix} '{hook_name}' path '{raw_path}' for package '{package_name}' must be located within '{DRIFT_HOOKS_DIR_NAME}/' directory "
        f"(hooks inside package directory are restricted to '{DRIFT_HOOKS_DIR_NAME}/'; external hooks outside package must use an absolute path). "
        f"If sharing hooks across packages, create a symlink inside '{DRIFT_HOOKS_DIR_NAME}/'."
    )


def _check_is_invalid_internal_relpath(relpath: Any) -> bool:
    """Returns True if internal_script_relpath is missing, non-relative, dot, or escapes drift_hooks/."""
    return not isinstance(relpath, Path) or not check_is_confined_relative_path(relpath, allow_dot=False)


def _raw_hook_item_to_str(item: Union[str, Path]) -> str:
    """Converts a raw hook command item to a stripped string (Paths via as_posix)."""
    return branch(
        isinstance(item, Path),
        lambda: as_posix(item),
        lambda: str(item),
    ).strip()


def _validate_raw_hook_value(
    hook_name: str,
    val: Any,
    package_name: str,
    allow_table_hint: bool = False,
) -> None:
    """Validates that a raw hook value is None, a string, Path, or list/tuple of non-empty strings/Paths (collecting all list errors)."""
    if val is None or isinstance(val, (str, Path)):
        return
    if not isinstance(val, (list, tuple)):
        shape_desc = choose(
            allow_table_hint,
            "a string, list of strings, or hook table",
            "a string or list of strings",
        )
        raise ConfigError(f"{hook_name} must be {shape_desc} for package '{package_name}'.")

    def _check_item(idx: int, item: Any) -> Optional[str]:
        if not isinstance(item, (str, Path)):
            return (
                f"Command #{idx + 1} in hook '{hook_name}' for package '{package_name}' must be a string, "
                f"got {item!r} ({type(item).__name__})."
            )
        s = _raw_hook_item_to_str(item)
        if not s or s.lower() in _DISABLED_HOOK_KEYWORDS:
            return (
                f"Command #{idx + 1} in hook '{hook_name}' for package '{package_name}' cannot be empty "
                f"or disabled keyword {item!r} inside a command list."
            )
        return None

    item_errs = tuple(filter(None, starmap(_check_item, enumerate(val))))
    if item_errs:
        raise ConfigError("\n".join(item_errs))


def _normalize_raw_hook_commands(raw_commands: Any) -> Tuple[str, ...]:
    """Normalizes a validated raw hook value into command strings, returning () for unset or disabled hooks."""
    if raw_commands is None:
        return ()
    if isinstance(raw_commands, (list, tuple)):
        return tuple(map(_raw_hook_item_to_str, raw_commands))
    s = _raw_hook_item_to_str(raw_commands)
    return branch(s.lower() in _DISABLED_HOOK_KEYWORDS, lambda: (), lambda: (s,))


# =============================================================================
# Layer 2: HookCommandKind & HookCommand
# =============================================================================

class HookCommandKind(str, Enum):
    """Classification of a parsed hook command executable."""

    INTERNAL_SCRIPT = "internal_script"  # Inside src/<pkg>/drift_hooks/ -> .drift/hooks/
    EXTERNAL_SCRIPT = "external_script"  # Absolute file path outside package
    SYSTEM_BINARY = "system_binary"      # Bare command name resolved via PATH

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class HookCommand:
    """Represents a single parsed command, its active execution tier, and working directory.

    Target executable identity is represented by a mutually exclusive 3-way field set
    corresponding to `kind`:
        - `HookCommandKind.INTERNAL_SCRIPT` -> `internal_script_relpath: Optional[Path]`
        - `HookCommandKind.EXTERNAL_SCRIPT` -> `external_path: Optional[Path]`
        - `HookCommandKind.SYSTEM_BINARY`   -> `binary_name: Optional[str]`
    """

    raw: str
    args: Tuple[str, ...]
    kind: HookCommandKind
    tier: PackageTier
    ctx: PackageContext
    cwd: Path                                       # Concrete absolute working directory Path
    internal_script_relpath: Optional[Path] = None  # Populated iff kind == INTERNAL_SCRIPT, relative to <pkg>/drift_hooks/
    external_path: Optional[Path] = None            # Populated iff kind == EXTERNAL_SCRIPT
    binary_name: Optional[str] = None               # Populated iff kind == SYSTEM_BINARY

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates canonical HookCommand invariants:
        - `ctx` must be a `PackageContext`, `raw` a `str`, `args` a `Tuple[str, ...]`,
          `kind` a `HookCommandKind`, `tier` a `PackageTier`, and `cwd` an absolute `Path`.
        - Variant target fields (`internal_script_relpath`, `external_path`, `binary_name`) must be
          mutually exclusive for `kind`, with `internal_script_relpath` strictly relative and
          non-escaping inside `drift_hooks/`, `external_path` an absolute `Path`, and `binary_name`
          a non-empty bare command name without path separators.
        Collects all independent violations and raises ConfigError.
        """
        ctx_ok = isinstance(self.ctx, PackageContext)
        pkg_name = branch(ctx_ok, lambda: self.ctx.package_name, lambda: "<unknown>")
        ctx_err = choose(
            not ctx_ok,
            f"HookCommand ctx must be a PackageContext instance, got {type(self.ctx).__name__}.",
            None,
        )
        raw_err = choose(
            not isinstance(self.raw, str),
            f"HookCommand raw must be a string for package '{pkg_name}'.",
            None,
        )
        args_err = branch(
            not isinstance(self.args, tuple) or not all(map(lambda a: isinstance(a, str), self.args)),
            lambda: f"HookCommand args must be a Tuple[str, ...] for package '{pkg_name}'.",
            lambda: None,
        )
        kind_ok = isinstance(self.kind, HookCommandKind)
        kind_err = choose(
            not kind_ok,
            f"HookCommand kind must be a HookCommandKind for package '{pkg_name}'.",
            None,
        )
        tier_ok = isinstance(self.tier, PackageTier)
        tier_err = choose(
            not tier_ok,
            f"HookCommand tier must be a PackageTier for package '{pkg_name}'.",
            None,
        )
        has_non_exclusive_fields = branch(
            self.kind == HookCommandKind.INTERNAL_SCRIPT,
            lambda: self.external_path is not None or self.binary_name is not None,
            self.kind == HookCommandKind.EXTERNAL_SCRIPT,
            lambda: self.internal_script_relpath is not None or self.binary_name is not None,
            self.kind == HookCommandKind.SYSTEM_BINARY,
            lambda: self.internal_script_relpath is not None or self.external_path is not None,
            lambda: False,
        )
        mutex_err = branch(
            kind_ok and has_non_exclusive_fields,
            lambda: (
                "HookCommand variant fields (internal_script_relpath, external_path, binary_name) "
                f"must be mutually exclusive for kind '{self.kind.value}' in package '{pkg_name}'."
            ),
            lambda: None,
        )
        is_invalid_internal = self.kind == HookCommandKind.INTERNAL_SCRIPT and (
            _check_is_invalid_internal_relpath(self.internal_script_relpath)
            or (
                ctx_ok
                and tier_ok
                and (not isinstance(self.script_path, Path) or not check_is_absolute_path(self.script_path))
            )
        )
        is_invalid_external = self.kind == HookCommandKind.EXTERNAL_SCRIPT and (
            not isinstance(self.external_path, Path) or not check_is_absolute_path(self.external_path)
        )
        is_invalid_binary = self.kind == HookCommandKind.SYSTEM_BINARY and (
            not isinstance(self.binary_name, str)
            or not self.binary_name
            or check_has_path_separator(self.binary_name)
        )
        target_err = branch(
            is_invalid_internal,
            lambda: (
                f"HookCommand internal_script_relpath must be a relative Path inside "
                f"'{DRIFT_HOOKS_DIR_NAME}/' and script_path must be absolute for package '{pkg_name}'."
            ),
            is_invalid_external,
            lambda: f"HookCommand external_path must be an absolute Path for package '{pkg_name}'.",
            is_invalid_binary,
            lambda: (
                f"HookCommand binary_name must be a non-empty bare command name without path "
                f"separators for package '{pkg_name}', got {self.binary_name!r}."
            ),
            lambda: None,
        )
        cwd_err = branch(
            not isinstance(self.cwd, Path) or not check_is_absolute_path(self.cwd),
            lambda: f"HookCommand cwd must be an absolute Path for package '{pkg_name}'.",
            lambda: None,
        )
        errors = tuple(
            filter(
                None,
                (ctx_err, raw_err, args_err, kind_err, tier_err, mutex_err, target_err, cwd_err),
            )
        )
        if errors:
            raise ConfigError("\n".join(errors))

    @property
    def is_internal(self) -> bool:
        return self.kind == HookCommandKind.INTERNAL_SCRIPT

    def resolve_source_match(self) -> Optional[RenderSourceMatch]:
        """Finds the actual source file (static or template) in src/<pkg>/drift_hooks/ for internal scripts.

        Returns None if this command is not an INTERNAL_SCRIPT or if the script/template file
        does not exist on disk yet (e.g. dynamically generated by `prepare_source`).
        """
        if not self.is_internal or self.internal_script_relpath is None:
            return None
        target_file = self.ctx.hooks_dir(PackageTier.SOURCE) / self.internal_script_relpath
        return self.ctx.render_engines.find_source_file_for_rendered_names(
            target_file.parent,
            [target_file.name],
        )

    def _raise_unsupported_kind(self) -> Any:
        raise ConfigError(f"Unsupported HookCommandKind: {self.kind!r}")

    @property
    def source_path(self) -> Optional[Path]:
        """Returns the absolute source file path for INTERNAL_SCRIPT/EXTERNAL_SCRIPT, or None for SYSTEM_BINARY."""
        return branch(
            self.kind == HookCommandKind.INTERNAL_SCRIPT,
            lambda: when_none(
                when_not_none(self.resolve_source_match(), lambda m: m.path),
                lambda: self.ctx.hooks_dir(PackageTier.SOURCE) / self.internal_script_relpath,  # type: ignore[operator]
            ),
            self.kind == HookCommandKind.EXTERNAL_SCRIPT,
            lambda: self.external_path,
            self.kind == HookCommandKind.SYSTEM_BINARY,
            lambda: None,
            self._raise_unsupported_kind,
        )

    @property
    def render_path(self) -> Optional[Path]:
        """Returns the absolute script path in render/ for INTERNAL_SCRIPT/EXTERNAL_SCRIPT, or None for SYSTEM_BINARY."""
        return branch(
            self.kind == HookCommandKind.INTERNAL_SCRIPT,
            lambda: self.ctx.hooks_dir(PackageTier.RENDER) / self.internal_script_relpath,  # type: ignore[operator]
            self.kind == HookCommandKind.EXTERNAL_SCRIPT,
            lambda: self.external_path,
            self.kind == HookCommandKind.SYSTEM_BINARY,
            lambda: None,
            self._raise_unsupported_kind,
        )

    @property
    def install_path(self) -> Optional[Path]:
        """Returns the absolute script path in install/ for INTERNAL_SCRIPT/EXTERNAL_SCRIPT, or None for SYSTEM_BINARY."""
        return branch(
            self.kind == HookCommandKind.INTERNAL_SCRIPT,
            lambda: self.ctx.hooks_dir(PackageTier.INSTALL) / self.internal_script_relpath,  # type: ignore[operator]
            self.kind == HookCommandKind.EXTERNAL_SCRIPT,
            lambda: self.external_path,
            self.kind == HookCommandKind.SYSTEM_BINARY,
            lambda: None,
            self._raise_unsupported_kind,
        )

    def tier_path(self, tier: PackageTier) -> Optional[Path]:
        """Returns the canonical absolute script path for the specified tier, or None for SYSTEM_BINARY."""
        if not isinstance(tier, PackageTier):
            raise ConfigError(f"tier must be a PackageTier instance, got {type(tier).__name__}")
        if tier == PackageTier.SOURCE:
            return self.source_path
        if tier == PackageTier.RENDER:
            return self.render_path
        if tier == PackageTier.INSTALL:
            return self.install_path
        raise ConfigError(f"Unsupported PackageTier: {tier!r}")

    @property
    def script_path(self) -> Optional[Path]:
        """Returns the absolute script file path for the active tier (INTERNAL_SCRIPT/EXTERNAL_SCRIPT), or None for SYSTEM_BINARY."""
        return self.tier_path(self.tier)

    def default_cwd(self, tier: PackageTier, ctx: Optional[PackageContext] = None) -> Path:
        """Returns the canonical working directory for executing this command in the given tier.

        - INTERNAL_SCRIPT: parent directory of the tier script (e.g. `.drift/hooks/[subdir]`),
          preserving relative helper sourcing (`source ./helper.sh`).
        - EXTERNAL_SCRIPT / SYSTEM_BINARY: root directory of the package in the specified tier
          (`src/<pkg>`, `render/<pkg>`, or `install/<pkg>`).
        """
        eff_ctx = when_none(ctx, self.ctx)
        return branch(
            self.kind == HookCommandKind.INTERNAL_SCRIPT,
            lambda: (eff_ctx.hooks_dir(tier) / self.internal_script_relpath).parent,  # type: ignore[operator]
            self.kind in (HookCommandKind.EXTERNAL_SCRIPT, HookCommandKind.SYSTEM_BINARY),
            lambda: eff_ctx.tier_dir(tier),
            self._raise_unsupported_kind,
        )

    def for_tier(self, tier: PackageTier) -> "HookCommand":
        """Returns a cloned HookCommand rebound to the target tier and its canonical cwd."""
        return dataclasses.replace(
            self,
            tier=tier,
            cwd=self.default_cwd(tier),
        )

    def with_context(self, new_ctx: PackageContext, tier: Optional[PackageTier] = None) -> "HookCommand":
        """Returns a cloned HookCommand rebound to new_ctx and recomputed cwd for tier (or self when unchanged)."""
        target_tier = when_none(tier, self.tier)
        if new_ctx == self.ctx and target_tier == self.tier:
            return self
        return dataclasses.replace(
            self,
            tier=target_tier,
            ctx=new_ctx,
            cwd=self.default_cwd(target_tier, ctx=new_ctx),
        )

    def with_overrides(
        self,
        tier: Optional[PackageTier] = None,
        cwd: Optional[Path] = None,
    ) -> "HookCommand":
        """Returns a cloned HookCommand with updated tier and/or cwd (or self when unchanged)."""
        if cwd is not None and not check_is_absolute_path(cwd):
            raise ValueError(f"Working directory '{cwd.as_posix()}' must be absolute.")
        target_tier = when_none(tier, self.tier)
        default_cwd_for_target = branch(
            target_tier != self.tier and cwd is None,
            lambda: self.default_cwd(target_tier),
            lambda: self.cwd,
        )
        eff_cwd = when_none(cwd, default_cwd_for_target)
        if target_tier == self.tier and eff_cwd == self.cwd:
            return self
        return dataclasses.replace(
            self,
            tier=target_tier,
            cwd=eff_cwd,
        )

    @property
    def display_command(self) -> str:
        """Formats a human-readable command string for logs and dry-run summaries."""
        exe_str = when_none(
            when_not_none(self.script_path, as_posix),
            lambda: when_none(self.binary_name, ""),
        )
        return branch(
            bool(self.args),
            lambda: shlex.join([exe_str, *self.args]),
            lambda: exe_str,
        )

    @classmethod
    def from_tokens(
        cls,
        raw_cmd: str,
        tokens: Sequence[str],
        hook_name: str,
        tier: PackageTier,
        ctx: PackageContext,
        is_custom: bool = False,
    ) -> "HookCommand":
        """Classifies pre-split `(executable, *args)` command tokens and binds them to `(ctx, tier)`."""
        if not tokens or not tokens[0]:
            raise ConfigError(f"Empty command in hook '{hook_name}' for package '{ctx.package_name}'.")
        exe_token = tokens[0]
        args = tuple(tokens[1:])

        if exe_token in _INVALID_DIR_EXE_TOKENS:
            raise ConfigError(
                f"Invalid hook executable '{exe_token}' in '{hook_name}' for package '{ctx.package_name}': "
                "hook command cannot be a directory."
            )

        needs_tilde_expand = exe_token.startswith("~/") or exe_token.startswith("~\\")
        exe_path = branch(needs_tilde_expand, lambda: expand_path(exe_token), lambda: Path(exe_token))

        if check_is_partially_anchored_path(exe_path):
            raise ConfigError(
                f"Hook path '{exe_token}' in '{hook_name}' for package '{ctx.package_name}' "
                "must be a relative or valid absolute Path."
            )

        # Case A: Absolute path (either inside package source_dir/drift_hooks/ or external host script)
        if check_is_absolute_path(exe_path):
            p_norm = Path(os.path.normpath(exe_path))
            src_norm = Path(os.path.normpath(ctx.source_dir))
            if is_relative_to(p_norm, src_norm):
                return _build_internal_hook_command(
                    raw_cmd=raw_cmd,
                    exe_token=exe_token,
                    args=args,
                    rel_in_pkg=p_norm.relative_to(src_norm),
                    hook_name=hook_name,
                    tier=tier,
                    ctx=ctx,
                    is_custom=is_custom,
                )

            return cls(
                raw=raw_cmd,
                args=args,
                kind=HookCommandKind.EXTERNAL_SCRIPT,
                tier=tier,
                ctx=ctx,
                cwd=ctx.tier_dir(tier),
                external_path=p_norm,
            )

        # Case B: Relative path or bare binary token
        if check_has_path_separator(exe_token):
            norm_token = exe_token.replace("\\", "/")
            return _build_internal_hook_command(
                raw_cmd=raw_cmd,
                exe_token=exe_token,
                args=args,
                rel_in_pkg=Path(os.path.normpath(norm_token)),
                hook_name=hook_name,
                tier=tier,
                ctx=ctx,
                is_custom=is_custom,
            )

        # Bare command name without path separators -> SYSTEM_BINARY
        return cls(
            raw=raw_cmd,
            args=args,
            kind=HookCommandKind.SYSTEM_BINARY,
            tier=tier,
            ctx=ctx,
            cwd=ctx.tier_dir(tier),
            binary_name=exe_token,
        )

    @classmethod
    def parse(
        cls,
        raw_cmd: str,
        hook_name: str,
        tier: PackageTier,
        ctx: PackageContext,
        use_posix: bool = True,
        is_custom: bool = False,
    ) -> "HookCommand":
        """Tokenizes and classifies a single hook command string, binding it to `(ctx, tier)`."""
        tokens = _split_hook_command_tokens(
            raw_cmd=raw_cmd,
            hook_name=hook_name,
            package_name=ctx.package_name,
            use_posix=use_posix,
        )
        return cls.from_tokens(
            raw_cmd=raw_cmd,
            tokens=tokens,
            hook_name=hook_name,
            tier=tier,
            ctx=ctx,
            is_custom=is_custom,
        )


def _build_internal_hook_command(
    raw_cmd: str,
    exe_token: str,
    args: Tuple[str, ...],
    rel_in_pkg: Path,
    hook_name: str,
    tier: PackageTier,
    ctx: PackageContext,
    is_custom: bool = False,
) -> HookCommand:
    """Validates that rel_in_pkg resides inside drift_hooks/ and constructs an INTERNAL_SCRIPT HookCommand."""
    hooks_dir_rel = Path(DRIFT_HOOKS_DIR_NAME)
    if not is_relative_to(rel_in_pkg, hooks_dir_rel) or rel_in_pkg == hooks_dir_rel:
        raise ConfigError(
            _format_drift_hooks_isolation_error(
                hook_name=hook_name,
                raw_path=exe_token,
                package_name=ctx.package_name,
                is_custom=is_custom,
            )
        )
    internal_script_relpath = rel_in_pkg.relative_to(hooks_dir_rel)
    return HookCommand(
        raw=raw_cmd,
        args=args,
        kind=HookCommandKind.INTERNAL_SCRIPT,
        tier=tier,
        ctx=ctx,
        cwd=(ctx.hooks_dir(tier) / internal_script_relpath).parent,
        internal_script_relpath=internal_script_relpath,
    )


def parse_hook_commands_from_tokens(
    tokenized_cmds: Sequence[TokenizedRawCommand],
    hook_name: str,
    tier: PackageTier,
    ctx: PackageContext,
    is_custom: bool = False,
) -> Tuple[HookCommand, ...]:
    """Classifies pre-tokenized `(raw_cmd, tokens)` pairs into HookCommands, collecting all errors in one pass."""
    parsed_cmds, cmd_errs = partition_config_outcomes(
        starmap(
            lambda raw_c, tokens: capture_config_error(
                lambda: HookCommand.from_tokens(
                    raw_cmd=raw_c,
                    tokens=tokens,
                    hook_name=hook_name,
                    tier=tier,
                    ctx=ctx,
                    is_custom=is_custom,
                )
            ),
            tokenized_cmds,
        )
    )
    if cmd_errs:
        raise ConfigError("\n".join(cmd_errs))
    return parsed_cmds


# =============================================================================
# Layer 3: HookSpec
# =============================================================================

@dataclass(frozen=True)
class HookSpec(AlwaysTruthy):
    """Encapsulates all commands and execution policies for a single lifecycle or custom hook event."""

    hook_name: str
    commands: Tuple[HookCommand, ...]
    tier: PackageTier
    timeout: Optional[float]
    is_fatal: bool
    preflight_check: bool
    ctx: PackageContext
    is_custom: bool = False
    default_tier: PackageTier = PackageTier.INSTALL

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validates canonical HookSpec invariants:
        - `ctx` must be a `PackageContext`, `hook_name` a non-empty `str`, and `tier` / `default_tier`
          `PackageTier` instances (with built-in lifecycle hooks matching `LIFECYCLE_HOOK_DEFAULT_TIERS`).
        - `is_fatal`, `preflight_check`, and `is_custom` must be strict `bool` instances, and `timeout`
          must be `None` or a positive finite `int | float` (rejecting `bool`).
        - `commands` must be a non-empty `Tuple[HookCommand, ...]` where every command shares `self.ctx`.
        Collects all independent violations and raises ConfigError.
        """
        ctx_ok = isinstance(self.ctx, PackageContext)
        pkg_name = branch(ctx_ok, lambda: self.ctx.package_name, lambda: "<unknown>")
        name_ok = isinstance(self.hook_name, str) and bool(self.hook_name)
        label_name = choose(name_ok, self.hook_name, "<unknown>")

        ctx_err = choose(
            not ctx_ok,
            f"Hook '{label_name}' ctx must be a PackageContext instance, got {type(self.ctx).__name__}.",
            None,
        )
        name_err = choose(
            not name_ok,
            f"HookSpec hook_name {self.hook_name!r} must be a non-empty string for package '{pkg_name}'.",
            None,
        )
        tier_err = choose(
            not isinstance(self.tier, PackageTier),
            f"Hook '{label_name}' tier must be a PackageTier for package '{pkg_name}'.",
            None,
        )
        is_custom_ok = isinstance(self.is_custom, bool)
        bool_errs = check_bool_fields(
            self,
            ("is_fatal", "preflight_check", "is_custom"),
            context=f"for package '{pkg_name}'",
            prefix=f"Hook '{label_name}' ",
        )
        default_tier_err = branch(
            not isinstance(self.default_tier, PackageTier),
            lambda: f"Hook '{label_name}' default_tier must be a PackageTier for package '{pkg_name}'.",
            (
                is_custom_ok
                and not self.is_custom
                and name_ok
                and self.hook_name in LIFECYCLE_HOOK_DEFAULT_TIERS
                and self.default_tier != LIFECYCLE_HOOK_DEFAULT_TIERS[self.hook_name]
            ),
            lambda: (
                f"Lifecycle hook '{label_name}' default_tier must be "
                f"'{LIFECYCLE_HOOK_DEFAULT_TIERS[self.hook_name].value}' for package '{pkg_name}', "
                f"got '{self.default_tier.value}'."
            ),
            lambda: None,
        )
        empty_cmds_err = branch(
            not isinstance(self.commands, tuple),
            lambda: f"Hook '{label_name}' commands must be a tuple for package '{pkg_name}'.",
            len(self.commands) == 0,
            lambda: f"Hook '{label_name}' must contain at least one command for package '{pkg_name}'.",
            lambda: None,
        )
        is_invalid_timeout = self.timeout is not None and (
            isinstance(self.timeout, bool)
            or not isinstance(self.timeout, (int, float))
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
        )
        timeout_err = branch(
            is_invalid_timeout,
            lambda: (
                f"timeout for hook '{label_name}' must be a positive number or None "
                f"(use false, -1, or one of 'false'/'none'/'disable' to disable) for package '{pkg_name}'."
            ),
            lambda: None,
        )

        def _check_cmd(cmd: Any) -> Optional[str]:
            if not isinstance(cmd, HookCommand):
                return f"Hook '{label_name}' command must be a HookCommand for package '{pkg_name}'."
            if ctx_ok and cmd.ctx != self.ctx:
                return f"Hook '{label_name}' command ctx must match HookSpec.ctx for package '{pkg_name}'."
            return None

        cmd_seq: Sequence[Any] = branch(
            isinstance(self.commands, (tuple, list)),
            lambda: self.commands,
            lambda: (),
        )
        cmd_errs = filter(None, map(_check_cmd, cmd_seq))
        errors = tuple(
            filter(
                None,
                chain(
                    (ctx_err, name_err, tier_err, default_tier_err, empty_cmds_err, timeout_err),
                    bool_errs,
                    cmd_errs,
                ),
            )
        )
        if errors:
            raise ConfigError("\n".join(errors))

    @classmethod
    def create(
        cls,
        hook_name: str,
        commands: Sequence[HookCommand],
        tier: PackageTier,
        timeout: Optional[float],
        is_fatal: bool,
        preflight_check: bool,
        ctx: PackageContext,
        is_custom: bool = False,
        default_tier: Optional[PackageTier] = None,
    ) -> "HookSpec":
        """Constructs a canonical HookSpec, resolving default_tier from hook_name/is_custom when omitted."""
        resolved_default = when_none(
            default_tier,
            lambda: choose(
                is_custom,
                PackageTier.INSTALL,
                LIFECYCLE_HOOK_DEFAULT_TIERS.get(hook_name, PackageTier.INSTALL),
            ),
        )
        return cls(
            hook_name=hook_name,
            commands=tuple(commands),
            tier=tier,
            timeout=timeout,
            is_fatal=is_fatal,
            preflight_check=preflight_check,
            ctx=ctx,
            is_custom=is_custom,
            default_tier=resolved_default,
        )

    @classmethod
    def parse(
        cls,
        hook_name: str,
        raw_commands: Any,
        tier: PackageTier,
        ctx: PackageContext,
        timeout: Union[float, int, str, bool, None] = DEFAULT_HOOK_TIMEOUT,
        is_fatal: Optional[bool] = None,
        is_custom: Optional[bool] = None,
    ) -> Optional["HookSpec"]:
        """Parses a raw hook command value (string or list of strings) into a HookSpec, or None when unset/disabled.

        Defaults `is_fatal` (when omitted) to `True` for installation lifecycle hooks (`INSTALLATION_HOOK_NAMES`)
        and `False` otherwise, delegating `default_tier` resolution to `HookSpec.create`.
        """
        eff_timeout: Optional[float] = branch(
            timeout is None,
            lambda: None,
            lambda: _parse_single_timeout(timeout, f"timeout for hook '{hook_name}'", ctx.package_name),
        )
        if is_fatal is not None and not isinstance(is_fatal, bool):
            raise ConfigError(
                f"is_fatal for hook '{hook_name}' must be a boolean for package '{ctx.package_name}', "
                f"got {type(is_fatal).__name__}."
            )
        eff_is_custom = when_none(is_custom, hook_name not in _LIFECYCLE_HOOK_NAME_SET)
        eff_is_fatal = when_none(
            is_fatal,
            not eff_is_custom and hook_name in _INSTALLATION_HOOK_NAME_SET,
        )

        _validate_raw_hook_value(hook_name, raw_commands, ctx.package_name)
        raw_cmds = _normalize_raw_hook_commands(raw_commands)
        if not raw_cmds:
            return None

        parsed_cmds, cmd_errs = partition_config_outcomes(
            map(
                lambda raw_c: capture_config_error(
                    lambda: HookCommand.parse(
                        raw_cmd=raw_c,
                        hook_name=hook_name,
                        tier=tier,
                        ctx=ctx,
                        use_posix=True,
                        is_custom=eff_is_custom,
                    )
                ),
                raw_cmds,
            )
        )
        if cmd_errs:
            raise ConfigError("\n".join(cmd_errs))
        return cls.create(
            hook_name=hook_name,
            commands=parsed_cmds,
            tier=tier,
            timeout=eff_timeout,
            is_fatal=eff_is_fatal,
            preflight_check=True,
            ctx=ctx,
            is_custom=eff_is_custom,
        )

    def with_context(self, new_ctx: PackageContext, tier: Optional[PackageTier] = None) -> "HookSpec":
        """Returns an immutable clone of this HookSpec rebound to new_ctx across all commands (or self when unchanged)."""
        target_tier = when_none(tier, self.tier)
        if new_ctx == self.ctx and target_tier == self.tier:
            return self
        return dataclasses.replace(
            self,
            tier=target_tier,
            ctx=new_ctx,
            commands=tuple(map(lambda cmd: cmd.with_context(new_ctx, target_tier), self.commands)),
        )

    def with_overrides(
        self,
        tier: Optional[PackageTier] = None,
        cwd: Optional[Path] = None,
        timeout: Optional[Union[float, int, str, bool]] = None,
        commands: Optional[Sequence[HookCommand]] = None,
    ) -> "HookSpec":
        """Returns an immutable clone of this HookSpec with tier, cwd, timeout, or command updates (or self when unchanged).

        Passing `timeout=None` leaves `self.timeout` unchanged; passing `False`, `-1`, or
        `'false'`/`'none'`/`'disable'` disables the timeout (`spec.timeout = None`).
        """
        if cwd is not None and not check_is_absolute_path(cwd):
            raise ValueError(f"Working directory '{cwd.as_posix()}' must be absolute.")
        if timeout is None:
            eff_timeout = self.timeout
        else:
            try:
                eff_timeout = _parse_single_timeout(timeout, "Hook timeout", self.ctx.package_name)
            except ConfigError as exc:
                raise ValueError(str(exc)) from exc
        target_tier = when_none(tier, self.tier)
        base_cmds = branch(
            commands is not None,
            lambda: tuple(commands),  # type: ignore[arg-type]
            target_tier != self.tier,
            lambda: tuple(map(lambda cmd: cmd.for_tier(target_tier), self.commands)),
            lambda: self.commands,
        )
        eff_cmds = branch(
            cwd is not None,
            lambda: tuple(map(lambda cmd: cmd.with_overrides(cwd=cwd), base_cmds)),
            lambda: base_cmds,
        )
        if target_tier == self.tier and eff_timeout == self.timeout and eff_cmds == self.commands:
            return self
        return dataclasses.replace(
            self,
            tier=target_tier,
            timeout=eff_timeout,
            commands=eff_cmds,
        )

    @property
    def pkg_tier_dir(self) -> Path:
        """Returns the package root directory for this hook's active tier (`src/<pkg>`, `render/<pkg>`, or `install/<pkg>`)."""
        return self.ctx.tier_dir(self.tier)

    @property
    def internal_commands(self) -> Tuple[HookCommand, ...]:
        """Returns all INTERNAL_SCRIPT commands within this hook specification."""
        return tuple(filter(lambda cmd: cmd.is_internal, self.commands))

    @property
    def display_command(self) -> str:
        """Formats a human-readable command summary across all commands in the active tier."""
        return "; ".join(map(lambda cmd: cmd.display_command, self.commands))
