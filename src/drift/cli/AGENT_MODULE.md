# `src/drift/cli/` — Layer 5 CLI Presentation, Dual Backends & Tab-Completion Module Map

## 1. Subpackage Purpose & Architectural Boundary
* **Architectural Layer**: **Layer 5 (Presentation, Command Schema, Dual Argparse/Typer Backends, Handlers & Shell Completion)**
* **Core Responsibility**: Defines the single-source-of-truth declarative CLI schema (`schema.py`), compiles both the `typer` (Rich) and `argparse` (stdlib fallback) CLI parsers from that schema, routes parsed commands through unified handlers (`cli_handlers.py`) and action executors (`actions.py`) wrapped in a standardized exit-code boundary (`error_boundary.py`), serves built-in help topics (`help_docs/`), and generates shell tab-completion scripts (`completion/`).
* **Dependency Rules**:
  * **Allowed Imports**: All lower layers ([`../utils/`](../utils/), [`../core/`](../core/), [`../models/`](../models/), [`../config/`](../config/), [`../hooks/`](../hooks/), [`../render/`](../render/), [`../primitives/`](../primitives/)).
  * **Forbidden Incoming Imports**: No module outside `src/drift/cli/` (except `src/drift/__main__.py`) may import from `src/drift/cli/`.

---

## 2. Internal Dependency Order (Bottom-Up)
1. **Declarative Schema, Logging & Help Assets**: [`schema.py`](schema.py), [`help_docs.py`](help_docs.py) (`help_docs/*.md`), [`error_boundary.py`](error_boundary.py), [`rich_logging.py`](rich_logging.py)
2. **Completion Code Generators & Operations**: [`completion/workspace_markers.py`](completion/workspace_markers.py) $\rightarrow$ [`completion/bash.py`](completion/bash.py), [`completion/zsh.py`](completion/zsh.py), [`completion/fish.py`](completion/fish.py), [`completion/nushell.py`](completion/nushell.py) $\rightarrow$ [`completion/completion_ops.py`](completion/completion_ops.py) $\rightarrow$ [`completion/__init__.py`](completion/__init__.py) (thin re-export facade)
3. **Action Executors & Unified Handlers**: [`actions.py`](actions.py) $\rightarrow$ [`cli_handlers.py`](cli_handlers.py)
4. **Dual Parser Backends & Entry Point**: [`argparse_backend.py`](argparse_backend.py), [`typer_backend.py`](typer_backend.py) $\rightarrow$ [`__init__.py`](__init__.py) (`setup_logging`, `main`)

---

## 3. Module & Public API Catalog

### [`schema.py`](schema.py) — Single Source of Truth CLI & Completion Schema
* `SourceType(Enum)`: `NONE`, `DYNAMIC_PACKAGES`, `DYNAMIC_HOOKS`, `FIXED_CHOICES`, `FILES`, `DIRECTORIES`.
* `Choice(value: str, description: str)`, `OptionSpec`, `PositionalSpec` (including `package_tier` and `extra_choices`), `CommandSpec`, `CompletionSchema`.
* `build_completion_schema() -> CompletionSchema`: Declarative registry of all global options, movable flags (`--json`, `-v/--verbose`, `--raw-errors`, `--trace`), high-level commands, and low-level primitive commands (with `hidden=True` commands such as the `install` guidance stub excluded from shell completion generators).

