# 🪝 Lifecycle & Custom Hooks: Parsing, Pre-Flight & Execution Engine

This document specifies the requirements, domain model, cross-OS parsing and overlay algebra, pre-flight verification rules, execution engine, and high-level code architecture for Drift's **subprocess lifecycle and custom hooks** subsystem (`[hooks]`, `[hooks.windows]`, and `[hooks.custom]`).

> **Scope Boundary**:
> * **This document** covers subprocess lifecycle hooks (`probe`, `prepare_source`, `post_render`, `pre_install`, `post_install`, `pre_update`, `post_update`, `pre_uninstall`, `post_uninstall`, `health`) and user-defined custom hooks (`[hooks.custom]`).
> * **In-memory Python config preprocessors** (`config/drift_workspace.py` and `src/<pkg>/drift_package.py`) and general TOML config schemas are specified in [`configuration_and_hooks.md`](configuration_and_hooks.md).
> * **Phase 2 Merkle DAG compilation & `0o755` permission enforcement** for `drift_hooks/` templates are detailed in [`render_dag.md`](render_dag.md).
> * **WAL & batch auto-rollback mechanics** triggered by fatal installation hook failures are detailed in [`rollback_and_wal.md`](rollback_and_wal.md).

---

## 1. Requirements & Architectural Mission

### 1.1 Core Design Requirements

1. **Control-Plane Isolation (`drift_hooks/` $\to$ `.drift/hooks/`)**:
   * Package-internal hook scripts and helper files must reside exclusively inside `src/<pkg>/drift_hooks/`. Relative paths with separators pointing elsewhere inside `src/<pkg>/` are rejected at config ingestion so payload dotfiles and executable scripts never mix.
   * During Phase 2 rendering (`render_hooks`), `src/<pkg>/drift_hooks/` compiles into `render/<pkg>/.drift/hooks/` (and stages 1:1 into `install/<pkg>/.drift/hooks/`), keeping host `$HOME` / target directories free of hook scripts.
2. **Polymorphic, Multi-Step Command Composition**:
   * Every hook accepts either a single command string or an ordered `list[str]` of sequential commands mixing internal scripts (`INTERNAL_SCRIPT`), external absolute/home-expanded scripts (`EXTERNAL_SCRIPT`), and `PATH` executables (`SYSTEM_BINARY`).
   * All commands in a single `HookSpec` share one wall-clock timeout budget and emit self-contained per-step telemetry (`CommandStepResult`) aggregated into `HookResult`.
3. **Cross-OS Validation with Platform-Selective Overlay**:
   * `[hooks.windows]` and `[hooks.windows.custom]` must be **fully schema-validated on every host OS** (Linux, macOS, Windows) so typos, forbidden options, malformed quotes, or invalid Windows paths fail immediately when edited on POSIX.
   * Applying the Windows overlay happens selectively on `sys.platform == "win32"` using field-level partial merging rather than wholesale replacement.
4. **Zero-Side-Effect Pre-Flight & Dry-Run Fidelity**:
   * Batch planning (`stage`, `apply`, `uninstall`) and `--dry-run` runs must catch missing scripts, missing `PATH` binaries, unresolvable POSIX scripts, and invalid `post_uninstall` payload references before mutating the host.
   * Pre-flight validation distinguishes workflow intent (`will_install_payload`) from hook lifecycle timing rather than guessing intent from the active tier.
5. **Tier-Aware Execution & On-the-Fly Source Compilation**:
   * Source-tier execution (`probe`, `prepare_source`, or `drift hook --from source` / `drift health --from source`) transparently compiles templated `drift_hooks/` scripts into `render/<pkg>/.drift/hooks/` (or an ephemeral temporary sandbox under `--dry-run`) before invoking them.
   * Compiled tiers (`render/`, `install/`) execute directly from `.drift/hooks/` with **zero cross-tier fallback** to `src/`.
6. **Deterministic User-Space Runtime & Explicit Fatality**:
   * Hooks always run in **user space** (never wrapped in `sudo`) so all 6 tiers of Drift environment variables remain intact.
   * Non-interactive defaults (`PAGER=cat`, `CI=true`, etc.) must never clobber keys explicitly set in package `[env.override]`.
   * Installation hooks (`pre_install`, `post_install`, `pre_update`, `post_update`) carry explicit `failure_is_fatal` semantics controlling whether a failure triggers transactional batch rollback.

### 1.2 The 10 Lifecycle Events & Custom Hooks Matrix

Defined in [`src/drift/core/constants.py`](../../src/drift/core/constants.py) (`LIFECYCLE_HOOK_NAMES`, `LIFECYCLE_HOOK_DEFAULT_TIERS`, `INSTALLATION_HOOK_NAMES`, `UNINSTALL_HOOK_NAMES`, `DRY_RUN_ENABLED_HOOKS`):

| Hook Name | Default Tier | Dry-Run Active? | Payload Live? | Supports `failure_is_fatal`? | Primary Invoker |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `probe` | `SOURCE` | Yes | No | No | `PackageConfig.evaluate_requirements` (`render_package.py`) |
| `prepare_source` | `SOURCE` | Yes | No | No | `render_package.py`, `add_resource.py`, `adopt_package.py` |
| `post_render` | `RENDER` | No (pre-flight) | No | No | `render_package.py` (after Phase 3 payload DAG) |
| `pre_install` | `INSTALL` | No (pre-flight) | No | **Yes** (default `true`) | `install_repo.py` (first-time deploy, before actions) |
| `post_install` | `INSTALL` | No (pre-flight) | **Yes** | **Yes** (default `true`) | `install_repo.py` (first-time deploy, after actions) |
| `pre_update` | `INSTALL` | No (pre-flight) | Existing only | **Yes** (default `true`) | `install_repo.py` (re-deploy, before actions) |
| `post_update` | `INSTALL` | No (pre-flight) | **Yes** | **Yes** (default `true`) | `install_repo.py` (re-deploy, after actions) |
| `pre_uninstall` | `INSTALL` | No (pre-flight) | **Yes** | No | `uninstall_repo.py` (before file removal) |
| `post_uninstall` | `INSTALL` | No (pre-flight) | No (deleted) | No | `uninstall_repo.py` (after removal & backup restore) |
| `health` | `INSTALL` | No (pre-flight) | **Yes** | No | `package_health.py` (`drift health`) |
| `[hooks.custom.*]` | Configurable (default `INSTALL`) | No (pre-flight) | Yes iff `default_tier == INSTALL` | No | `trigger_hook.py` (`drift hook <pkg> <name>`) |

