"""Layered configuration ingestion, coercion, and multi-error validation toolkit for Drift.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Provides pure functional primitives for parsing TOML tables, suggesting
canonical keys for typos/legacy names, validating scalar/boolean/command/3-state
path fields, and aggregating all independent `ConfigError` violations in a
single pass rather than short-circuiting on the first failure.

Pipeline Architecture:
    Raw TOML text / parsed config Mapping
      -> parse_config_toml(content, source_path, is_rendered_template)
           -> parse_toml() + format_toml_parse_error() -> ConfigError on syntax errors
      -> load_known_table_fields(data, field_parsers, known_keys, ...)
           - Captures unknown-key errors via capture_config_error(validate_known_keys)
               -> suggest_closest_key() (_COMMON_KEY_SYNONYMS + difflib)
           - Evaluates every field parser independently via capture_config_error():
               * get_nested_from / parse_bool_value / parse_string_or_list_field
               * parse_command_tokens (shlex.split)
               * parse_config_path / parse_optional_config_path / resolve_path_within_base_dir
           - Partitions outcomes via partition_config_outcomes()
           - Joins all unknown-key and per-field errors into one ConfigError
      -> Frozen dataclass validate() invariants:
           * check_bool_fields / check_field_types / check_duplicate_keys

Layers (ordered bottom-up by dependency):
    Layer 1: Key Suggestions, Outcome Combinators & Dataclass Validation Primitives
        - _COMMON_KEY_SYNONYMS: Mapping of common typos/plural variants to canonical keys
        - suggest_closest_key(unknown_key, known_keys) -> Optional[str]:
          Synonym lookup followed by difflib fuzzy match (cutoff=0.6)
        - capture_config_error(fn) -> Tuple[Optional[T], Optional[str]]:
          Captures ConfigError into a (value, err) outcome tuple
        - partition_config_outcomes(outcomes) -> Tuple[Tuple[T, ...], Tuple[str, ...]]:
          Splits (value, err) outcomes into valid values and error messages
        - check_bool_fields(obj, field_names, context, prefix) -> Tuple[str, ...]:
          Checks strict bool attributes on a dataclass, returning all violations
        - check_field_types(obj, field_specs, context, allow_none, prefix) -> Tuple[str, ...]:
          Checks typed attributes (rejecting bool for int/float), returning all violations
        - check_duplicate_keys(items, key_fn, format_err) -> Tuple[str, ...]:
          Reports all duplicate keys across an iterable via Counter

    Layer 2: Scalar, Boolean, Command, 3-State Path & TOML Parsers
        - get_nested_from(data, keys, default, required, is_table, context) -> Any:
          Traverses dotted or sequence key paths with presence/table guards
        - validate_known_keys(data, known_keys, context, message_prefix, suffix) -> None:
          Aggregates all unknown keys and attaches suggest_closest_key hints
        - parse_syntax_version(data, *, supported_version, context, default_when_missing) -> int:
          Validates optional/required top-level `syntax_version` integer against supported schema version
        - parse_bool_value(val, default, strict, context) -> bool:
          Coerces bool/numeric/string flags with optional strict ConfigError rejection
        - check_is_valid_hook_timeout(val) -> bool:
          Returns True iff val is None or a positive finite float (rejecting bool and int)
        - parse_hook_timeout(raw_val, label, context, *, allow_none) -> Optional[float]:
          Parses positive finite timeout numbers or disable sentinels (false/-1/none/disable) into Optional[float]
        - parse_string_or_list_field(raw_val, field_name, *, context, suffix) -> Tuple[str, ...]:
          Normalizes optional scalar str or list/tuple of non-empty strings
        - parse_command_tokens(raw_cmd, field_name, context) -> List[str]:
          Tokenizes command string (shlex.split posix=True) or validates string sequence
        - parse_config_path(raw_val, field_name, default, expand, allow_dot, context) -> Path:
          Coerces str/Path with optional ~/$VAR expansion and empty/dot guards
        - resolve_path_within_base_dir(path, base_dir, field_name, context) -> Path:
          Rejects partially anchored paths and enforces strict containment inside base_dir
        - parse_optional_config_path(raw_val, field_name, expand, empty_as_none, allow_dot,
          base_dir, must_be_inside_base, context) -> Optional[Path]:
          Composes parse_config_path, optional empty-string clearing, 3-state checks, and base_dir resolution
        - parse_config_toml(content, source_path, *, is_rendered_template) -> dict:
          Parses TOML and wraps ValueError into ConfigError with backslash-escape hints

    Layer 3: Multi-Error Table Aggregation
        - load_known_table_fields(data, field_parsers, *, known_keys, context,
          message_prefix, suffix) -> Dict[str, Any]:
          Runs validate_known_keys and all field_parsers in one pass, raising a
          single joined ConfigError on any violations
===============================================================================
"""