### [`cli_handlers.py`](cli_handlers.py) & [`actions.py`](actions.py) — Unified Command Routing & Execution
* `DriftCLIContext(directory=None, json_mode=False, use_rich=True, raw_errors=False, verbose=False)`: Frozen CLI context normalizing global flags (`-C/--directory`, `--json`, `--raw-errors`, `-v/--verbose`, `--trace`), rebinding movable subcommand flags via identity-preserving `.with_subcommand_flags(...)`, and resolving `drift_root` via `get_drift_root()` (marker-based upward walk from `get_start_dir()`, see [`utils/workspace_root.py`](../utils/workspace_root.py)). `handle_init` uses `get_start_dir()` literally.
* `handle_<command>(ctx: DriftCLIContext, ...)` in [`cli_handlers.py`](cli_handlers.py): Normalizes CLI arguments (e.g. `RollbackPolicy.from_val`, `PackageTier.from_str` tier parsing for `--from-tier` / `--from`, `parse_hook_timeout` for `health --timeout`, `--no-render` / `--with-render` mutual exclusion on `adopt`), dispatches to `actions.execute_<command>(...)`, and formats accurate per-package summaries for `handle_render` (`_format_render_summary`) and `handle_reverse_sync` (`_format_reverse_sync_summary`).
* `check_sudo_and_root(drift_root: Path) -> None` in [`actions.py`](actions.py): Enforces the CLI Sudo Guard (blocks running `drift` under `sudo` on user-owned workspaces).
* `assert_workspace_healthy(drift_root: Path, command_name: str = "diff") -> None`: Runs pre-flight workspace health checks before executing commands and raises `ConfigError` on uninitialized or broken workspaces (intentionally omitted on `drift health` and `drift repair` so diagnostic commands report issues without pre-aborting).
* `handle_enable` / `handle_disable` share `_handle_packages_enable`; `execute_packages_enable(drift_root, packages, enabled, local, dry_run, json_mode) -> PackageEnableResult` loads the config with `quiet=True` and prints `res.to_json()`, the `--dry-run` diff via `print_unified_diff(diff, use_rich)` (Rich-colored `+`/`-`/`@@`/header lines, plain fallback; Rich strips styles on non-TTY), or `res.format_text()`.
* `execute_<command>(...)` in [`actions.py`](actions.py): Loads `WorkspaceConfig`, invokes the corresponding primitive in `src/drift/primitives/`, formats Rich/text or `--json` output (including `InitResult` on `init --json` and `CommitResult` on `render-commit --json` / `install-commit --json`), and exits with the appropriate [`ExitCode`](../core/constants.py).

### [`typer_backend.py`](typer_backend.py), [`argparse_backend.py`](argparse_backend.py), [`rich_logging.py`](rich_logging.py) & [`__init__.py`](__init__.py) — Dual CLI Backends & Logging
* `UnpaddedRichHandler(RichHandler)` ([`rich_logging.py`](rich_logging.py)): Optional Rich logging handler (imported lazily by `setup_logging()`) that replaces `LogRender`'s expanded `Table.grid(expand=True)` with flat `rich.text.Text` on `Console(stderr=True, soft_wrap=True)`, eliminating right-edge space padding and terminal width cropping while preserving color-coded levels, timestamps (`omit_repeated_times`), `ReprHighlighter`, `markup=False`, and `rich_tracebacks=True`.
* `setup_logging(level: int = logging.INFO) -> None` ([`__init__.py`](__init__.py)): Re-entrantly configures root logging to `sys.stderr` via `UnpaddedRichHandler` (or stdlib `StreamHandler(sys.stderr)` when Rich is absent) using `force=True`.
* `generate_typer_app() -> typer.Typer` ([`typer_backend.py`](typer_backend.py)): Dynamically builds the Typer/Rich CLI application from `build_completion_schema()`.
* `generate_argparse_parser(schema: CompletionSchema) -> argparse.ArgumentParser` & `run_argparse_cli(argv=None) -> None` ([`argparse_backend.py`](argparse_backend.py)): Zero-dependency standard-library CLI backend compiled from the same `CompletionSchema`.
* `main(argv=None) -> None` ([`__init__.py`](__init__.py)): Entry point dispatching to Typer when installed or falling back seamlessly to `run_argparse_cli`.

### [`error_boundary.py`](error_boundary.py) & [`help_docs.py`](help_docs.py) — Error Handling & Built-in Manual
* `cli_error_boundary(json_mode: bool = False, use_rich: bool = False, raw_errors: bool = False)`: Context manager catching `DriftError` subclasses, formatting soft-wrapped error messages to `sys.stderr` (`Console(stderr=True, soft_wrap=True)` when Rich is enabled, plain fallback otherwise), and raising `SystemExit(exc.exit_code)`.
* `format_help_topics_list() -> str`, `resolve_help_topic(topic: Optional[str]) -> str`, `get_help_page(topic: Optional[str]) -> str` & `print_help_document(topic: Optional[str] = None, raw: bool = False, list_topics: bool = False) -> None`: Loads markdown manuals from [`help_docs/`](help_docs/) (`overall.md`, `quickstart.md`, `package.md`, `src.md`, `render.md`, `env.md`, `hooks.md`, `install.md`, `deploy.md`, `fcd.md`, `ignore.md`, `drift_package_toml.md`, `drift_workspace_toml.md`, `workspace.md`, `health.md`, `rollback.md`, `clone.md`, `faq.md`), supports grouped topic listing (`-l/--list`), renders on interactive TTYs via `glow -p` $\rightarrow$ Rich `Markdown` + `Console.pager` $\rightarrow$ `pydoc.pager` fallback, and prints raw Markdown on non-TTY pipes or `--raw`.

