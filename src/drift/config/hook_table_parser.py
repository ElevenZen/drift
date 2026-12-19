"""Raw TOML `[hooks]`, `[hooks.windows]`, and `[hooks.custom]` parser and partial-override resolver.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Single-Pass Command Tokenization & Policy Parsing
       ├─ _parse_and_tokenize_raw_hook_commands: validates raw hook value types,
       │    splits tokens once via _split_hook_command_tokens (posix=True for [hooks],
       │    posix=False for [hooks.windows]), and checks cross-OS path containment via
       │    _check_raw_command_tokens_syntax.
       └─ _parse_hook_policy_fields: parses timeout, preflight_check,
            and failure_is_fatal while aggregating all field errors.

    2. Unified Multi-Level Table Validation (Cross-OS)
       ├─ _parse_validated_hook_table -> _parse_single_level_hook_table +
       │    _parse_windows_sub_table (`[hooks.windows]`, validated on every OS).
       └─ _parse_hook_entry / _parse_hook_entry_dict / _parse_custom_table ->
            produces immutable _PartialHookEntry and _ParsedHookTable records.

    3. Platform Overlay & HookSpec Promotion
       ├─ _resolve_effective_hook_table: applies _ParsedHookTable.overlay selectively
       │    when sys.platform == "win32" using _PartialHookEntry.merge.
       └─ compile_hook_specs_from_dict: promotes active lifecycle and custom entries
            into tier-bound HookSpecs via _PartialHookEntry.to_spec (falling back to
            the optional workspace `default_timeout`, default `None` = unlimited)
            without re-tokenizing command strings.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Scalar, Policy & Single-Pass Tokenization Helpers
        _parse_strict_hook_bool, _parse_preflight_field, _parse_custom_hook_tier,
        _parse_hook_policy_fields,
        _check_raw_command_tokens_syntax, _parse_and_tokenize_raw_hook_commands

    Layer 2: Partial Entry & Table Overlay Models
        _PartialHookEntry, _parse_hook_entry_dict, _parse_hook_entry,
        _parse_custom_table, _ParsedHookTable

    Layer 3: Cross-OS Table Resolution & HookSpec Compilation
        _parse_single_level_hook_table, _parse_windows_sub_table,
        _parse_validated_hook_table, _resolve_effective_hook_table,
        compile_hook_specs_from_dict
===============================================================================
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import chain, starmap
from pathlib import PurePosixPath, PureWindowsPath
import posixpath
import sys
from types import MappingProxyType
from typing import Any, Dict, FrozenSet, Iterator, Mapping, Optional, Sequence, Tuple

from ..core.constants import (
    DRIFT_HOOKS_DIR_NAME,
    INSTALLATION_HOOK_NAMES,
    LIFECYCLE_HOOK_NAMES,
    PackageTier,
)
from ..core.exceptions import ConfigError
from ..utils.config_utils import (
    capture_config_error,
    check_is_valid_hook_timeout,
    parse_bool_value,
    parse_hook_timeout,
    partition_config_outcomes,
    validate_known_keys,
)
from ..utils.func_utils import branch, choose, when_none, when_not_none
from ..utils.path_utils import (
    check_has_path_separator,
    check_is_absolute_path,
    check_is_partially_anchored_path,
)
from .hook_models import (
    HookSpec,
    TokenizedRawCommand,
    _INSTALLATION_HOOK_NAME_SET,
    _INVALID_DIR_EXE_TOKENS,
    _format_drift_hooks_isolation_error,
    _normalize_raw_hook_commands,
    _split_hook_command_tokens,
    _validate_raw_hook_value,
    parse_hook_commands_from_tokens,
)
from .package_context import PackageContext

_HOOK_POLICY_OPTIONS = (
    "timeout",
    "failure_is_fatal",
    "preflight_check",
)
_HOOK_CONFIG_OPTIONS = (
    *LIFECYCLE_HOOK_NAMES,
    *_HOOK_POLICY_OPTIONS,
    "custom",
)
_HOOK_CONFIG_OPTION_SET: FrozenSet[str] = frozenset(_HOOK_CONFIG_OPTIONS)
_WINDOWS_SUBTABLE_KEY = "windows"
_DISALLOWED_CUSTOM_PLATFORM_NAMES: FrozenSet[str] = frozenset({"windows", "win", "win32", "winos"})
_RESERVED_CUSTOM_HOOK_NAMES: FrozenSet[str] = _HOOK_CONFIG_OPTION_SET | frozenset({"tier", "command"})

_RawHookTable = Mapping[str, Any]


# =============================================================================
# Layer 1: Scalar, Policy & Single-Pass Tokenization Helpers
# =============================================================================

def _parse_strict_hook_bool(
    raw_val: Any,
    label: str,
    package_name: str,
) -> bool:
    """Parses a strict scalar boolean or boolean string (`bool | str`), rejecting numeric/collection types."""
    if not isinstance(raw_val, (bool, str)):
        raise ConfigError(
            f"{label} must be a boolean or boolean string for package '{package_name}', "
            f"got {type(raw_val).__name__}."
        )
    return parse_bool_value(
        raw_val,
        strict=True,
        context=f"package '{package_name}' {label}",
    )


def _parse_preflight_field(
    table: _RawHookTable,
    table_label: str,
    package_name: str,
) -> Optional[bool]:
    """Extracts and validates `preflight_check` from a hook table."""
    raw_val = table.get("preflight_check")
    if raw_val is None:
        return None
    return _parse_strict_hook_bool(
        raw_val,
        f"'preflight_check' in {table_label}",
        package_name,
    )


def _parse_custom_hook_tier(
    raw_tier: Any,
    table_label: str,
    package_name: str,
) -> PackageTier:
    """Parses and validates `tier` on a custom hook sub-table via `PackageTier.from_str`."""
    if not isinstance(raw_tier, str):
        raise ConfigError(
            f"Invalid tier {raw_tier!r} in {table_label} for package '{package_name}'. "
            "Expected 'source', 'render', or 'install'."
        )
    try:
        return PackageTier.from_str(raw_tier)
    except ValueError as exc:
        raise ConfigError(
            f"Invalid tier {raw_tier!r} in {table_label} for package '{package_name}'. "
            "Expected 'source', 'render', or 'install'."
        ) from exc


def _parse_hook_policy_fields(
    table: Mapping[str, Any],
    table_label: str,
    package_name: str,
    *,
    parse_fatal: bool = True,
) -> Tuple[Optional[float], bool, Optional[bool], Optional[bool], Tuple[str, ...]]:
    """Parses shared `(timeout, has_timeout, preflight_check, failure_is_fatal)` fields and aggregates errors."""
    has_raw_timeout = table.get("timeout") is not None
    parsed_timeout, timeout_err = branch(
        has_raw_timeout,
        lambda: capture_config_error(
            lambda: parse_hook_timeout(
                table["timeout"],
                f"'timeout' in {table_label}",
                f"for package '{package_name}'",
            )
        ),
        lambda: (None, None),
    )
    parsed_preflight, preflight_err = capture_config_error(
        lambda: _parse_preflight_field(table, table_label, package_name)
    )
    parsed_fatal, fatal_err = branch(
        parse_fatal and table.get("failure_is_fatal") is not None,
        lambda: capture_config_error(
            lambda: _parse_strict_hook_bool(
                table["failure_is_fatal"], f"'failure_is_fatal' in {table_label}", package_name
            )
        ),
        lambda: (None, None),
    )
    errs = tuple(filter(None, (timeout_err, preflight_err, fatal_err)))
    return parsed_timeout, (has_raw_timeout and timeout_err is None), parsed_preflight, parsed_fatal, errs


def _check_raw_command_tokens_syntax(
    tokens: Tuple[str, ...],
    hook_name: str,
    package_name: str,
    use_posix: bool,
    is_custom: bool = False,
) -> Optional[str]:
    """Checks pre-split command tokens for cross-OS 3-state path validity and `drift_hooks/` containment."""
    exe_token = tokens[0]
    if exe_token in _INVALID_DIR_EXE_TOKENS:
        return (
            f"Invalid hook executable '{exe_token}' in '{hook_name}' for package '{package_name}': "
            "hook command cannot be a directory."
        )
    if exe_token.startswith(("~/", "~\\")):
        return None

    if use_posix and check_is_absolute_path(PurePosixPath(exe_token)):
        return None

    win_p = PureWindowsPath(exe_token)
    if check_is_partially_anchored_path(win_p):
        return (
            f"Hook path '{exe_token}' in '{hook_name}' for package '{package_name}' "
            "must be a relative or valid absolute Path."
        )
    if check_is_absolute_path(win_p):
        return None

    if check_has_path_separator(exe_token):
        norm_rel = posixpath.normpath(exe_token.replace("\\", "/"))
        parts = PurePosixPath(norm_rel).parts
        if not parts or parts[0] != DRIFT_HOOKS_DIR_NAME or len(parts) < 2:
            return _format_drift_hooks_isolation_error(
                hook_name=hook_name,
                raw_path=exe_token,
                package_name=package_name,
                is_custom=is_custom,
            )
    return None


def _parse_and_tokenize_raw_hook_commands(
    entry_label: str,
    hook_name: str,
    raw_commands: Any,
    package_name: str,
    use_posix: bool,
    is_custom: bool = False,
    allow_table_hint: bool = False,
) -> Tuple[TokenizedRawCommand, ...]:
    """Validates raw hook values, tokenizes once via shlex, and checks cross-OS path containment."""
    _validate_raw_hook_value(entry_label, raw_commands, package_name, allow_table_hint=allow_table_hint)
    normalized_cmds = _normalize_raw_hook_commands(raw_commands)

    def _tokenize_one(cmd_str: str) -> Tuple[Optional[TokenizedRawCommand], Optional[str]]:
        tokens, split_err = capture_config_error(
            lambda: _split_hook_command_tokens(
                raw_cmd=cmd_str,
                hook_name=hook_name,
                package_name=package_name,
                use_posix=use_posix,
            )
        )
        if split_err is not None or tokens is None:
            return None, split_err
        syntax_err = _check_raw_command_tokens_syntax(
            tokens=tokens,
            hook_name=hook_name,
            package_name=package_name,
            use_posix=use_posix,
            is_custom=is_custom,
        )
        if syntax_err is not None:
            return None, syntax_err
        return (cmd_str, tokens), None

    tokenized_pairs, cmd_errs = partition_config_outcomes(map(_tokenize_one, normalized_cmds))
    if cmd_errs:
        raise ConfigError("\n".join(cmd_errs))
    return tokenized_pairs


# =============================================================================
# Layer 2: Partial Entry & Table Overlay Models
# =============================================================================

@dataclass(frozen=True)
class _PartialHookEntry:
    """Validated partial or complete per-hook entry parsed from shorthand (`str`/`list[str]`) or a `dict`."""

    commands: Optional[Tuple[TokenizedRawCommand, ...]] = None  # None = omitted/inherit, () = disabled, non-empty = active
    timeout: Optional[float] = None
    has_timeout: bool = False
    preflight_check: Optional[bool] = None
    failure_is_fatal: Optional[bool] = None
    default_tier: Optional[PackageTier] = None

    @property
    def has_command(self) -> bool:
        """Returns True if `command` (or a shorthand value) was explicitly provided on this entry."""
        return self.commands is not None

    @property
    def has_active_command(self) -> bool:
        """Returns True if this entry defines at least one non-disabled tokenized command."""
        return bool(self.commands)

    def merge(self, override: "_PartialHookEntry") -> "_PartialHookEntry":
        """Merges a platform partial override (`override`) onto this base hook entry."""
        merged_cmds = choose(override.has_command, override.commands, self.commands)
        merged_timeout, merged_has_timeout = branch(
            override.has_timeout,
            lambda: (override.timeout, True),
            lambda: (self.timeout, self.has_timeout),
        )
        return _PartialHookEntry(
            commands=merged_cmds,
            timeout=merged_timeout,
            has_timeout=merged_has_timeout,
            preflight_check=when_none(override.preflight_check, self.preflight_check),
            failure_is_fatal=when_none(override.failure_is_fatal, self.failure_is_fatal),
            default_tier=when_none(override.default_tier, self.default_tier),
        )

    def to_spec(
        self,
        hook_name: str,
        *,
        ctx: PackageContext,
        tier: PackageTier,
        is_custom: bool,
        default_timeout: Optional[float],
        default_fatal: bool,
        default_preflight: bool,
    ) -> Optional[HookSpec]:
        """Promotes this resolved hook entry into a tier-bound `HookSpec` (or `None` when unset/disabled)."""
        if not self.commands:
            return None
        eff_timeout: Optional[float] = choose(self.has_timeout, self.timeout, default_timeout)
        eff_preflight = when_none(self.preflight_check, default_preflight)
        eff_fatal = (
            not is_custom
            and hook_name in _INSTALLATION_HOOK_NAME_SET
            and when_none(self.failure_is_fatal, default_fatal)
        )
        parsed_cmds = parse_hook_commands_from_tokens(
            tokenized_cmds=self.commands,
            hook_name=hook_name,
            tier=tier,
            ctx=ctx,
            is_custom=is_custom,
        )
        return HookSpec.create(
            hook_name=hook_name,
            commands=parsed_cmds,
            tier=tier,
            timeout=eff_timeout,
            is_fatal=eff_fatal,
            preflight_check=eff_preflight,
            ctx=ctx,
            is_custom=is_custom,
            default_tier=self.default_tier,
        )


def _parse_hook_entry_dict(
    hook_name: str,
    entry_dict: Mapping[str, Any],
    package_name: str,
    table_label: str,
    is_custom: bool,
    use_posix: bool,
    allow_partial: bool,
) -> _PartialHookEntry:
    """Validates and parses a single hook's dictionary value (`[hooks.<name>]`, `[hooks.custom.<name>]`, or Windows override)."""
    tier_forbidden_err = branch(
        not is_custom and "tier" in entry_dict,
        lambda: (
            f"'tier' cannot be configured on lifecycle hook '{hook_name}' in {table_label} "
            f"for package '{package_name}' (lifecycle hooks have fixed execution tiers; "
            "'tier' is only supported under [hooks.custom.<name>])."
        ),
        lambda: None,
    )
    fatal_forbidden_err = branch(
        is_custom and "failure_is_fatal" in entry_dict,
        lambda: (
            f"'failure_is_fatal' is not supported on custom hook '{hook_name}' in {table_label} "
            f"for package '{package_name}' (only installation hooks support rollback fatality)."
        ),
        hook_name not in _INSTALLATION_HOOK_NAME_SET and "failure_is_fatal" in entry_dict,
        lambda: (
            f"'failure_is_fatal' is only supported on installation hooks "
            f"({', '.join(INSTALLATION_HOOK_NAMES)}), not on '{hook_name}' in {table_label} "
            f"for package '{package_name}'."
        ),
        lambda: None,
    )

    allowed_keys = (
        "command",
        "timeout",
        "preflight_check",
        "tier",
        "failure_is_fatal",
    )
    _, unknown_key_err = capture_config_error(
        lambda: validate_known_keys(
            entry_dict,
            allowed_keys,
            message_prefix=f"Unknown option in {table_label}",
            suffix=f" for package '{package_name}'",
        )
    )

    raw_cmd = entry_dict.get("command")
    has_cmd_key = raw_cmd is not None

    parsed_cmds, cmd_err = branch(
        not has_cmd_key and not allow_partial,
        lambda: (None, f"Hook table {table_label} must specify 'command' for package '{package_name}'."),
        has_cmd_key,
        lambda: capture_config_error(
            lambda: _parse_and_tokenize_raw_hook_commands(
                entry_label=f"'command' in {table_label}",
                hook_name=hook_name,
                raw_commands=raw_cmd,
                package_name=package_name,
                use_posix=use_posix,
                is_custom=is_custom,
            )
        ),
        lambda: (None, None),
    )

    parsed_timeout, has_timeout, parsed_preflight, parsed_fatal, policy_errs = _parse_hook_policy_fields(
        entry_dict,
        table_label,
        package_name,
        parse_fatal=(fatal_forbidden_err is None),
    )
    parsed_tier, tier_val_err = branch(
        tier_forbidden_err is None and entry_dict.get("tier") is not None,
        lambda: capture_config_error(
            lambda: _parse_custom_hook_tier(entry_dict["tier"], table_label, package_name)
        ),
        lambda: (None, None),
    )

    sub_errors = tuple(filter(None, (
        tier_forbidden_err,
        fatal_forbidden_err,
        unknown_key_err,
        cmd_err,
        *policy_errs,
        tier_val_err,
    )))
    if sub_errors:
        raise ConfigError("\n".join(sub_errors))

    return _PartialHookEntry(
        commands=parsed_cmds,
        timeout=parsed_timeout,
        has_timeout=has_timeout,
        preflight_check=parsed_preflight,
        failure_is_fatal=parsed_fatal,
        default_tier=parsed_tier,
    )


