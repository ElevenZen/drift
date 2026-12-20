"""Environment variable utilities, secret vault loading, and 6-tier pure in-memory resolution.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    Parsing & 6-Tier In-Memory Resolution:
         parse_env_dict / read_plain_secrets_file / parse_env_file -> EnvConfig
           -> resolve_env_configs(current_layer, lower_layer, package_facts)
                - Seeds in-memory base from os.environ + system/package facts
                - Per tier (secrets -> fallback -> default -> override):
                    * update_env_dict(scratch_base, ...) [Layer 1] (forbids os.environ)
                    * resolve_env_references(raw_env, base_env, error_cls) [Layer 1]
                        -> topological_sort_env(raw_env, error_cls)
                             -> extract_var_refs() + topological_sort()
                        -> python_envsubst(template_content, error_cls, env)
                - Returns EnvResolve.create(current, effective, all_facts)
                    -> lazy cached EnvResolve.impact -> build_env_impact() -> EnvImpact
                       (full_env() / restricted_env() / secret_keys -- zero os.environ mutation)
           -> interpolate_config_dict(data, env, exclude_keys, error_cls)
                -> recursive python_envsubst() over dicts, lists, tuples, and strings

Layers (ordered bottom-up by dependency):
    Layer 1: Platform-Aware Env Primitives, Parsing, Reference DAG & Substitution
        - Constants:
            * ENV_SUBTABLE_NAMES, ENV_VAR_PATTERN
        - Platform-Aware Env Primitives (Unix: exact casing; Windows: case-insensitive matching
          via `key.upper()` while preserving winning key casing on merge; explicitly forbids
          mutating process-global `os.environ`):
            * canonical_env_key(key, *, case_insensitive=None) -> str
            * merge_env_dicts(*mappings, case_insensitive=None) -> Dict[str, str]
            * normalize_env_dict(env_map, *, case_insensitive=None) -> Dict[str, str]
            * prepare_env_lookup(env_map, *, case_insensitive=None) -> Mapping[str, Any]
            * get_env_value(env_map, key, default=None, *, case_insensitive=None) -> Optional[str]
            * get_env_path_value(env_map, *, case_insensitive=None) -> str
            * update_env_dict(target, source, overwrite, env_keep, *, case_insensitive=None) -> target
            * merge_kvpairs(mappings) -> Dict[str, str]
        - Parsing & Plaintext Secret Readers:
            * _extract_env_subtable(table_name, table_data, context_desc) -> (Dict[str, str], Tuple[str, ...])
            * parse_env_text(content, strict, source_desc) -> Dict[str, str]
            * read_plain_secrets_file(file_path, required) -> Dict[str, str]
            * parse_env_file(file_path) -> Dict[str, str]
        - Reference Extraction, Kahn's DAG Sort & Substitution:
            * extract_var_refs(value) -> FrozenSet[str]
            * topological_sort(graph, error_cls, cycle_msg_prefix) -> List[T]
            * topological_sort_env(raw_env, error_cls, *, case_insensitive=None) -> List[str]
            * python_envsubst(template_content, error_cls, env, *, case_insensitive=None) -> str
            * resolve_env_references(raw_env, base_env, error_cls, *, case_insensitive=None) -> Dict[str, str]

    Layer 2: Environment Data Models & Builders
        - EnvConfig(override, secrets, default, fallback) -- to_env_dict()
        - EnvImpact(overrides, defaults, secret_keys) -- declared_keys, full_env(), restricted_env()
        - build_env_impact(effective, all_facts, *, case_insensitive=None) -> EnvImpact
        - EnvResolve(current, effective, all_facts) -- create(), cached impact,
          build_impact(), secret_keys
        - parse_env_dict(env_data, context_desc) -> EnvConfig

    Layer 3: Resolution & Config Interpolation Pipelines
        - resolve_env_configs(current_layer, lower_layer, package_facts, interpolate_current) -> EnvResolve
        - interpolate_config_dict(data, env, exclude_keys, error_cls) -> Any
===============================================================================
"""

import os
import re
import sys
import logging
from dataclasses import dataclass, field
from functools import cached_property
from itertools import chain, starmap
from pathlib import Path
from types import MappingProxyType
from typing import (
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    MutableMapping,
    Optional,
    Set,
    FrozenSet,
    Tuple,
    Union,
    Iterable,
    Any,
    Type,
    TypeVar,
    overload,
)

from ..core.exceptions import ConfigError, DriftError
from ..core.mixins import AlwaysTruthy
from .func_utils import branch, choose, star_filter, when_none
from .host_facts import get_cached_system_facts

logger = logging.getLogger(__name__)


def _should_ignore_env_case(case_insensitive: Optional[bool] = None) -> bool:
    """Returns True when env key operations should ignore case (default: Windows)."""
    return choose(case_insensitive is None, sys.platform == "win32", bool(case_insensitive))


