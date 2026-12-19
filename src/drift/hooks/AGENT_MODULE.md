# `src/drift/hooks/` — Layer 2 Hook Execution Engines Module Map

## 1. Subpackage Purpose & Architectural Boundary
* **Architectural Layer**: **Layer 2 (Python Preprocessor Hooks & Subprocess Lifecycle Hook Engines)**
* **Core Responsibility**: Executes dynamic Python configuration preprocessor hooks (`config/drift_workspace.py` and `src/<pkg>/drift_package.py`) in a zero-`os.environ`-mutation clean room, and executes subprocess lifecycle & custom hook specifications (`HookSpec` / `HookCommand` across `probe`, `prepare_source`, `post_render`, `pre_install`, `post_install`, `pre_update`, `post_update`, `pre_uninstall`, `post_uninstall`, `health`, and `[hooks.custom]`) across `source`, `render`, and `install` tiers (`PackageTier`).
* **Dependency Rules**:
  * **Allowed Imports**: [`../utils/`](../utils/), [`../core/`](../core/), [`../models/`](../models/) (`CommandStepResult`, `HookResult`), [`../config/`](../config/), and [`../render/`](../render/) (for compiling hook templates when triggered from `source`).
  * **Forbidden Imports**: Must **never** import from `primitives/` or `cli/`.

---

## 2. Internal Dependency Order (Bottom-Up)
1. **In-Memory Python Preprocessor Hooks**: [`workspace_config_hook.py`](workspace_config_hook.py), [`package_config_hook.py`](package_config_hook.py)
2. **Subprocess Lifecycle Hook Runner**: [`lifecycle_hooks.py`](lifecycle_hooks.py)
3. **Standalone CLI Hook Trigger Primitive (`drift hook`)**: [`trigger_hook.py`](trigger_hook.py)

---

## 3. Module & Public API Catalog

### [`workspace_config_hook.py`](workspace_config_hook.py) — Dynamic Python Workspace Preprocessor (`config/drift_workspace.py`)
* `WorkspaceHookContext(config, drift_root, env=..., discovered_packages=...)`: Clean-room context passed to `configure_workspace(context) -> Dict[str, Any]` with `@property` `.facts`, convenience properties `.os`, `.arch`, `.distro`, `.hostname`, `.user`, and platform-aware `.get_env(key, default=None) -> Optional[str]` (delegating to `get_env_value`).
* `apply_workspace_hook(drift_root: Path, config_dict: Dict[str, Any], secrets_file_dict: Optional[Mapping[str, str]] = None) -> Dict[str, Any]`: Validates `[workspace] hook_file` / `source_directory` and `[env.secrets]` / `[env.override]` (`is_table=True`, raising `ConfigError` on malformed values), builds an in-memory `real_env` snapshot via `merge_env_dicts` without touching `os.environ`, and returns the transformed workspace config dictionary.

### [`package_config_hook.py`](package_config_hook.py) — Dynamic Python Package Preprocessor (`src/<pkg>/drift_package.py`)
* `PackageHookContext(config, package_name, package_dir, drift_root=None, workspace_config=None, env=...)`: Clean-room context passed to `configure_package(context) -> Dict[str, Any]` with `@property` `.facts`, `.package_facts`, `.os`, `.arch`, `.distro`, `.hostname`, `.user`, and platform-aware `.get_env(key, default=None) -> Optional[str]` (delegating to `get_env_value`).
* `resolve_package_hook_path(package_dir: Path, config_dict: Dict[str, Any]) -> Optional[Path]`: Resolves `[package] hook_file` (or default `src/<pkg>/drift_package.py`) using 3-state hybrid path validation (rejecting `""`/`.` and skipping inactive foreign-OS absolute paths when `[package.requirements] os` excludes the running host OS).
* `apply_package_hook(package_dir: Path, config_dict: Dict[str, Any], workspace_config: WorkspaceConfig) -> Tuple[Dict[str, Any], Optional[Path]]`: Executes `configure_package(context)` in-memory and returns `(transformed_dict, resolved_hook_path)`.