def _parse_hook_entry(
    hook_name: str,
    raw_entry: Any,
    package_name: str,
    table_prefix: str,
    entry_label: str,
    is_custom: bool,
    use_posix: bool,
    allow_partial: bool,
) -> _PartialHookEntry:
    """Parses either a shorthand hook value (`str` / `list[str]`) or a per-hook options `dict`."""
    if isinstance(raw_entry, dict):
        return _parse_hook_entry_dict(
            hook_name=hook_name,
            entry_dict=raw_entry,
            package_name=package_name,
            table_label=f"[{table_prefix}.{hook_name}]",
            is_custom=is_custom,
            use_posix=use_posix,
            allow_partial=allow_partial,
        )
    tokenized_cmds = _parse_and_tokenize_raw_hook_commands(
        entry_label=entry_label,
        hook_name=hook_name,
        raw_commands=raw_entry,
        package_name=package_name,
        use_posix=use_posix,
        is_custom=is_custom,
        allow_table_hint=True,
    )
    return _PartialHookEntry(
        commands=choose(raw_entry is not None, tokenized_cmds, None),
    )


def _parse_custom_table(
    custom_dict: Any,
    package_name: str,
    table_prefix: str,
    use_posix: bool,
    base_custom_entries: Mapping[str, _PartialHookEntry],
) -> Dict[str, _PartialHookEntry]:
    """Validates and parses `[hooks.custom]` or `[hooks.windows.custom]` as a pure map of custom hook names."""
    custom_section = f"{table_prefix}.custom"
    if not isinstance(custom_dict, dict):
        raise ConfigError(f"'custom' in [{table_prefix}] must be a table for package '{package_name}'.")

    def _parse_single_custom(k: Any, v: Any) -> Tuple[Optional[Tuple[str, _PartialHookEntry]], Optional[str]]:
        if not k or not isinstance(k, str):
            return None, f"Custom hook name in [{custom_section}] must be a non-empty string for package '{package_name}'."
        if k in _DISALLOWED_CUSTOM_PLATFORM_NAMES:
            return None, (
                f"Platform sub-table '[{custom_section}.{k}]' is not supported for package '{package_name}'. "
                "Please move it to '[hooks.windows.custom]'."
            )
        if k in _RESERVED_CUSTOM_HOOK_NAMES:
            return None, (
                f"Custom hook name '{k}' in [{custom_section}] conflicts with reserved hook option '{k}' "
                f"for package '{package_name}'. Configure global defaults under [{table_prefix}] or "
                f"per-hook options under [{custom_section}.<name>]."
            )
        allow_partial = k in base_custom_entries and base_custom_entries[k].has_active_command
        entry, err = capture_config_error(
            lambda: _parse_hook_entry(
                hook_name=k,
                raw_entry=v,
                package_name=package_name,
                table_prefix=custom_section,
                entry_label=f"custom.{k}",
                is_custom=True,
                use_posix=use_posix,
                allow_partial=allow_partial,
            )
        )
        if err is not None or entry is None:
            return None, err
        return (k, entry), None

    custom_pairs, errs = partition_config_outcomes(starmap(_parse_single_custom, custom_dict.items()))
    if errs:
        raise ConfigError("\n".join(errs))
    return dict(custom_pairs)


