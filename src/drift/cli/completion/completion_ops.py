"""Shell completion registry, script generation, and installation operations (`drift complete`).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    CLI caller [src/drift/cli/actions.py]
      ├── install=False -> render_completion_script(shell, schema) -> CompletionScriptResult
      │                      ├── detect_active_shell() [when shell is None]
      │                      ├── _resolve_shell_spec() [canonicalizes alias/case]
      │                      └── generate_completion_script(shell, schema)
      └── install=True  -> install_completion_scripts(shell, schema) -> CompletionInstallResult
                             ├── get_default_completion_path(shell) [XDG / OS-native autoload]
                             ├── generate_completion_script(shell, schema)
                             └── _write_completion_file_atomic() [LF-only, no symlink clobber]

Layers (Bottom-Up):
    Layer 1 — Shell Registry, Session Detection & Platform Paths
        _resolve_shell_spec, detect_active_shell, _get_xdg_config_home,
        _get_xdg_data_home, get_default_completion_path, _write_completion_file_atomic
    Layer 2 — Script Code Generation
        generate_completion_script
    Layer 3 — CLI Completion Entry Points
        render_completion_script, install_completion_scripts
===============================================================================
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import MappingProxyType
from typing import Any, FrozenSet, Mapping, Optional, Tuple, Type

from ...models import (
    CompletionInstallResult,
    CompletionScriptResult,
    InstalledCompletionEntry,
)
from ...utils.func_utils import branch, when_none
from ...utils.path_utils import check_is_absolute_path
from ..schema import SHELLS, CompletionSchema, build_completion_schema
from .bash import BashGenerator
from .fish import FishGenerator
from .nushell import NushellGenerator
from .zsh import ZshGenerator

CANONICAL_COMPLETION_SHELLS: Tuple[str, ...] = ("bash", "zsh", "fish", "nu")
VALID_COMPLETION_SHELLS: FrozenSet[str] = frozenset(c.value for c in SHELLS)

# Maps accepted shell names/aliases to (canonical_shell, GeneratorClass)
_SHELL_SPECS: Mapping[str, Tuple[str, Type[Any]]] = MappingProxyType(
    {
        "bash": ("bash", BashGenerator),
        "zsh": ("zsh", ZshGenerator),
        "fish": ("fish", FishGenerator),
        "nu": ("nu", NushellGenerator),
        "nushell": ("nu", NushellGenerator),
    }
)


# =====================================================================
# Layer 1: Shell Registry, Session Detection & Platform Paths
# =====================================================================


def _resolve_shell_spec(shell: str) -> Tuple[str, Type[Any]]:
    """Resolves a shell name or alias to its `(canonical_shell, GeneratorClass)` tuple."""
    shell_lower = shell.strip().lower()
    spec = _SHELL_SPECS.get(shell_lower)
    if spec is None:
        valid = ", ".join(c.value for c in SHELLS)
        raise ValueError(f"Unsupported shell '{shell}'. Supported shells are: {valid}")
    return spec


def detect_active_shell() -> str:
    """Detects the active interactive shell, prioritizing live-session markers over login `$SHELL`.

    Active-session markers (`NU_VERSION`, `FISH_VERSION`, `ZSH_VERSION`, `BASH_VERSION`) are
    checked before `$SHELL` so running inside a non-login shell (e.g. Nushell launched from Bash)
    identifies the actual active shell. Defaults to `'bash'`.
    """
    if os.environ.get("NU_VERSION"):
        return "nu"
    if os.environ.get("FISH_VERSION"):
        return "fish"
    if os.environ.get("ZSH_VERSION"):
        return "zsh"
    if os.environ.get("BASH_VERSION"):
        return "bash"

    shell_env = os.environ.get("SHELL", "").strip()
    shell_stem = branch(bool(shell_env), lambda: Path(shell_env).stem.lower(), lambda: "")
    return branch(
        shell_stem in _SHELL_SPECS,
        lambda: _SHELL_SPECS[shell_stem][0],
        lambda: "bash",
    )


def _resolve_xdg_env_path(env_var: str) -> Optional[Path]:
    """Returns expanded Path for an XDG env var when set and strictly absolute per XDG spec."""
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    return branch(check_is_absolute_path(candidate), lambda: candidate, lambda: None)


def _get_xdg_config_home() -> Path:
    """Returns `$XDG_CONFIG_HOME` when set and strictly absolute, else `~/.config`."""
    return when_none(_resolve_xdg_env_path("XDG_CONFIG_HOME"), lambda: Path.home() / ".config")


def _get_xdg_data_home() -> Path:
    """Returns `$XDG_DATA_HOME` when set and strictly absolute, else `~/.local/share`."""
    return when_none(_resolve_xdg_env_path("XDG_DATA_HOME"), lambda: Path.home() / ".local" / "share")


def get_default_completion_path(shell: str) -> Path:
    """Returns the standard user-level completion destination for `shell` honoring XDG and OS conventions.

    - `bash`: `$BASH_COMPLETION_USER_DIR/completions/drift` or `$XDG_DATA_HOME/bash-completion/completions/drift`
    - `zsh`:  `$XDG_DATA_HOME/zsh/site-functions/_drift`
    - `fish`: `$XDG_CONFIG_HOME/fish/completions/drift.fish`
    - `nu`:   Nushell user autoload directory (`autoload/drift.nu`) under `$XDG_CONFIG_HOME/nushell`
              when set (absolute), else `%APPDATA%\\nushell` (Windows),
              `~/Library/Application Support/nushell` (macOS), or `~/.config/nushell` (Linux/POSIX).
    """
    canonical, _generator_cls = _resolve_shell_spec(shell)
    if canonical == "bash":
        bash_user_dir = os.environ.get("BASH_COMPLETION_USER_DIR", "").strip()
        base = branch(
            bool(bash_user_dir),
            lambda: Path(bash_user_dir).expanduser(),
            lambda: _get_xdg_data_home() / "bash-completion",
        )
        return base / "completions" / "drift"

    if canonical == "zsh":
        return _get_xdg_data_home() / "zsh" / "site-functions" / "_drift"

    if canonical == "fish":
        return _get_xdg_config_home() / "fish" / "completions" / "drift.fish"

    if canonical != "nu":
        raise ValueError(f"Unsupported canonical shell: {canonical!r}")

    xdg_cfg = _resolve_xdg_env_path("XDG_CONFIG_HOME")
    if xdg_cfg is not None:
        return xdg_cfg / "nushell" / "autoload" / "drift.nu"

    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        nu_base = branch(
            bool(appdata),
            lambda: Path(appdata),
            lambda: Path.home() / "AppData" / "Roaming",
        )
        return nu_base / "nushell" / "autoload" / "drift.nu"

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "nushell" / "autoload" / "drift.nu"

    return Path.home() / ".config" / "nushell" / "autoload" / "drift.nu"


def _write_completion_file_atomic(dest_path: Path, content: str) -> None:
    """Atomically writes a UTF-8 LF-only completion script (0o644 on POSIX) without following symlinks."""
    if dest_path.exists() and dest_path.is_dir() and not dest_path.is_symlink():
        raise IsADirectoryError(
            f"Cannot install completion script to '{dest_path.as_posix()}': destination is a directory."
        )
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_path.name}.", suffix=".tmp", dir=dest_path.parent)
    tmp_path = Path(tmp_name)
    fd_handed_off = False
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        fd_handed_off = True
        with fh:
            fh.write(content)
            if hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), 0o644)
        os.replace(tmp_path, dest_path)
    except BaseException:
        if not fd_handed_off:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


# =====================================================================
# Layer 2: Script Code Generation
# =====================================================================


def generate_completion_script(shell: str, schema: Optional[CompletionSchema] = None) -> str:
    """Generates the native tab-completion script for the specified shell.

    Args:
        shell: Target shell ('bash', 'zsh', 'fish', or 'nu'/'nushell').
        schema: Optional CompletionSchema instance. If omitted, uses build_completion_schema().

    Returns:
        The compiled shell completion script string.

    Raises:
        ValueError: If an unsupported shell type is requested.
    """
    resolved_schema = when_none(schema, build_completion_schema)
    _canonical, generator_cls = _resolve_shell_spec(shell)
    return generator_cls(resolved_schema).generate()


# =====================================================================
# Layer 3: CLI Completion Entry Points
# =====================================================================


def render_completion_script(
    shell: Optional[str] = None,
    schema: Optional[CompletionSchema] = None,
) -> CompletionScriptResult:
    """Resolves the target or active shell, compiles its completion script, and returns CompletionScriptResult."""
    target_shell = branch(
        shell is None,
        detect_active_shell,
        lambda: _resolve_shell_spec(shell)[0],  # type: ignore[arg-type]
    )
    script = generate_completion_script(target_shell, schema=schema)
    return CompletionScriptResult(shell=target_shell, script=script)


def install_completion_scripts(
    shell: Optional[str] = None,
    schema: Optional[CompletionSchema] = None,
) -> CompletionInstallResult:
    """Compiles and atomically writes completion scripts for the requested shell (or all canonical shells when None)."""
    resolved_schema = when_none(schema, build_completion_schema)
    target_shells: Tuple[str, ...] = branch(
        shell is None,
        lambda: CANONICAL_COMPLETION_SHELLS,
        lambda: (_resolve_shell_spec(shell)[0],),  # type: ignore[arg-type]
    )

    def _install_one(target: str) -> InstalledCompletionEntry:
        script_content = generate_completion_script(target, schema=resolved_schema)
        dest_path = get_default_completion_path(target)
        _write_completion_file_atomic(dest_path, script_content)
        return InstalledCompletionEntry(shell=target, path=dest_path)

    return CompletionInstallResult(installed=tuple(map(_install_one, target_shells)))
