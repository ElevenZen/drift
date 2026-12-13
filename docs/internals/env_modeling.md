# Drift Environment Architecture: Modeling & Implementation

## 1. Executive Overview

Drift manages configuration and runtime variables across multi-package dotfile workspaces through a strictly encapsulated, 6-tier precedence model. The system cleanly separates **data gathering**, **pure graph-based resolution**, **explicit subprocess environment passing**, and **cache-stable Merkle DAG hashing**.

This architecture eliminates ambient host pollution, ensures zero global process leakage, guarantees deterministic reproducibility across execution environments, and allows dotfiles to safely reference both auto-detected host facts and user-defined environment variables.

---

## 2. Core Domain Primitives & Modeling

The environment architecture is organized into three distinct structural layers and domain primitives:

```
Layer 3: Configuration Resolution & Interpolation Pipeline
  │   - resolve_env_configs(): Kahn's DAG topological sort across 6 tiers
  │   - interpolate_config_dict(): Full-environment string interpolation
  │
Layer 2: Platform-Aware In-Memory Dictionary Primitives
  │   - canonical_env_key(): Unix exact casing; Windows uniform `key.upper()` comparison key
  │   - merge_env_dicts() / normalize_env_dict(): Case-preserving, case-insensitive deduplicated builders
  │   - prepare_env_lookup() / get_env_value() / get_env_path_value(): Uniform platform-aware lookups
  │   - update_env_dict(): In-memory mapping updater (explicitly raises ValueError on os.environ)
  │
Layer 1: Pure Data Containers & Zero-Dependency Probes
      - SystemFacts: Low-level OS, CPU arch, distro, hostname, user, IP detection
      - SYSTEM_FACTS: In-memory process facts cache
      - EnvConfig: Quad-table container (override, secrets, default, fallback)
      - EnvImpact: Compiled precedence container (overrides, defaults, secret_keys; full_env(), restricted_env())
      - EnvResolve: Cumulative resolution container (current, effective, all_facts)
```

### 2.1 Host Facts Detection & Encapsulation ([`src/drift/utils/host_facts.py`](../../src/drift/utils/host_facts.py))

* **Zero External Dependencies**: Host facts are probed directly via POSIX `libc` ctypes (`getifaddrs`), `/etc/os-release` parsing, Python standard library platform utilities, and UDP routing sockets.
* **Probed Properties (`SystemFacts`)**:
  * `drift_os`: Normalized operating system identifier (`linux`, `darwin`, `windows`, `freebsd`).
  * `drift_arch`: Normalized CPU architecture (`x86_64`, `arm64`, `x86`).
  * `drift_distro`: Normalized distribution identifier (`ubuntu`, `arch`, `debian`, `fedora`, `macos`, `windows`).
  * `drift_hostname`: Short local machine hostname without domain suffix.
  * `drift_user`: Current login user.
  * `drift_ip_addresses`: Semicolon-delimited non-loopback, non-link-local IPv4/IPv6 addresses.
* **Process Encapsulation (`SYSTEM_FACTS`)**:
  * Facts are stored in a private module dictionary `SYSTEM_FACTS: Dict[str, str]` via [`init_system_facts()`](../../src/drift/utils/host_facts.py).
  * Ambient `os.environ` is **never polluted** at startup.
  * Standalone scripts and unit tests lazily populate the cache through [`get_cached_system_facts()`](../../src/drift/utils/host_facts.py).

### 2.2 Configuration Containers & Immutability ([`src/drift/utils/env_utils.py`](../../src/drift/utils/env_utils.py))

#### `EnvConfig` (Data Container)
Represents the 4 canonical environment tables defined in `drift_workspace.toml` or `drift_package.toml`:
* `override`: Forced overrides (Tier 1). Always takes precedence over ambient environment and defaults.
* `secrets`: Secret variables loaded from `[env.secrets]` or `config/secrets.env` (Tier 4).
* `default`: Standard workspace or package defaults (Tier 5).
* `fallback`: Low-priority fallbacks (Tier 6).