@dataclass(frozen=True)
class _ParsedHookTable:
    """Validated and parsed representation of one hook table (`[hooks]` or `[hooks.windows]`)."""

    lifecycle_entries: Mapping[str, _PartialHookEntry]
    custom_entries: Mapping[str, _PartialHookEntry]
    timeout: Optional[float] = None
    has_timeout: bool = False
    failure_is_fatal: Optional[bool] = None
    preflight_check: Optional[bool] = None

    def overlay(self, other: "_ParsedHookTable") -> "_ParsedHookTable":
        """Merges a Windows override table onto this base table with field-level partial override semantics."""
        all_lifecycle_keys: Tuple[str, ...] = tuple(
            dict.fromkeys(chain(self.lifecycle_entries.keys(), other.lifecycle_entries.keys()))
        )
        all_custom_keys: Tuple[str, ...] = tuple(
            dict.fromkeys(chain(self.custom_entries.keys(), other.custom_entries.keys()))
        )

        def _merge_map(
            keys: Sequence[str],
            base_map: Mapping[str, _PartialHookEntry],
            ov_map: Mapping[str, _PartialHookEntry],
        ) -> Mapping[str, _PartialHookEntry]:
            return MappingProxyType(
                dict(
                    map(
                        lambda k: (
                            k,
                            branch(
                                k in base_map and k in ov_map,
                                lambda: base_map[k].merge(ov_map[k]),
                                k in ov_map,
                                lambda: ov_map[k],
                                lambda: base_map[k],
                            ),
                        ),
                        keys,
                    )
                )
            )

        merged_timeout, merged_has_timeout = branch(
            other.has_timeout,
            lambda: (other.timeout, True),
            lambda: (self.timeout, self.has_timeout),
        )
        return _ParsedHookTable(
            lifecycle_entries=_merge_map(all_lifecycle_keys, self.lifecycle_entries, other.lifecycle_entries),
            custom_entries=_merge_map(all_custom_keys, self.custom_entries, other.custom_entries),
            timeout=merged_timeout,
            has_timeout=merged_has_timeout,
            failure_is_fatal=when_none(other.failure_is_fatal, self.failure_is_fatal),
            preflight_check=when_none(other.preflight_check, self.preflight_check),
        )


