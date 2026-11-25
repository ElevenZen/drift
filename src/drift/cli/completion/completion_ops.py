"""Shell completion registry, script generation, and installation operations (`drift complete`).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    CLI caller [src/drift/cli/actions.py]
      ├── install=False -> render_completion_script(shell, schema) -> CompletionScriptResult
      │                      ├── detect_active_shell() [when shell omitted]
      │                      └── generate_completion_script(shell, schema)
      └── install=True  -> install_completion_scripts(shell, schema) -> CompletionInstallResult
                             ├── get_default_completion_path(shell)
                             └── generate_completion_script(shell, schema)

Layers (Bottom-Up):
    Layer 1 — Shell Registry & Active-Shell Detection (`_resolve_shell_spec`, `detect_active_shell`, `get_default_completion_path`)
    Layer 2 — Script Code Generation (`generate_completion_script`)
    Layer 3 — CLI Completion Entry Points (`render_completion_script`, `install_completion_scripts`)
===============================================================================
"""

from __future__ import annotations

import os
from pathlib import Path
from types import MappingProxyType
from typing import Any, FrozenSet, Mapping, Optional, Tuple, Type

from ...models import (
    CompletionInstallResult,
    CompletionScriptResult,
    InstalledCompletionEntry,
)
from ...utils.func_utils import branch, choose, when_none
from ..schema import SHELLS, CompletionSchema, build_completion_schema
from .bash import BashGenerator
from .fish import FishGenerator
from .nushell import NushellGenerator
from .zsh import ZshGenerator

CANONICAL_COMPLETION_SHELLS: Tuple[str, ...] = ("bash", "zsh", "fish", "nu")
VALID_COMPLETION_SHELLS: FrozenSet[str] = frozenset(c.value for c in SHELLS)

_SHELL_SPECS: Mapping[str, Tuple[Type[Any], Path]] = MappingProxyType(
    {
        "bash": (BashGenerator, Path(".local", "share", "bash-completion", "completions", "drift")),
        "zsh": (ZshGenerator, Path(".local", "share", "zsh", "site-functions", "_drift")),
        "fish": (FishGenerator, Path(".config", "fish", "completions", "drift.fish")),
        "nu": (NushellGenerator, Path(".config", "nushell", "completions", "drift.nu")),
        "nushell": (NushellGenerator, Path(".config", "nushell", "completions", "drift.nu")),
    }
)


# =====================================================================
# Layer 1: Shell Registry & Active-Shell Detection
# =====================================================================


def _resolve_shell_spec(shell: str) -> Tuple[Type[Any], Path]:
    """Resolves a shell name or alias to its (GeneratorClass, relative_home_dest_path) tuple."""
    shell_lower = shell.strip().lower()
    spec = _SHELL_SPECS.get(shell_lower)
    if spec is None:
        valid = ", ".join(c.value for c in SHELLS)
        raise ValueError(f"Unsupported shell '{shell}'. Supported shells are: {valid}")
    return spec


def detect_active_shell() -> str:
    """Detects the active interactive shell from $SHELL or $NU_VERSION, defaulting to 'bash'."""
    shell_env = os.environ.get("SHELL", "")
    shell_stem = branch(bool(shell_env), lambda: Path(shell_env).stem.lower(), lambda: "")
    return choose(
        shell_stem in VALID_COMPLETION_SHELLS, shell_stem,
        bool(os.environ.get("NU_VERSION")), "nu",
        "bash",
    )


def get_default_completion_path(shell: str) -> Path:
    """Returns the standard user-level completion file path under $HOME for the given shell."""
    _generator_cls, rel_dest = _resolve_shell_spec(shell)
    return Path.home() / rel_dest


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
    generator_cls, _rel_dest = _resolve_shell_spec(shell)
    return generator_cls(resolved_schema).generate()


# =====================================================================
# Layer 3: CLI Completion Entry Points
# =====================================================================


def render_completion_script(
    shell: Optional[str] = None,
    schema: Optional[CompletionSchema] = None,
) -> CompletionScriptResult:
    """Resolves the target or active shell, compiles its completion script, and returns CompletionScriptResult."""
    target_shell = branch(bool(shell), lambda: str(shell), detect_active_shell)
    script = generate_completion_script(target_shell, schema=schema)
    return CompletionScriptResult(shell=target_shell, script=script)


def install_completion_scripts(
    shell: Optional[str] = None,
    schema: Optional[CompletionSchema] = None,
) -> CompletionInstallResult:
    """Compiles and writes completion scripts for the requested shell (or all canonical shells when shell is None)."""
    resolved_schema = when_none(schema, build_completion_schema)
    target_shells: Tuple[str, ...] = branch(
        shell is None,
        lambda: CANONICAL_COMPLETION_SHELLS,
        lambda: (branch(bool(shell), lambda: str(shell), detect_active_shell),),
    )

    def _install_one(target: str) -> InstalledCompletionEntry:
        script_content = generate_completion_script(target, schema=resolved_schema)
        dest_path = get_default_completion_path(target)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text(script_content, encoding="utf-8")
        return InstalledCompletionEntry(shell=target, path=dest_path)

    return CompletionInstallResult(installed=tuple(map(_install_one, target_shells)))