from collections import Counter
import difflib
from itertools import starmap
import math
from pathlib import Path
import shlex
from types import MappingProxyType
from typing import Any, Callable, Dict, FrozenSet, Hashable, Iterable, List, Optional, Mapping, Sequence, Tuple, Type, TypeVar, Union, cast

from ..core.constants import SYNTAX_VERSION_KEY
from ..core.exceptions import ConfigError
from .func_utils import (
    branch,
    choose,
    star_filter,
    when_none,
    when_not_none,
)
from .path_utils import (
    check_is_absolute_path,
    check_is_partially_anchored_path,
    expand_path,
    is_relative_to,
)
from .toml_utils import format_toml_parse_error, parse_toml

_T = TypeVar("_T")
_K = TypeVar("_K", bound=Hashable)

_COMMON_KEY_SYNONYMS: Mapping[str, str] = MappingProxyType(
    {
        "version": SYNTAX_VERSION_KEY,
        "schema_version": SYNTAX_VERSION_KEY,
        "config_version": SYNTAX_VERSION_KEY,
        "overwrite": "override",
        "binaries": "binary",
        "ips": "ip",
        "ip_address": "ip",
        "ip_addresses": "ip",
        "win": "windows",
        "win32": "windows",
        "winos": "windows",
        "target_directory_win": "target_directory_windows",
        "target_directory_win32": "target_directory_windows",
        "target_directory_winos": "target_directory_windows",
        "commands": "command",
        "preflight_checks": "preflight_check",
        "allow_symlink_on_windows": "enable_symlink_on_windows",
        "allow_symlinks_on_windows": "enable_symlink_on_windows",
        "enable_symlinks_on_windows": "enable_symlink_on_windows",
        "hook_encoding": "hook_output_encoding",
        "hooks_encoding": "hook_output_encoding",
        "hooks_output_encoding": "hook_output_encoding",
        "default_hook_timeout": "hook_timeout",
        "hooks_timeout": "hook_timeout",
        "timeout": "hook_timeout",
        "inject_hook_non_interactive_envs": "hook_inject_non_interactive_envs",
        "inject_hook_non_interactive_env": "hook_inject_non_interactive_envs",
        "hook_inject_non_interactive_env": "hook_inject_non_interactive_envs",
        "ensure_hook_executable_in_src": "ensure_hooks_executable_in_src",
        "ensure_hooks_executable_in_source": "ensure_hooks_executable_in_src",
        "ensure_hook_executable_in_source": "ensure_hooks_executable_in_src",
    }
)


def suggest_closest_key(unknown_key: Any, known_keys: Iterable[str]) -> Optional[str]:
    """Returns the closest canonical key name for `unknown_key` from `known_keys`, or `None`."""
    if not isinstance(unknown_key, str) or not unknown_key:
        return None
    known_tuple: Tuple[str, ...] = tuple(known_keys)
    known_set = frozenset(known_tuple)
    synonym = _COMMON_KEY_SYNONYMS.get(unknown_key)
    if synonym is not None and synonym in known_set:
        return synonym
    matches = difflib.get_close_matches(unknown_key, known_tuple, n=1, cutoff=0.6)
    return branch(bool(matches), lambda: matches[0], lambda: None)