# =============================================================================
# Layer 3: Cross-OS Table Resolution & HookSpec Compilation
# =============================================================================

def _parse_single_level_hook_table(
    hook_table: _RawHookTable,
    package_name: str,
    table_prefix: str,
    is_root_table: bool,
    base_table: Optional[_ParsedHookTable] = None,
) -> _ParsedHookTable:
    """Validates and parses one level of hook table (`[hooks]` when `is_root_table=True`, or `[hooks.windows]`)."""
    table_label = f"[{table_prefix}]"
    _, unknown_key_err = capture_config_error(
        lambda: validate_known_keys(
            hook_table,
            _HOOK_CONFIG_OPTION_SET | choose(is_root_table, frozenset({_WINDOWS_SUBTABLE_KEY}), frozenset()),
            message_prefix=f"Unknown hook option in {choose(is_root_table, 'package [hooks]', table_label)}",
            suffix=f" for package '{package_name}'",
        )
    )

    parsed_timeout, has_timeout, parsed_preflight, parsed_fatal, policy_errs = _parse_hook_policy_fields(
        hook_table,
        table_label,
        package_name,
    )

    base_lifecycle = when_none(when_not_none(base_table, lambda b: b.lifecycle_entries), dict)
    base_custom = when_none(when_not_none(base_table, lambda b: b.custom_entries), dict)
    use_posix = is_root_table

    def _parse_single_lifecycle(hook_name: str) -> Tuple[Optional[Tuple[str, _PartialHookEntry]], Optional[str]]:
        entry, err = capture_config_error(
            lambda: _parse_hook_entry(
                hook_name=hook_name,
                raw_entry=hook_table[hook_name],
                package_name=package_name,
                table_prefix=table_prefix,
                entry_label=hook_name,
                is_custom=False,
                use_posix=use_posix,
                allow_partial=(
                    hook_name in base_lifecycle and base_lifecycle[hook_name].has_active_command
                ),
            )
        )
        if err is not None or entry is None:
            return None, err
        return (hook_name, entry), None

    lifecycle_pairs, lifecycle_errs = partition_config_outcomes(
        map(_parse_single_lifecycle, filter(hook_table.__contains__, LIFECYCLE_HOOK_NAMES))
    )

    raw_custom = hook_table.get("custom")
    custom_entries, custom_err = branch(
        raw_custom is not None,
        lambda: capture_config_error(
            lambda: _parse_custom_table(
                raw_custom,
                package_name=package_name,
                table_prefix=table_prefix,
                use_posix=use_posix,
                base_custom_entries=base_custom,
            )
        ),
        lambda: ({}, None),
    )

    all_errs = tuple(
        filter(
            None,
            (
                unknown_key_err,
                *policy_errs,
                *lifecycle_errs,
                custom_err,
            ),
        )
    )
    if all_errs:
        raise ConfigError("\n".join(all_errs))

    lifecycle_entries: Mapping[str, _PartialHookEntry] = MappingProxyType(dict(lifecycle_pairs))
    return _ParsedHookTable(
        lifecycle_entries=lifecycle_entries,
        custom_entries=MappingProxyType(dict(custom_entries or {})),
        timeout=parsed_timeout,
        has_timeout=has_timeout,
        failure_is_fatal=parsed_fatal,
        preflight_check=parsed_preflight,
    )