def canonical_env_key(
    key: str,
    *,
    case_insensitive: Optional[bool] = None,
) -> str:
    """Returns the platform-canonical lookup/comparison key for an environment variable.

    - On Unix (`case_insensitive=False`): preserves exact key casing (`key`).
    - On Windows (`case_insensitive=True`): folds uniformly to `key.upper()` for all keys
      (used for case-insensitive matching, deduplication, and masking without renaming stored keys).
    """
    return choose(_should_ignore_env_case(case_insensitive), key.upper(), key)


def merge_env_dicts(
    *mappings: Optional[Mapping[str, Any]],
    case_insensitive: Optional[bool] = None,
) -> Dict[str, str]:
    """Merges environment mappings from lowest to highest precedence with platform-aware deduplication.

    - On Unix (`case_insensitive=False`): exact key matching.
    - On Windows (`case_insensitive=True`): case-insensitive deduplication preserving the winning
      (highest-precedence) key's original casing so no case-colliding duplicates are ever produced.
    """
    from .path_utils import as_posix

    ignore_case = _should_ignore_env_case(case_insensitive)
    all_items: Iterator[Tuple[Any, Any]] = chain.from_iterable(
        map(lambda m: m.items(), filter(None, mappings))
    )
    if not ignore_case:
        return dict(starmap(lambda k, v: (str(k), as_posix(v)), all_items))
    by_canon: Dict[str, Tuple[str, str]] = dict(
        starmap(lambda k, v: (str(k).upper(), (str(k), as_posix(v))), all_items)
    )
    return dict(by_canon.values())


def normalize_env_dict(
    env_map: Mapping[str, Any],
    *,
    case_insensitive: Optional[bool] = None,
) -> Dict[str, str]:
    """Returns a plain `Dict[str, str]` deduplicated for the active platform while preserving key casing."""
    return merge_env_dicts(env_map, case_insensitive=case_insensitive)


def prepare_env_lookup(
    env_map: Mapping[str, Any],
    *,
    case_insensitive: Optional[bool] = None,
) -> Mapping[str, Any]:
    """Returns a read-only mapping keyed by `canonical_env_key` (zero-copy on Unix; upper-keyed dict on Windows)."""
    if not _should_ignore_env_case(case_insensitive):
        return env_map
    return dict(starmap(lambda k, v: (str(k).upper(), v), env_map.items()))


@overload
def get_env_value(
    env_map: Mapping[str, str],
    key: str,
    default: str,
    *,
    case_insensitive: Optional[bool] = None,
) -> str: ...


@overload
def get_env_value(
    env_map: Mapping[str, str],
    key: str,
    default: None = None,
    *,
    case_insensitive: Optional[bool] = None,
) -> Optional[str]: ...


def get_env_value(
    env_map: Mapping[str, str],
    key: str,
    default: Optional[str] = None,
    *,
    case_insensitive: Optional[bool] = None,
) -> Optional[str]:
    """Retrieves an environment variable value from `env_map` using platform-aware key matching.

    - On Unix (`case_insensitive=False`): exact key lookup (`env_map.get(key, default)`).
    - On Windows (`case_insensitive=True`): canonicalizes both `env_map` keys and `key` via
      `canonical_env_key` so casing differences (`Path`/`PATH`, `app_theme`/`APP_THEME`,
      `DRIFT_OS`/`drift_os`) resolve uniformly without exact-then-fallback branching.
    """
    ignore_case = _should_ignore_env_case(case_insensitive)
    lookup_env = prepare_env_lookup(env_map, case_insensitive=ignore_case)
    return lookup_env.get(canonical_env_key(key, case_insensitive=ignore_case), default)


def get_env_path_value(
    env_map: Mapping[str, str],
    *,
    case_insensitive: Optional[bool] = None,
) -> str:
    """Returns the `PATH` value from `env_map` (case-insensitively on Windows or when `case_insensitive=True`), defaulting to `""`."""
    return get_env_value(env_map, "PATH", "", case_insensitive=case_insensitive)


@dataclass(frozen=True)
class EnvConfig(AlwaysTruthy):
    """Structured container holding 4 raw/resolved environment tables."""
    override: Dict[str, str] = field(default_factory=dict)
    secrets: Dict[str, str] = field(default_factory=dict)
    default: Dict[str, str] = field(default_factory=dict)
    fallback: Dict[str, str] = field(default_factory=dict)

    def to_env_dict(self) -> Dict[str, Any]:
        """Serializes environment tables for TOML dump using pure functional mapping."""
        tables = {
            "override": self.override,
            "secrets": self.secrets,
            "default": self.default,
            "fallback": self.fallback,
        }
        return {k: dict(v) for k, v in tables.items() if v}


