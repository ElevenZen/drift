"""Workspace secrets configuration model and decryption provider execution.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Layer 2: Workspace Secrets Provider Execution
    fetch_workspace_secrets(drift_root, secrets_config=None)
        - Resolves plaintext fallback (`config/secrets.env`), explicit plaintext `secrets_file`,
          or in-memory subprocess decryption (`decrypt_command` with `%i` and `%s`).

Layer 1: [secrets] Section Model & Field Parsers
    SecretsConfig (Dataclass)
        - decrypt_command, secrets_file, key_file
        - validate(): Multi-error placeholder (`%i`, `%s`) and 3-state hybrid path validation
        - resolve_secrets_file(drift_root) / resolve_key_file(drift_root) -> _resolve_config_file(...)
        - create(...) / from_dict(data): Declarative normalization and dictionary constructors
    parse_decrypt_command(raw_cmd)
===============================================================================
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from itertools import chain, starmap
from pathlib import Path
from typing import (
    Any,
    ClassVar,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
    cast,
)

from ..core.constants import CONFIG_DIR_NAME, SECRETS_ENV_FILE_NAME
from ..core.exceptions import ConfigError
from ..core.mixins import AlwaysTruthy
from ..utils.config_utils import (
    load_known_table_fields,
    parse_command_tokens,
    parse_optional_config_path,
)
from ..utils.env_utils import parse_env_text, read_plain_secrets_file
from ..utils.func_utils import (
    branch,
    choose,
    when_none,
    when_not_none,
)
from ..utils.path_utils import check_is_partially_anchored_path, resolve_hybrid_path
from ..utils.process_utils import run_command


def parse_decrypt_command(raw_cmd: Any) -> List[str]:
    """Parses a raw decrypt_command value (string or sequence of strings) into a List[str]."""
    return parse_command_tokens(raw_cmd, field_name="decrypt_command", context="under [secrets]")


def _parse_secrets_path(raw_val: Optional[Union[Path, str]], field_name: str) -> Optional[Path]:
    """Normalizes an optional [secrets] path field with tilde/env expansion, allowing '' as unset while rejecting '.'."""
    return parse_optional_config_path(
        raw_val,
        field_name=field_name,
        expand=True,
        empty_as_none=True,
        allow_dot=False,
        context="under [secrets]",
    )


def _check_secrets_path_field(val: Any, field_name: str) -> Optional[str]:
    """Returns a validation error message if an optional [secrets] Path field is malformed, else None."""
    if val is None:
        return None
    if not isinstance(val, Path):
        return f"{field_name} under [secrets] must be a Path, got {type(val).__name__}."
    if val == Path("."):
        return f"{field_name} under [secrets] cannot be '.' or empty."
    if check_is_partially_anchored_path(val):
        return f"{field_name} '{val.as_posix()}' under [secrets] must be a relative or valid absolute path."
    return None


@dataclass(frozen=True)
class SecretsConfig(AlwaysTruthy):
    """Represents options defined under the [secrets] section in drift_workspace.toml."""
    KNOWN_KEYS: ClassVar[Tuple[str, ...]] = (
        "decrypt_command",
        "secrets_file",
        "key_file",
    )

    decrypt_command: Tuple[str, ...] = ()
    secrets_file: Optional[Path] = None
    key_file: Optional[Path] = None

    def __post_init__(self) -> None:
        self.validate()

    @classmethod
    def create(
        cls,
        decrypt_command: Union[str, Sequence[str], None] = None,
        secrets_file: Optional[Union[Path, str]] = None,
        key_file: Optional[Union[Path, str]] = None,
    ) -> "SecretsConfig":
        """Normalizes raw command/path inputs and constructs a validated SecretsConfig."""
        return cls(
            decrypt_command=tuple(parse_decrypt_command(decrypt_command)),
            secrets_file=_parse_secrets_path(secrets_file, "secrets_file"),
            key_file=_parse_secrets_path(key_file, "key_file"),
        )

    @property
    def requires_secrets_file(self) -> bool:
        """Returns True if decrypt_command references the '%s' secrets file placeholder."""
        return any("%s" in token for token in self.decrypt_command)

    @property
    def requires_key_file(self) -> bool:
        """Returns True if decrypt_command references the '%i' key file placeholder."""
        return any("%i" in token for token in self.decrypt_command)

    def _resolve_config_file(
        self,
        path: Optional[Path],
        field_name: str,
        drift_root: Path,
    ) -> Optional[Path]:
        """Resolves an optional [secrets] file path against drift_root/config when relative."""
        base_dir = Path(drift_root).resolve() / CONFIG_DIR_NAME
        return when_not_none(
            path,
            lambda p: resolve_hybrid_path(
                p,
                base_dir,
                field_desc=f"{field_name} under [secrets]",
                error_cls=ConfigError,
            ),
        )

    def resolve_secrets_file(self, drift_root: Path) -> Optional[Path]:
        """Resolves secrets_file against drift_root/config if relative, or returns it directly if absolute."""
        return self._resolve_config_file(self.secrets_file, "secrets_file", drift_root)

    def resolve_key_file(self, drift_root: Path) -> Optional[Path]:
        """Resolves key_file against drift_root/config if relative, or returns it directly if absolute."""
        return self._resolve_config_file(self.key_file, "key_file", drift_root)

    def validate(self) -> None:
        """Validates canonical SecretsConfig invariants:
        - `decrypt_command` must be a `tuple` of non-empty stripped `str` tokens.
        - `secrets_file` and `key_file` must each be `None` or a non-`.` non-partially-anchored `Path`.
        - `secrets_file` is required when `%s` appears in `decrypt_command`; `key_file` is required when `%i` appears.
        Collects all independent violations and raises ConfigError.
        """
        valid_cmd = isinstance(self.decrypt_command, tuple) and all(
            isinstance(token, str) and bool(token.strip()) for token in self.decrypt_command
        )
        cmd_err = choose(
            not valid_cmd,
            "decrypt_command under [secrets] must be a sequence of non-empty strings.",
            None,
        )
        path_errs = starmap(
            _check_secrets_path_field,
            (
                (self.secrets_file, "secrets_file"),
                (self.key_file, "key_file"),
            ),
        )
        placeholder_errs = branch(
            valid_cmd,
            lambda: (
                choose(
                    self.requires_secrets_file and self.secrets_file is None,
                    "secrets_file must be specified under [secrets] when '%s' is used in decrypt_command.",
                    None,
                ),
                choose(
                    self.requires_key_file and self.key_file is None,
                    "key_file must be specified under [secrets] when '%i' is used in decrypt_command.",
                    None,
                ),
            ),
            lambda: (),
        )
        errors = tuple(filter(None, chain((cmd_err,), path_errs, placeholder_errs)))
        if errors:
            raise ConfigError("\n".join(errors))

    @classmethod
    def from_dict(cls, data: Any) -> "SecretsConfig":
        """Builds a SecretsConfig instance from a parsed TOML dictionary (aggregating all independent errors)."""
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ConfigError("[secrets] must be a TOML table.")
        if not data:
            return cls()
        parsed = load_known_table_fields(
            data,
            {
                "decrypt_command": lambda v: tuple(parse_decrypt_command(v)),
                "secrets_file": lambda v: _parse_secrets_path(v, "secrets_file"),
                "key_file": lambda v: _parse_secrets_path(v, "key_file"),
            },
            known_keys=cls.KNOWN_KEYS,
            context="[secrets]",
        )
        return cls(**parsed)


def _assert_optional_secrets_file_exists(resolved_path: Optional[Path], field_name: str) -> Optional[str]:
    """Returns an error string if a configured [secrets] file path is missing on disk, else None."""
    if resolved_path is not None and not resolved_path.is_file():
        return f"Configured {field_name} '{resolved_path.as_posix()}' under [secrets] does not exist."
    return None


def fetch_workspace_secrets(
    drift_root: Path,
    secrets_config: Optional[SecretsConfig] = None,
) -> Dict[str, str]:
    """Fetches and parses workspace secrets according to [secrets] configuration.

    1. When `secrets_config` is None or defines neither `decrypt_command` nor `secrets_file`,
       reads `config/secrets.env` as an optional plaintext `.env` file (`required=False`).
    2. When `secrets_file` is specified without `decrypt_command`, reads `secrets_file`
       strictly as UTF-8 `.env` text (`required=True`), raising ConfigError if missing,
       binary/non-UTF-8, or malformed.
    3. When `decrypt_command` is specified, validates any configured `secrets_file` and
       `key_file`, substitutes `%i` (key_file) and `%s` (secrets_file), executes the
       command in-memory, and strictly parses stdout as `.env` key-value pairs.
    """
    if secrets_config is not None and not isinstance(secrets_config, SecretsConfig):
        raise ConfigError(
            f"secrets_config must be a SecretsConfig instance or None, got {type(secrets_config).__name__}."
        )
    root = Path(drift_root).resolve()
    cfg = when_none(secrets_config, SecretsConfig)

    if not cfg.decrypt_command:
        return branch(
            cfg.secrets_file is None,
            lambda: read_plain_secrets_file(root / CONFIG_DIR_NAME / SECRETS_ENV_FILE_NAME, required=False),
            lambda: read_plain_secrets_file(cast(Path, cfg.resolve_secrets_file(root)), required=True),
        )

    secrets_path = cfg.resolve_secrets_file(root)
    key_path = cfg.resolve_key_file(root)
    missing_errors = tuple(
        filter(
            None,
            starmap(
                _assert_optional_secrets_file_exists,
                (
                    (secrets_path, "secrets_file"),
                    (key_path, "key_file"),
                ),
            ),
        )
    )
    if missing_errors:
        raise ConfigError("\n".join(missing_errors))

    def _substitute_token(token: str) -> str:
        with_key = branch(
            key_path is not None and "%i" in token,
            lambda: token.replace("%i", cast(Path, key_path).as_posix()),
            lambda: token,
        )
        return branch(
            secrets_path is not None and "%s" in with_key,
            lambda: with_key.replace("%s", cast(Path, secrets_path).as_posix()),
            lambda: with_key,
        )

    cmd = [_substitute_token(tok) for tok in cfg.decrypt_command]
    config_dir = root / CONFIG_DIR_NAME
    cwd = branch(config_dir.is_dir(), lambda: config_dir, lambda: root)
    try:
        res = run_command(cmd, cwd=cwd, text=True, suppress_output=True)
    except subprocess.CalledProcessError as exc:
        stderr_msg = (exc.stderr or "").strip()
        detail = choose(bool(stderr_msg), f": {stderr_msg}", f" (exit code {exc.returncode})")
        raise ConfigError(f"Failed to execute decrypt_command under [secrets]{detail}") from exc
    except (FileNotFoundError, OSError) as exc:
        raise ConfigError(f"Failed to execute decrypt_command under [secrets]: {exc}") from exc

    return parse_env_text(res.stdout or "", strict=True, source_desc="secrets decrypt_command")