### [`completion/`](completion/) — Shell Tab-Completion Generators & Installer (`drift complete`)
* [`completion/workspace_markers.py`](completion/workspace_markers.py): Single-source-of-truth shell snippet helpers derived from `core.constants` (workspace markers, config paths, `FORBIDDEN_PACKAGE_NAMES`, `.drift/drift_package.toml`, `state.toml`).
* [`completion/bash.py`](completion/bash.py), [`completion/zsh.py`](completion/zsh.py), [`completion/fish.py`](completion/fish.py), [`completion/nushell.py`](completion/nushell.py): Schema-compiled generators supporting tier-aware dynamic package discovery (with `[workspace]` overrides, `install/state.toml`, and `DEFAULT`), read-only zero-render custom hook scanning (`DYNAMIC_HOOKS`), `mutex_group` exclusions, Bash 3.2-safe injection-free completion, Zsh dual-mode `fpath` + `eval` registration, Fish pure-Fish context helpers, and Nushell `export extern "drift"` autoload + `[context: string]` completers without hijacking `--help`.
* [`completion/completion_ops.py`](completion/completion_ops.py) (re-exported via thin [`completion/__init__.py`](completion/__init__.py) facade):
  * `generate_completion_script(shell: str, schema: Optional[CompletionSchema] = None) -> str`: Compiles native tab-completion scripts for `bash`, `zsh`, `fish`, and `nu` / `nushell` via `_resolve_shell_spec()` (canonicalizing aliases/case to `bash`/`zsh`/`fish`/`nu` and rejecting empty strings).
  * `detect_active_shell() -> str` & `get_default_completion_path(shell: str) -> Path`: Detects the active shell by prioritizing live session env vars (`NU_VERSION`, `FISH_VERSION`, `ZSH_VERSION`, `BASH_VERSION`) before login `$SHELL`, and resolves XDG/OS-aware install destinations (`BASH_COMPLETION_USER_DIR`, `XDG_DATA_HOME`, `XDG_CONFIG_HOME`, and native Nushell `autoload/drift.nu` across Linux/macOS/Windows).
  * `render_completion_script(shell=None, schema=None) -> CompletionScriptResult` & `install_completion_scripts(shell=None, schema=None) -> CompletionInstallResult` (using models from [`../models/workspace_models.py`](../models/workspace_models.py)): Typed `SerializableModel` entry points invoked by `execute_complete`, installing atomically with LF-only bytes (never following symlinks, refusing directory collisions), deduplicating canonical shells (`CANONICAL_COMPLETION_SHELLS`), and formatting dynamic Zsh (`fpath`) and Nushell (`autoload` + `source`) setup hints via `.format_text()`.

---

## 4. Local Invariants & Modification Rules
1. **Schema-First CLI Changes**: Whenever adding or modifying a CLI command, flag, or choice list, update [`schema.py`](schema.py) (`build_completion_schema`), [`cli_handlers.py`](cli_handlers.py), and [`actions.py`](actions.py) together—never hardcode divergent flags in only one backend (`typer_backend.py` or `argparse_backend.py`).
2. **Dual Backend Testing Requirement**: Every new CLI command or flag must be tested against both `main([...])` (Typer) and `run_argparse_cli([...])` (Argparse) in `tests/test_cli.py`.
3. **Sudo Workspace Guard**: All workspace-mutating or workspace-reading commands in `actions.py` must call `prepare_cli_environment(drift_root)` (which runs `check_sudo_and_root(drift_root)` and `init_system_facts()`).

---

## 5. Related Feature Docs & Targeted Tests
* **Feature Specifications**: [`docs/cli.md`](../../../docs/cli.md), [`docs/internals/tab_completion.md`](../../../docs/internals/tab_completion.md)
* **Targeted Unit Tests**:
  ```bash
  PYTHONPATH=src python3 -m unittest tests/test_cli.py
  PYTHONPATH=src python3 -m unittest tests/test_rich_logging.py
  PYTHONPATH=src python3 -m unittest tests/test_completion.py
  PYTHONPATH=src python3 -m unittest tests/test_help.py
  ```