def get_nested_from(
    data: Optional[Mapping[str, Any]],
    keys: Union[str, Sequence[str]],
    default: Any = None,
    required: bool = False,
    is_table: bool = False,
    context: str = "configuration",
) -> Any:
    """Retrieves a nested value from a mapping given a dot-delimited key path or key sequence.

    Args:
        data: Mapping to traverse.
        keys: Dot-separated path string (e.g. "packages.enable") or sequence of keys.
        default: Fallback value if the nested path is missing and required is False.
        required: If True, raises ConfigError when the path does not exist.
        is_table: If True and the retrieved value is not a table/mapping, raises ConfigError.
        context: Context descriptor (e.g. "workspace configuration", "package configuration")
            used in error messages.

    Returns:
        The nested value at the specified key path, or `default` if not found.

    Raises:
        ConfigError: If required is True and the key path is missing, or if is_table is True
            and the found value is not a mapping.
    """
    path_str = keys if isinstance(keys, str) else ".".join(str(k) for k in keys)
    path_parts = [k.strip() for k in keys.split(".")] if isinstance(keys, str) else [str(k) for k in keys]

    if not isinstance(data, (dict, Mapping)):
        if required:
            raise ConfigError(f"Missing '[{path_str}]' section in {context}.")
        return default

    val: Any = data
    for key in path_parts:
        if not isinstance(val, (dict, Mapping)) or key not in val:
            if required:
                raise ConfigError(f"Missing '[{path_str}]' section in {context}.")
            return default
        val = val[key]

    if val is None:
        if required:
            raise ConfigError(f"Missing '[{path_str}]' section in {context}.")
        return default

    if is_table and not isinstance(val, (dict, Mapping)):
        raise ConfigError(f"'[{path_str}]' must be a TOML table.")

    return val


def parse_syntax_version(
    data: Optional[Mapping[str, Any]],
    *,
    supported_version: int,
    context: str,
    default_when_missing: Optional[int] = None,
) -> int:
    """Validates a top-level `syntax_version` field against `supported_version`.

    Rejects booleans, non-integer types, non-positive integers, and unsupported versions.
    When `SYNTAX_VERSION_KEY` is omitted from `data`, returns `default_when_missing` if
    provided, otherwise raises `ConfigError`.
    """
    if data is None:
        if default_when_missing is not None:
            return default_when_missing
        raise ConfigError(
            f"Missing '{SYNTAX_VERSION_KEY}' in {context} (expected integer {supported_version})."
        )
    if not isinstance(data, Mapping):
        raise ConfigError(
            f"Invalid {context}: expected a TOML table mapping, got {type(data).__name__}."
        )
    if SYNTAX_VERSION_KEY not in data:
        if default_when_missing is not None:
            return default_when_missing
        raise ConfigError(
            f"Missing '{SYNTAX_VERSION_KEY}' in {context} (expected integer {supported_version})."
        )

    raw = data[SYNTAX_VERSION_KEY]
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(
            f"Invalid '{SYNTAX_VERSION_KEY}' in {context}: expected positive integer "
            f"{supported_version}, got {type(raw).__name__} ({raw!r})."
        )
    if raw <= 0:
        raise ConfigError(
            f"Invalid '{SYNTAX_VERSION_KEY}' in {context}: must be a positive integer "
            f"(supported: {supported_version}), got {raw}."
        )
    if raw > supported_version:
        raise ConfigError(
            f"Unsupported '{SYNTAX_VERSION_KEY} = {raw}' in {context}: this version of Drift "
            f"supports syntax_version {supported_version}. Please upgrade Drift."
        )
    if raw < supported_version:
        raise ConfigError(
            f"Unsupported legacy '{SYNTAX_VERSION_KEY} = {raw}' in {context}: "
            f"current supported syntax_version is {supported_version}."
        )
    return raw


def parse_bool_value(
    val: Any,
    default: bool = False,
    strict: bool = False,
    context: str = "",
) -> bool:
    """Coerces a boolean, string, or numeric value into a boolean.

    Recognizes standard boolean truthy strings: 'true', '1', 'yes', 'on', 'enable', 'enabled' (case-insensitive).
    Recognizes standard boolean falsy strings: 'false', '0', 'no', 'off', 'disable', 'disabled' (case-insensitive).

    Args:
        val: Value to parse or coerce.
        default: Fallback boolean value if val is None.
        strict: If True, raises ConfigError for unparseable strings or non-boolean types.
        context: Optional description of the field or section for error messages when strict=True.

    Returns:
        The coerced boolean value.

    Raises:
        ConfigError: If strict is True and val cannot be parsed as a valid boolean.
    """
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        if strict and val not in (0, 1):
            ctx_str = f" under {context}" if context else ""
            raise ConfigError(f"Invalid boolean value '{val}'{ctx_str} (expected 0 or 1).")
        return bool(val)
    if isinstance(val, str):
        cleaned = val.strip().lower()
        if cleaned in ("true", "1", "yes", "on", "enable", "enabled"):
            return True
        if cleaned in ("false", "0", "no", "off", "disable", "disabled"):
            return False
        if strict:
            ctx_str = f" under {context}" if context else ""
            raise ConfigError(f"Invalid boolean value '{val}'{ctx_str}.")
        return default
    if strict:
        ctx_str = f" under {context}" if context else ""
        raise ConfigError(f"Expected boolean value, got {type(val).__name__}{ctx_str}.")
    return bool(val)