def _parse_windows_sub_table(
    hook_table: _RawHookTable,
    root_parsed: _ParsedHookTable,
    package_name: str,
) -> Optional[_ParsedHookTable]:
    """Validates and parses `[hooks.windows]` on every OS."""
    if _WINDOWS_SUBTABLE_KEY not in hook_table:
        return None
    sub_table = hook_table[_WINDOWS_SUBTABLE_KEY]
    if not isinstance(sub_table, dict):
        raise ConfigError(f"'windows' hooks sub-table must be a dictionary for package '{package_name}'.")
    return _parse_single_level_hook_table(
        sub_table,
        package_name=package_name,
        table_prefix="hooks.windows",
        is_root_table=False,
        base_table=root_parsed,
    )


def _parse_validated_hook_table(
    hook_table: _RawHookTable,
    package_name: str,
) -> Tuple[_ParsedHookTable, Optional[_ParsedHookTable]]:
    """Validates and parses both `[hooks]` and `[hooks.windows]` on every OS."""
    root_parsed = _parse_single_level_hook_table(
        hook_table,
        package_name=package_name,
        table_prefix="hooks",
        is_root_table=True,
    )
    win_parsed = _parse_windows_sub_table(
        hook_table,
        root_parsed=root_parsed,
        package_name=package_name,
    )
    return root_parsed, win_parsed


