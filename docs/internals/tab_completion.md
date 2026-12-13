# 🐚 Interactive Shell Tab-Completion Architecture & Specification

## 1. Overview & Objectives

This document specifies the technical design, command taxonomy, declarative schema model, and **compiler-based code generation architecture** for **Interactive Tab-Completions** in Drift across `bash`, `zsh`, `fish`, and `nu` / `nushell` (filtering out `hidden=True` error stubs and emitting all `--long` option aliases).

### Core Architectural Principles:
1. **Single Source of Truth (`src/drift/cli/schema.py`)**: All commands, flags, descriptions, positional patterns, tier hints, and choice registries live in a declarative Python schema. Shell scripts and CLI parser backends are compiled programmatically from this data model.
2. **Rich Interactive Hints**: Shells with interactive menu support (Zsh, Fish, and Nushell) automatically display detailed documentation descriptions for subcommands, options, and fixed/dynamic choices (e.g. lifecycle hooks, custom hooks, package tiers, rollback policies, manual topics, install methods).
3. **Context-Aware, Tier-Aware Dynamic Discovery**: Package names are queried live on `<TAB>` across all 4 shells (including Nushell via `[context: string]`):
   * Walks upward from `-C / --directory` (unquoted and `~`-expanded) or cwd to the nearest workspace root using markers generated from `WORKSPACE_ROOT_MARKER_FILE_NAMES` via [`workspace_markers.py`](../../src/drift/cli/completion/workspace_markers.py), matching [`resolve_drift_workspace_root`](../../src/drift/utils/workspace_root.py).
   * Honors `[workspace]` custom directory settings (`source_directory`, `render_directory`, `install_directory`) from `config/drift_workspace.toml` and `config/drift_workspace.local.toml`.
   * Enumerates subdirectories only and excludes `FORBIDDEN_PACKAGE_NAMES` (matching `WorkspaceConfig.get_package_names_from_dir`).
   * Routes by command tier: `source` (default), `render` (`stage`, `render-commit`), `install` + `install/state.toml` entries (`uninstall`, `rollback`, `reverse-sync`, `apply`, `install-commit`), `auto_from` (`health`, switches on `--from`), and `auto_from_all` (`hook`, unions `install` + `source` when `--from` is omitted).
   * Surfaces command-specific extra targets such as `DEFAULT` for `enable` and `disable`.
4. **Read-Only, Zero-Render Custom Hook Discovery (`SourceType.DYNAMIC_HOOKS`)**: On `drift hook <package> <TAB>`, all 4 shells always offer the 10 built-in `LIFECYCLE_HOOKS` unioned with custom hooks discovered purely read-only:
   * For compiled tiers (`install/` default or `--from render`), reads the already-compiled `.drift/drift_package.toml` (which already contains merged `.envst.toml`, `.local.toml`, and `drift_package.py` hooks).
   * For `--from source` (or pre-deploy fallback when `install/<pkg>/.drift/drift_package.toml` does not exist yet), performs a strictly read-only text scan of `src/<pkg>/drift_package*.toml` for literal identifier keys (`^[A-Za-z0-9_-]+$`) under `[hooks.custom.*]`, `[hooks.windows.custom.*]`, `[hooks.custom]`, and `custom.<name> =`, skipping unrendered template placeholders (`${...}`, `{{...}}`) without **ever** rendering templates, executing `drift_package.py`, or decrypting secrets.
5. **Dual-Mode `new` Command**: Seamlessly accepts free-text for brand-new packages or completes existing folders in `src/` to scaffold missing configuration files.
6. **Zero-Latency, Injection-Free Execution**: Generated shell scripts execute entirely in native shell memory without Python startup overhead, never invoke `compgen -W` / `eval` on untrusted filenames, and wrap Nushell I/O in `try`/`catch`.
7. **Movable Global Flags**: Options designated in `MOVABLE_GLOBAL_FLAGS` (`--json`, `-v/--verbose`, `--raw-errors`, `--trace`) are supported both before and after subcommands across all shell engines and CLI backends.

---

## 2. Command Syntax & Positional Argument Taxonomy

Drift commands are categorized into **8 distinct positional argument patterns**:

| Category | Positional Pattern | Drift Commands | `<TAB>` Completion Source |
| :--- | :--- | :--- | :--- |
| **A. None** | `None` | `init`, `gc`, `repair` | Command flags only |
| **B. Optional Pkgs** | `[packages...]` | `deploy`, `status`, `diff`, `adopt`, `plan`, `render`, `stage`, `apply`, `rollback`, `health`, `reverse-sync`, `render-commit`, `install-commit` | Tier-aware dynamic packages (`source`, `render`, `install` + `state.toml`, or `--from`) |
| **C. Required Pkgs** | `<packages...>` | `uninstall`, `enable`, `disable` | `install` + `state.toml` (`uninstall`), or `DEFAULT` + `src/` (`enable`, `disable`) |
| **D. Pkg + Hook** | `<package> <hook>` | `hook` | Arg 1: `auto_from_all` pkgs; Arg 2: `LIFECYCLE_HOOKS` + read-only `[hooks.custom*]` |
| **E. Pkg + Paths** | `<package> <paths...>` | `add` | Arg 1: `src/` pkg; Arg 2+: host paths |
| **F. New / Existing** | `<package_name>` | `new` | Free-text or existing `src/` folder |
| **G. Fixed Choices** | `[topic]` / `[shell]` | `help`, `complete` | Static manual topics or shell targets |
| **H. URL + Dest** | `<git_url> [dest]` | `clone` | Arg 1: free-text URL; Arg 2: directory |

* **Positional Pattern Notes**:
  * **Tier Routing**: `stage` and `render-commit` query `render/`; `uninstall`, `rollback`, `reverse-sync`, `apply`, and `install-commit` query `install/` unioned with `[packages.*]` from `install/state.toml`; `health` defaults to `install/` and switches on `--from`; `hook` unions `install/` and `src/` unless narrowed by `--from`.
  * **Category F (`new`)**: Accepts either a brand-new package name (free-text) or an existing folder in `src/` to scaffold a missing `drift_package.toml`, alongside `-m/--method` (`symlink`/`copy`) and `-t/--target` (directory).

---

## 3. End-to-End System Architecture

* **Single Source of Truth**: [`src/drift/cli/schema.py`](../../src/drift/cli/schema.py) (`CommandSpec`, `OptionSpec`, `PositionalSpec`, `CompletionSchema`)
  * **CLI Parser Layer**:
    * [`src/drift/cli/argparse_backend.py`](../../src/drift/cli/argparse_backend.py) (`generate_argparse_parser`)
    * [`src/drift/cli/typer_backend.py`](../../src/drift/cli/typer_backend.py) (`generate_typer_app`)
    * $\rightarrow$ **Router / Dispatcher**: [`src/drift/cli/cli_handlers.py`](../../src/drift/cli/cli_handlers.py) (`DriftCLIContext & handle_*`)
    * $\rightarrow$ **Action Execution**: [`src/drift/cli/actions.py`](../../src/drift/cli/actions.py) (`execute_*`)
  * **Shell Completion Generators**:
    * [`src/drift/cli/completion/workspace_markers.py`](../../src/drift/cli/completion/workspace_markers.py) (shared marker, layout, and forbidden-name snippets derived from `core.constants`)
    * [`src/drift/cli/completion/bash.py`](../../src/drift/cli/completion/bash.py) (`BashGenerator`)
    * [`src/drift/cli/completion/zsh.py`](../../src/drift/cli/completion/zsh.py) (`ZshGenerator`)
    * [`src/drift/cli/completion/fish.py`](../../src/drift/cli/completion/fish.py) (`FishGenerator`)
    * [`src/drift/cli/completion/nushell.py`](../../src/drift/cli/completion/nushell.py) (`NushellGenerator`)
    * $\rightarrow$ **Operations & Re-Export Facade**: [`src/drift/cli/completion/completion_ops.py`](../../src/drift/cli/completion/completion_ops.py) & [`src/drift/cli/completion/__init__.py`](../../src/drift/cli/completion/__init__.py) (`generate_completion_script`, `render_completion_script`, `install_completion_scripts`, `get_default_completion_path`, `detect_active_shell`)

---

## 4. The Declarative Schema Model (`src/drift/cli/schema.py`)

All completion metadata, hints, and structural relationships are encapsulated in Python dataclasses:

```python
class SourceType(Enum):
    NONE = auto()             # No completion / free text
    DYNAMIC_PACKAGES = auto() # Tier-aware live package list (src/render/install + state.toml)
    DYNAMIC_HOOKS = auto()    # LIFECYCLE_HOOKS unioned with read-only [hooks.custom*] scan
    FIXED_CHOICES = auto()    # Predefined static Choice items (topics, shells)
    FILES = auto()            # Filesystem files
    DIRECTORIES = auto()      # Filesystem directories

@dataclass(frozen=True)
class Choice:
    value: str
    description: str          # Interactive hint displayed in Zsh/Fish/Nushell menus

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
    choices: List[Choice] = field(default_factory=list)
    is_directory: bool = False
    is_file: bool = False
    mutex_group: Optional[str] = None

@dataclass
class PositionalSpec:
    name: str
    description: str
    source_type: SourceType = SourceType.NONE
    choices: List[Choice] = field(default_factory=list)
    nargs: Optional[str] = None
    default: Any = None
    repeatable: bool = False
    required: bool = True
    allow_free_text: bool = False
    package_tier: Optional[str] = None  # "source", "render", "install", "auto_from", "auto_from_all"
    extra_choices: List[Choice] = field(default_factory=list)  # e.g. Choice("DEFAULT", ...)
```

### Choice Registries & Movable Global Flags
* `LIFECYCLE_HOOKS`: `probe`, `prepare_source`, `post_render`, `pre_install`, `post_install`, `pre_update`, `post_update`, `pre_uninstall`, `post_uninstall`, `health`.
* `PACKAGE_TIERS`: `install`, `render`, `source`.
* `ROLLBACK_POLICIES`: `auto`, `always`, `yes`, `never`, `no`.
* `HELP_TOPICS`: `overall`, `quickstart`, `package`, `src`, `render`, `env`, `hooks`, `install`, `deploy`, `fcd`, `ignore`, `drift_package.toml`, `drift_workspace.toml`, `workspace`, `health`, `rollback`, `clone`, `faq`.
* `INSTALL_METHODS`: `symlink`, `copy`.
* `SHELLS`: `bash`, `zsh`, `fish`, `nu`, `nushell`.
* `GLOBAL_OPTIONS`: `-C/--directory`, `-v/--verbose`, `--json`, `--raw-errors`, `--trace`.
* `MOVABLE_GLOBAL_FLAGS`: `--json`, `-v`, `--verbose`, `--raw-errors`, `--trace`.

---

## 5. Shell Code Generators (`src/drift/cli/completion/`)

### 1. Bash Generator (`src/drift/cli/completion/bash.py`)
* **Injection-Free Filtering**: Never calls `compgen -W` (which evaluates word strings through shell expansion); uses pure-Bash `_drift_add_words` / `_drift_filter_stdin` and guards `compopt -o filenames` for macOS Bash 3.2 compatibility.
* **Accurate Command-Line Parsing**: Uses `_init_completion -s` when available and includes a Bash 3.2 fallback rejoining `=`-split tokens; handles `-C <dir>` / `--directory=<dir>` / `-C<dir>` before subcommand, `--opt=val`, short-flag clusters (e.g. `-vm`), `--` end-of-options, `-h`/`--help`, and `mutex_group` suppression.
* **Zero-Fork Root Walk & Read-Only Discovery**: Unquotes/`~`-expands `-C`, walks upward using `${_cur_path%/*}`, honors `[workspace]` custom directories, enumerates directories only excluding `FORBIDDEN_PACKAGE_NAMES`, merges `install/state.toml`, surfaces `DEFAULT` for `enable`/`disable`, and scans custom hooks read-only via `_drift_hooks()`.