def validate_known_keys(
    data: Optional[Mapping[str, Any]],
    known_keys: Iterable[str],
    context: str = "",
    message_prefix: Optional[str] = None,
    suffix: str = "",
) -> None:
    """Validates that all keys in a mapping are within a set of known valid keys.

    Uses a functional filter to gather all unknown keys and raises a ConfigError
    reporting all unknown keys if any are found.

    Args:
        data: The dictionary or mapping to validate.
        known_keys: Iterable of allowed/known key names.
        context: Context descriptor (e.g. "[settings]", "requirements") used to build
            the error message prefix if message_prefix is not explicitly provided.
        message_prefix: Explicit prefix for the error message (e.g. "Unknown workspace option").
        suffix: Suffix appended to the error message (e.g. " for package 'foo'").

    Raises:
        ConfigError: If any keys in data are not in known_keys.
    """
    if not data or not isinstance(data, (dict, Mapping)):
        return

    known_tuple: Tuple[str, ...] = tuple(known_keys)
    known_set = frozenset(known_tuple)
    unknown_keys: Tuple[Any, ...] = tuple(filter(lambda k: k not in known_set, data.keys()))
    if not unknown_keys:
        return

    keys_str = ", ".join(map(lambda k: f"'{k}'", unknown_keys))
    prefix = branch(
        message_prefix is not None,
        lambda: cast(str, message_prefix),
        bool(context),
        lambda: f"Unknown option under {context}",
        lambda: "Unknown option",
    )
    hints: Tuple[str, ...] = tuple(
        filter(
            None,
            map(
                lambda k: when_not_none(
                    suggest_closest_key(k, known_tuple),
                    lambda match: choose(
                        len(unknown_keys) == 1,
                        f"Did you mean '{match}'?",
                        f"'{k}' -> '{match}'",
                    ),
                ),
                unknown_keys,
            ),
        )
    )
    hint_str = branch(
        not hints,
        lambda: "",
        len(unknown_keys) == 1,
        lambda: f". {hints[0]}",
        lambda: f". Did you mean: {', '.join(hints)}?",
    )
    raise ConfigError(f"{prefix}: {keys_str}{suffix}{hint_str}")


def parse_string_or_list_field(
    raw_val: Any,
    field_name: str,
    *,
    context: str = "",
    suffix: str = "",
) -> Tuple[str, ...]:
    """Parses an optional scalar string or list/tuple of strings into `Tuple[str, ...]`, rejecting empty strings."""
    ctx_phrase = branch(bool(context), lambda: f" under {context.strip()}", lambda: "")
    if raw_val is None:
        return ()
    if isinstance(raw_val, str):
        stripped = raw_val.strip()
        if not stripped:
            raise ConfigError(f"'{field_name}'{ctx_phrase} cannot be an empty string{suffix}.")
        return (stripped,)
    if isinstance(raw_val, (list, tuple)):
        if not all(isinstance(item, str) for item in raw_val):
            raise ConfigError(f"Items in '{field_name}' must be strings{suffix}.")
        stripped_items: Tuple[str, ...] = tuple(map(str.strip, raw_val))
        if not all(bool(item) for item in stripped_items):
            raise ConfigError(f"Items in '{field_name}'{ctx_phrase} cannot be empty strings{suffix}.")
        return stripped_items
    raise ConfigError(f"'{field_name}'{ctx_phrase} must be a string or list of strings{suffix}.")