@dataclass(frozen=True)
class EnvImpact(AlwaysTruthy):
    """Encapsulates the compiled two-phase environment overlay (`defaults` < `base_env` < `overrides`) and secret mask keys."""
    overrides: Dict[str, str] = field(default_factory=dict)
    defaults: Dict[str, str] = field(default_factory=dict)
    secret_keys: FrozenSet[str] = field(default_factory=frozenset)

    @property
    def declared_keys(self) -> Set[str]:
        """Returns the closed set of variable names declared across defaults and overrides."""
        return set(self.defaults.keys()) | set(self.overrides.keys())

    def full_env(
        self,
        base_env: Mapping[str, str] = os.environ,
        *,
        case_insensitive: Optional[bool] = None,
    ) -> Dict[str, str]:
        """Computes the full environment dictionary overlaying defaults and forced overrides.

        Precedence: Tier 1/2 overrides > Tier 3 base_env > Tier 4/5/6 defaults.
        On Windows (`case_insensitive=True`), case-colliding keys deduplicate cleanly while
        preserving the highest-precedence layer's key casing.
        """
        return merge_env_dicts(
            self.defaults,
            base_env,
            self.overrides,
            case_insensitive=case_insensitive,
        )

    def restricted_env(
        self,
        base_env: Mapping[str, str] = os.environ,
        *,
        case_insensitive: Optional[bool] = None,
    ) -> Dict[str, str]:
        """Derives the projected runtime dictionary strictly bounded to declared keys.

        Guarantees zero ambient session noise leakage (no SHLVL, SSH_AUTH_SOCK, etc.),
        while faithfully projecting ambient CLI values that override defaults and keeping
        declared key names stable across host casing variations on Windows.
        """
        ignore_case = _should_ignore_env_case(case_insensitive)
        canon: Callable[[str], str] = lambda k: canonical_env_key(k, case_insensitive=ignore_case)
        full = self.full_env(base_env, case_insensitive=ignore_case)
        lookup = prepare_env_lookup(full, case_insensitive=ignore_case)
        ordered_declared: Dict[str, str] = merge_env_dicts(
            self.defaults,
            self.overrides,
            case_insensitive=ignore_case,
        )
        return dict(map(lambda k: (k, lookup[canon(k)]), ordered_declared.keys()))


def build_env_impact(
    effective: EnvConfig,
    all_facts: Optional[Mapping[str, str]] = None,
    *,
    case_insensitive: Optional[bool] = None,
) -> EnvImpact:
    """Constructs an EnvImpact from effective tables and authoritative facts following 6-Tier Precedence."""
    ignore_case = _should_ignore_env_case(case_insensitive)
    canon: Callable[[str], str] = lambda k: canonical_env_key(k, case_insensitive=ignore_case)
    defaults: Dict[str, str] = merge_env_dicts(
        effective.fallback,
        effective.default,
        effective.secrets,
        case_insensitive=ignore_case,
    )
    overrides: Dict[str, str] = merge_env_dicts(
        all_facts,
        effective.override,
        case_insensitive=ignore_case,
    )
    override_canon: FrozenSet[str] = frozenset(map(canon, overrides.keys()))
    disjoint_defaults: Dict[str, str] = dict(
        star_filter(lambda k, _v: canon(k) not in override_canon, defaults.items())
    )
    return EnvImpact(
        overrides=overrides,
        defaults=disjoint_defaults,
        secret_keys=frozenset(effective.secrets.keys()),
    )


@dataclass(frozen=True)
class EnvResolve(AlwaysTruthy):
    """Holds layer-local environment definitions, cumulative effective tables, and derived two-phase impact."""
    raw: EnvConfig = field(default_factory=EnvConfig)
    raw_lower: Optional[EnvConfig] = None
    current: EnvConfig = field(default_factory=EnvConfig)
    effective: EnvConfig = field(default_factory=EnvConfig)
    all_facts: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}),
        repr=False,
    )

    @classmethod
    def create(
        cls,
        raw: Optional[EnvConfig] = None,
        raw_lower: Optional[EnvConfig] = None,
        current: Optional[EnvConfig] = None,
        effective: Optional[EnvConfig] = None,
        all_facts: Optional[Mapping[str, str]] = None,
    ) -> "EnvResolve":
        """Builds a resolved EnvResolve instance wrapping facts in an immutable MappingProxyType."""
        return cls(
            raw=when_none(raw, lambda: current or EnvConfig()),
            raw_lower=raw_lower,
            current=current or EnvConfig(),
            effective=effective or EnvConfig(),
            all_facts=MappingProxyType(dict(all_facts or {})),
        )

    @cached_property
    def impact(self) -> EnvImpact:
        """Lazily compiles and caches the 6-tier EnvImpact from effective tables and authoritative facts."""
        return build_env_impact(self.effective, all_facts=self.all_facts)

    def build_impact(
        self,
        all_facts: Optional[Mapping[str, str]] = None,
    ) -> EnvImpact:
        """Constructs an EnvImpact from the effective tables and authoritative facts following 6-Tier Precedence."""
        return build_env_impact(self.effective, all_facts=all_facts)

    @property
    def secret_keys(self) -> Set[str]:
        """Returns the set of all effective secret variable names."""
        return set(self.impact.secret_keys)


