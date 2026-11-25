# 🐚 Interactive Shell Tab-Completion Architecture & Specification

## 1. Overview & Objectives

This document specifies the technical design, command taxonomy, declarative schema model, and **compiler-based code generation architecture** for **Interactive Tab-Completions** in Drift across `bash`, `zsh`, `fish`, and `nu` / `nushell` (filtering out `hidden=True` error stubs and emitting all `--long` option aliases).

### Core Architectural Principles:
1. **Single Source of Truth (`src/drift/cli/schema.py`)**: All commands, flags, descriptions, positional patterns, and choice hints live in a declarative Python schema. Shell scripts and CLI parser backends are compiled programmatically from this data model.
2. **Rich Interactive Hints**: Shells with interactive menu support (Zsh, Fish, and Nushell) automatically display detailed documentation descriptions for subcommands, options, and fixed choices (e.g. lifecycle hooks, package tiers, manual topics, install methods).
3. **Dynamic Discovery**: Package names are queried live on `<TAB>` by walking upward from the cwd (or `-C / --directory` in Bash/Zsh/Fish; `$env.PWD` in Nushell) to the nearest workspace root and listing its `src/`. The marker test is generated from `WORKSPACE_ROOT_MARKER_FILE_NAMES` via [`workspace_markers.py`](../../src/drift/cli/completion/workspace_markers.py), so it always matches the CLI's own discovery ([`resolve_drift_workspace_root`](../../src/drift/utils/workspace_root.py)).
4. **Dual-Mode `new` Command**: Seamlessly accepts free-text for brand-new packages or completes existing folders in `src/` to scaffold missing configuration files.
5. **Zero-Latency Execution**: Generated shell scripts execute entirely in native shell memory, eliminating Python interpreter startup overhead during `<TAB>`.
6. **Movable Global Flags**: Options designated in `MOVABLE_GLOBAL_FLAGS` (such as `--json` and `-v/--verbose`) are supported both before and after subcommands across all shell engines and CLI backends.

---

## 2. Command Syntax & Positional Argument Taxonomy

Drift commands are categorized into **8 distinct positional argument patterns**:

| Category | Positional Pattern | Drift Commands | `<TAB>` Completion Source |
| :--- | :--- | :--- | :--- |
| **A. None** | `None` | `init`, `gc`, `repair` | Command flags only |
| **B. Optional Pkgs** | `[packages...]` | `deploy`, `status`, `diff`, `adopt`, `rollback`, `health`, `plan`, etc. | Dynamic package names from `src/` |
| **C. Required Pkgs** | `<packages...>` | `uninstall`, `enable`, `disable` | Dynamic package names from `src/` (1+) |
| **D. Pkg + Hook** | `<package> <hook>` | `hook` | Arg 1: `src/` pkg; Arg 2: lifecycle or custom hook |
| **E. Pkg + Paths** | `<package> <paths...>` | `add` | Arg 1: `src/` pkg; Arg 2+: host paths |
| **F. New / Existing** | `<package_name>` | `new` | Free-text or existing `src/` folder |
| **G. Fixed Choices** | `[topic]` / `[shell]` | `help`, `complete` | Static manual topics or shell targets |
| **H. URL + Dest** | `<git_url> [dest]` | `clone` | Arg 1: free-text URL; Arg 2: directory |

* **Positional Pattern Notes**:
  * **Category B (`[packages...]`)**: Includes `deploy`, `status`, `diff`, `adopt`, `rollback`, `health`, `plan`, `render`, `stage`, `apply`, `reverse-sync`, `render-commit`, and `install-commit`.
  * **Category F (`new`)**: Accepts either a brand-new package name (free-text) or an existing folder in `src/` to scaffold a missing `drift_package.toml`, alongside `-m/--method` (`symlink`/`copy`) and `-t/--target` (directory).

---

## 3. End-to-End System Architecture