def load_known_table_fields(
    data: Mapping[str, Any],
    field_parsers: Mapping[str, Callable[[Any], Any]],
    *,
    known_keys: Optional[Iterable[str]] = None,
    context: str = "",
    message_prefix: Optional[str] = None,
    suffix: str = "",
) -> Dict[str, Any]:
    """Validates `known_keys` and evaluates all `field_parsers` in a single multi-error pass.

    Aggregates any unknown-key `ConfigError` alongside every independent field parser `ConfigError`,
    raising one joined `ConfigError` on failure or returning `{field_name: parsed_value}` on success.
    """
    effective_known: Iterable[str] = when_none(known_keys, lambda: field_parsers.keys())
    _, unknown_err = capture_config_error(
        lambda: validate_known_keys(
            data,
            effective_known,
            context=context,
            message_prefix=message_prefix,
            suffix=suffix,
        )
    )

    def _run_field(field_name: str, parser: Callable[[Any], Any]) -> Tuple[Optional[Tuple[str, Any]], Optional[str]]:
        val, err = capture_config_error(lambda: parser(data.get(field_name)))
        return branch(err is not None, lambda: (None, err), lambda: ((field_name, val), None))

    parsed_pairs, field_errs = partition_config_outcomes(starmap(_run_field, field_parsers.items()))
    all_errs: Tuple[str, ...] = tuple(filter(None, (unknown_err, *field_errs)))
    if all_errs:
        raise ConfigError("\n".join(all_errs))
    return dict(parsed_pairs)


def parse_command_tokens(
    raw_cmd: Any,
    field_name: str = "command",
    context: str = "",
) -> List[str]:
    """Parses a raw command configuration value (string or sequence of strings) into a List[str].

    Args:
        raw_cmd: Raw command value (None, str, list, or tuple).
        field_name: Name of the configuration field (e.g. "render_command", "decrypt_command").
        context: Optional context suffix (e.g. "for render engine 'jinja'", "under [secrets]").

    Returns:
        Tokenized list of non-empty strings (or [] if raw_cmd is None or blank).

    Raises:
        ConfigError: If raw_cmd has invalid shell syntax, non-string/empty list tokens, or an invalid type.
    """
    ctx = branch(bool(context), lambda: f" {context.strip()}", lambda: "")
    if raw_cmd is None:
        return []
    if isinstance(raw_cmd, str):
        stripped = raw_cmd.strip()
        if not stripped:
            return []
        try:
            return shlex.split(stripped, posix=True)
        except ValueError as exc:
            raise ConfigError(f"Invalid {field_name} syntax{ctx}: {exc}") from exc
    if isinstance(raw_cmd, (list, tuple)):
        if not all(isinstance(token, str) and bool(token.strip()) for token in raw_cmd):
            raise ConfigError(f"{field_name} list{ctx} must contain only non-empty strings.")
        return list(raw_cmd)
    raise ConfigError(
        f"{field_name}{ctx} must be a string or list of strings, got {type(raw_cmd).__name__}."
    )


def parse_config_path(
    raw_val: Any,
    field_name: str = "path",
    default: Optional[Path] = None,
    expand: bool = False,
    allow_dot: bool = False,
    context: str = "",
) -> Path:
    """Coerces a raw configuration value (str or Path) into a Path, using default when None.

    Empty strings are always rejected (even when ``allow_dot=True``). Literal ``"."``
    and ``Path(".")`` are rejected unless ``allow_dot=True``.

    Args:
        raw_val: Raw path value (None, str, or Path).
        field_name: Name of the configuration field for error reporting.
        default: Optional fallback Path when raw_val is None.
        expand: If True, expands '~' and environment variables via expand_path().
        allow_dot: If False (default), rejects ``"."`` / ``Path(".")`` and values
            expanding to ``Path(".")``.
        context: Optional context suffix (e.g. "for package 'zsh'", "under [workspace]").

    Returns:
        Coerced (and optionally expanded) Path object.

    Raises:
        ConfigError: If raw_val is None without a default, not a str/Path, empty,
            or ``"."`` when ``allow_dot=False``.
    """
    ctx = branch(bool(context), lambda: f" {context.strip()}", lambda: "")
    if raw_val is None:
        if default is None:
            raise ConfigError(f"{field_name}{ctx} must be a Path or str, got NoneType.")
        return branch(expand, lambda: expand_path(default), lambda: default)
    if not isinstance(raw_val, (str, Path)):
        raise ConfigError(f"{field_name}{ctx} must be a Path or str, got {type(raw_val).__name__}.")
    if isinstance(raw_val, str):
        stripped = raw_val.strip()
        if not stripped:
            raise ConfigError(f"{field_name}{ctx} cannot be empty.")
        path = Path(stripped)
    else:
        path = raw_val
    if not allow_dot and path == Path("."):
        raise ConfigError(f"{field_name}{ctx} cannot be '.' or empty.")
    resolved = branch(expand, lambda: expand_path(path), lambda: path)
    if not allow_dot and resolved == Path("."):
        raise ConfigError(f"{field_name}{ctx} cannot resolve to '.' or empty.")
    return resolved