ENV_SUBTABLE_NAMES: Tuple[str, ...] = ("override", "secrets", "default", "fallback")


def _extract_env_subtable(
    table_name: str,
    table_data: Any,
    context_desc: str,
) -> Tuple[Dict[str, str], Tuple[str, ...]]:
    """Validates and extracts stringified key-value pairs from an env sub-table, aggregating all errors."""
    if not isinstance(table_data, dict):
        return {}, (f"[env.{table_name}] must be a table of key-value pairs in {context_desc}.",)
    from .path_utils import as_posix

    bad_entries: Tuple[str, ...] = tuple(
        starmap(
            lambda k, v: (
                f"[env.{table_name}] entry '{k}' must be a scalar value in {context_desc}, "
                f"got {type(v).__name__}."
            ),
            star_filter(lambda _k, v: isinstance(v, (dict, list, tuple, set)), table_data.items()),
        )
    )
    if bad_entries:
        return {}, bad_entries
    return dict(starmap(lambda k, v: (str(k), as_posix(v)), table_data.items())), ()


def merge_kvpairs(mappings: Iterable[Mapping[str, str]]) -> Dict[str, str]:
    """Pure functional helper to merge multiple key-value mappings into a single dictionary."""
    return {k: v for m in mappings for k, v in m.items()}


def parse_env_dict(
    env_data: Any,
    context_desc: str = "workspace configuration",
) -> EnvConfig:
    """Parses environment configuration tables into an EnvConfig instance.

    Supports canonical sub-tables [env.override], [env.secrets], [env.default], and [env.fallback].
    Aggregates all unknown keys, non-table sub-sections, and non-scalar values into a single ConfigError.
    """
    if not env_data:
        return EnvConfig()
    if not isinstance(env_data, dict):
        raise ConfigError(f"[env] section must be a table in {context_desc}.")

    from .config_utils import suggest_closest_key

    valid_keys = frozenset(ENV_SUBTABLE_NAMES)

    def _format_invalid_env_key(key: Any) -> str:
        suggestion = suggest_closest_key(key, ENV_SUBTABLE_NAMES)
        hint = branch(
            suggestion is not None,
            lambda: f" Did you mean '[env.{suggestion}]'?",
            lambda: "",
        )
        return (
            f"Unsupported key '{key}' in [env] in {context_desc}. "
            f"Expected [env.override], [env.secrets], [env.default], or [env.fallback].{hint}"
        )

    invalid_key_errors: Tuple[str, ...] = tuple(
        map(_format_invalid_env_key, filter(lambda k: k not in valid_keys, env_data))
    )

    present_names: Tuple[str, ...] = tuple(filter(env_data.__contains__, ENV_SUBTABLE_NAMES))
    subtable_outcomes: Tuple[Tuple[str, Tuple[Dict[str, str], Tuple[str, ...]]], ...] = tuple(
        map(lambda name: (name, _extract_env_subtable(name, env_data[name], context_desc)), present_names)
    )
    subtable_errors: Tuple[str, ...] = tuple(
        chain.from_iterable(starmap(lambda _name, outcome: outcome[1], subtable_outcomes))
    )
    all_errors = (*invalid_key_errors, *subtable_errors)
    if all_errors:
        raise ConfigError("\n".join(all_errors))

    extracted: Dict[str, Dict[str, str]] = dict(
        starmap(lambda name, outcome: (name, outcome[0]), subtable_outcomes)
    )

    return EnvConfig(
        override=extracted.get("override", {}),
        secrets=extracted.get("secrets", {}),
        default=extracted.get("default", {}),
        fallback=extracted.get("fallback", {}),
    )


