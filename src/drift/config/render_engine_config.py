"""Render engine configuration model, override schema, registry collection, and source matching.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    1. Field Parsing & Engine Validation
       ├─ parse_render_command / parse_render_input_file -> _parse_engine_dict_fields:
       │    parses `[render.<name>]` tokens and confines `input_file` inside `base_dir`.
       └─ RenderEngineOverride & RenderEngineConfig: frozen dataclasses with
            `create()` / `from_dict(name, config_dict, base_dir)` factories and
            pure multi-error `validate()` enforced in `__post_init__`.

    2. Registry Construction & Package Overlay
       ├─ RenderEngineRegistry.from_dict(config_dict, base_dir): builds a read-only
       │    MappingProxyType registry of complete `RenderEngineConfig` entries,
       │    self-validated via `RenderEngineRegistry.validate()`.
       └─ parse_render_engine_overrides(config_dict, base_dir) ->
            RenderEngineRegistry.overlay(overrides): patches base engines via
            `RenderEngineConfig.patch()` and promotes standalone overrides via
            `RenderEngineOverride.to_config()`.

    3. Template Resolution & Conflict Detection (RenderEngineRegistry)
       ├─ find_engine_for_file / make_new_template_name: suffix detection and
       │    reverse-sync template naming.
       └─ find_source_{files,paths,file}_for_rendered_names /
            find_conflict_in_source_dir: locates static/templated sources and
            file-vs-directory blocking collisions as `RenderSourceMatch`.

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 1: Raw Field Parsers & Invariant Checkers
        parse_render_command, parse_render_input_file, _parse_engine_dict_fields,
        _check_engine_name, _check_engine_suffix, _check_engine_command,
        _check_engine_input_file, _check_engine_use_env,
        _check_engine_internal_use_env

    Layer 2: Individual Engine Models, Override Parser & Source Match
        RenderEngineOverride
            - create(), validate(), from_dict(name, config_dict, base_dir),
              copy(), to_config()
        parse_render_engine_overrides(config_dict, base_dir)
        RenderEngineConfig
            - create(), validate(), from_dict(name, config_dict, base_dir),
              is_internal, requires_input_file, copy(), patch(override),
              matches_filename(filename), candidate_template_names(target_name),
              strip_suffix(filename)
        RenderSourceMatch
            - path, engine, target_name, status, is_templated

    Layer 3: First-Class Collection Registry
        RenderEngineRegistry
            - validate(), copy(), overlay(overrides), from_dict(config_dict, base_dir)
            - find_engine_for_file(filename), make_new_template_name(old, new)
            - find_source_files_for_rendered_names(directory, target_names)
            - find_source_paths_for_rendered_names(directory, target_names)
            - find_source_file_for_rendered_names(directory, target_names)
            - find_conflict_in_source_dir(src_pkg_dir, rel_target_path)
===============================================================================
"""

import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from itertools import chain, starmap
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar, Dict, FrozenSet, List, Optional, Tuple, Any, Sequence, Union

from ..core.constants import INTERNAL_RENDER_COMMAND, FORBIDDEN_RENDER_ENGINE_SUFFIXES
from ..core.exceptions import ConfigError
from ..core.mixins import AlwaysTruthy
from ..utils.func_utils import (
    branch,
    choose,
    star_filter,
    when_none,
)
from ..utils.config_utils import (
    capture_config_error,
    check_duplicate_keys,
    load_known_table_fields,
    parse_bool_value,
    parse_command_tokens,
    parse_optional_config_path,
    partition_config_outcomes,
)
from ..utils.path_utils import check_is_partially_anchored_path

logger = logging.getLogger(__name__)


def parse_render_command(raw_cmd: Any, engine_name: str = "") -> List[str]:
    """Parses a raw render_command value (string or sequence of strings) into a List[str]."""
    ctx = choose(bool(engine_name), f"for render engine '{engine_name}'", "")
    return parse_command_tokens(raw_cmd, field_name="render_command", context=ctx)