#### `EnvImpact` (Two-Phase Precedence Overlay)
Models the exact environment overlay that a configuration layer projects onto a base environment (`{**defaults, **base_env, **overrides}`) without mutating the host process:
* `overrides: Dict[str, str]`: Variables that override `base_env` (Tier 1 overrides and Tier 2 facts).
* `defaults: Dict[str, str]`: Variables that fill unset keys in `base_env` (Tier 4 secrets, Tier 5 defaults, and Tier 6 fallbacks, kept mutually disjoint from `overrides`).
* `secret_keys: FrozenSet[str]`: Keys masked in all debug logs and diagnostics.
* `declared_keys: Set[str]`: The closed union of keys explicitly declared across overrides and defaults.

#### `EnvResolve` (Resolution Pipeline Container)
Constructed by [`resolve_env_configs()`](../../src/drift/utils/env_utils.py) / `EnvResolve.create(...)`:
* `current: EnvConfig`: Environment tables resolved locally for the current layer.
* `effective: EnvConfig`: Cumulative merged tables inherited from parent layers.
* `all_facts: Mapping[str, str]`: Immutable `MappingProxyType` of Tier 2 system + package facts included in equality comparisons.
* `impact: EnvImpact`: `@cached_property` lazily compiling the two-phase impact from `effective` and `all_facts`.
* `build_impact(all_facts=None) -> EnvImpact`: Pure helper method compiling `effective` tables and explicit `all_facts` into an `EnvImpact`.

---

## 3. The 6-Tier Precedence Hierarchy

Drift enforces a 6-tier precedence hierarchy. Within each tier, **Package** configuration overrides **Workspace** configuration:

| Tier | Category | Source | Overwrites Host? | References Allowed |
| :---: | :--- | :--- | :---: | :--- |
| **Tier 1** | **Override** | `[env.override]` (Package > Workspace) | Yes (`overwrite=True`) | Can reference Tiers 2–6 |
| **Tier 2** | **Facts** | Package Facts > System Facts (`SYSTEM_FACTS`) | Yes (during resolution) | Protected; cannot be overridden by ambient env |
| **Tier 3** | **Ambient Context** | Host `os.environ` & CLI flags | Existing process state | Read-only during resolution |
| **Tier 4** | **Secrets** | `[env.secrets]` (Package > Workspace) > `[secrets]` / `secrets.env` | No (`overwrite=False`) | Can reference Tiers 2–3 + lower-layer secrets |
| **Tier 5** | **Default** | `[env.default]` (Package > Workspace) | No (`overwrite=False`) | Can reference Tiers 2–4 & Tier 6 |
| **Tier 6** | **Fallback** | `[env.fallback]` (Package > Workspace) | No (`overwrite=False`) | Can reference Tiers 2–4 |

### Topological Reference Resolution (Kahn's Algorithm)
Variables within and across tiers can dynamically reference other variables using `${VAR}` syntax. In [`resolve_env_configs()`](../../src/drift/utils/env_utils.py), sub-tables evaluate in dependency order: **Tier 4 (`secrets`) $\rightarrow$ Tier 6 (`fallback`) $\rightarrow$ Tier 5 (`default`) $\rightarrow$ Tier 1 (`override`)**.
* [`topological_sort_env()`](../../src/drift/utils/env_utils.py) builds a directed acyclic graph (DAG) of inter-variable dependencies using public helper `extract_var_refs` (also shared by the Render DAG to project built-in `internal` template env hashes).
* Detects cycles and self-references upfront, raising a structured [`ConfigError`](../../src/drift/core/exceptions.py).
* Resolves values sequentially along topological order, allowing earlier-tier variables to reference later-tier fallbacks, secrets, and ambient host variables.

---

## 4. Scoping Boundaries & Dual Environment Views

A fundamental invariant of Drift is the strict separation between **Merkle DAG Incremental Cache Hashing** and **Runtime Process / Template Interpolation**:

### 4.1 Restricted Environment (`impact.restricted_env()`)
* **Purpose**: Incremental build hashing for external render engines with `use_env = true` ([`ExpansionContext.env_node`](../../src/drift/render/render_expansion.py)); built-in `internal` templates further narrow hashing strictly to variables referenced in template text (`extract_var_refs()`) projected from `impact.full_env()`, and external engines with `use_env = false` omit env hashing entirely.
* **Behavior**: Derives a dictionary strictly restricted to `impact.declared_keys`.
* **Rationale**: If cache hashing inspected the full `os.environ`, volatile shell variables (such as `SHLVL`, `_`, `SSH_AUTH_SOCK`, `XDG_SESSION_ID`, or terminal window titles) would invalidate the render cache on every command invocation. By restricting hashing strictly to declared keys (plus ambient overrides for declared keys) — or strictly referenced keys for built-in templates — the Merkle tree remains completely stable across terminal sessions.

### 4.2 Full Environment (`impact.full_env()`)
* **Purpose**: TOML configuration string interpolation ([`interpolate_config_dict()`](../../src/drift/utils/env_utils.py)) and hook/subprocess execution.
* **Behavior**: Merges `{**defaults, **base_env, **overrides}`.
* **Rationale**: Enables users to reference common host environment variables (such as `${HOME}`, `${USER}`, `${XDG_CONFIG_HOME}`) in workspace and package configurations (e.g. `target_directory = "${HOME}/.config/app"`) without requiring redundant declarations in `[env.fallback]`.

---

## 5. End-to-End Environment Call Graph & Lifecycle

The lifecycle spans 6 operational phases:

### Phase 1: Startup & Facts Ingestion
1. **CLI Ingestion**: [`prepare_cli_environment()`](../../src/drift/cli/actions.py) invokes [`init_system_facts()`](../../src/drift/utils/host_facts.py).
2. **Probe Execution**: [`SystemFacts.probe()`](../../src/drift/utils/host_facts.py) gathers operating system, CPU architecture, distro, hostname, user, and IP addresses.
3. **In-Memory Storage**: Stored inside `SYSTEM_FACTS: Dict[str, str]`. Ambient `os.environ` remains untouched.

### Phase 2: Workspace Configuration Resolution
1. **Secrets Provider Fetch**: [`fetch_workspace_secrets()`](../../src/drift/config/secrets_config.py) parses `[secrets]` (`decrypt_command` with `%i`/`%s`, `secrets_file`, `key_file`) or falls back to `config/secrets.env` via [`read_plain_secrets_file()`](../../src/drift/utils/env_utils.py).
2. **Dynamic Workspace Hook**: [`apply_workspace_hook()`](../../src/drift/hooks/workspace_config_hook.py) compiles `real_env = merge_env_dicts(resolved_secrets, raw_secrets, os.environ, system_facts, raw_overrides)` and passes it to [`WorkspaceHookContext`](../../src/drift/hooks/workspace_config_hook.py) (which also exposes `context.get_env(key, default=None)`).
3. **Workspace Env Parsing**: [`workspace_loader.py`](../../src/drift/config/workspace_loader.py) parses `[env]` into an `EnvConfig`.
4. **DAG Resolution**: Calls [`resolve_env_configs()`](../../src/drift/utils/env_utils.py) with lower layer secrets from `[secrets]` / `config/secrets.env`.
5. **Workspace Interpolation**: Calls [`interpolate_config_dict()`](../../src/drift/utils/env_utils.py) using `resolved_env.impact.full_env()`.