* **Dry-Run Policy Notes**:
  * Only `DRY_RUN_ENABLED_HOOKS = ("probe", "prepare_source")` may physically execute when `dry_run=True` (and only when `no_hooks=False`, e.g., `--with-hooks` in `drift plan` / `drift deploy --dry-run`).
  * All other hooks skip physical execution under `dry_run=True`, running pre-flight resolution checks via `_dry_run_skip_hook_spec` before returning `HookResult(status="SKIPPED")`.
* **Symlink vs. Copy Event Timing (`pre_update` / `post_update`)**:
  * Under `install_method = "copy"`, host files remain on the old revision during `pre_update` and switch during physical delivery.
  * Under `install_method = "symlink"`, staging (`render/` $\to$ `install/`) updates existing symlink targets before `pre_update` runs, while new/deleted symlinks apply between `pre_update` and `post_update`.

---

## 2. Domain & Logic Model

All hook domain objects are **pure canonical `@dataclass(frozen=True)` models** with zero `object.__setattr__` hacks and zero circular parent references. Every model self-validates on construction (`__post_init__` $\to$ pure side-effect-free `.validate()`).

### 2.1 Acyclic Ownership Graph

* [`PackageContext`](../../src/drift/config/package_context.py) (shared leaf context; **no** reference to `PackageConfig`)
  * Holds required absolute workspace paths (`source_dir`, `render_dir`, `install_dir`, `drift_root`), host `target_dir`, `render_engines: RenderEngineRegistry`, `env_resolve: EnvResolve`, `source_payload_subdir: Path`, and `enable_render: bool`.
  * Exposes `.tier_dir(tier)`, `.hooks_dir(tier)` (`source_dir / "drift_hooks"` for `SOURCE`; `tier_dir / ".drift" / "hooks"` for `RENDER`/`INSTALL`), `.override_env_keys`, and `.source_payload_dir`.
* [`PackageHooks`](../../src/drift/config/package_hooks.py) (frozen registry container)
  * Holds required `ctx: PackageContext`, `specs: MappingProxyType[str, HookSpec]`, and `tier: PackageTier = PackageTier.SOURCE`.
  * `PackageHooks.validate()` guarantees every key matches `spec.hook_name`, `spec.ctx == self.ctx`, `spec.tier == self.tier`, and every `cmd.tier == self.tier`.
  * Exposes `.get(hook_name)` for unified lifecycle + custom lookup (custom hook names are never exposed as Python attributes so arbitrary user names cannot shadow methods like `get` or `trigger`), plus one typed `@property` per lifecycle hook (`.probe`, `.prepare_source`, ..., `.health`).
* [`HookSpec`](../../src/drift/config/hook_models.py) (single event specification)
  * Holds `hook_name: str`, `commands: Tuple[HookCommand, ...]`, `tier: PackageTier`, `timeout: Optional[float]`, `is_fatal: bool`, `preflight_check: bool`, `ctx: PackageContext`, `is_custom: bool = False`, `default_tier: PackageTier = PackageTier.INSTALL`.
* [`HookCommand`](../../src/drift/config/hook_models.py) (atomic command descriptor)
  * Holds `raw: str`, `args: Tuple[str, ...]`, `kind: HookCommandKind`, `tier: PackageTier`, `ctx: PackageContext`, `cwd: Path`, plus the mutually exclusive 3-way target fields (`internal_script_relpath`, `external_path`, `binary_name`).

### 2.2 Command Classification Algebra (`HookCommandKind` & `HookCommand`)

`HookCommand` models a **3-way discriminated union** over `HookCommandKind(str, Enum)`:

| Variant (`HookCommandKind`) | Active Field (Mutually Exclusive) | Derived `script_path` (`tier_path(tier)`) | Default `cwd` (`default_cwd(tier)`) |
| :--- | :--- | :--- | :--- |
| `INTERNAL_SCRIPT` | `internal_script_relpath: Path` (strictly relative, confined inside `drift_hooks/`, not `.`) | `SOURCE`: `resolve_source_match().path` else `src/<pkg>/drift_hooks/<rel>`; `RENDER`: `render/<pkg>/.drift/hooks/<rel>`; `INSTALL`: `install/<pkg>/.drift/hooks/<rel>` | `(ctx.hooks_dir(tier) / rel).parent` (preserves relative `source ./helper.sh`) |
| `EXTERNAL_SCRIPT` | `external_path: Path` (strictly absolute `Path`) | `external_path` (identical across all tiers) | `ctx.tier_dir(tier)` (`src/<pkg>`, `render/<pkg>`, or `install/<pkg>`) |
| `SYSTEM_BINARY` | `binary_name: str` (non-empty bare name, zero `/` or `\`) | `None` (resolved at runtime via `shutil.which`) | `ctx.tier_dir(tier)` |

**Classification Rules (`HookCommand.from_tokens`)**:
1. Reject empty token lists and directory-only executable tokens (`_INVALID_DIR_EXE_TOKENS = {"~", ".", ".."}`).
2. Expand `~/` or `~\` via `expand_path(exe_token)`; otherwise wrap in `Path(exe_token)`.
3. Reject **Partially Anchored** paths via `check_is_partially_anchored_path` (e.g., Windows `/foo`, `\foo`, `C:foo` — see 3-State Path Taxonomy in [`configuration_and_hooks.md`](configuration_and_hooks.md)).
4. **Strictly Absolute Path (`check_is_absolute_path`)**:
   * Normalize with `os.path.normpath`. If inside `ctx.source_dir` (`is_relative_to`), route to `_build_internal_hook_command` (must reside strictly beneath `drift_hooks/`, else raise isolation `ConfigError`).
   * Otherwise construct `EXTERNAL_SCRIPT`.
5. **Relative Path with Path Separator (`check_has_path_separator`)**:
   * Normalize `\` $\to$ `/` and route to `_build_internal_hook_command`; any path outside `drift_hooks/<sub_rel>` (including `drift_hooks` itself or `drift_hooks/../escape.sh`) raises an isolation `ConfigError`.
6. **Bare Token (no separator)**:
   * Construct `SYSTEM_BINARY`.

> **Design Note**: `script_path` is computed dynamically via `@property` (`self.tier_path(self.tier)`), never cached as a dataclass field, so rebinding `tier` or `ctx` can never leave stale path state.

### 2.3 Canonical `HookSpec` Invariants & Split Transformers

* **Strict Canonical `timeout: Optional[float]`**:
  * `HookSpec.validate()` requires `self.timeout is None or (isinstance(self.timeout, float) and math.isfinite(self.timeout) and self.timeout > 0)`. In Python, `isinstance(True, float)` and `isinstance(10, float)` are both `False`, rejecting booleans, raw ints, NaN, infinity, zero, and negative values in a single positive predicate.
  * `HookSpec.create(...)` normalizes non-`bool` `int` values (`type(timeout) is int` $\to$ `float(timeout)`) and resolves omitted `default_tier` from `LIFECYCLE_HOOK_DEFAULT_TIERS` (or `PackageTier.INSTALL` for custom hooks).
* **Lifecycle `default_tier` Lock**: For built-in lifecycle hooks (`not is_custom`), `HookSpec.validate()` verifies `default_tier == LIFECYCLE_HOOK_DEFAULT_TIERS[hook_name]`.
* **Focused Identity-Preserving Transformers** (all short-circuit and `return self` when effective fields are unchanged):
  * `HookSpec.with_context(new_ctx, tier=None)`: Rebinds `ctx`, `tier`, and all child `HookCommand`s.
  * `HookSpec.with_overrides(tier=None, cwd=None)`: Rebinds `tier` (recomputing default `cwd` when `cwd is None`) and/or validates and applies an absolute `cwd` override.
  * `HookSpec.with_timeout(timeout: Optional[float])`: Sets a strict canonical `float` timeout or disables timeout with `None` (identity check guards `isinstance(timeout, float)` so `1 == 1.0` or `True == 1.0` never bypass validation).
  * `HookSpec.with_commands(commands: Sequence[HookCommand])`: Replaces `commands` as a canonical tuple (used by `compile_source_hook_spec`).

### 2.4 Execution Control Flags (`HookExecFlags`) & 4-Layer Precedence

Implemented in [`src/drift/hooks/lifecycle_hooks.py`](../../src/drift/hooks/lifecycle_hooks.py):

* **Fields**: `no_hooks=False`, `streaming=True`, `inject_non_interactive_envs=True`, `raise_on_error=True`, `load_envs=True`, `no_cache=False`, `dry_run=False`, `output_encoding=<locale preferred or utf-8>`.
* **Explicit-Field Tracking (`_explicit_fields`)**:
  * `HookExecFlags.__new__` records exactly which fields the caller passed explicitly.
  * `"system"` (case-insensitive) on `output_encoding` resolves to `locale.getpreferredencoding(False) or "utf-8"`; an empty string resets to default and removes `"output_encoding"` from `_explicit_fields`.
  * `.with_overrides(**changes)` merges `self.explicit_dict() | changes` so unmentioned fields stay implicit (whereas `dataclasses.replace` would mark every field explicit and break downstream layering).
* **4-Layer Resolution Ladder (`HookExecFlags.resolve`)**:
  $$\text{settings} \;<\; \text{fallback} \;<\; \text{flags (caller)} \;<\; \text{override}$$
  1. `settings`: Workspace `[settings]` values (`hook_inject_non_interactive_envs`, `hook_output_encoding`).
  2. `fallback`: Low-priority defaults (e.g., `streaming=False` in `package_health.py`, or `no_hooks` from `DeployOptions`).
  3. `flags`: Explicit user/caller overrides.
  4. `override`: Hard semantic constraints (e.g., `raise_on_error=False` in `trigger_probe` and `package_health.py`, or `dry_run=True` / `no_cache=True` from `resolve_options_hook_flags`).
* **Shared `*Options` Bridge (`resolve_options_hook_flags`)**: Used by `RenderOptions`, `StageOptions`, `InstallOptions`, `UninstallOptions`, `AdoptOptions`, `DeployOptions`, and `plan_repo` so `dry_run=False` / `no_cache=False` option defaults never clobber an explicit `HookExecFlags(dry_run=True)` passed by a caller.

### 2.5 Multi-Step Telemetry Models (`CommandStepResult` & `HookResult`)

Defined in [`src/drift/models/workspace_models.py`](../../src/drift/models/workspace_models.py):

* `CommandStepResult` (frozen): Captures `executable_path: Path`, `command: Tuple[str, ...]`, `cwd: Path`, `exit_code`, `duration_ms`, `stdout`, `stderr`, `timed_out`, and non-serialized `error: Optional[Exception]`, with `@property is_success` (`exit_code == 0 and not timed_out and error is None`), `@property error_message`, `@property error_type`, and `.to_dict()` emitting `error_message` + `error_type`.
* `HookResult(SerializableModel)`: Stores `package`, `hook_name`, `tier`, `package_tier_dir`, `status` (`"SUCCESS"` | `"SKIPPED"` | `"FAILED"`), `steps: List[CommandStepResult]`, and `error_message`. Derives `.duration_ms` (sum), `.exit_code` (last step or `0`), `.stdout` / `.stderr` (concatenated), `.timed_out` (any), `.hook_path` (`"; "`-joined POSIX `executable_path`s), and `__bool__` (`status == "SUCCESS"`).

---

## 3. Parsing, Validation & Platform Overlay Pipeline

Implemented across [`src/drift/config/hook_table_parser.py`](../../src/drift/config/hook_table_parser.py) and [`src/drift/config/hook_models.py`](../../src/drift/config/hook_models.py), invoked via `PackageHooks.from_dict(data, ctx, tier)`.

### 3.1 Supported TOML Schema & Sentinels

```toml
[hooks]
timeout = 120                 # optional positive finite number/str, or false/-1/"none"/"disable" (defaults to [settings] hook_timeout, or unlimited)
failure_is_fatal = true       # strict bool or boolean string (installation hooks only)
preflight_check = true        # strict bool or boolean string
prepare_source = "drift_hooks/prepare.sh"
post_install = ["drift_hooks/init.sh --fast", "systemctl --user daemon-reload"]

[hooks.post_update]
command = "drift_hooks/update.sh"
timeout = 30
failure_is_fatal = false      # non-fatal: commits "installed" state even on failure
preflight_check = true

[hooks.custom]
reload = "killall -HUP waybar"

[hooks.custom.build]
tier = "source"               # "source" | "render" | "install" (custom hooks only; default "install")
timeout = false               # disables timeout for this hook
command = "drift_hooks/build.sh"

[hooks.windows]
timeout = 180                 # Windows-only default override (validated on all OSes)

[hooks.windows.post_update]
timeout = 60                  # partial override: inherits `command` from [hooks.post_update]

[hooks.windows.custom]
reload = "disable"            # explicitly disables `reload` on Windows
```

* **Allowed Keys & Guards**:
  * `[hooks]` allows `LIFECYCLE_HOOK_NAMES`, `timeout`, `failure_is_fatal`, `preflight_check`, `custom`, and `windows`. `[hooks.windows]` allows the same keys minus `windows`.
  * Per-hook tables (`[hooks.<name>]`, `[hooks.custom.<name>]`, and Windows counterparts) allow `command`, `timeout`, `preflight_check`, `tier` (rejected on lifecycle hooks), and `failure_is_fatal` (rejected on custom hooks and non-installation lifecycle hooks).
  * `[hooks.custom]` and `[hooks.windows.custom]` reject platform sub-tables (`_DISALLOWED_CUSTOM_PLATFORM_NAMES = {"windows", "win", "win32", "winos"}`, guiding users to `[hooks.windows.custom]`) and reserved option/lifecycle names (`_RESERVED_CUSTOM_HOOK_NAMES`).
  * Unknown keys are checked via `validate_known_keys`, emitting `"Did you mean '...'?"` suggestions via `suggest_closest_key`.
* **Command Disable Sentinels (`_DISABLED_HOOK_KEYWORDS`)**: `None`, `""`, `"disable"`, `"disabled"` (case-insensitive), or `[]` disable a hook cleanly. Empty strings or disable keywords *inside* a command list raise `ConfigError` with 1-based command numbering (`Command #2 in hook '...'`).
* **Timeout Parsing (`parse_hook_timeout` in [`src/drift/utils/config_utils.py`](../../src/drift/utils/config_utils.py))**:
  * Disables timeout (`None`): `False`, `-1`, or case-insensitive `"false"`, `"none"`, `"disable"`, `"-1"`, `"-1.0"` (plus `None` when `allow_none=True`, used for `[settings] hook_timeout`).
  * Rejects `True`, `0`, negatives other than `-1`, `NaN`, `inf`, and non-numeric strings.

### 3.2 Single-Pass Cross-OS Tokenization & Containment

1. **Dual-Mode Tokenization (`_split_hook_command_tokens`)**:
   * `[hooks]` and `[hooks.custom]` run `shlex.split(raw_cmd, posix=True)` so POSIX escaping and inline quotes behave uniformly on every OS.
   * `[hooks.windows]` and `[hooks.windows.custom]` run `shlex.split(raw_cmd, posix=False)` followed by `_strip_outer_quotes` on each token so unquoted Windows paths like `C:\Tools\setup.ps1` and `drift_hooks\pre.ps1` keep their backslashes intact even when parsed on Linux/macOS.
2. **Cross-OS Syntax & Path Containment (`_check_raw_command_tokens_syntax`)**:
   * Runs unconditionally on every tokenized command for both `[hooks]` and `[hooks.windows]`.
   * Rejects directory tokens (`~`, `.`, `..`).
   * Accepts `~/` and `~\` home prefixes, POSIX absolute paths (when `use_posix=True`), and strictly absolute Windows paths (`PureWindowsPath`).
   * Rejects partially anchored Windows paths (`\drift_hooks\x.ps1`, `C:drift_hooks\x.ps1`).
   * For any remaining token containing `/` or `\`, normalizes via `posixpath.normpath` and requires `parts[0] == "drift_hooks"` and `len(parts) >= 2`.
3. **Zero Re-Tokenization**:
   * Validated commands are stored as `TokenizedRawCommand = Tuple[str, Tuple[str, ...]]` inside `_PartialHookEntry.commands`. When promoted into `HookSpec`, `parse_hook_commands_from_tokens` classifies the already-split tokens directly without running `shlex.split` a second time.

### 3.3 Partial Entry & Table Overlay Algebra

* **`_PartialHookEntry` Tri-State Representation**:
  * `commands: Optional[Tuple[TokenizedRawCommand, ...]]`:
    * `None` $\to$ omitted (inherit from base table during overlay).
    * `()` $\to$ explicitly disabled (suppresses an active base command).
    * non-empty tuple $\to$ active commands (replaces base commands).
  * `(timeout: Optional[float], has_timeout: bool)`: Distinguishes "explicitly disabled timeout (`None`, `has_timeout=True`)" from "omitted (`None`, `has_timeout=False`, inherit default)".
* **Partial Override Permission (`allow_partial`)**:
  * In `[hooks]` / `[hooks.custom]`, a per-hook dictionary table must specify `command`.
  * In `[hooks.windows]` / `[hooks.windows.custom]`, `allow_partial` is `True` iff the corresponding base entry in `[hooks]` has an active command (`has_active_command == True`), allowing Windows tables to override only `timeout` or `preflight_check` without repeating `command`.
* **Overlay & Promotion Order (`compile_hook_specs_from_dict`)**:
  1. `_parse_validated_hook_table` parses and validates **both** `[hooks]` (`root_parsed`) and `[hooks.windows]` (`win_parsed`).
  2. `_resolve_effective_hook_table` returns `root_parsed.overlay(win_parsed)` iff `sys.platform == "win32" and win_parsed is not None`, else `root_parsed`.
  3. Table-level defaults resolve as:
     * `effective_default_timeout`: effective table `timeout` if `has_timeout` else the optional workspace `default_timeout` (`workspace_config.settings.hook_timeout`, default `None` = unlimited).
     * `default_fatal`: effective table `failure_is_fatal` if set else `True`.
     * `default_preflight`: effective table `preflight_check` if set else `True`.
  4. Each active `_PartialHookEntry` promotes via `.to_spec(...)`:
     * Entry-level `timeout` / `preflight_check` / `failure_is_fatal` override table defaults.
     * `eff_fatal` is forced to `False` for custom hooks and non-installation lifecycle hooks.
     * `HookCommand`s are constructed directly at the target `tier` (avoiding redundant double-rebinding).

### 3.4 Multi-Error Aggregation

Every stage (`_validate_raw_hook_value`, `_parse_hook_policy_fields`, `_parse_and_tokenize_raw_hook_commands`, `_parse_hook_entry_dict`, `_parse_custom_table`, `_parse_single_level_hook_table`, `parse_hook_commands_from_tokens`, and all `.validate()` methods) uses `capture_config_error` and `partition_config_outcomes` to collect **all** independent violations before raising a single joined `ConfigError`.

---

## 4. Pre-Flight Verification & Payload Timeline Model

Implemented in [`src/drift/config/package_hooks.py`](../../src/drift/config/package_hooks.py) (`PackageHooks.check_missing_hooks`) and [`src/drift/primitives/package_assertions.py`](../../src/drift/primitives/package_assertions.py) (`assert_packages_hooks_exist`).

### 4.1 Per-Command Pre-Flight Matrix

| `HookCommandKind` | Gated by `spec.preflight_check`? | Validation Performed in `check_missing_hooks` |
| :--- | :--- | :--- |
| `INTERNAL_SCRIPT` | **No** (always checked) | `cmd.script_path` must exist and be a regular file in the active tier (`drift_hooks/` for `SOURCE`, `.drift/hooks/` for `RENDER`/`INSTALL`). |
| `EXTERNAL_SCRIPT` | **Yes** | (1) If lifecycle `post_uninstall` points into this package's own payload $\to$ **always error**. (2) If `ext_path.exists()` $\to$ must be a regular file. (3) Else if `_check_is_external_script_satisfied_by_payload` $\to$ **allowed**. (4) Else error with hint. |
| `SYSTEM_BINARY` | **Yes** | `shutil.which(binary_name, path=effective_path)` against `ctx.env_resolve.impact.full_env()` must resolve a binary, else error suggesting installation, `[package.requirements] binary`, or `preflight_check = false`. |

### 4.2 Orthogonal Payload Satisfaction Model

A package may declare an `EXTERNAL_SCRIPT` pointing to a file that the package *itself* delivers into `target_dir` (e.g., `~/.local/bin/my-reload-tool`). Whether that missing-on-disk target file is valid during pre-flight depends on **two orthogonal conditions**:

1. **Workflow Intent (`will_install_payload`)**:
   * Callers explicitly declare whether the current workflow delivers payload files (`will_install_payload=True` in `stage_repo.py` and `install_repo.py`, gated further by `metadata.package.enable_install` inside `assert_packages_hooks_exist`; `False` in `uninstall_repo.py` and standalone inspections).
   * Drift never guesses intent from `hooks.tier == PackageTier.INSTALL`, because `drift health`, `drift hook`, and `drift uninstall` also inspect `INSTALL` without deploying new payload files.
2. **Lifecycle Timeline (`_check_hook_runs_while_payload_installed`)**:
   * **Before payload delivery** (`probe`, `prepare_source`, `post_render`, `pre_install`, `pre_update`): returns `False` — newly deployed payload files are not on `target_dir` yet.
   * **While payload is live** (`_PAYLOAD_PRESENT_HOOK_NAMES = {"post_install", "post_update", "pre_uninstall", "health"}` plus custom hooks with `default_tier == PackageTier.INSTALL`): returns `True`.
   * **After payload removal** (`post_uninstall`): returns `False`, and `_check_single_command_missing` proactively rejects any `post_uninstall` external script pointing inside the package's own payload even if the file currently exists on disk (because uninstall removes the payload before `post_uninstall` executes).
3. **`dot-` Prefix Lookup Across Tiers (`_check_is_external_script_in_package_payload`)**:
   * Maps `rel_to_target = ext_path.relative_to(ctx.target_dir)` through `decode_dot_prefix(rel_to_target)` (e.g., `.config/tool` $\to$ `dot-config/tool`).
   * In `SOURCE`, checks `ctx.render_engines.find_source_file_for_rendered_names(ctx.source_payload_dir / parent, [name])` so unrendered template payloads (e.g., `dot-config/tool.envst`) satisfy the check.
   * In `RENDER` / `INSTALL`, checks `(spec.pkg_tier_dir / payload_rel).is_file()`.

---

## 5. Execution Engine, Source Compilation & Interpreter Resolution

Implemented in [`src/drift/hooks/lifecycle_hooks.py`](../../src/drift/hooks/lifecycle_hooks.py) and dispatched via `PackageHooks.trigger(...)`.

### 5.1 End-to-End Execution Pipeline

```mermaid
flowchart TD
    Trigger["PackageHooks.trigger(hook_name, cwd, flags, tier)"] --> Lookup{"spec = get(hook_name)"}
    Lookup -- "None" --> SkipMissing["Return HookResult.skipped(...)"]
    Lookup -- "HookSpec" --> Rebind["active_spec = spec.with_overrides(tier, cwd)"]
    Rebind --> TierRoute{"eff_tier?"}

    TierRoute -- "SOURCE" --> SrcExec["execute_source_hook_spec"]
    SrcExec --> SrcNoHooks{"no_hooks?"}
    SrcNoHooks -- "Yes" --> Skip1["Return SKIPPED"]
    SrcNoHooks -- "No" --> SrcDry{"dry_run and not in DRY_RUN_ENABLED_HOOKS?"}
    SrcDry -- "Yes" --> DryPreflight1["_dry_run_skip_hook_spec (base_env PATH preflight)"]
    SrcDry -- "No" --> Sandbox["Enter hooks.render_sandbox(enabled=dry_run)"]
    Sandbox --> Compile["compile_source_hook_spec -> render_hooks() -> bind INTERNAL_SCRIPT to RENDER"]
    Compile --> ExecCoreDirect

    TierRoute -- "RENDER / INSTALL" --> ExecCoreDirect["execute_hook_spec(flags)"]
    ExecCoreDirect --> CoreNoHooks{"no_hooks?"}
    CoreNoHooks -- "Yes" --> Skip2["Return SKIPPED"]
    CoreNoHooks -- "No" --> CoreEnv["_build_base_hook_env (in-memory dict, zero os.environ mutation)"]
    CoreEnv --> CoreDry{"dry_run and not in DRY_RUN_ENABLED_HOOKS?"}
    CoreDry -- "Yes" --> DryPreflight2["_dry_run_skip_hook_spec (base_env PATH preflight)"]
    CoreDry -- "No" --> RuntimeEnv["exec_env = {**base_env, **_build_hook_runtime_envs(...)}"]

    RuntimeEnv --> Loop["For each cmd in spec.commands (shared timeout countdown)"]
    Loop --> StepRun["_execute_single_hook_command -> resolve_execution_command(env) -> run_command(env, mask_env_keys)"]
    StepRun --> StepOK{"step.is_success?"}
    StepOK -- "No" --> HandleFail["_handle_hook_spec_failure (raise HookExecutionError or return FAILED)"]
    StepOK -- "Yes (more cmds)" --> Loop
    StepOK -- "Yes (all done)" --> Success["Return HookResult(status='SUCCESS', steps=steps)"]
```

### 5.2 Source-Tier On-the-Fly Compilation (`execute_source_hook_spec`)

When executing a hook in `PackageTier.SOURCE` (`probe`, `prepare_source`, `drift hook --from source`, `drift health --from source`):

1. **Preserve Custom `cwd` Overrides**: `_rebind_spec_to_source_context` rebinds `spec` to `(hooks.ctx, PackageTier.SOURCE)`, keeping any caller-supplied `cwd` override via `_rebind_command_preserving_cwd` (`has_custom_cwd = cmd.cwd != cmd.default_cwd(cmd.tier)`).
2. **Zero `os.environ` Mutation**: Dry-run preflight builds `(base_env, _)` via `_build_base_hook_env` for explicit `PATH` resolution, and live execution delegates directly to `execute_hook_spec(compiled_spec, flags=exec_flags)`.
3. **Dry-Run Sandbox Isolation (`PackageHooks.render_sandbox`)**:
   * When `dry_run=True` for a dry-run-enabled hook (`probe`, `prepare_source`), `hooks.render_sandbox(enabled=True)` creates an ephemeral `TemporaryDirectory`, rebinds `ctx.render_dir` into it, and pairs it with a fresh `RenderCache` so zero files are written to real `render/<pkg>/`.
   * When `dry_run=False`, yields `(self, render_cache or RenderCache())` directly.
4. **Template Compilation (`compile_source_hook_spec`)**:
   * Short-circuits immediately if `source_spec.internal_commands` is empty (no `render_hooks` call needed for pure `EXTERNAL_SCRIPT` / `SYSTEM_BINARY` hooks).
   * Validates every internal command's `source_path` via `assert_valid_hook_file` (raises logged `HookMissingError` if absent or not a regular file).
   * Compiles `src/<pkg>/drift_hooks/` into `<pkg_render_dir>/.drift/hooks/` via `render_hooks(..., settings=SettingsConfig(ensure_hooks_executable_in_src=False), no_cache=exec_flags.no_cache)` — ensuring compiled outputs get `0o755` without mutating `src/` permissions during ad-hoc execution.
   * Rebinds only `INTERNAL_SCRIPT` commands to `PackageTier.RENDER` via `_bind_compiled_source_command` (preserving explicit `cwd` overrides) and attaches them via `source_spec.with_commands(compiled_cmds)`.

### 5.3 Explicit Subprocess Environment Construction (`_build_base_hook_env` & `_build_hook_runtime_envs`)

Inside `execute_hook_spec`, two pure in-memory dictionary layers are merged and passed directly to `subprocess.run(env=exec_env)` without mutating process-global `os.environ`:

1. **Base Layer (`_build_base_hook_env`, gated on `exec_flags.load_envs`)**:
   * When `load_envs=True`, computes `impact.full_env(os.environ)` across all 6 environment tiers (`[env.override]` > Package/System Facts > Ambient/CLI > Secrets > `[env.default]` > `[env.fallback]`), including `drift_package_*` facts, along with `secret_keys = impact.secret_keys` for debug log redaction; when `load_envs=False`, uses `(dict(os.environ), frozenset())`.
   * `_dry_run_skip_hook_spec` and `resolve_execution_command` pass `env` explicitly into `shutil.which(..., path=get_env_path_value(env))` so `SYSTEM_BINARY` lookups reflect package-modified `PATH` without mutating `os.environ`.
2. **Runtime Hook Layer (`_build_hook_runtime_envs`, merged on top as `exec_env = {**base_env, **env_injections}`)**:
   * **Tier 2.5 Non-Interactive External Defaults** (`DEFAULT_HOOK_NON_INTERACTIVE_EXTERNAL_ENVS`: `PAGER=cat`, `GIT_PAGER=cat`, `SYSTEMD_PAGER=cat`, `BAT_PAGER=cat`, `DEBIAN_FRONTEND=noninteractive`, `CI=true`): Injected when `exec_flags.inject_non_interactive_envs=True`, filtered by `k not in spec.ctx.override_env_keys` so explicit package `[env.override]` values are **never** clobbered.
   * **Tier 2 Runtime Hook Facts** (always injected unconditionally):
     * `drift_hook = "1"`
     * `drift_non_interactive = "1"`
     * `drift_hook_name = spec.hook_name`
     * `drift_hook_tier = spec.tier.value`
   * **Consolidated Masked Debug Logging**: `run_command(..., env=exec_env, mask_env_keys=secret_keys)` emits a single `[External] Env diff (...)` DEBUG summary showing only keys added/updated/removed relative to `os.environ` with `secret_keys` redacted as `****`.

### 5.4 Cross-Platform Interpreter Resolution (`resolve_execution_command`)

* **`INTERNAL_SCRIPT` & `EXTERNAL_SCRIPT`**:
  1. Verifies file exists and is a regular file via `assert_valid_hook_file` (raises logged `HookMissingError`).
  2. Resolves interpreter via `build_hook_execution_command`:
     * **POSIX (`build_hook_execution_command_posix`)**:
       * Recognizes `_POSIX_SCRIPT_INTERPRETERS`: `.sh`/`.bash` $\to$ `("/bin/bash",)`, `.zsh` $\to$ `("/usr/bin/env", "zsh")`, `.fish` $\to$ `("/usr/bin/env", "fish")`, `.nu` $\to$ `("/usr/bin/env", "nu")`, `.py` $\to$ `(sys.executable,)`.
       * **Executable (`st_mode & 0o111`)**: Runs `[posix_hook]` directly, **unless** it has a recognized script extension and no `#!` shebang — in which case it prefixes the extension interpreter so shebang-less `.py` / `.zsh` / `.fish` / `.nu` scripts do not fall back to `/bin/sh`.
       * **Non-executable**: Honors an explicit `#!` shebang first (`_parse_shebang_args`) without mutating disk permissions, then falls back to `_POSIX_SCRIPT_INTERPRETERS`. If none match, raises `HookExecutionError` (captured by `_execute_single_hook_command` / `_preflight_check_command` as an `exit_code=126` `CommandStepResult`).
     * **Windows (`build_hook_execution_command_win32`)**:
       * `.exe` $\to$ `[win_hook]`
       * `.ps1` $\to$ `["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", win_hook]`
       * `.bat`, `.cmd` $\to$ `["cmd.exe", "/c", win_hook]`
       * `.py` $\to$ `[sys.executable, win_hook]`
       * `.nu` $\to$ `["nu.exe", win_hook]`
       * `.sh`, `.bash` $\to$ `["bash.exe", PureWindowsPath(win_hook).as_posix()]` (forward slashes prevent backslash escape corruption)
       * `.zsh` $\to$ `["zsh.exe", PureWindowsPath(win_hook).as_posix()]`
       * `.fish` $\to$ `["fish.exe", PureWindowsPath(win_hook).as_posix()]`
       * Fallback $\to$ `[win_hook]`
  3. Appends `cmd.args` to produce `(target_path, [*base_cmd, *cmd.args])`.
* **`SYSTEM_BINARY`**:
  * Resolves via `shutil.which(cmd.binary_name, path=get_env_path_value(env))` against the explicit subprocess environment; raises logged `HookBinaryMissingError` if absent.
  * On Windows, passes `resolved_bin` through `build_hook_execution_command_win32` so `.cmd` / `.bat` / `.ps1` shims on `PATH` execute cleanly; on POSIX, uses `[as_posix(resolved_bin)]`.
* **Dry-Run Template Exception (`_preflight_check_command`)**:
  * For `INTERNAL_SCRIPT` in `PackageTier.SOURCE`, if `cmd.resolve_source_match()` finds a templated source file (`src_match.engine is not None`), pre-flight verifies the template exists via `assert_valid_hook_file` rather than inspecting executable bits/extensions on the uncompiled template filename.

### 5.5 Shared Timeout Budget, Streaming & Failure Handling

* **Shared Wall-Clock Countdown**:
  * `execute_hook_spec` captures `start_time = time.perf_counter()` once before iterating `spec.commands`.
  * Before step $i$, computes `remaining_timeout = total - (time.perf_counter() - start_time)` (or `None` when `spec.timeout is None`).
  * If `remaining_timeout <= 0`, `_execute_single_hook_command` immediately returns a synthetic `CommandStepResult(exit_code=124, timed_out=True, error=TimeoutExpired(...))` without spawning step $i$.
* **Failure Exit Codes & Diagnostics (`_extract_hook_failure_details`, `_handle_hook_spec_failure`)**:
  * `subprocess.TimeoutExpired` $\to$ `exit_code = 124`, `timed_out = True`.
  * Unresolvable POSIX hook file (`HookExecutionError` during resolution) $\to$ `exit_code = 126`.
  * `subprocess.CalledProcessError` $\to$ `exit_code = exc.returncode`.
  * Stream decoding honors `exec_flags.output_encoding` via `decode_process_stream`.
  * **Short-Circuit vs. Aggregate**: Live execution short-circuits on the first failing step; dry-run pre-flight (`_dry_run_skip_hook_spec`) collects **all** failing command steps and formats diagnostics for every failure together.
  * When `exec_flags.raise_on_error=True`, logs and raises `mark_logged(HookExecutionError(..., is_fatal=spec.is_fatal, exit_code=primary_failed.exit_code))`; when `False`, returns `HookResult(status="FAILED", steps=..., error_message=...)`.

---

## 6. High-Level Code Architecture & Subsystem Integrations

### 6.1 Module Ownership Map (Bottom-Up by Dependency Layer)

| Layer | Module | Core Responsibilities |
| :--- | :--- | :--- |
| **Layer 0** | [`src/drift/utils/config_utils.py`](../../src/drift/utils/config_utils.py) | `check_is_valid_hook_timeout`, `parse_hook_timeout` |
| **Layer 1** | [`src/drift/core/constants.py`](../../src/drift/core/constants.py) | `PackageTier`, `LIFECYCLE_HOOK_NAMES`, `LIFECYCLE_HOOK_DEFAULT_TIERS`, `INSTALLATION_HOOK_NAMES`, `UNINSTALL_HOOK_NAMES`, `DRY_RUN_ENABLED_HOOKS`, `DEFAULT_HOOK_COMMON_ENVS`, `DEFAULT_HOOK_NON_INTERACTIVE_EXTERNAL_ENVS`, `ExitCode` |
| **Layer 1** | [`src/drift/core/exceptions.py`](../../src/drift/core/exceptions.py) | `HookMissingError`, `HookBinaryMissingError`, `HookExecutionError(is_fatal, exit_code)` |
| **Layer 1** | [`src/drift/models/workspace_models.py`](../../src/drift/models/workspace_models.py) | `CommandStepResult`, `HookResult`, `PackageHealthStatus`, `PackageHealthResult`, `HealthResult` |
| **Layer 2** | [`src/drift/config/package_context.py`](../../src/drift/config/package_context.py) | Acyclic `PackageContext` (`tier_dir`, `hooks_dir`, `override_env_keys`, `source_payload_dir`) |
| **Layer 2** | [`src/drift/config/hook_models.py`](../../src/drift/config/hook_models.py) | Tokenization helpers (`_split_hook_command_tokens`), `HookCommandKind`, `HookCommand`, `HookSpec` |
| **Layer 2** | [`src/drift/config/hook_table_parser.py`](../../src/drift/config/hook_table_parser.py) | Cross-OS `[hooks]` / `[hooks.windows]` / `[hooks.custom]` parser, `_PartialHookEntry`, `_ParsedHookTable`, `compile_hook_specs_from_dict` |
| **Layer 2** | [`src/drift/config/package_hooks.py`](../../src/drift/config/package_hooks.py) | `PackageHooks` registry, `render_sandbox`, `check_missing_hooks`, `trigger` & `trigger_*` facade |
| **Layer 2** | [`src/drift/hooks/lifecycle_hooks.py`](../../src/drift/hooks/lifecycle_hooks.py) | `HookExecFlags`, `resolve_options_hook_flags`, interpreter resolution, `execute_hook_spec`, `compile_source_hook_spec`, `execute_source_hook_spec` |
| **Layer 2** | [`src/drift/hooks/trigger_hook.py`](../../src/drift/hooks/trigger_hook.py) | Direct CLI hook primitive `run_primitive_trigger_hook` (`drift hook`) |
| **Layer 2–3** | [`src/drift/render/render_hooks.py`](../../src/drift/render/render_hooks.py) | Phase 2 Merkle DAG hook template compilation (`build_phase2_hooks_dag`, `render_hooks`) |
| **Layer 3–4** | [`src/drift/primitives/package_assertions.py`](../../src/drift/primitives/package_assertions.py) | Batch pre-flight guard `assert_packages_hooks_exist` |
| **Layer 3–4** | [`src/drift/primitives/package_health.py`](../../src/drift/primitives/package_health.py) | Health probe primitive `run_one_package_health_probe` / `run_primitive_health_checks` (`drift health`) |

### 6.2 Direct Trigger Primitive (`drift hook` — `trigger_hook.py`)

`run_primitive_trigger_hook(workspace_config, package_name, hook_name, from_tier=None, flags=None, cwd=None)` resolves the target tier with **zero cross-tier fallback** (`_resolve_trigger_target`):

1. **Determine `config_tier`**:
   * Explicit `from_tier` (`--from source|render|install`) $\to$ `from_tier`.
   * Omitted + lifecycle hook $\to$ `LIFECYCLE_HOOK_DEFAULT_TIERS[hook_name]` (`probe`/`prepare_source` $\to$ `SOURCE`, `post_render` $\to$ `RENDER`, all others $\to$ `INSTALL`).
   * Omitted + custom hook $\to$ `PackageTier.INSTALL`.
2. **Fail-Fast Config Load**: Verifies tier readiness via `assert_package_tier_has_config` and loads `PackageConfig.from_tier(..., dry_run=resolved_flags.dry_run)`. Raises a descriptive `ConfigError` listing configured hooks if `hook_name` is absent.
3. **Custom Hook `default_tier` Redirect**: When `from_tier` was omitted and a staged custom hook declares `tier = "source"` or `tier = "render"`, reloads `PackageConfig` strictly from `spec.default_tier` and verifies `hook_name` exists there before dispatching `pkg_config.hooks.trigger(...)`.
4. **CLI Exit Mapping**: `SKIPPED` exits with `ExitCode.HOOK_SKIPPED` (`7`); `SUCCESS` exits `0`.

### 6.3 Health Probes (`drift health` — `package_health.py`)

* Defaults to `from_tier = PackageTier.INSTALL` (switchable via `--from`), resolving flags with `fallback=HookExecFlags(streaming=False)` and `override=HookExecFlags(raise_on_error=False)`.
* Reports legacy root `drift_package.toml` in `render/` or `install/` explicitly as `PackageHealthStatus.ERROR` with a `drift repair` hint; missing config maps to `NO_HOOK` (`SOURCE`) or `NOT_INSTALLED` (`RENDER`/`INSTALL`).
* Translates primitive `timeout_override` cleanly: `None` preserves the package's configured timeout (which itself falls back to `[settings] hook_timeout`, default unlimited), while any non-`None` override (including `-1` to disable) runs through `parse_hook_timeout` and `spec.with_timeout(...)`.
* Maps `HookResult` and `HookMissingError` / `HookBinaryMissingError` into `PackageHealthStatus` (`HEALTHY`, `UNHEALTHY`, `TIMEOUT`, `MISSING_HOOK`, `NO_HOOK`, `SKIPPED`, `NOT_INSTALLED`, `ERROR`) and exits with `ExitCode.HEALTH_CHECK_FAILED` (`6`) if any probe fails.

### 6.4 Pipeline Integration Points

* **Render (`src/drift/render/render_package.py`)**:
  * Passes `env_impact` explicitly into DAG digestion (zero `os.environ` mutation) and delegates hook env construction directly to `execute_hook_spec` / `execute_source_hook_spec`.
  * Calls `pkg_config.evaluate_requirements(...)` $\to$ `trigger_probe` (`raise_on_error=False`); on cold `SKIPPED`, cleans up any newly created `render/<pkg>/` stub.
  * Calls `trigger_prepare_source`; if it returns `SUCCESS`, re-runs Phase 1 config compilation and Phase 2 `render_hooks` so dynamically generated source files and configs are picked up before Phase 3 payload rendering.
  * Calls `trigger_post_render` (in `PackageTier.RENDER`) after Phase 3 payload digestion.
* **Stage (`src/drift/primitives/stage_repo.py`) & Apply (`src/drift/primitives/install_repo.py`)**:
  * Both `prepare_stage_packages` and `prepare_install` run `assert_packages_hooks_exist(..., will_install_payload=True)` (when not `no_hooks`) before mutating `install/` or the host.
  * In `execute_package_install_impl`:
    * `pre_install` / `pre_update`: A non-fatal `HookExecutionError` (`e.is_fatal == False`) restores `state.toml` cleanly and stops without triggering rollback; a fatal error triggers batch rollback policy evaluation.
    * `post_install` / `post_update`: A non-fatal `HookExecutionError` still marks the package `"installed"` in `state.toml` so `install/` can commit cleanly; a fatal error leaves rollback eligibility active and evaluates the 3-tier `RollbackPolicy` ladder (`CLI --rollback` > `[settings] rollback` > `[package] auto_rollback`).
* **Uninstall (`src/drift/primitives/uninstall_repo.py`)**:
  * Runs `assert_packages_hooks_exist(..., hook_names=UNINSTALL_HOOK_NAMES)` (skipped under `--detach` or `no_hooks`).
  * Executes `trigger_pre_uninstall` before deleting deployed files, and `trigger_post_uninstall` after deletion and backup restoration.
* **Source-Mutating Workflows (`add_resource.py`, `adopt_package.py`)**:
  * Trigger `prepare_source` before inspecting/patching source packages, passing `prepare_source_already_triggered` through `PackageAdoptPlan` so `drift adopt` never runs `prepare_source` twice in one cycle.

---

## 7. Core Invariants & Targeted Verification

### 7.1 Invariants Checklist
1. **Zero `object.__setattr__` & Self-Validation**: `HookCommand`, `HookSpec`, and `PackageHooks` are pure canonical `@dataclass(frozen=True)` models validated on construction via pure functional `.validate()` methods.
2. **Single Tokenization & Cross-OS Validation**: `[hooks.windows]` is validated on all platforms with `posix=False`; command tokens are split once and never re-parsed during `HookSpec` promotion.
3. **Strict `drift_hooks/` Isolation**: No relative hook script path may escape `src/<pkg>/drift_hooks/`.
4. **User-Space Only & `[env.override]` Priority**: Subprocess hooks never run under `sudo`, and `DEFAULT_HOOK_NON_INTERACTIVE_EXTERNAL_ENVS` never overwrite keys in `ctx.override_env_keys`.
5. **No Cross-Tier Fallback**: `drift hook` and `drift health` load compiled configs strictly from `.drift/drift_package.toml` in the resolved tier without falling back to `src/` or legacy root `drift_package.toml`.
6. **Zero Dry-Run Mutation**: Source hooks allowed under `--dry-run` (`probe`, `prepare_source`) compile exclusively inside `PackageHooks.render_sandbox(enabled=True)`.

### 7.2 Targeted Unit Test Suites
```bash
PYTHONPATH=src python3 -m unittest tests/test_hook.py
PYTHONPATH=src python3 -m unittest tests/test_drift_hooks_isolation.py
PYTHONPATH=src python3 -m unittest tests/test_health.py
PYTHONPATH=src python3 -m unittest tests/test_config.py
PYTHONPATH=src python3 -m unittest tests/test_render_phase1_phase2.py
```