def _parse_engine_dict_fields(
    name: str,
    config_dict: Any,
    base_dir: Path,
    known_keys: Tuple[str, ...],
    *,
    use_env_default: Optional[bool],
) -> Dict[str, Any]:
    """Validates `[render.<name>]` keys and parses `input_file`, `suffix`, `render_command`, and `use_env` in one pass."""
    if not isinstance(config_dict, dict):
        raise ConfigError(f"Render engine '{name}' configuration must be a dictionary.")
    return load_known_table_fields(
        config_dict,
        {
            "input_file": lambda v: parse_render_input_file(v, base_dir=base_dir, engine_name=name),
            "suffix": lambda v: when_none(v, ""),
            "render_command": lambda v: tuple(parse_render_command(v, name)),
            "use_env": lambda v: branch(
                v is None,
                lambda: use_env_default,
                lambda: parse_bool_value(v, strict=True, context=f"render.{name} use_env"),
            ),
        },
        known_keys=known_keys,
        context=f"render.{name}",
    )


def parse_render_input_file(
    raw_input: Any,
    base_dir: Path,
    engine_name: str = "",
) -> Optional[Path]:
    """Parses, resolves, and validates a render engine's input_file against base_dir."""
    ctx = choose(bool(engine_name), f"for render engine '{engine_name}'", "")
    return parse_optional_config_path(
        raw_input,
        field_name="input_file",
        empty_as_none=False,
        allow_dot=False,
        base_dir=base_dir,
        must_be_inside_base=True,
        context=ctx,
    )


def _check_engine_name(name: Any) -> Optional[str]:
    """Returns an error message if render engine name is missing or invalid, else None."""
    if not name or not isinstance(name, str):
        return "Render engine must have a non-empty 'name'."
    return None


def _check_engine_suffix(suffix: Any, allow_empty: bool = False) -> Optional[str]:
    """Returns an error message if render engine suffix format or reserved restriction is violated."""
    if not isinstance(suffix, str):
        return choose(allow_empty, "suffix must be a string.", "suffix must be a non-empty string.")
    if not allow_empty and not suffix:
        return "suffix must be a non-empty string."
    if suffix:
        if "." in suffix:
            return f"Render engine suffix '{suffix}' cannot contain dots ('.')."
        if suffix.lower() in FORBIDDEN_RENDER_ENGINE_SUFFIXES:
            return f"Render engine suffix '{suffix}' is a forbidden reserved keyword."
    return None


def _check_engine_command(render_command: Any, allow_empty: bool = False) -> Optional[str]:
    """Returns an error message if render_command token tuple structure is invalid."""
    is_valid = (
        isinstance(render_command, tuple)
        and (allow_empty or bool(render_command))
        and all(isinstance(token, str) and bool(token) for token in render_command)
    )
    if not is_valid:
        return "render_command must be a non-empty list of strings."
    return None


def _check_engine_input_file(input_file: Any, engine_name: str) -> Optional[str]:
    """Returns an error message if optional input_file violates Path type, non-'.', or 3-state hybrid path discipline."""
    if input_file is None:
        return None
    if not isinstance(input_file, Path):
        return (
            f"Render engine '{engine_name}' input_file must be a Path or None, "
            f"got {type(input_file).__name__}."
        )
    if input_file == Path("."):
        return f"Render engine '{engine_name}' input_file cannot be '.' or empty."
    if check_is_partially_anchored_path(input_file):
        return (
            f"Render engine '{engine_name}' input_file '{input_file.as_posix()}' "
            "must be a relative or valid absolute path."
        )
    return None


def _check_engine_use_env(use_env: Any, engine_name: str, allow_none: bool = False) -> Optional[str]:
    """Returns an error message if use_env is not a strict bool (or None when allow_none=True)."""
    if allow_none and use_env is None:
        return None
    if not isinstance(use_env, bool):
        expected = choose(allow_none, "a boolean or None", "a boolean")
        return f"Render engine '{engine_name}' use_env must be {expected}, got {type(use_env).__name__}."
    return None


def _check_engine_internal_use_env(render_command: Any, use_env: Any, engine_name: str) -> Optional[str]:
    """Returns an error message when the built-in internal engine explicitly disables environment variables."""
    if isinstance(render_command, tuple) and render_command == (INTERNAL_RENDER_COMMAND,) and use_env is False:
        return (
            f"Render engine '{engine_name}': built-in '{INTERNAL_RENDER_COMMAND}' engine requires "
            "environment variable access and cannot set 'use_env = false'."
        )
    return None