### [`lifecycle_hooks.py`](lifecycle_hooks.py) — Subprocess Lifecycle & Custom Hook Engine
* `HookExecFlags(no_hooks=False, streaming=True, inject_non_interactive_envs=True, raise_on_error=True, load_envs=True, no_cache=False, dry_run=False, output_encoding=_default_hook_output_encoding())` & `resolve_options_hook_flags(flags=None, *, settings=None, dry_run=False, no_cache=False, fallback_no_hooks=None) -> HookExecFlags`:
  * `.with_overrides(**changes) -> HookExecFlags`: Rebinds explicit fields while preserving `self._explicit_fields | frozenset(changes)` (unlike `dataclasses.replace`, which marks all fields explicit).
  * `.resolve(flags: Optional[HookExecFlags], settings: Optional[SettingsConfig] = None, fallback=None, override=None) -> HookExecFlags`: Merges explicit flags with workspace `[settings]` defaults; `resolve_options_hook_flags` provides the shared `*Options.get_hook_flags()` helper across `RenderOptions`, `StageOptions`, `InstallOptions`, `UninstallOptions`, `AdoptOptions`, `DeployOptions`, and `plan_repo` without clobbering explicit caller flags when option booleans are `False`.
* `assert_valid_hook_file(hook_path: Optional[Path], package_name: str, hook_name: str) -> Path`: Verifies hook file exists and is a regular file (raising logged `HookMissingError(..., hook_file=hook_path)`).
* `resolve_execution_command(cmd: HookCommand, hook_name: str, env: Optional[Mapping[str, str]] = None) -> Tuple[Path, List[str]]`: Resolves a `HookCommand` (`INTERNAL_SCRIPT`, `EXTERNAL_SCRIPT`, or `SYSTEM_BINARY`) into `(executable_path, exec_cmd)`, using `get_env_path_value(env)` for explicit `PATH` binary lookup without mutating `os.environ`, handling POSIX shebang-first + extension-map fallback (`.sh`, `.bash`, `.zsh`, `.fish`, `.nu`, `.py`; raising `HookExecutionError` on non-executable files without shebang or recognized extension), Windows script interpreter resolution (`.ps1`, `.bat`, `.cmd`, `.py`, `.nu`, `.sh`, `.bash`, `.zsh`, `.fish`, `.exe`), and logged `HookBinaryMissingError` for missing `PATH` binaries.
* `_build_base_hook_env(spec: HookSpec, exec_flags: HookExecFlags) -> Tuple[Dict[str, str], FrozenSet[str]]` & `_build_hook_runtime_envs(spec: HookSpec, exec_flags: HookExecFlags) -> Dict[str, str]`: Builds the pure in-memory subprocess environment dict (all 6 tiers when `load_envs=True`, or `normalize_env_dict(os.environ)` when `False`, merged via `merge_env_dicts` with `drift_hook`, `drift_non_interactive`, `drift_hook_name`, `drift_hook_tier`, and non-interactive external vars filtered via `canonical_env_key` against `spec.ctx.override_env_keys`) and secret mask keys without mutating process-global `os.environ`.
* `_execute_single_hook_command(cmd, spec, exec_flags, remaining_timeout, env=None, mask_env_keys=()) -> CommandStepResult`: Pure single-step subprocess runner passing explicit `env` and `mask_env_keys` to `execute_hook_command` / `run_command` and returning `CommandStepResult` without raising on non-zero exit codes, timeouts, or non-executable POSIX scripts (`exit_code=126`).
* `execute_hook_spec(spec: HookSpec, flags: Optional[HookExecFlags] = None) -> HookResult`: Builds pure in-memory `(base_env, secret_keys)` via `_build_base_hook_env` (when `exec_flags.load_envs` is `True`, zero `os.environ` mutation) and sequentially executes `spec.commands` with explicit `env=exec_env` and `mask_env_keys=secret_keys`, short-circuiting on live failure (and multi-failure pre-flight error aggregation in dry-run via `_dry_run_skip_hook_spec`), assembling `HookResult(steps=...)` and delegating failure logging/raising to `_handle_hook_spec_failure` (honoring `spec.is_fatal` and `exec_flags.raise_on_error` in both live and dry-run preflight checks).
* `compile_source_hook_spec(hooks: PackageHooks, spec: HookSpec, render_cache=None, no_cache=False) -> HookSpec` & `execute_source_hook_spec(hooks: PackageHooks, spec: HookSpec, render_cache=None, flags=None) -> HookResult`: Handles dry-run gating with explicit `base_env` PATH lookup, compiles internal source hook templates via `render_hooks(..., no_cache=exec_flags.no_cache)` (using `hooks.render_sandbox(enabled=exec_flags.dry_run, render_cache=render_cache)`), and delegates execution directly to `execute_hook_spec(..., flags=exec_flags)` without mutating `os.environ`.