### 2. Zsh Generator (`src/drift/cli/completion/zsh.py`)
* **Dual-Mode Registration**: Emits `#compdef drift` at line 1 for `fpath` autoloading AND a guarded footer (`if [[ "$funcstack[1]" == "_drift" ]]; then _drift "$@"; elif (( $+functions[compdef] )); then compdef _drift drift; fi`) so `eval "$(drift complete zsh)"` also registers cleanly.
* **Strict `_arguments` Specs**: Uses outer `_arguments -C -s -S -A "-*"`, captures `drift_dir` before inner subcommand `_arguments -s -S`, annotates value-taking options with `=` (long) and `+` (short), enforces `mutex_group` exclusions (e.g. `'(-t --template -s --system)-t['`), propagates `ret=1`, and escapes `\` first in `_escape_zsh_desc`.
* **Native Zsh Discovery**: Uses native glob qualifiers (`"$target_dir"/*(N/:t)`) with zero external `ls` forks, passes package names via `_wanted ... compadd -a -- pkgs` (immune to `:` in descriptions), invokes zero-arg wrapper functions (`_drift_packages_source`, `_drift_packages_enable`, `_drift_hooks`), and deduplicates choice registries.

### 3. Fish Generator (`src/drift/cli/completion/fish.py`)
* **Accurate Pure-Fish Context Helpers**: Replaces Fish's built-in `__fish_use_subcommand` / `__fish_seen_subcommand_from` / raw token counting with `__drift_subcommand`, `__drift_is_root`, `__drift_using_command`, `__drift_pos_count`, `__drift_first_pos`, `__drift_drift_dir`, `__drift_from_tier`, and `__drift_not_seen_mutex` (immune to `-C <dir>`, colliding topic/package names, and `--`).
* **Clean Quoting & Single-Rule Choice Menus**: Escapes `\`, `$`, `"` in double-quoted `-d "..."` (without corrupting `'`), emits deduplicated `__drift_choices_<name>` helper functions referenced from a single `complete -x -a "(__drift_choices_<name>)"` rule (avoiding duplicate `-d` overrides), and omits stray `-r` on positional directory rules (`clone`).

### 4. Nushell Generator (`src/drift/cli/completion/nushell.py`)
* **Native Autoload & `--help` Pass-Through**: Declares `export extern "drift"` (not `"main"`) so the generated file works directly inside Nushell's native autoload directory (`autoload/drift.nu`) and via `source`. Intentionally omits `--help(-h)` from `extern` blocks so `drift --help` and `drift <subcmd> --help` pass through to the real Drift executable.
* **Context-Aware Dynamic Completers**: All dynamic package and hook completers take `[context: string]`, tokenize and parse `-C`/`--directory`, `--from`, and `<package>`, read `[workspace]` and `install/state.toml` via native `from toml` (with read-only line-scan fallback for unrendered `.envst.toml` templates), wrap all filesystem/TOML I/O in `try`/`catch`, and use strongly-typed annotations (`: directory`, `: int`, `: number`, `...rest`).
* **Static `extern` Boundary Note**: Nushell dispatches `export extern "drift <subcmd>"` when `<subcmd>` immediately follows `drift`. Movable global flags placed *after* `<subcmd>` (e.g. `drift deploy -v <TAB>`) are fully completed; flags placed *before* `<subcmd>` match only the root `export extern "drift"`.

---

## 6. User Integration & Execution (`drift complete`)

The `drift complete` command prints or atomically installs LF-only (`\n`) shell completion scripts:

### A. Active Shell Detection (`detect_active_shell`)
When `<shell>` is omitted, Drift checks live interactive shell variables **first** (`NU_VERSION`, `FISH_VERSION`, `ZSH_VERSION`, `BASH_VERSION`), then falls back to `$SHELL`'s executable stem (e.g. `nu.exe` $\rightarrow$ `nu`), and defaults to `bash`.

### B. Automatic File Installation (`--install` / `-i`)
Writes completion scripts atomically (via temporary file + `os.replace`, never following destination symlinks, always using LF line endings) into standard XDG/OS user directories (no `sudo` required):
* **Bash**: `${BASH_COMPLETION_USER_DIR:-${XDG_DATA_HOME:-~/.local/share}/bash-completion}/completions/drift`
* **Zsh**: `${XDG_DATA_HOME:-~/.local/share}/zsh/site-functions/_drift`
* **Fish**: `${XDG_CONFIG_HOME:-~/.config}/fish/completions/drift.fish`
* **Nushell**: Native `autoload/drift.nu` (`~/.config/nushell/autoload/drift.nu` or `$XDG_CONFIG_HOME/nushell/autoload/drift.nu` on Linux, `~/Library/Application Support/nushell/autoload/drift.nu` on macOS when `XDG_CONFIG_HOME` is unset, `%APPDATA%\nushell\autoload\drift.nu` on Windows).

```bash
drift complete --install          # Installs completion scripts for all canonical shells (bash, zsh, fish, nu)
drift complete nu --install       # Installs directly into Nushell's user autoload directory
drift complete fish --install     # Installs to ~/.config/fish/completions/drift.fish
drift complete bash --install     # Installs to ~/.local/share/bash-completion/completions/drift
drift complete zsh --install      # Installs to ~/.local/share/zsh/site-functions/_drift
```

### C. Dynamic Startup Evaluation (Shell RC)
```bash
# Bash setup (~/.bashrc):
eval "$(drift complete bash)"

# Zsh setup (~/.zshrc):
eval "$(drift complete zsh)"

# Fish setup (~/.config/fish/config.fish):
drift complete fish | source

# Nushell setup (Nushell 0.99+ autoloads autoload/drift.nu automatically;
# for older Nushell versions, add to config.nu):
source "~/.config/nushell/autoload/drift.nu"

# Auto-detect active shell:
drift complete

# Machine-readable JSON output:
drift complete zsh --json
drift complete --install --json
```