@dataclass(frozen=True)
class RenderEngineOverride(AlwaysTruthy):
    """Represents a package-level [render.<name>] partial override or engine definition."""
    KNOWN_KEYS: ClassVar[Tuple[str, ...]] = ("input_file", "suffix", "render_command", "use_env")

    name: str
    input_file: Optional[Path] = None
    suffix: str = ""
    render_command: Tuple[str, ...] = ()
    use_env: Optional[bool] = None

    def __post_init__(self) -> None:
        """Validates canonical partial render engine override fields."""
        self.validate()

    @classmethod
    def create(
        cls,
        name: str,
        input_file: Optional[Union[Path, str]] = None,
        suffix: str = "",
        render_command: Sequence[str] = (),
        use_env: Optional[bool] = None,
    ) -> "RenderEngineOverride":
        """Normalizes path/command inputs and constructs a validated RenderEngineOverride."""
        if not isinstance(render_command, (list, tuple)):
            raise ConfigError("render_command must be a non-empty list of strings.")
        return cls(
            name=name,
            input_file=parse_optional_config_path(
                input_file,
                field_name="input_file",
                empty_as_none=False,
                allow_dot=False,
            ),
            suffix=suffix,
            render_command=tuple(render_command),
            use_env=use_env,
        )

    def validate(self) -> None:
        """Validates RenderEngineOverride invariants (allowing omitted fields for inheritance):
        - `name` must be a non-empty `str`.
        - `suffix` must be a `str` (empty allowed; if non-empty, no `.` and not in `FORBIDDEN_RENDER_ENGINE_SUFFIXES`).
        - `render_command` must be a `tuple` of non-empty `str` tokens (empty tuple allowed).
        - `input_file` must be `None` or a non-`.` non-partially-anchored `Path`.
        - `use_env` must be `None` or a strict `bool`, and cannot be `False` when `render_command` is `('internal',)`.
        Collects all independent errors and raises ConfigError.
        """
        errors = tuple(filter(None, (
                    _check_engine_name(self.name),
                    _check_engine_suffix(self.suffix, allow_empty=True),
                    _check_engine_command(self.render_command, allow_empty=True),
                    _check_engine_input_file(self.input_file, str(self.name)),
                    _check_engine_use_env(self.use_env, str(self.name), allow_none=True),
                    _check_engine_internal_use_env(self.render_command, self.use_env, str(self.name)),
                )))
        if errors:
            raise ConfigError("\n".join(errors))

    @classmethod
    def from_dict(cls, name: str, config_dict: Any, base_dir: Path) -> "RenderEngineOverride":
        """Builds a RenderEngineOverride instance from a parsed package [render.<name>] TOML dictionary."""
        parsed = _parse_engine_dict_fields(
            name,
            config_dict,
            base_dir=base_dir,
            known_keys=cls.KNOWN_KEYS,
            use_env_default=None,
        )
        return cls(name=name, **parsed)

    def to_config(self) -> "RenderEngineConfig":
        """Promotes this override into a complete RenderEngineConfig (validating full completeness)."""
        return RenderEngineConfig(
            name=self.name,
            input_file=self.input_file,
            suffix=self.suffix,
            render_command=tuple(self.render_command),
            use_env=when_none(self.use_env, True),
        )


def parse_render_engine_overrides(config_dict: Any, base_dir: Path) -> Tuple[RenderEngineOverride, ...]:
    """Parses package-level [render.*] TOML entries into validated RenderEngineOverride objects (collecting all errors)."""
    if not config_dict:
        return ()
    if not isinstance(config_dict, dict):
        raise ConfigError("'[render]' must be a TOML table.")
    base = branch(isinstance(base_dir, Path), lambda: base_dir, lambda: Path(base_dir))

    overrides, errs = partition_config_outcomes(
        starmap(
            lambda name, engine_dict: capture_config_error(
                lambda: RenderEngineOverride.from_dict(name, engine_dict, base_dir=base)
            ),
            config_dict.items(),
        )
    )
    if errs:
        raise ConfigError("\n".join(errs))
    return overrides