### [`trigger_hook.py`](trigger_hook.py) — Standalone Hook Execution (`drift hook`)
* `run_primitive_trigger_hook(workspace_config, package_name, hook_name, from_tier: Optional[PackageTier] = None, flags=None, cwd=None) -> HookResult`: Unified tier-aware hook trigger validating tier readiness via `assert_package_tier_has_config` ([`../config/package_loader.py`](../config/package_loader.py)), loading `PackageConfig.from_tier(...)` without cross-tier fallback (when `from_tier` is omitted, lifecycle hooks follow `LIFECYCLE_HOOK_DEFAULT_TIERS` — `probe`/`prepare_source` $\to$ `SOURCE`, `post_render` $\to$ `RENDER`, remaining lifecycle hooks $\to$ `INSTALL` — while custom hooks inspect staged `INSTALL` config and dispatch to `spec.default_tier`; explicit `from_tier` inspects and executes strictly in `from_tier`), and delegating execution to `pkg_config.hooks.trigger(...)`.

---

## 4. Local Invariants & Modification Rules
1. **Clean-Room Python Preprocessor Invariant**: `apply_workspace_hook` and `apply_package_hook` must **never** mutate `os.environ`. All environment variables and facts are passed strictly via `context.env`, `context.facts`, and `context.package_facts`.
2. **User-Space Execution & Tier-Default Working Directory**: Subprocess hooks always execute in user space (never prefixed with `sudo`) so all 6 tiers of subprocess environment variables (passed via explicit `env=`) are preserved, and run with `cmd.cwd` (defaulting to the compiled script directory for `INTERNAL_SCRIPT`, or the tier/target directory per `cmd.default_cwd(tier)` for `EXTERNAL_SCRIPT` and `SYSTEM_BINARY`).
3. **Hook Fatality Respect (`spec.is_fatal`)**: `execute_hook_spec` and `_handle_hook_spec_failure` propagate `spec.is_fatal` onto `HookExecutionError.is_fatal` so `install_repo.py` can distinguish fatal aborts from non-fatal post-hook warnings.

---

## 5. Related Feature Docs & Targeted Tests
* **Feature Specifications**: [`docs/internals/lifecycle_hooks.md`](../../../docs/internals/lifecycle_hooks.md), [`docs/internals/configuration_and_hooks.md`](../../../docs/internals/configuration_and_hooks.md), [`docs/internals/path_conventions.md`](../../../docs/internals/path_conventions.md), [`docs/internals/rollback_and_wal.md`](../../../docs/internals/rollback_and_wal.md)
* **Targeted Unit Tests**:
  ```bash
  PYTHONPATH=src python3 -m unittest tests/test_hook.py
  PYTHONPATH=src python3 -m unittest tests/test_package_hook.py
  PYTHONPATH=src python3 -m unittest tests/test_workspace_hook.py
  ```
