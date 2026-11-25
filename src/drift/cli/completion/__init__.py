"""Drift CLI shell tab-completion generators and installation entry points."""

from ...models import (
    CompletionInstallResult,
    CompletionScriptResult,
    InstalledCompletionEntry,
)
from .bash import BashGenerator
from .completion_ops import (
    CANONICAL_COMPLETION_SHELLS,
    VALID_COMPLETION_SHELLS,
    detect_active_shell,
    generate_completion_script,
    get_default_completion_path,
    install_completion_scripts,
    render_completion_script,
)
from .fish import FishGenerator
from .nushell import NushellGenerator
from .zsh import ZshGenerator

__all__ = [
    "CANONICAL_COMPLETION_SHELLS",
    "VALID_COMPLETION_SHELLS",
    "BashGenerator",
    "ZshGenerator",
    "FishGenerator",
    "NushellGenerator",
    "InstalledCompletionEntry",
    "CompletionScriptResult",
    "CompletionInstallResult",
    "detect_active_shell",
    "get_default_completion_path",
    "generate_completion_script",
    "render_completion_script",
    "install_completion_scripts",
]