def resolve_env_configs(
    current_layer: EnvConfig,
    lower_layer: Optional[EnvConfig] = None,
    package_facts: Optional[Mapping[str, str]] = None,
    *,
    interpolate_current: bool = True,
) -> EnvResolve:
    """Evaluates the 6-Tier Precedence Model and Kahn's DAG topological sorting.

    6-Tier Precedence Hierarchy (Package > Workspace within each tier):
    - Tier 1: Override (Package [env.override] > Workspace [env.override])
    - Tier 2: Facts (Package Facts > System facts)
    - Tier 3: CLI & Ambient Process Context (os.environ / CLI arguments)
    - Tier 4: Secrets (Package [env.secrets] > Workspace [env.secrets] > secrets_file)
    - Tier 5: Default (Package [env.default] > Workspace [env.default])
    - Tier 6: Fallback (Package [env.fallback] > Workspace [env.fallback])

    When `interpolate_current=False`, `current_layer` entries are treated as already-interpolated
    literals (skipping `resolve_env_references()` so escaped `\\$VAR` values persisted in compiled
    `render/` / `install/` configs are never double-evaluated), while still merging with `lower_layer`
    and `package_facts` using the exact 6-tier precedence.

    Returns:
        EnvResolve containing current layer tables, cumulative effective tables, and two-phase EnvImpact.
    """
    lower = lower_layer or EnvConfig()
    system_facts = get_cached_system_facts()
    all_facts: Dict[str, str] = merge_env_dicts(system_facts, package_facts)
    protected_facts = frozenset(all_facts.keys())

    # Seed resolution base from host os.environ, with Tier 2 facts taking precedence over Tier 3 ambient context
    base_env: Dict[str, str] = merge_env_dicts(os.environ, all_facts)

    def _resolve_subtable(subtable: Mapping[str, str], eval_base: Mapping[str, str]) -> Dict[str, str]:
        if not subtable:
            return {}
        if not interpolate_current:
            return normalize_env_dict(subtable)
        return resolve_env_references(subtable, base_env=eval_base, error_cls=ConfigError)

    # 1. Tier 4 (Secrets): Target secrets > Lower secrets
    secrets_base = dict(base_env)
    update_env_dict(secrets_base, lower.secrets, overwrite=True, env_keep=protected_facts)
    resolved_secrets = _resolve_subtable(current_layer.secrets, secrets_base)
    effective_secrets = merge_env_dicts(lower.secrets, resolved_secrets)

    # 2. Tier 6 (Fallback): Target fallback > Lower fallback (can reference secrets)
    fallback_base = dict(secrets_base)
    update_env_dict(fallback_base, effective_secrets, overwrite=True, env_keep=protected_facts)
    update_env_dict(fallback_base, lower.fallback, overwrite=False)
    resolved_fallback = _resolve_subtable(current_layer.fallback, fallback_base)
    effective_fallback = merge_env_dicts(lower.fallback, resolved_fallback)

    # 3. Tier 5 (Default): Target default > Lower default (can reference secrets + fallback)
    default_base = dict(fallback_base)
    update_env_dict(default_base, effective_fallback, overwrite=True, env_keep=protected_facts)
    update_env_dict(default_base, lower.default, overwrite=True, env_keep=protected_facts)
    resolved_default = _resolve_subtable(current_layer.default, default_base)
    effective_default = merge_env_dicts(lower.default, resolved_default)

    # 4. Tier 1 (Override): Target override > Lower override (can reference all)
    override_base = dict(default_base)
    update_env_dict(override_base, effective_default, overwrite=True, env_keep=protected_facts)
    update_env_dict(override_base, lower.override, overwrite=True)
    resolved_override = _resolve_subtable(current_layer.override, override_base)
    effective_override = merge_env_dicts(lower.override, resolved_override)

    current = EnvConfig(
        override=resolved_override,
        secrets=resolved_secrets,
        default=resolved_default,
        fallback=resolved_fallback,
    )
    effective = EnvConfig(
        override=effective_override,
        secrets=effective_secrets,
        default=effective_default,
        fallback=effective_fallback,
    )
    return EnvResolve.create(
        raw=current_layer,
        raw_lower=lower_layer,
        current=current,
        effective=effective,
        all_facts=all_facts,
    )