### Phase 3: Package Configuration Resolution
1. **Fact Gathering**: [`WorkspaceConfig.get_drift_package_facts()`](../../src/drift/config/workspace_config.py) resolves initial package facts (`drift_package_name`, `drift_package_source_dir`, `drift_package_src_dir`, `drift_package_render_dir`, `drift_package_install_dir`, `drift_package_target_dir`, `drift_package_install_method`), and `PackageConfig._build_drift_package_facts()` refines `drift_package_target_dir` and `drift_package_install_method` after `[package]` is parsed.
2. **Dynamic Package Hook**: [`apply_package_hook()`](../../src/drift/hooks/package_config_hook.py) executes `configure_package(context)` in clean-room memory (`os.environ` remains untouched; Phase 1 template rendering passes `env_impact.full_env()` explicitly inside `EngineOutputFileNode.digest()` without mutating `os.environ`).
3. **Package Env Resolution**: [`resolve_env_configs()`](../../src/drift/utils/env_utils.py) evaluates package tables against workspace effective tables and `all_facts = {**get_cached_system_facts(), **package_facts}`.
4. **Package Interpolation**: Calls [`interpolate_config_dict()`](../../src/drift/utils/env_utils.py) using `resolved_env.impact.full_env()`.
5. **Package Model Instantiation**: Builds [`PackageConfig`](../../src/drift/config/package_config.py) containing `env_resolve`.

### Phase 4: Requirements & Probe Evaluation
1. **Declarative Host Gate (`[package.requirements]`)**: [`PackageConfig.evaluate_requirements()`](../../src/drift/config/package_config.py) invokes [`check_requirements()`](../../src/drift/config/package_requirements.py) directly against genuine cached `SystemFacts` (`os`, `arch`, `distro`, `ip`) and the unmutated host startup `os.environ` (`binary` in startup `$PATH` and non-empty `env` variables) — isolated from both ambient fact spoofing and `[env.*]` self-satisfaction.
2. **Explicit Subprocess Probe Execution**: When declarative checks pass and a `probe` hook is configured, `trigger_probe()` executes with explicit 6-tier subprocess `env=` (zero `os.environ` mutation). Unmet packages return `status == "SKIPPED"`, clean up any newly created `render/<pkg>/` stub, and are excluded from downstream staging and deployment (raising `MissingDependencyError` if required by another active package).

### Phase 5: Render Pipeline & Merkle DAG Hashing
1. **DAG Expansion & Per-Engine Hashing**: [`render_expansion.py`](../../src/drift/render/render_expansion.py) resolves each template's `env_node` via `resolve_env_node_for_engine()`: built-in `internal` (`python_envsubst`) templates project only their statically referenced `$VAR` / `${VAR}` keys (`extract_var_refs()`) from `env_impact.full_env()`; external engines with `use_env = false` omit `env_node`; external engines with `use_env = true` hash `pkg_config.env_resolve.impact.restricted_env()`.
2. **Zero-Mutation Template Expansion & Masked Debug Logs**: [`EngineOutputFileNode.digest()`](../../src/drift/render/render_dag.py) derives a local read-only `context.env_impact.full_env()` dict and `context.env_impact.secret_keys` and passes them explicitly into [`render_template_to_file(..., env=..., mask_env_keys=...)`](../../src/drift/render/render_core.py) when `engine_config.use_env` is `True` (or `env=None` when `False`), keeping process-global `os.environ` completely untouched. In `DEBUG` mode, built-in `internal` renders emit one masked `[Internal] Template vars (N used)` summary and external renders emit one masked `[External] Env diff` summary in [`run_command()`](../../src/drift/utils/process_utils.py).

### Phase 6: Stage, Install & Lifecycle Hooks
1. **Explicit Subprocess Environment Passing (Zero `os.environ` Mutation)**: [`execute_hook_spec()`](../../src/drift/hooks/lifecycle_hooks.py) and [`execute_source_hook_spec()`](../../src/drift/hooks/lifecycle_hooks.py) assemble `(base_env, secret_keys)` purely in memory via `_build_base_hook_env()` (using `spec.ctx.env_resolve.impact.full_env(os.environ)` when `HookExecFlags.load_envs` is `True`, or `normalize_env_dict(os.environ)` when `False`), resolving `SYSTEM_BINARY` commands against `get_env_path_value(env)` without ever modifying process-global `os.environ`.
2. **Lifecycle Hook Injections**: `_build_hook_runtime_envs()` overlays runtime metadata (`drift_hook="1"`, `drift_non_interactive="1"`, `drift_hook_name`, `drift_hook_tier`) plus non-interactive tool flags filtered via `canonical_env_key` against `spec.ctx.override_env_keys` into `exec_env = merge_env_dicts(base_env, env_injections)`.
3. **Consolidated Masked Debug Logging**: [`run_command()`](../../src/drift/utils/process_utils.py) invokes [`format_subprocess_env_diff()`](../../src/drift/utils/process_utils.py) when `DEBUG` logging is active, emitting a single sorted `[External] Env diff (...)` delta relative to host `os.environ` (comparing keys via `canonical_env_key`) with every key in `mask_env_keys` (`secret_keys`) redacted to `****`.
4. **Process Isolation**: Because Drift never mutates `os.environ` across config loading, template rendering, or lifecycle hook execution, no environment rollback is needed and ambient parent process state stays 100% pure even on errors or concurrent invocations.