* **Single Source of Truth**: [`src/drift/cli/schema.py`](../../src/drift/cli/schema.py) (`CommandSpec`, `OptionSpec`, `CompletionSchema`)
  * **CLI Parser Layer**:
    * [`src/drift/cli/argparse_backend.py`](../../src/drift/cli/argparse_backend.py) (`generate_argparse_parser`)
    * [`src/drift/cli/typer_backend.py`](../../src/drift/cli/typer_backend.py) (`generate_typer_app`)
    * $\rightarrow$ **Router / Dispatcher**: [`src/drift/cli/cli_handlers.py`](../../src/drift/cli/cli_handlers.py) (`DriftCLIContext & handle_*`)
    * $\rightarrow$ **Action Execution**: [`src/drift/cli/actions.py`](../../src/drift/cli/actions.py) (`execute_*`)
  * **Shell Completion Generators**:
    * [`src/drift/cli/completion/bash.py`](../../src/drift/cli/completion/bash.py) (`BashGenerator`)
    * [`src/drift/cli/completion/zsh.py`](../../src/drift/cli/completion/zsh.py) (`ZshGenerator`)
    * [`src/drift/cli/completion/fish.py`](../../src/drift/cli/completion/fish.py) (`FishGenerator`)
    * [`src/drift/cli/completion/nushell.py`](../../src/drift/cli/completion/nushell.py) (`NushellGenerator`)
    * $\rightarrow$ **Operations & Re-Export Facade**: [`src/drift/cli/completion/completion_ops.py`](../../src/drift/cli/completion/completion_ops.py) & [`src/drift/cli/completion/__init__.py`](../../src/drift/cli/completion/__init__.py) (`generate_completion_script`, `render_completion_script`, `install_completion_scripts`, `get_default_completion_path`, `detect_active_shell`)

---

## 4. The Declarative Schema Model (`src/drift/cli/schema.py`)

All completion metadata, hints, and structural relationships are encapsulated in clean Python dataclasses:

```python
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import List, Optional, Dict, Any, Sequence

class SourceType(Enum):
    NONE = auto()             # No completion / free text
    DYNAMIC_PACKAGES = auto() # Evaluates live package list (e.g. `ls src/`)
    FIXED_CHOICES = auto()    # Predefined static Choice items (e.g. hooks, topics, shells)
    FILES = auto()            # Filesystem files
    DIRECTORIES = auto()      # Filesystem directories

@dataclass(frozen=True)
class Choice:
    value: str
    description: str          # Interactive hint displayed in Zsh/Fish menus

@dataclass
class OptionSpec:
    flags: List[str]          # e.g. ["-m", "--method"]
    description: str          # Documentation hint
    takes_value: bool = False
    dest: Optional[str] = None
    default: Any = None
    type: Optional[Any] = None
    required: bool = False
    action: Optional[str] = None
    choices: List[Choice] = field(default_factory=list) # Predefined allowed values for this option
    is_directory: bool = False
    is_file: bool = False
    mutex_group: Optional[str] = None

@dataclass
class PositionalSpec:
    name: str                 # e.g. "package", "hook_name", "paths"
    description: str          # Argument description hint
    source_type: SourceType = SourceType.NONE
    choices: List[Choice] = field(default_factory=list) # Choices when source_type == FIXED_CHOICES
    nargs: Optional[str] = None
    default: Any = None
    repeatable: bool = False  # True for `packages...` or `paths...`
    required: bool = True     # False if optional (e.g. `[packages...]`)
    allow_free_text: bool = False # True for 'new' command

@dataclass
class CommandSpec:
    name: str
    description: str
    positionals: List[PositionalSpec] = field(default_factory=list)
    options: List[OptionSpec] = field(default_factory=list)
    hidden: bool = False

@dataclass
class CompletionSchema:
    cli_name: str
    description: str
    global_options: List[OptionSpec]
    commands: Dict[str, CommandSpec]
```

### Choice Registries & Movable Global Flags