def _resolve_effective_hook_table(
    root_parsed: _ParsedHookTable,
    win_parsed: Optional[_ParsedHookTable],
) -> _ParsedHookTable:
    """Applies `[hooks.windows]` partial overrides onto `[hooks]` selectively on Windows (`sys.platform == 'win32'`)."""
    return branch(
        sys.platform == "win32" and win_parsed is not None,
        lambda: root_parsed.overlay(win_parsed),  # type: ignore[arg-type]
        lambda: root_parsed,
    )


def compile_hook_specs_from_dict(
    data: _RawHookTable,
    ctx: PackageContext,
    tier: PackageTier = PackageTier.SOURCE,
    default_timeout: Optional[float] = None,
    bind_host_commands: bool = True,
) -> Dict[str, HookSpec]:
    """Validates `[hooks]`, applies platform overrides, and compiles active entries into `HookSpec`s.

    When `bind_host_commands=False` (used for packages whose `[package.requirements] os`
    explicitly excludes the running host OS), full cross-OS syntax validation still runs
    via `_parse_validated_hook_table`, but host-bound `HookSpec` promotion is skipped so
    foreign absolute script paths (e.g. POSIX `/usr/bin/...` on Windows) do not fail
    host-OS `Path` binding before `evaluate_requirements()` skips the package.
    """
    if not check_is_valid_hook_timeout(default_timeout):
        raise ConfigError(
            f"default_timeout must be a positive finite float or None for package '{ctx.package_name}', "
            f"got {default_timeout!r}."
        )
    root_parsed, win_parsed = _parse_validated_hook_table(data, package_name=ctx.package_name)
    if not bind_host_commands:
        return {}
    effective_table = _resolve_effective_hook_table(root_parsed, win_parsed)

    effective_default_timeout: Optional[float] = choose(
        effective_table.has_timeout,
        effective_table.timeout,
        default_timeout,
    )
    default_fatal = when_none(effective_table.failure_is_fatal, True)
    default_preflight = when_none(effective_table.preflight_check, True)

    tagged_entries: Iterator[Tuple[str, _PartialHookEntry, bool]] = chain(
        starmap(lambda h_name, entry: (h_name, entry, False), effective_table.lifecycle_entries.items()),
        starmap(lambda h_name, entry: (h_name, entry, True), effective_table.custom_entries.items()),
    )
    promoted_specs: Iterator[HookSpec] = filter(
        None,
        starmap(
            lambda h_name, entry, is_custom: entry.to_spec(
                h_name,
                ctx=ctx,
                tier=tier,
                is_custom=is_custom,
                default_timeout=effective_default_timeout,
                default_fatal=default_fatal,
                default_preflight=default_preflight,
            ),
            tagged_entries,
        ),
    )
    return dict(map(lambda spec: (spec.hook_name, spec), promoted_specs))