---

## 6. Windows vs. Unix Platform Case Semantics

Because Unix process environments are strictly case-sensitive while Windows environments (`CreateProcessW` and Python's Win32 `os.environ`) are case-insensitive (and reject duplicate case-colliding keys in child environment blocks), Drift centralizes all platform environment casing logic in [`src/drift/utils/env_utils.py`](../../src/drift/utils/env_utils.py) using **case-preserving, case-insensitive deduplication** with zero `drift_*` prefix special cases:

* **Uniform Matching Key (`canonical_env_key`) + Case-Preserving Storage**:
  * **Unix (`case_insensitive=False`)**: Exact key casing is used for both matching and storage (`APP_THEME` and `app_theme` are distinct keys).
  * **Windows (`case_insensitive=True`)**: All comparisons, deduplication, lookup tables, and secret masking fold keys uniformly via `key.upper()` (no prefix exceptions). Merged dictionaries **preserve the highest-precedence layer's original key casing** and drop stale case-colliding keys — so Tier 2 built-in facts (`drift_os`, `drift_package_name`, `drift_hook`) naturally overwrite any ambient `DRIFT_OS` and stay lowercase for POSIX subshells (Git Bash / MSYS2) without special-case lowercasing, while user-defined keys keep their declared casing unless overridden by a higher-precedence layer.
* **Unified Layering, Lookups & Merkle Stability**:
  * All multi-tier merges (`EnvImpact.full_env`, `EnvImpact.restricted_env`, `build_env_impact`, `resolve_env_configs`, `apply_workspace_hook`, `execute_hook_spec`) route through `merge_env_dicts()` / `normalize_env_dict()` / `update_env_dict()`, ensuring higher-tier keys overwrite case-variant lower-tier keys cleanly on Windows (e.g., ambient `APP_THEME` beats lowercase `[env.default] app_theme`, and `[env.override] pager` suppresses Tier 2.5 `PAGER=cat`).
  * `EnvImpact.restricted_env()` projects values via `prepare_env_lookup()` while keying the output dictionary by the package/workspace's **declared key names**, keeping Render DAG Merkle hashes invariant to host casing variations on Windows.
  * All variable lookups (`python_envsubst`, `topological_sort_env`, `ExpansionContext.resolve_env_node_for_engine`, `_format_internal_template_env_log`, `PackageRequirements.check_requirements`, `WorkspaceHookContext.get_env`, `PackageHookContext.get_env`, `get_env_path_value`, and Windows `%VAR%` expansion in `expand_path`) route through `prepare_env_lookup()` + `canonical_env_key()` (or `get_env_value()`).
* **Windows Subprocess `PATH` & Shell Resolution**:
  * [`run_command()`](../../src/drift/utils/process_utils.py) passes `normalize_env_dict(env, case_insensitive=True)` when an explicit `env` dict is provided on Windows (preventing duplicate case-colliding keys in `CreateProcessW` while preserving key casing) and resolves bare shell names (`bash`, `zsh`, `fish`, `nu`, `pwsh`, `powershell`) against `get_env_path_value(env, case_insensitive=True)` before spawning, working around `CreateProcessW` searching the parent process's `PATH` instead of the child `env` dict.
* **Cross-Platform Authoring Recommendation**: Built-in Drift facts are lowercase (`drift_*`) across all OSes. For user variables passed from an external Windows shell (`os.environ`), prefer `UPPER_SNAKE_CASE` so external POSIX subshells see consistent names on both Unix and Windows, and prefer `context.get_env("...")` inside Python hooks for platform-aware lookup.

---

## 7. Architectural Guarantees & Invariants

* **Process State Purity**: Neither host fact probing, config loading, template rendering, nor lifecycle hook execution mutates process-global `os.environ` — every subprocess receives an explicit `env=` dict, and `update_env_dict()` explicitly raises `ValueError` if given `os.environ` as its target.
* **Sticky Secret-Key Masking Scope**: Every key declared in `effective.secrets` (`secrets_file`, workspace `[env.secrets]`, or package `[env.secrets]`) remains in `EnvImpact.secret_keys` and is redacted to `****` in `[Internal] Template vars` and `[External] Env diff` debug logs even when its runtime value is overridden by `[env.override]` (Tier 1), Tier 2.5 hook defaults, or ambient `os.environ` (Tier 3) — including across compiled `render/` $\to$ `install/` reloads. Non-secret keys that merely interpolate a secret value (e.g., `[env.override] AUTH = "Bearer ${SECRET}"`) are not automatically added to `secret_keys`.
* **Zero Ambient Leakage in Tests**: Test runs execute with pristine dots-only stdout (`python3 -m unittest discover -s tests`).
* **Authoritative Package Precedence**: Within Tier 2, package facts (`drift_package_*`) take precedence over system facts (`drift_*`).
* **Cache Immunity**: Terminal session variables and unrelated declared variables cannot invalidate the render cache unnecessarily because `PackageConfigNode` omits bulk env coupling, built-in `internal` templates project strictly to `extract_var_refs()`, external engines with `use_env = false` omit env hashing, and external engines with `use_env = true` bind strictly to `restricted_env()`.
* **No Legacy Compatibility Burden**: Outdated functions, compatibility shims, and `os.environ` mutation wrappers (`inject_system_facts`, `INITIAL_ENV`, `DRIFT_SYSTEM_FACT_KEYS`, `effective_dict`, `extra_facts`, `build_effective_env_dict`, `PackageContext.package_envs`, `PackageConfig.package_envs`, `EnvImpact.scope`, `env_scope`, `load_env_settings`, `unload_env_settings`, `restore_env_dict`, `normalize_windows_drift_env`) have been deleted.

---

## 8. Reference File Map

* Host Facts Detection & In-Memory Store: [`src/drift/utils/host_facts.py`](../../src/drift/utils/host_facts.py)
* Environment Parsing, Resolution & Kahn's DAG: [`src/drift/utils/env_utils.py`](../../src/drift/utils/env_utils.py)
* Workspace Configuration Model: [`src/drift/config/workspace_config.py`](../../src/drift/config/workspace_config.py)
* Workspace Loader & Interpolation: [`src/drift/config/workspace_loader.py`](../../src/drift/config/workspace_loader.py)
* Package Configuration Model: [`src/drift/config/package_config.py`](../../src/drift/config/package_config.py)
* Package Loader & Interpolation: [`src/drift/config/package_loader.py`](../../src/drift/config/package_loader.py)
* Declarative Requirements Evaluation: [`src/drift/config/package_requirements.py`](../../src/drift/config/package_requirements.py)
* Dynamic Workspace Hooks: [`src/drift/hooks/workspace_config_hook.py`](../../src/drift/hooks/workspace_config_hook.py)
* Dynamic Package Hooks: [`src/drift/hooks/package_config_hook.py`](../../src/drift/hooks/package_config_hook.py)
* Lifecycle Hook Execution: [`src/drift/hooks/lifecycle_hooks.py`](../../src/drift/hooks/lifecycle_hooks.py)
* Render DAG Hashing: [`src/drift/render/render_dag.py`](../../src/drift/render/render_dag.py)
* Core Architectural Reference: [`docs/architecture.md`](../architecture.md)