def parse_env_text(
    content: str,
    strict: bool = False,
    source_desc: str = "env",
) -> Dict[str, str]:
    """Parses standard key-value lines (stripping comments and quotes)."""
    parsed: Dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            if strict:
                raise ConfigError(
                    f"Invalid key-value line {raw_line!r} in {source_desc}: expected 'KEY=VALUE'."
                )
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and ((v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'"))):
            v = v[1:-1]
        if len(k) >= 2 and ((k.startswith('"') and k.endswith('"')) or (k.startswith("'") and k.endswith("'"))):
            k = k[1:-1]
        if strict and not k:
            raise ConfigError(f"Empty key name in line {raw_line!r} in {source_desc}.")
        parsed[k] = v
    return parsed


def read_plain_secrets_file(file_path: Path, required: bool = False) -> Dict[str, str]:
    """Reads and strictly parses a plaintext UTF-8 secrets file into a dictionary."""
    if not file_path.is_file():
        if required:
            raise ConfigError(f"Secrets file not found at '{file_path}'.")
        return {}
    try:
        content = file_path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError) as e:
        raise ConfigError(
            f"Failed to read or decode secrets file '{file_path}' as UTF-8 text: {e}"
        ) from e
    return parse_env_text(content, strict=True, source_desc=f"secrets file '{file_path}'")


def parse_env_file(file_path: Path) -> Dict[str, str]:
    """Parses a key-value env file if present, returning a dictionary."""
    if not file_path.is_file():
        return {}
    try:
        content = file_path.read_text(encoding="utf-8", errors="ignore")
        return parse_env_text(content)
    except Exception as e:
        logger.warning(f"Failed to read env file at '{file_path}': {e}")
        return {}


def update_env_dict(
    target: MutableMapping[str, str],
    source: Optional[Union[Mapping[str, Any], Iterable[Tuple[str, Any]]]],
    overwrite: bool = True,
    env_keep: Optional[Iterable[str]] = None,
    *,
    case_insensitive: Optional[bool] = None,
) -> MutableMapping[str, str]:
    """Updates an in-memory environment mapping with stringified key-value pairs from `source`.

    Explicitly forbids mutating process-global `os.environ` (raises ValueError).
    On Windows (`case_insensitive=True`), keys and `env_keep` are matched case-insensitively via
    `canonical_env_key`, winning key casing from `source` is preserved, and stale case-colliding
    keys in `target` are removed when overwritten so duplicate entries are never produced.

    Args:
        target: The mutable in-memory mapping (must not be `os.environ`) to update in-place.
        source: A mapping or iterable of `(key, value)` pairs to apply.
        overwrite: If True, overwrites existing keys in `target` unless protected by `env_keep`.
                   If False, only sets keys that are currently unset in `target`.
        env_keep: Optional set/iterable of variable names protected from being overwritten
                  when already present in `target`.
        case_insensitive: Optional override for platform case-folding (defaults to `sys.platform == "win32"`).

    Returns:
        The updated `target` mapping.

    Raises:
        ValueError: If `target` is `os.environ`.
    """
    if target is os.environ:
        raise ValueError(
            "update_env_dict() must not mutate process-global os.environ; "
            "pass an explicit dictionary instead."
        )
    if not source:
        return target

    from .path_utils import as_posix

    ignore_case = _should_ignore_env_case(case_insensitive)
    canon: Callable[[str], str] = lambda k: canonical_env_key(k, case_insensitive=ignore_case)

    raw_items: Iterable[Tuple[Any, Any]] = branch(
        isinstance(source, Mapping),
        lambda: source.items(),  # type: ignore[union-attr]
        lambda: source,
    )
    existing_canon_keys: FrozenSet[str] = frozenset(map(canon, target.keys()))
    keep_canon: FrozenSet[str] = branch(
        env_keep is None,
        frozenset,
        lambda: frozenset(map(canon, env_keep)),  # type: ignore[arg-type]
    )
    # Preserve source key casing and normalize Path values to POSIX strings.
    normalized: Tuple[Tuple[str, str], ...] = tuple(
        starmap(lambda k, v: (str(k), as_posix(v)), raw_items)
    )
    eligible: Tuple[Tuple[str, str], ...] = tuple(
        star_filter(
            lambda k, _v: canon(k) not in existing_canon_keys or (overwrite and canon(k) not in keep_canon),
            normalized,
        )
    )
    # Resolve duplicate keys (including case-colliding keys on Windows) in sequence/iterable inputs:
    # - overwrite=True:  last-wins  -> iterate eligible forward
    # - overwrite=False: first-wins -> iterate eligible reversed so earlier entries take precedence
    ordered_eligible: Iterable[Tuple[str, str]] = branch(
        overwrite,
        lambda: eligible,
        lambda: reversed(eligible),
    )
    by_canon: Dict[str, Tuple[str, str]] = dict(
        starmap(lambda k, v: (canon(k), (k, v)), ordered_eligible)
    )
    applicable: Dict[str, str] = dict(by_canon.values())
    if ignore_case and applicable:
        applicable_canon: FrozenSet[str] = frozenset(by_canon.keys())
        stale_keys: Tuple[str, ...] = tuple(
            filter(lambda old_k: old_k not in applicable and canon(old_k) in applicable_canon, tuple(target.keys()))
        )
        tuple(map(target.pop, stale_keys))
    target.update(applicable)
    return target


def python_envsubst(
    template_content: str,
    error_cls: Type[DriftError],
    env: Optional[Mapping[str, str]] = None,
    *,
    case_insensitive: Optional[bool] = None,
) -> str:
    """Pure-Python envsubst equivalent for platforms without GNU gettext or as fallback.

    Supports escaping with backslash (e.g. \\$VAR or \\${VAR}) to output literal $VAR or ${VAR}
    without variable substitution. On Windows (`case_insensitive=True`), matches variables
    uniformly via `prepare_env_lookup` + `canonical_env_key`.

    Args:
        template_content: Raw template string containing $VAR or ${VAR}.
        error_cls: Exception class to raise on missing variable (e.g. RenderError or ConfigError).
        env: Optional dictionary of environment variables (defaults to os.environ).
        case_insensitive: Optional override for platform case-folding (defaults to `sys.platform == "win32"`).

    Returns:
        The rendered template content as a string.

    Raises:
        error_cls: If any unescaped referenced variable is not defined in the environment.
    """
    ignore_case = _should_ignore_env_case(case_insensitive)
    raw_env: Mapping[str, str] = when_none(env, lambda: os.environ)
    lookup_env: Mapping[str, str] = prepare_env_lookup(raw_env, case_insensitive=ignore_case)

    def replace_var(match: re.Match) -> str:
        escaped, braced_var, plain_var = match.group(1), match.group(2), match.group(3)
        var_name = braced_var or plain_var

        if escaped:
            # Escaped: strip leading backslash and preserve literal variable syntax
            if braced_var:
                return f"${{{braced_var}}}"
            return f"${plain_var}"

        lookup_key = canonical_env_key(var_name, case_insensitive=ignore_case)
        if lookup_key not in lookup_env:
            raise error_cls(
                f"Environment variable '${var_name}' referenced in template "
                f"was not found in environment tables, secrets.env, or process environment."
            )
        return str(lookup_env[lookup_key])

    return ENV_VAR_PATTERN.sub(replace_var, template_content)


# =====================================================================
# Variable Reference Extraction
# =====================================================================

ENV_VAR_PATTERN = re.compile(r"(\\)?\$(?:\{([a-zA-Z_][a-zA-Z0-9_]*)\}|([a-zA-Z_][a-zA-Z0-9_]*))")
"""Unified pattern matching $VAR / ${VAR} references with optional backslash escape group.

Capture groups:
    1: Backslash escape prefix (if present, the reference is literal)
    2: Braced variable name (e.g. 'FOO' from '${FOO}')
    3: Plain variable name (e.g. 'FOO' from '$FOO')
"""


def extract_var_refs(value: str) -> FrozenSet[str]:
    """Extracts the immutable set of unescaped variable names referenced in a text string."""
    return frozenset(starmap(
            lambda _escaped, braced, plain: braced or plain,
            star_filter(
                lambda escaped, _braced, _plain: not escaped,
                ENV_VAR_PATTERN.findall(value),
            )))


T = TypeVar("T")


def topological_sort(
    graph: Mapping[T, Set[T]],
    error_cls: Type[Exception] = ValueError,
    cycle_msg_prefix: str = "Cyclic dependency detected",
) -> List[T]:
    """Computes a topologically sorted evaluation order for a directed acyclic graph (DAG) using Kahn's algorithm.

    In this graph representation, graph[node] is the set of prerequisite dependencies that must
    be processed before node.

    Args:
        graph: Mapping from each node to the set of nodes it depends on (prerequisites).
        error_cls: Exception class to raise if a cyclic dependency or immediate self-reference is detected.
        cycle_msg_prefix: Prefix for exception message on cyclic dependency detection.

    Returns:
        List of nodes in valid topological evaluation order (prerequisites appear before dependents).

    Raises:
        error_cls: If one or more cycles are detected.
    """
    raw_keys = set(graph.keys())

    # 1. Check for immediate self-reference
    for node, deps in graph.items():
        if node in deps:
            raise error_cls(f"{cycle_msg_prefix}: '{node}' references itself.")

    # 2. In-degree represents the count of unmet prerequisites within the graph
    in_degree: Dict[T, int] = {
        node: len(deps & raw_keys)
        for node, deps in graph.items()
    }

    # 3. Map each prerequisite to the set of nodes that depend on it
    dependents: Dict[T, Set[T]] = {k: set() for k in raw_keys}
    for node, deps in graph.items():
        for dep in (deps & raw_keys):
            dependents[dep].add(node)

    # 4. Topological sort using Kahn's algorithm with min-heap for deterministic tie-breaking
    import heapq

    queue: List[T] = []
    heap: List[Any] = []
    try:
        heap = [k for k, deg in in_degree.items() if deg == 0]
        heapq.heapify(heap)
        use_heap = True
    except TypeError:
        # Fallback for unorderable node types
        queue = [k for k, deg in in_degree.items() if deg == 0]
        use_heap = False

    eval_order: List[T] = []

    if use_heap:
        while heap:
            curr: T = heapq.heappop(heap)
            eval_order.append(curr)
            try:
                deps_iter = sorted(dependents[curr])  # type: ignore[type-var]
            except TypeError:
                deps_iter = list(dependents[curr])
            for dep in deps_iter:
                in_degree[dep] -= 1
                if in_degree[dep] == 0:
                    heapq.heappush(heap, dep)
    else:
        while queue:
            curr = queue.pop(0)
            eval_order.append(curr)
            for dep in dependents[curr]:
                in_degree[dep] -= 1
                if in_degree[dep] == 0:
                    queue.append(dep)

    if len(eval_order) != len(raw_keys):
        cyclic_keys = sorted([str(k) for k, deg in in_degree.items() if deg > 0])
        raise error_cls(
            f"{cycle_msg_prefix} among: {', '.join(cyclic_keys)}"
        )

    return eval_order


def topological_sort_env(
    raw_env: Mapping[str, str],
    error_cls: Type[DriftError] = ConfigError,
    *,
    case_insensitive: Optional[bool] = None,
) -> List[str]:
    """Computes a topologically sorted evaluation order for environment variables using Kahn's algorithm.

    Identifies variable references within raw_env keys (e.g. $VAR, ${VAR}), ignoring escaped
    variables (e.g. \\$VAR), and returns a list of keys in valid evaluation order. On Windows
    (`case_insensitive=True`), references match keys via `canonical_env_key`.

    Args:
        raw_env: Mapping of environment variable names to string values.
        error_cls: Exception class to raise on cyclic dependencies or immediate self-references.
        case_insensitive: Optional override for platform case-folding (defaults to `sys.platform == "win32"`).

    Returns:
        List of environment variable keys in topological evaluation order.

    Raises:
        error_cls: If an immediate self-reference or cyclic dependency is detected.
    """
    ignore_case = _should_ignore_env_case(case_insensitive)
    canon: Callable[[str], str] = lambda k: canonical_env_key(k, case_insensitive=ignore_case)
    canon_to_raw: Dict[str, str] = dict(map(lambda k: (canon(k), k), raw_env.keys()))

    def _deps_for(raw_key: str, raw_val: str) -> Set[str]:
        ref_canons: FrozenSet[str] = frozenset(map(canon, extract_var_refs(raw_val)))
        return set(
            map(
                lambda rc: choose(rc == canon(raw_key), raw_key, canon_to_raw[rc]),
                filter(canon_to_raw.__contains__, ref_canons),
            )
        )

    # Build dependency graph: each key maps to internal dependencies within raw_env
    graph: Dict[str, Set[str]] = dict(starmap(lambda k, v: (k, _deps_for(k, v)), raw_env.items()))

    return topological_sort(
        graph,
        error_cls=error_cls,
        cycle_msg_prefix="Cyclic dependency detected in environment variables",
    )


def resolve_env_references(
    raw_env: Mapping[str, str],
    base_env: Mapping[str, str],
    error_cls: Type[DriftError] = ConfigError,
    *,
    case_insensitive: Optional[bool] = None,
) -> Dict[str, str]:
    """Resolves inter-variable references in an environment dictionary using topological sorting.

    Variables can reference other variables in raw_env, as well as external base_env.
    Any referenced variable missing from both raw_env and base_env will trigger error_cls.
    Cyclic dependencies will also trigger error_cls.

    Args:
        raw_env: Mapping of raw environment variable definitions to strings.
        base_env: Required base environment mapping.
        error_cls: Exception class to raise on error (defaults to ConfigError).
        case_insensitive: Optional override for platform case-folding (defaults to `sys.platform == "win32"`).

    Returns:
        A dictionary of fully resolved, string-valued environment variables.

    Raises:
        error_cls: If any referenced variable is missing or if a cyclic dependency is detected.
    """
    ignore_case = _should_ignore_env_case(case_insensitive)
    eval_order = topological_sort_env(raw_env, error_cls=error_cls, case_insensitive=ignore_case)

    # Gradual evaluation in topological order
    resolved: Dict[str, str] = normalize_env_dict(base_env, case_insensitive=ignore_case)
    result: Dict[str, str] = {}
    for k in eval_order:
        rendered_val = python_envsubst(
            raw_env[k],
            env=resolved,
            error_cls=error_cls,
            case_insensitive=ignore_case,
        )
        update_env_dict(resolved, {k: rendered_val}, overwrite=True, case_insensitive=ignore_case)
        result[k] = rendered_val

    return result


def interpolate_config_dict(
    data: Any,
    env: Mapping[str, str],
    exclude_keys: Optional[Set[str]] = None,
    error_cls: Type[DriftError] = ConfigError,
) -> Any:
    """Recursively interpolates ${VAR} strings in a parsed TOML dictionary structure.

    Args:
        data: The parsed configuration structure (dict, list, string, etc.).
        env: The resolved environment variable mapping.
        exclude_keys: Optional set of dictionary keys to skip from interpolation (e.g. {'env'}).
        error_cls: Exception class to raise if an unresolvable variable is encountered.

    Returns:
        The structure with all string values interpolated.

    Raises:
        error_cls: If any unescaped referenced variable is missing from the environment.
    """
    excluded = exclude_keys or set()

    if isinstance(data, dict):
        new_dict = {}
        for k, v in data.items():
            if k in excluded:
                new_dict[k] = v
            else:
                new_dict[k] = interpolate_config_dict(v, env=env, exclude_keys=None, error_cls=error_cls)
        return new_dict
    elif isinstance(data, list):
        return [interpolate_config_dict(item, env=env, exclude_keys=None, error_cls=error_cls) for item in data]
    elif isinstance(data, tuple):
        return tuple(interpolate_config_dict(item, env=env, exclude_keys=None, error_cls=error_cls) for item in data)
    elif isinstance(data, str):
        if "$" in data:
            return python_envsubst(data, env=env, error_cls=error_cls)
        return data
    else:
        return data