@dataclass(frozen=True)
class RenderEngineConfig(AlwaysTruthy):
    """Represents a complete render engine configuration inside workspace or resolved package context."""
    KNOWN_KEYS: ClassVar[Tuple[str, ...]] = ("input_file", "suffix", "render_command", "use_env")

    name: str
    input_file: Optional[Path] = None
    suffix: str = ""
    render_command: Tuple[str, ...] = ()
    use_env: bool = True

    def __post_init__(self) -> None:
        """Validates canonical complete render engine configuration fields."""
        self.validate()

    @classmethod
    def create(
        cls,
        name: str,
        input_file: Optional[Union[Path, str]] = None,
        suffix: str = "",
        render_command: Sequence[str] = (),
        use_env: bool = True,
    ) -> "RenderEngineConfig":
        """Normalizes path/command inputs and constructs a validated RenderEngineConfig."""
        if not isinstance(render_command, (list, tuple)):
            raise ConfigError("render_command must be a non-empty list of strings.")
        return cls(
            name=name,
            input_file=parse_optional_config_path(
                input_file,
                field_name="input_file",
                empty_as_none=False,
                allow_dot=False,
            ),
            suffix=suffix,
            render_command=tuple(render_command),
            use_env=use_env,
        )

    @property
    def is_internal(self) -> bool:
        """Returns True if the engine uses Drift's built-in Python substitution renderer."""
        return tuple(self.render_command) == (INTERNAL_RENDER_COMMAND,)

    @property
    def requires_input_file(self) -> bool:
        """Returns True if the render command references the '%i' input file placeholder."""
        if not isinstance(self.render_command, tuple) or self.is_internal:
            return False
        return any(isinstance(token, str) and "%i" in token for token in self.render_command)

    def validate(self) -> None:
        """Validates complete RenderEngineConfig invariants:
        - `name` must be a non-empty `str`.
        - `suffix` must be a non-empty `str` containing no `.` and not in `FORBIDDEN_RENDER_ENGINE_SUFFIXES`.
        - `render_command` must be a non-empty `tuple` of non-empty `str` tokens.
        - `input_file` must be `None` or a non-`.` non-partially-anchored `Path`, and is required when `%i` is used.
        - `use_env` must be a strict `bool`, and cannot be `False` when `is_internal` is `True`.
        Collects all independent errors and raises ConfigError.
        """
        missing_input_err = choose(
            self.requires_input_file and self.input_file is None,
            "input_file must be specified for render engine when '%i' is used in render_command.",
            None,
        )
        errors = tuple(filter(None, (
                    _check_engine_name(self.name),
                    _check_engine_suffix(self.suffix, allow_empty=False),
                    _check_engine_command(self.render_command, allow_empty=False),
                    missing_input_err,
                    _check_engine_input_file(self.input_file, str(self.name)),
                    _check_engine_use_env(self.use_env, str(self.name), allow_none=False),
                    _check_engine_internal_use_env(self.render_command, self.use_env, str(self.name)),
                )))
        if errors:
            raise ConfigError("\n".join(errors))

    @classmethod
    def from_dict(cls, name: str, config_dict: Any, base_dir: Path) -> "RenderEngineConfig":
        """Builds a RenderEngineConfig instance from a parsed [render.<name>] TOML dictionary."""
        parsed = _parse_engine_dict_fields(
            name,
            config_dict,
            base_dir=base_dir,
            known_keys=cls.KNOWN_KEYS,
            use_env_default=True,
        )
        return cls(name=name, **parsed)

    def patch(self, override: RenderEngineOverride) -> "RenderEngineConfig":
        """Creates a new RenderEngineConfig by applying non-empty RenderEngineOverride fields onto this config."""
        if not isinstance(override, RenderEngineOverride):
            raise ConfigError(
                f"Cannot patch render engine '{self.name}': expected RenderEngineOverride, got {type(override).__name__}."
            )
        return replace(
            self,
            input_file=when_none(override.input_file, self.input_file),
            suffix=choose(bool(override.suffix), override.suffix, self.suffix),
            render_command=branch(
                bool(override.render_command),
                lambda: tuple(override.render_command),
                lambda: tuple(self.render_command),
            ),
            use_env=when_none(override.use_env, self.use_env),
        )

    def matches_filename(self, filename: str) -> bool:
        """Returns True if `filename` carries this engine's suffix (`<name>.<suffix>` or `<stem>.<suffix>.<ext>`)."""
        if not self.suffix:
            return False
        return filename.endswith(f".{self.suffix}") or f".{self.suffix}." in filename

    def candidate_template_names(self, target_name: str) -> Tuple[str, ...]:
        """Returns candidate template filenames in priority order that render to `target_name`."""
        if not self.suffix:
            return ()
        form_end = f"{target_name}.{self.suffix}"
        dot_idx = target_name.rfind(".")
        return branch(
            dot_idx == -1,
            lambda: (form_end,),
            lambda: (form_end, f"{target_name[:dot_idx]}.{self.suffix}{target_name[dot_idx:]}"),
        )

    def strip_suffix(self, filename: str) -> str:
        """Strips the engine suffix segment from the filename, replacing only the last occurrence."""
        suffix = self.suffix
        if filename.endswith(f".{suffix}"):
            return filename[:-len(f".{suffix}")]

        pattern = f".{suffix}."
        idx = filename.rfind(pattern)
        if idx != -1:
            # Replaces only the last occurrence of the pattern with "."
            return filename[:idx] + "." + filename[idx + len(pattern):]
        return filename