```python
LIFECYCLE_HOOKS: List[Choice] = [
    Choice("probe", "Run pre-flight dynamic requirement probe"),
    Choice("prepare_source", "Run before reading source templates"),
    Choice("post_render", "Run after sandbox compilation"),
    Choice("pre_install", "Run before first-time installation"),
    Choice("post_install", "Run after successful first-time installation"),
    Choice("pre_update", "Run before update deployment"),
    Choice("post_update", "Run after successful update deployment"),
    Choice("pre_uninstall", "Run before uninstallation"),
    Choice("post_uninstall", "Run after uninstallation"),
    Choice("health", "Run runtime health check probe"),
]

HELP_TOPICS: List[Choice] = [
    Choice("overall", "High-level architectural model and loop overview"),
    Choice("package", "Package structure, directory layouts, and configuration"),
    Choice("src", "Declarative source templates and dot-prefix rules"),
    Choice("render", "Sandbox rendering zone, compilers, and DAG pipelines"),
    Choice("install", "State database mechanics, delta staging, and collision guards"),
    Choice("deploy", "End-to-end composite deployment pipeline, flags, and safeguards"),
    Choice("fcd", "Fully-Controlled Directories, wild file tracking, and adoption"),
    Choice("ignore", "PCRE ignore pattern rules and .drift_ignore mechanics"),
    Choice("drift_package.toml", "Package-level configuration reference"),
    Choice("drift_workspace.toml", "Workspace-level configuration reference"),
    Choice("workspace", "Multi-machine workflows, host profiling, and local overrides"),
    Choice("health", "Package runtime health check probes and hooks"),
    Choice("rollback", "Transactional WAL rollback recovery and auto-rollback configuration"),
    Choice("clone", "Workspace cloning, bootstrap self-healing, and legacy migration"),
    Choice("faq", "Frequently asked questions and troubleshooting guides"),
]

INSTALL_METHODS: List[Choice] = [
    Choice("symlink", "Symlink-based deployment (ideal for user dotfiles)"),
    Choice("copy", "Direct physical copy deployment (ideal for system configs)"),
]

SHELLS: List[Choice] = [
    Choice("bash", "GNU Bourne-Again Shell completion script"),
    Choice("zsh", "Z Shell completion script with rich descriptions"),
    Choice("fish", "Fish Shell declarative completion script"),
    Choice("nu", "Nushell custom completion module"),
    Choice("nushell", "Nushell custom completion module (alias)"),
]

GLOBAL_OPTIONS: List[OptionSpec] = [
    OptionSpec(["-C", "--directory"], "Run in <directory> instead of current working directory", takes_value=True, is_directory=True),
    OptionSpec(["-v", "--verbose"], "Enable verbose (DEBUG) logging output"),
    OptionSpec(["--json"], "Output results in structured machine-readable JSON format"),
    OptionSpec(["--raw-errors"], "Bypass CLI error boundary to print raw exceptions and full stack trace", dest="raw_errors"),
    OptionSpec(["--trace"], "Enable trace/debug logging and bypass CLI error boundary for full stack traces", dest="trace"),
]

MOVABLE_GLOBAL_FLAGS: List[str] = [
    "--json",
    "-v",
    "--verbose",
    "--raw-errors",
    "--trace",
]
```

---

## 5. Shell Code Generators (`src/drift/cli/completion/`)

The generator suite translates `CompletionSchema` into native shell completion scripts:

### 1. Bash Generator (`src/drift/cli/completion/bash.py`)
- Employs standard `_init_completion` and `compgen` builtins.
- Implements `_drift_packages()` helper scanning `src/` dynamically with `-C / --directory` and upward workspace root detection.
- Generates command parsing loops and positional argument tracking based on `pos_count`.

### 2. Zsh Generator (`src/drift/cli/completion/zsh.py`)
- Uses native Zsh `compsys` with `#compdef drift`, `_arguments -C -s`, and state transitions (`1: :->command`, `*:: :->args`).
- Emits dedicated choice functions (e.g. `_drift_hook_name_choices()`, `_drift_topic_choices()`) rendering multi-column interactive selection menus with colon-separated documentation (`value:Description`).

### 3. Fish Generator (`src/drift/cli/completion/fish.py`)
- Emits declarative `complete -c drift` rules with condition predicates (`__fish_use_subcommand` and `__fish_seen_subcommand_from`).
- Defines `__drift_packages` helper and registers positional completions via token counting tests (`test (count (commandline -poc)) -eq N`).

### 4. Nushell Generator (`src/drift/cli/completion/nushell.py`)
- Emits strongly-typed Nushell `export extern "drift ..."` command declarations with long and short flag bindings (`--force(-f)`).
- Defines custom completer commands (`def "nu-complete drift-packages" []`, `def "nu-complete drift-shells" []`) returning record lists with `{ value: "...", description: "..." }` for rich dropdown menus.
- Binds completers to positional parameters (`string@"nu-complete drift-packages"`).

---

## 6. User Integration & Execution (`drift complete`)

The `drift complete` command prints or directly installs compiled shell completion scripts:

### A. Automatic File Installation (`--install` / `-i`)
Automatically writes completion scripts into standard user-level XDG directories (no `sudo` required):
```bash
drift complete --install          # Installs completion scripts for all supported shells (bash, zsh, fish, nu)
drift complete nu --install       # Installs to ~/.config/nushell/completions/drift.nu
drift complete fish --install     # Installs to ~/.config/fish/completions/drift.fish
drift complete bash --install     # Installs to ~/.local/share/bash-completion/completions/drift
drift complete zsh --install      # Installs to ~/.local/share/zsh/site-functions/_drift
```

### B. Dynamic Startup Evaluation (Shell RC)
```bash
# Bash setup (~/.bashrc):
eval "$(drift complete bash)"

# Zsh setup (~/.zshrc):
eval "$(drift complete zsh)"

# Fish setup (~/.config/fish/config.fish):
drift complete fish | source

# Nushell setup (~/.config/nushell/config.nu):
use ~/.config/nushell/completions/drift.nu *

# Auto-detect from $SHELL:
drift complete

# Machine-readable JSON output:
drift complete zsh --json
drift complete --install --json
```