def resolve_path_within_base_dir(
    path: Path,
    base_dir: Path,
    field_name: str = "path",
    context: str = "",
) -> Path:
    """Resolves path against base_dir and asserts that it resides strictly inside base_dir.

    Args:
        path: Relative or absolute Path to resolve and validate.
        base_dir: Base directory that must contain the resolved path.
        field_name: Name of the configuration field for error reporting.
        context: Optional context suffix (e.g. "for render engine 'jinja'").

    Returns:
        The resolved absolute Path strictly inside base_dir.

    Raises:
        ConfigError: If path is partially anchored, resolves outside base_dir, or equals base_dir itself.
    """
    ctx = branch(bool(context), lambda: f" {context.strip()}", lambda: "")
    if check_is_partially_anchored_path(path):
        raise ConfigError(
            f"{field_name} must be an absolute Path or relative path{ctx}, got '{path.as_posix()}'."
        )
    resolved_base = base_dir.resolve()
    resolved_path = branch(check_is_absolute_path(path), lambda: path, lambda: base_dir / path).resolve()
    if not is_relative_to(resolved_path, resolved_base):
        raise ConfigError(
            f"{field_name}{ctx} '{path.as_posix()}' cannot resolve outside base directory '{base_dir.as_posix()}'."
        )
    if resolved_path == resolved_base:
        raise ConfigError(
            f"{field_name}{ctx} '{path.as_posix()}' cannot be the base directory itself."
        )
    return resolved_path


def parse_optional_config_path(
    raw_val: Any,
    field_name: str = "path",
    expand: bool = False,
    empty_as_none: bool = False,
    allow_dot: bool = False,
    base_dir: Optional[Path] = None,
    must_be_inside_base: bool = False,
    context: str = "",
) -> Optional[Path]:
    """Coerces an optional configuration value (str or Path) into a Path or None.

    Args:
        raw_val: Raw optional path value (None, str, or Path).
        field_name: Name of the configuration field for error reporting.
        expand: If True, expands '~' and environment variables via expand_path().
        empty_as_none: If True, treats empty/whitespace-only strings ``""`` as None
            (for optional TOML clear/unset semantics where TOML has no ``null``).
            Does NOT treat literal ``"."`` or ``Path(".")`` as None.
        allow_dot: If False (default), rejects ``"."`` / ``Path(".")`` (a concrete
            path is required).
        base_dir: Optional base directory to resolve relative paths against.
        must_be_inside_base: If True (requires base_dir), enforces that the resolved path
            resides strictly inside base_dir and is not base_dir itself.
        context: Optional context suffix (e.g. "under [secrets]", "for render engine 'jinja'").

    Returns:
        Coerced Path (or resolved Path against base_dir), or None.

    Raises:
        ConfigError: If raw_val is not None/str/Path, empty (when ``empty_as_none=False``),
            ``"."`` (when ``allow_dot=False``), or fails base_dir containment checks.
    """
    def _coerce(val: Any) -> Optional[Path]:
        if isinstance(val, str) and not val.strip() and empty_as_none:
            return None
        path = parse_config_path(
            val,
            field_name=field_name,
            expand=expand,
            allow_dot=allow_dot,
            context=context,
        )
        if base_dir is None:
            return path
        resolved_base: Path = base_dir
        if must_be_inside_base:
            return resolve_path_within_base_dir(path, resolved_base, field_name=field_name, context=context)
        if check_is_partially_anchored_path(path):
            ctx = branch(bool(context), lambda: f" {context.strip()}", lambda: "")
            raise ConfigError(
                f"{field_name} must be an absolute Path or relative path{ctx}, got '{path.as_posix()}'."
            )
        return branch(check_is_absolute_path(path), lambda: path, lambda: (resolved_base / path).resolve())

    return when_not_none(raw_val, _coerce)


def capture_config_error(fn: Callable[[], _T]) -> Tuple[Optional[_T], Optional[str]]:
    """Invokes `fn()`, returning `(result, None)` on success or `(None, str(exc))` on `ConfigError`."""
    try:
        return fn(), None
    except ConfigError as exc:
        return None, str(exc)