@dataclass(frozen=True)
class RenderSourceMatch:
    """Encapsulates a match or blocking entry found in the source directory."""
    path: Path
    engine: Optional[RenderEngineConfig]
    target_name: str
    status: str = "match"  # "match" or "block"

    @property
    def is_templated(self) -> bool:
        """Returns True if the matched source file is rendered by a template engine."""
        return self.engine is not None


class RenderEngineRegistry(AlwaysTruthy, Mapping[str, RenderEngineConfig]):
    """Immutable collection registry managing multiple named RenderEngineConfig objects.

    Implements Mapping[str, RenderEngineConfig] backed by a read-only MappingProxyType view,
    with strict validation, overlay patching, template resolution, and conflict detection.
    """

    def __init__(
        self,
        engines: Sequence[RenderEngineConfig] = (),
    ) -> None:
        if not isinstance(engines, Sequence) or isinstance(engines, (str, bytes, bytearray, Mapping)):
            raise ConfigError(
                f"engines must be a Sequence of RenderEngineConfig instances, got {type(engines).__name__}."
            )

        type_errors = tuple(
            starmap(
                lambda idx, item: (
                    f"engines[{idx}] must be a RenderEngineConfig instance, got {type(item).__name__}."
                ),
                star_filter(lambda _idx, item: not isinstance(item, RenderEngineConfig), enumerate(engines)),
            )
        )
        valid_engines: Tuple[RenderEngineConfig, ...] = tuple(
            item for item in engines if isinstance(item, RenderEngineConfig)
        )
        val_errors = tuple(
            filter(
                None,
                map(lambda eng: capture_config_error(eng.validate)[1], valid_engines),
            )
        )
        dup_errors = check_duplicate_keys(
            valid_engines,
            lambda eng: eng.name,
            lambda name: f"Duplicate render engine '{name}' in RenderEngineRegistry.",
        )
        errors = (*type_errors, *val_errors, *dup_errors)
        if errors:
            raise ConfigError("\n".join(errors))

        self._engines: Mapping[str, RenderEngineConfig] = MappingProxyType(
            dict(map(lambda eng: (eng.name, eng), valid_engines))
        )
        self.validate()

    def __getitem__(self, key: str) -> RenderEngineConfig:
        return self._engines[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._engines)

    def __len__(self) -> int:
        return len(self._engines)

    def __contains__(self, key: object) -> bool:
        return key in self._engines

    def __repr__(self) -> str:
        return f"RenderEngineRegistry({tuple(self._engines.values())!r})"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, RenderEngineRegistry):
            return dict(self._engines) == dict(other._engines)
        if isinstance(other, Mapping):
            return dict(self._engines) == dict(other)
        return False

    def overlay(
        self,
        overrides: Sequence[RenderEngineOverride] = (),
    ) -> "RenderEngineRegistry":
        """Creates a new RenderEngineRegistry by overlaying package-level RenderEngineOverride entries onto this registry.

        Implements field-level inheritance/patching:
        - Inherits base engine fields from self, overriding only specified non-empty fields from overrides.
        - Promotes new engine definitions declared in overrides via RenderEngineOverride.to_config().
        - Returns a validated RenderEngineRegistry (or self when overrides is empty).
        """
        if not isinstance(overrides, Sequence) or isinstance(overrides, (str, bytes, bytearray, Mapping)):
            raise ConfigError(
                f"overrides must be a Sequence of RenderEngineOverride instances, got {type(overrides).__name__}."
            )
        if len(overrides) == 0:
            return self

        type_errors = tuple(
            starmap(
                lambda idx, item: (
                    f"overrides[{idx}] must be a RenderEngineOverride instance, got {type(item).__name__}."
                ),
                star_filter(lambda _idx, item: not isinstance(item, RenderEngineOverride), enumerate(overrides)),
            )
        )
        valid_overrides: Tuple[RenderEngineOverride, ...] = tuple(
            item for item in overrides if isinstance(item, RenderEngineOverride)
        )
        dup_errors = check_duplicate_keys(
            valid_overrides,
            lambda ov: ov.name,
            lambda name: f"Duplicate render engine override '{name}'.",
        )
        structural_errors = (*type_errors, *dup_errors)
        if structural_errors:
            raise ConfigError("\n".join(structural_errors))

        override_map: Dict[str, RenderEngineOverride] = dict(
            map(lambda ov: (ov.name, ov), valid_overrides)
        )

        existing_outcomes = starmap(
            lambda name, engine: branch(
                name in override_map,
                lambda: capture_config_error(lambda: engine.patch(override_map[name])),
                lambda: (engine, None),
            ),
            self._engines.items(),
        )
        new_outcomes = map(
            lambda ov: capture_config_error(ov.to_config),
            filter(lambda ov: ov.name not in self._engines, valid_overrides),
        )
        resolved_configs, resolution_errors = partition_config_outcomes(chain(existing_outcomes, new_outcomes))
        if resolution_errors:
            raise ConfigError("\n".join(resolution_errors))

        return RenderEngineRegistry(resolved_configs)

    def validate(self) -> None:
        """Validates RenderEngineRegistry invariants: every entry must have a non-empty `str` key
        matching a valid `RenderEngineConfig` instance (`key == engine.name`), raising ConfigError on all failures.
        """
        def _check_entry(name: Any, engine: Any) -> Optional[str]:
            if not isinstance(name, str) or not name:
                return "Render engine registry key must be a non-empty string."
            if not isinstance(engine, RenderEngineConfig):
                return f"Render engine value for '{name}' must be a RenderEngineConfig instance."
            if name != engine.name:
                return f"Render engine registry key '{name}' must match engine.name '{engine.name}'."
            return capture_config_error(engine.validate)[1]

        errors = tuple(filter(None, starmap(_check_entry, self._engines.items())))
        if errors:
            raise ConfigError("\n".join(errors))

    @classmethod
    def from_dict(cls, config_dict: Any, base_dir: Path) -> "RenderEngineRegistry":
        """Builds a RenderEngineRegistry collection from parsed [render.*] TOML dictionary,
        resolving any relative input_file to base_dir.
        """
        # type guards
        if not config_dict:
            return cls()
        if not isinstance(config_dict, dict):
            raise ConfigError("'[render]' must be a TOML table.")
        base = branch(isinstance(base_dir, Path), lambda: base_dir, lambda: Path(base_dir))

        configs, errs = partition_config_outcomes(
            starmap(
                lambda name, engine_dict: capture_config_error(
                    lambda: RenderEngineConfig.from_dict(name, engine_dict, base_dir=base)
                ),
                config_dict.items(),
            )
        )
        if errs:
            raise ConfigError("\n".join(errs))
        return cls(configs)

    def find_engine_for_file(self, filename: str) -> Optional[RenderEngineConfig]:
        """Finds which engine (if any) should render the given file based on suffix patterns."""
        return next(
            filter(lambda engine: engine.matches_filename(filename), self._engines.values()),
            None,
        )

    def make_new_template_name(self, old_template_name: str, new_rendered_name: str) -> str:
        """Calculates the new template filename based on the old template's engine suffix and the new target filename.

        Example: old_template_name = "dot-old.envst.sh", new_rendered_name = "dot-new.sh"
                 Returns: "dot-new.envst.sh"
                 old_template_name = "dot-old.envst", new_rendered_name = "dot-new"
                 Returns: "dot-new.envst"
        """
        valid_suffixes: FrozenSet[str] = frozenset(
            filter(bool, map(lambda engine: engine.suffix, self._engines.values()))
        )
        engine_suffix: Optional[str] = next(
            filter(valid_suffixes.__contains__, reversed(old_template_name.split("."))),
            None,
        )
        if not engine_suffix:
            return new_rendered_name

        dot_idx = new_rendered_name.rfind(".")
        return branch(
            dot_idx <= 0,
            lambda: f"{new_rendered_name}.{engine_suffix}",
            lambda: f"{new_rendered_name[:dot_idx]}.{engine_suffix}{new_rendered_name[dot_idx:]}",
        )

    def find_source_files_for_rendered_names(
        self,
        directory: Path,
        target_names: Sequence[str],
    ) -> Tuple[RenderSourceMatch, ...]:
        """Locates all existing source files and templates in `directory` that render to `target_names`.

        Iterates `target_names` in priority order (checking static `directory / name` first, then each
        engine's candidate template filenames for `name`), deduplicating by `match.path` and ignoring
        directories. Keeping `target_names` as the outer order guarantees layered overrides such as
        `drift_package.envst.toml` + `drift_package.local.toml` preserve base-before-local precedence.
        """
        if not directory.is_dir() or not target_names:
            return ()

        def _candidates_for_name(name: str) -> Iterator[RenderSourceMatch]:
            static_match = RenderSourceMatch(
                path=directory / name,
                engine=None,
                target_name=name,
                status="match",
            )
            templated_matches: Iterator[RenderSourceMatch] = chain.from_iterable(
                map(
                    lambda engine: map(
                        lambda cand_name: RenderSourceMatch(
                            path=directory / cand_name,
                            engine=engine,
                            target_name=name,
                            status="match",
                        ),
                        engine.candidate_template_names(name),
                    ),
                    self._engines.values(),
                )
            )
            return chain((static_match,), templated_matches)

        matches_seq: Tuple[RenderSourceMatch, ...] = tuple(
            filter(lambda m: m.path.is_file(), chain.from_iterable(map(_candidates_for_name, target_names)))
        )
        first_by_path: Dict[Path, RenderSourceMatch] = dict(
            map(lambda m: (m.path, m), reversed(matches_seq))
        )
        unique_paths: Dict[Path, None] = dict.fromkeys(map(lambda m: m.path, matches_seq))
        return tuple(map(first_by_path.__getitem__, unique_paths))

    def find_source_paths_for_rendered_names(
        self,
        directory: Path,
        target_names: Sequence[str],
    ) -> Tuple[Path, ...]:
        """Returns all existing source file and template paths in `directory` targeting `target_names`."""
        return tuple(map(lambda m: m.path, self.find_source_files_for_rendered_names(directory, target_names)))

    def find_source_file_for_rendered_names(
        self,
        directory: Path,
        target_names: Sequence[str],
    ) -> Optional[RenderSourceMatch]:
        """Locates the first source file or template in `directory` that renders to one of `target_names`."""
        return next(iter(self.find_source_files_for_rendered_names(directory, target_names)), None)

    def find_conflict_in_source_dir(
        self,
        src_pkg_dir: Path,
        rel_target_path: Path
    ) -> Optional[RenderSourceMatch]:
        """
        Finds a source file that renders to rel_target_path or a blocking path.
        Returns RenderSourceMatch with status="match" if it's an exact rendering match,
        or status="block" if an intermediate path segment is blocked by a file or if
        the leaf target file is blocked by an existing directory.
        """
        from ..utils.path_utils import decode_dot_prefix

        translated_path = decode_dot_prefix(rel_target_path)
        parts = translated_path.parts

        current_dir = src_pkg_dir
        for i, part in enumerate(parts):
            if i < len(parts) - 1:
                # Intermediate segment: check if blocked by template/file
                render_match = self.find_source_file_for_rendered_names(current_dir, [part])
                if render_match and render_match.path.is_file():
                    return replace(render_match, status="block")

                # Descend concrete directory
                next_dir = current_dir / part
                if not next_dir.exists() and not next_dir.is_symlink():
                    return None
                if not next_dir.is_dir():
                    return RenderSourceMatch(path=next_dir, engine=None, target_name=part, status="block")
                current_dir = next_dir
            else:
                leaf_path = current_dir / part
                # Check if leaf target file is blocked by an existing folder in source
                if leaf_path.is_dir():
                    return RenderSourceMatch(path=leaf_path, engine=None, target_name=part, status="block")

                # Leaf segment: exact match check for file/template
                render_match = self.find_source_file_for_rendered_names(current_dir, [part])
                if render_match:
                    return replace(render_match, status="match")

                # Broken symlink blocking check
                if leaf_path.is_symlink() and not leaf_path.exists():
                    return RenderSourceMatch(path=leaf_path, engine=None, target_name=part, status="block")

                return None
        return None