def partition_config_outcomes(
    outcomes: Iterable[Tuple[Optional[_T], Optional[str]]],
) -> Tuple[Tuple[_T, ...], Tuple[str, ...]]:
    """Splits `(value, err)` outcomes into `(valid_values, error_messages)` tuples in a single pass."""
    materialized: Tuple[Tuple[Optional[_T], Optional[str]], ...] = tuple(outcomes)
    values: Tuple[_T, ...] = tuple(val for val, _err in materialized if val is not None)
    errors: Tuple[str, ...] = tuple(err for _val, err in materialized if err is not None)
    return values, errors


def check_bool_fields(
    obj: Any,
    field_names: Iterable[str],
    context: str = "",
    prefix: str = "",
) -> Tuple[str, ...]:
    """Validates that every named attribute on `obj` is a strict `bool` instance, returning all error messages."""
    ctx = branch(bool(context), lambda: f" {context.strip()}", lambda: "")
    return tuple(
        f"{prefix}{name} must be a boolean{ctx}, got {type(getattr(obj, name)).__name__}."
        for name in field_names
        if not isinstance(getattr(obj, name), bool)
    )


def check_field_types(
    obj: Any,
    field_specs: Iterable[Tuple[str, Type[Any]]],
    context: str = "",
    allow_none: bool = False,
    prefix: str = "",
) -> Tuple[str, ...]:
    """Validates `(field_name, expected_type)` attributes on `obj` (rejecting `bool` for `int`/`float`),
    returning all independent error messages.
    """
    ctx = branch(bool(context), lambda: f" {context.strip()}", lambda: "")

    def _check_one(name: str, expected: Type[Any]) -> Optional[str]:
        val = getattr(obj, name)
        if allow_none and val is None:
            return None
        is_bool_leak = expected in (int, float) and isinstance(val, bool)
        if not isinstance(val, expected) or is_bool_leak:
            shape = choose(
                allow_none,
                f"{expected.__name__} or None",
                f"{expected.__name__} instance",
            )
            return f"{prefix}{name} must be a {shape}{ctx}, got {type(val).__name__}."
        return None

    return tuple(filter(None, starmap(_check_one, field_specs)))


def parse_config_toml(
    content: str,
    source_path: Optional[Path] = None,
    *,
    is_rendered_template: bool = False,
) -> dict:
    """Parses TOML configuration text, raising ConfigError with actionable diagnostics on syntax errors."""
    try:
        return parse_toml(content)
    except ValueError as e:
        raise ConfigError(
            format_toml_parse_error(e, source_path=source_path, is_rendered_template=is_rendered_template)
        ) from e


_DISABLED_TIMEOUT_STRINGS: FrozenSet[str] = frozenset({"false", "none", "disable"})


def check_is_valid_hook_timeout(val: Any) -> bool:
    """Returns True iff `val` is `None` or a strictly canonical positive finite `float`."""
    return val is None or (isinstance(val, float) and math.isfinite(val) and val > 0)


def parse_hook_timeout(
    raw_val: Any,
    label: str,
    context: str = "",
    *,
    allow_none: bool = False,
) -> Optional[float]:
    """Parses a hook timeout into a positive finite float, or None when disabled.

    Accepted disable values: `False`, `-1`, or case-insensitive `'false'`, `'none'`, `'disable'`
    (and `'-1'`, `'-1.0'`), plus `None` when `allow_none=True`.
    All other booleans (`True`), zero, negative numbers (`!= -1`), non-finite floats,
    and unknown strings raise ConfigError.
    """
    if allow_none and raw_val is None:
        return None
    ctx_suffix = branch(bool(context), lambda: f" {context.strip()}", lambda: "")
    invalid_msg = (
        f"{label} must be a positive number, false, -1, or one of 'false'/'none'/'disable'"
        f"{ctx_suffix}, got {raw_val!r}."
    )
    if raw_val is False:
        return None
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float, str)):
        raise ConfigError(invalid_msg)
    if isinstance(raw_val, str):
        stripped = raw_val.strip().lower()
        if stripped in _DISABLED_TIMEOUT_STRINGS or stripped in ("-1", "-1.0"):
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


def check_duplicate_keys(
    items: Iterable[_T],
    key_fn: Callable[[_T], _K],
    format_err: Callable[[_K], str],
) -> Tuple[str, ...]:
    """Returns formatted error messages for any duplicate keys produced by `key_fn` across `items`."""
    counts = Counter(map(key_fn, items))
    return tuple(
        starmap(
            lambda key, _count: format_err(key),
            star_filter(lambda _key, count: count > 1, counts.items()),
        )
    )




