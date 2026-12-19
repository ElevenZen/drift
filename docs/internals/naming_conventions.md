# Drift Naming Conventions: Fields, Enums, States & Schemas

This document defines the canonical naming rules across Drift's **public `--json` models**, **enums and lifecycle states**, **TOML/JSON persisted schemas**, **built-in environment variables**, and **Python domain APIs**.

New models, enum types, status labels, TOML keys, and primitive functions must follow these conventions. Intentional boundary conventions and persisted schema constraints are summarized in [Section 7](#7-intentional-boundary-exceptions--persistence-constraints).

---

## 1. Guiding Principles & Naming Boundaries

Drift distinguishes three naming boundaries, each with explicit expectations:

1. **Public Wire Contracts (`--json` output models & persisted schemas)**:
   * Favor full, self-explanatory `lower_snake_case` field names (`package`, `source_directory`, `target_directory`, `executable_path`, `step_name`, `error_message`).
   * Avoid opaque abbreviations (`pkg`, `tgt`, `rel`, `abs`, or `src_dir_to_render` / `target_base`) in new package-level serialized keys; reserve the concise `src_path` / `dst_path` pair strictly for per-file atomic `FileAction` records so file endpoints stay visually distinct from package-level `source_directory` / `target_directory` roots.
   * For **transient CLI `--json` models**, retire obsolete names cleanly without keeping alias properties or compatibility shims.
   * For **persisted on-disk schemas** (`drift_workspace.toml`, `drift_package.toml`, `install/state.toml`, `.drift/render_lock.json`), never rename keys silently without an explicit `syntax_version` plan. (Short-lived transaction WAL files `backup/<pkg>/wal/actions.json` exist only during uncommitted install/apply windows and are cleared on commit, rollback, uninstall, or GC.)
2. **User-Facing Config & CLI Interfaces**:
   * TOML keys are self-documenting, deterministic, and alias-free (`validate_known_keys` + `suggest_closest_key` guides typos).
   * Built-in `drift_*` environment variables are uniformly lowercase.
3. **Internal Python APIs**:
   * May use concise, well-established abbreviations where domain context is unambiguous (`pkg_ctx`, `src_dir`, `target_dir`, `install_pkg_dir`, `package_name`), while enforcing strict prefix and suffix semantics (`ensure_`/`assert_`/`check_`, `*Plan`/`*Result`/`*Context`/`*Options`).

---

## 2. Enums, Statuses & Persisted Lifecycle States

### 2.1 The Two-Tier Wire-Value Casing Law

Every string enum value, status tag, and state label in Drift follows a strict two-tier semantic split:

| Casing | Semantic Category | When to Use | Canonical Examples |
| :--- | :--- | :--- | :--- |
| **`UPPER_SNAKE_CASE`** | **Computed outcomes, statuses & action verbs** | Command/package execution outcomes, diagnostic audit labels, health states, declarative filesystem action verbs | `SUCCESS`, `FAILED`, `SKIPPED`, `UP_TO_DATE`, `DRIFTED`, `HEALTHY`, `CREATE_SYMLINK` |
| **`lower_snake_case`** | **Choices, persisted states & discriminators** | TOML/CLI choice values, persisted `state.toml` lifecycle phases, type/kind discriminators, pipeline step IDs | `symlink`, `copy`, `source`, `auto`, `staged`, `installed`, `internal_script`, `template_rendering` |

* **Rule of thumb**: If a value answers *"what happened / what did the audit conclude / what filesystem mutation is planned?"*, use **`UPPER_SNAKE_CASE`**. If it answers *"which mode/option was selected, which lifecycle phase is persisted on disk, or which variant/category is this record?"*, use **`lower_snake_case`**.
* **Never introduce `kebab-case`** for enums or JSON/TOML values.

### 2.2 `state` vs. `status` Semantic Distinction

Drift intentionally separates `state` from `status`:

* **`state`** (`lower_snake_case`): A **durable lifecycle phase** persisted in `install/state.toml` ([`VALID_PACKAGE_STATES`](../../src/drift/core/constants.py)) and surfaced on `PackageState.state` / `PackageStatus.state`:
  * `"staging"` — Midway staging transaction in progress (`MIDWAY_TRANSACTION_STATES`).
  * `"staged"` — Staged in `install/<pkg>/` (either never-installed on a fresh host or awaiting physical install).
  * `"installing"` — Midway host delivery transaction in progress (`MIDWAY_TRANSACTION_STATES`).
  * `"installed"` — Successfully delivered to the host target directory.
  * `"unknown"` — Read-only display fallback on `PackageStatus` when no `state.toml` entry exists.
* **`status`** (`UPPER_SNAKE_CASE`): A **computed outcome or read-only audit verdict** produced by a command, step, probe, or status axis (`"SUCCESS"`, `"FAILED"`, `"SKIPPED"`, `"CLEAN"`, `"MODIFIED"`, `"DRIFTED"`, `"HEALTHY"`, etc.).

### 2.3 Python `Enum` Implementation Rules

1. **Class Name**: Singular `PascalCase` noun (`PackageTier`, `InstallMethod`, `RollbackPolicy`, `PackageHealthStatus`, `FileActionType`, `AdoptStatus`).
2. **Base Class**:
   * Use `class Foo(str, Enum)` with `def __str__(self) -> str: return self.value` for every enum that crosses CLI, JSON, TOML, or log boundaries.
   * Use `IntEnum` for numeric process codes (`ExitCode`).
   * Use plain `Enum` with `auto()` strictly for internal-only, never-serialized dispatch enums (`SourceType` in [`src/drift/cli/schema.py`](../../src/drift/cli/schema.py)).
3. **Member Names**: Always `UPPER_SNAKE_CASE`, matching `.value.upper()` verbatim unless justified by an explicit semantic alias (`InstallMethod.DEFAULT = "symlink"`) or storage key (`RenderBucket.CONFIG = "config_hashes"`).
4. **Boundary Parsing & Exhaustiveness**:
   * Convert raw strings to enums strictly at CLI (`cli_handlers.py`), TOML (`from_dict()`), and permissive `create()` boundaries.
   * Canonical dataclass fields and internal Python APIs must accept concrete `Enum` types (never `Union[str, Enum]`), validate via `isinstance(val, EnumCls)` (remembering `(str, Enum)` values are also `str` instances), and guard **every** enum variant explicitly with a `ConfigError` / `ValueError` fallback rather than an unchecked `else`.
   * Prefer typed `(str, Enum)` over bare `str` literals when introducing new public status or mode fields.

### 2.4 Authoritative Value Catalog

#### Uppercase Outcomes, Statuses & Action Verbs

| Type / Field | Defined In | Canonical Values |
| :--- | :--- | :--- |
| Top-level command `status` | `models/*_models.py` | `SUCCESS`, `FAILED`, `UNCHANGED`, `ABORTED_DRIFT`, `DRIFT_DETECTED` |
| Per-package execution `status` | `render_models.py`, `install_models.py`, `uninstall_models.py`, `reverse_sync_models.py`, `workspace_models.py` | `SUCCESS`, `SKIPPED`, `FAILED`, `UP_TO_DATE`, `PENDING` |
| `AdoptStatus` | [`adopt_models.py`](../../src/drift/models/adopt_models.py) | `UP_TO_DATE`, `SUCCESS`, `PARTIAL`, `SKIPPED`, `FAILED` |
| `ItemAdoptOutcome` | [`adopt_models.py`](../../src/drift/models/adopt_models.py) | `ADOPTED`, `SKIPPED`, `CONFLICT` |
| `ComponentStatus` | [`workspace_models.py`](../../src/drift/models/workspace_models.py) | `GOOD`, `BROKEN`, `NOT_FOUND` |
| `PackageHealthStatus` | [`workspace_models.py`](../../src/drift/models/workspace_models.py) | `HEALTHY`, `UNHEALTHY`, `TIMEOUT`, `MISSING_HOOK`, `NO_HOOK`, `SKIPPED`, `NOT_INSTALLED`, `ERROR` |
| `PackageStatus` axes & `StatusResult.overall_status` | [`workspace_status.py`](../../src/drift/primitives/workspace_status.py) | `CLEAN`, `MODIFIED`, `DRIFTED`, `STAGED`, `NEW`, `ORPHAN`, `EMPTY`, `PENDING`, `UNKNOWN`, `BROKEN` |
| `FileActionType` | [`file_action.py`](../../src/drift/core/file_action.py) | `CREATE_SYMLINK`, `CREATE_COPY`, `CREATE_KEEP_FILE`, `UPDATE_COPY`, `UPDATE_PERMISSION`, `ENSURE_DIR`, `SKIP_IDENTICAL`, `RENDER_ITEM`, `WRITE_CONFIG`, `WRITE_CACHE`, `BACKUP_OVERWRITE`, `BACKUP_PRUNE`, `DELETE_ITEM`, `DELETE_TREE`, `INFO_MESSAGE` |

#### Lowercase Config Choices, States & Discriminators

| Type / Field | Defined In | Canonical Values |
| :--- | :--- | :--- |
| `PackageTier` | [`constants.py`](../../src/drift/core/constants.py) | `source`, `render`, `install` |
| `InstallMethod` | [`constants.py`](../../src/drift/core/constants.py) | `symlink` (`DEFAULT`), `copy` |
| `RollbackPolicy` | [`constants.py`](../../src/drift/core/constants.py) | `auto`, `always`, `never` |
| `LineEnding` | [`constants.py`](../../src/drift/core/constants.py) | `lf`, `crlf`, `preserve` |
| `DirMode` | [`constants.py`](../../src/drift/core/constants.py) | `no_dir`, `only_empty_dir`, `all_dirs` |
| `WorkspaceDiffType` | [`workspace_models.py`](../../src/drift/models/workspace_models.py) | `template`, `system`, `pending` |
| `VALID_PACKAGE_STATES` (`state.toml`) | [`constants.py`](../../src/drift/core/constants.py) | `staging`, `staged`, `installing`, `installed` (plus `unknown` display fallback) |
| `HookCommandKind` | [`hook_models.py`](../../src/drift/config/hook_models.py) | `internal_script`, `external_script`, `system_binary` |
| `BackupSubfolder` | [`constants.py`](../../src/drift/core/constants.py) | `overwritten`, `deleted`, `wal`, `stash` |
| `RenderBucket` | [`render_lock.py`](../../src/drift/render/render_lock.py) | `config_hashes`, `hook_hashes`, `payload_hashes` |
| `NextActionType` | [`deploy_models.py`](../../src/drift/models/deploy_models.py) | `none`, `fix_template`, `adopt_or_force`, `rollback`, `install_commit`, `resolve_git`, `manual_inspection` |
| `TomlEditAction` | [`toml_edit.py`](../../src/drift/utils/toml_edit.py) | `updated`, `inserted`, `unchanged` |
| `FileDiffDetail.change_type` | [`workspace_models.py`](../../src/drift/models/workspace_models.py) | `added`, `modified`, `deleted`, `renamed` |
| Deploy `step_name` (`CompletedStep`, `DeployFailure`) | [`deploy_repo.py`](../../src/drift/primitives/deploy_repo.py) | `template_rendering`, `render_commit`, `sandbox_staging`, `physical_install`, `install_commit` |
| Internal AST / parser enums | `adopt_models.py`, `toml_edit.py` | `TokenKind` (`word`, `punct`, `space`), `DiffRelation` (`tr`, `rh`), `DiffUnitType` (`equal`, `single_edit`, `single_skel_edit`, `block_edit`, `insert`, `delete`), `TomlLineKind` (`header`, `array_header`, `assignment`, `other`) |

#### Process Exit Codes (`ExitCode(IntEnum)`)

Defined in [`src/drift/core/constants.py`](../../src/drift/core/constants.py):

* `SUCCESS = 0`
* `GENERAL_ERROR = 1`
* `CONFIG_ERROR = 2`
* `DRIFT_DETECTED = 3`
* `RENDER_ERROR = 4`
* `COLLISION_ERROR = 5`
* `HEALTH_CHECK_FAILED = 6`
* `HOOK_SKIPPED = 7`

---

## 3. Public Model & `--json` Field Naming Conventions

### 3.1 Top-Level Command Result Envelopes

Every top-level `*Result` (or `*Preview`) serialized by `drift --json` follows a uniform envelope:

| Field | Type | Rule |
| :--- | :--- | :--- |
| `command` | `str` | Exact CLI subcommand name (`"deploy"`, `"plan"`, `"render"`, `"render-commit"`, `"stage"`, `"apply"`, `"install-commit"`, `"uninstall"`, `"add"`, `"new"`, `"enable"`, `"disable"`, `"status"`, `"diff"`, `"health"`, `"hook"`, `"gc"`, `"repair"`, `"rollback"`, `"adopt"`, `"reverse-sync"`, `"init"`, `"clone"`, `"complete"`, plus `"install"` guidance stub). |
| `status` | `str` / `Enum` | `UPPER_SNAKE_CASE` outcome (`"SUCCESS"`, `"FAILED"`, etc.). |
| `dry_run` | `bool` | Included on commands that support `--dry-run`. |
| `packages` / `package` | `List[...]` / `str` | `packages` on multi-package results; `package` on single-package results (`AddResourceResult`, `NewPackageResult`, `HookResult`). |
| `error_message` | `Optional[str]` | Human-readable failure summary when `status != "SUCCESS"`; `None` on success. |

### 3.2 Entity & Sub-Record Identifiers

* **Package name on public models**: Always **`package: str`** across all per-package plans, previews, statuses, and single-package results (`PackageRenderResult.package`, `PackageStagePlan.package`, `PackageInstallPlan.package`, `PackageUninstallPlan.package`, `PackageReverseSyncPlan.package`, `PackageAdoptResult.package`, `PackageDeployPreview.package`, `PackageStatus.package`, `PackageHealthResult.package`, `PackageDiffDetail.package`, `AddResourcePlan.package`, `HookResult.package`, `DeployFailure.package`).
  * Never use `name`, `pkg`, or `package_name` as the package identifier on public JSON models.
  * Reserve `package_name: str` for Python function parameters and internal context objects (`PackageContext.package_name`, `PackageHookContext.package_name`, `PackageDependencies.package_name`) where `package` would collide with `PackageSectionConfig` or a package object.
* **Pipeline steps**: Always **`step_index: int`** and **`step_name: str`** (`CompletedStep`, `DeployFailure`) — never bare `name`.
* **Hooks**: Always **`hook_name: str`**, **`tier: PackageTier`**, **`package_tier_dir: Path`**, and **`steps: List[CommandStepResult]`** (`HookResult`).
* **Generic named sub-items**: Use bare `name: str` only when no narrower domain noun exists (`RepairCheckDetail.name`, `CheckResult.name`, `RenderEngineConfig.name`, `PackageDependency.name`).

### 3.3 Hybrid Directory, File & Path Suffix Rule

Drift applies a deliberate boundary rule between full `_directory`, concise `_dir`, and concrete `_path` / `_file`:

| Suffix | Boundary & Meaning | Canonical Examples |
| :--- | :--- | :--- |
| **`*_directory`** | **TOML config keys** and **public JSON fields mirroring configured directory roots** | `source_directory`, `render_directory`, `install_directory`, `backup_directory`, `target_directory`, `default_target_directory`, `AddResourcePlan.source_directory`, `AddResourcePlan.target_directory`, `NewPackageResult.source_directory`, `PackageInstallPlan.target_directory`, `PackageStatus.target_directory`, `CloneResult.target_directory` |
| **`*_path`** | **Concrete file or executable paths** (resolved binaries, scripts, completion files, atomic `FileAction` endpoints) | `CommandStepResult.executable_path`, `PackageHealthResult.hook_path`, `InstalledCompletionEntry.path`, `FileAction.{src_path, dst_path}` |
| **`*_file`** | **Concrete configuration or data files** (especially TOML/env config references) | `NewPackageResult.config_file`, `PackageEnableResult.config_file`, `SecretsConfig.secrets_file`, `SecretsConfig.key_file`, `RenderEngineConfig.input_file`, `PackageSectionConfig.hook_file` |
| **`*_dir`** | **Internal Python contexts**, **built-in `drift_*` env vars**, and **compound package-scoped directory descriptors** | `PackageContext.{source_dir, render_dir, install_dir, target_dir, hooks_dir}`, `PackageInstallContext.{install_pkg_dir, backup_pkg_dir, target_dir}`, `$drift_package_target_dir`, `HookResult.package_tier_dir`, `BackupFileAction.backup_package_dir` |

Additional path field invariants:
* **Per-File `FileAction` Endpoints vs. Package Roots**: `FileAction.src_path` and `FileAction.dst_path` are intentionally concise canonical names for atomic per-file filesystem operations, keeping them visually distinct from package-level `source_directory` / `target_directory` attributes. Do not abbreviate package-level fields (`pkg`, `src_dir_to_render`, `target_base`).
* **Workspace Root Exclusion**: Leaf action-formatting plan/preview models (`PackageRenderResult`, `PackageStagePlan`, `PackageInstallPlan`, `PackageUninstallPlan`, `PackageReverseSyncPlan`, `AddResourcePlan`, `PackageDeployPreview`) store a required `drift_root: Path = field(repr=False, metadata={"serialize": False})` validated via `assert_valid_drift_root` so `.format_text()` is self-contained without leaking `drift_root` into `--json`. (Only `InitResult.drift_root` serializes `drift_root`, because reporting the initialized workspace path is its primary purpose.)
* **POSIX Wire Serialization**: All serialized `Path` values emit `.as_posix()` forward slashes across Linux, macOS, and Windows.

### 3.4 Errors, Diagnostics, Booleans, Collections, Counts & Units

* **Errors & Skip Reasons**:
  * Use **`error_message: Optional[str] = None`** for all serialized error text fields, paired with **`error_type: Optional[str] = None`** when exposing the exception class name (`DeployFailure`, `PackageDeployPreview`, `CommandStepResult`). Models carrying raw Python `Exception` objects (`PackageDeployPreview.error`, `CommandStepResult.error`) mark `error` with `metadata={"serialize": False}` so JSON emits only `error_message` and `error_type`.
  * Use **`skip_reason: Optional[str] = None`** when a package or operation is benignly skipped (`PackageRenderResult`, `PackageInstallResult`).
* **User Guidance**: `fix_hint`, `recommended_command`, `alternative_command`, `remedy_instructions`, `recommended_next_steps`, `recommended_next_command`.
* **Booleans**:
  * Prefer predicate prefixes: `is_*` (`is_first_time`, `is_global_deploy`, `is_drift_workspace`, `is_fatal`, `is_custom`), `has_*` (`has_changes`, `has_drift`, `has_conflict`), `can_*` (`can_skip`), `enable_*` (`enable_render`, `enable_install`), `auto_*` (`auto_rollback`), `requires_*` (`requires_rollback`).
  * Concise domain adjectives are accepted where idiomatic: `dry_run`, `list_only`, `detach_mode`, `timed_out`, `committed`, `created_file`, `enabled`, `sudo`.
* **Collections**: Plural nouns (`packages`, `actions`, `steps`, `checks`, `drifted_files`, `synced_files`, `imported_files`, `deployed_files`, `removed_files`, `hooks_to_trigger`, `target_packages`, `disabled_installed_packages`).
* **Counts & Physical Units**:
  * Integer counts end in **`_count`**: `healthy_count`, `unhealthy_count`, `skipped_count`, `deployed_files_count`.
  * Millisecond durations end in **`_ms`**: `duration_ms`, `total_duration_ms`.
  * Timeout limits in seconds use bare `timeout` / `hook_timeout` in TOML/models (and `timeout_seconds` in low-level process helpers where unit clarity helps).

---

## 4. TOML Configuration Keys & Persisted Schemas

1. **Canonical Key Shape**: `<what_you_want_to_do>_<limitation/where/when>` (e.g., `ensure_hooks_executable_in_src`, `hook_inject_non_interactive_envs`, `hook_output_encoding`, `target_directory_windows`, `default_target_directory`, `default_install_method`).
2. **Zero Aliases**: Never define TOML key, section, or platform aliases. Every config table validates against an explicit allowlist via `validate_known_keys`, guiding typos through `suggest_closest_key` (`Did you mean '...'?`).
3. **Singular / Plural Law**:
   * **Singular** whenever the field accepts a scalar or `scalar | list`: `os`, `arch`, `distro`, `binary`, `env`, `ip`, `command`, `preflight_check`, `render_command`, `input_file`.
   * **Plural** strictly when the field requires a `list` (`dependencies`, `fully_controlled_dirs`) or is a collection table (`[packages]`, `[hooks]`, `[secrets]`, `[env.secrets]`).
4. **Top-Level Schema Version Key**: Persisted configuration and metadata files use top-level **`syntax_version = 1`** (`SYNTAX_VERSION_KEY`), defined across `drift_workspace.toml`, `drift_package.toml`, `install/state.toml`, and `.drift/render_lock.json`.

---

## 5. Built-In Environment Variables (`drift_*`)

* **Case & Prefix Rule**: All Drift-injected built-in variables use **`lower_snake_case`** prefixed with `drift_<scope>_<noun>` (never `DRIFT_*` ALL_CAPS; users remain free to use any casing in `[env.*]`).
* **Three Built-In Scopes**:
  * **Host Facts** (`SYSTEM_FACTS` in [`host_facts.py`](../../src/drift/utils/host_facts.py)): `drift_os`, `drift_arch`, `drift_distro`, `drift_hostname`, `drift_user`, `drift_ip_addresses`.
  * **Package Facts** (`DRIFT_PACKAGE_FACT_KEYS` in [`constants.py`](../../src/drift/core/constants.py)): `drift_package_name`, `drift_package_source_dir`, `drift_package_src_dir`, `drift_package_render_dir`, `drift_package_install_dir`, `drift_package_target_dir`, `drift_package_install_method`.
  * **Hook Runtime Facts** ([`constants.py`](../../src/drift/core/constants.py), [`lifecycle_hooks.py`](../../src/drift/hooks/lifecycle_hooks.py)): `drift_hook`, `drift_non_interactive`, `drift_hook_name`, `drift_hook_tier`.
* **Cross-Platform Matching**: Drift preserves lowercase canonical names internally and in POSIX/built-in templates while performing case-insensitive deduplication and lookups on Windows via `canonical_env_key` / `get_env_value` (see [`env_modeling.md`](env_modeling.md)).

---

## 6. Python API & Architectural Symbol Naming

### 6.1 Model Role Suffixes

| Suffix | Role | Inherits `SerializableModel`? | Examples |
| :--- | :--- | :---: | :--- |
| **`*Options`** | Execution/behavior switches passed into primitives | No | `RenderOptions`, `StageOptions`, `InstallOptions`, `UninstallOptions`, `DeployOptions`, `AdoptOptions`, `PackageEnableOptions` |
| **`*Context`** | Resolved runtime paths, flags, and dependencies | No | `PackageContext`, `PackageInstallContext`, `PackageUninstallContext`, `PackageHookContext`, `DigestionContext`, `DeliveryInspectionContext` |
| **`*Plan`** | Pre-execution declarative actions (read-only output of `prepare_*`) | Yes (for public leaf plans) | `AddResourcePlan`, `PackageStagePlan`, `PackageInstallPlan`, `PackageUninstallPlan`, `PackageReverseSyncPlan` |
| **`*Result`** | Post-execution outcome emitted by `--json` | Yes | `DeployResult`, `RenderResult`, `StageResult`, `InstallResult`, `UninstallResult`, `AdoptResult`, `StatusResult`, `HealthResult`, `HookResult`, `CommitResult`, `InitResult` |
| **`*Preview`** | Full-cycle dry-run simulation output | Yes | `PackageDeployPreview`, `WorkspaceDeployPreview` |

### 6.2 Function Prefixes & Pipeline Verbs

* **Guards, Queries & Mutators**:
  * `ensure_*`: Mutates or creates state to guarantee a postcondition (e.g., `ensure_dir`, `ensure_git_repo`).
  * `assert_*`: Read-only precondition guard that raises on violation and returns `None` (or validated path/value) on success (e.g., `assert_valid_drift_root`, `assert_package_tier_has_config`, `assert_no_import_conflicts`).
  * `check_*`: Read-only inspection returning a value (`bool`, status, report) without raising or mutating (e.g., `check_is_absolute_path`, `check_has_compiled_package_config`, `check_is_package_rollback_eligible`).
* **Primitive Workflow Stages**:
  * `prepare_*`: Read-only pre-flight audit and plan construction (zero host/state mutations).
  * `plan_*`: Pure action/diff compiler producing declarative `FileAction` lists or `*Plan` objects.
  * `execute_*`: Side-effecting execution (or dry-run simulation) consuming a compiled `*Plan`.
  * `run_primitive_*`: Public composite entry point (`prepare_* >> execute_*`).

---

## 7. Intentional Boundary Exceptions & Persistence Constraints

All audited naming, enum casing, error-field, envelope, and `SerializableModel` outliers across Drift have been aligned with this specification (`0` remaining legacy outliers). The following design choices are **intentional permanent conventions** rather than debt:

* **Per-File Action Endpoints (`FileAction.src_path`, `FileAction.dst_path`)**: Intentionally concise atomic per-file operation fields (distinct from package-level `source_directory` / `target_directory` roots; see §3.3).
* **Command `status` vs. Audit Verdict (`StatusResult.overall_status`, `RepairResult.overall_health`)**: Both results expose top-level `status` (`"SUCCESS"` / `"FAILED"`) for command execution alongside their domain audit verdict (`overall_status` / `overall_health`, both `UPPER_SNAKE_CASE`).
* **Non-Serialized `FolderDiff.matches`**: `FolderDiff.matches` carries `metadata={"serialize": False}` so `PackageStatus.pending_changes` emits only actual deltas (`added`, `modified`, `deleted`, `permissions_differ`) in `drift status --json` while remaining accessible in Python.
* **Persisted On-Disk Schemas**: Any future key rename in `drift_workspace.toml`, `drift_package.toml`, `install/state.toml`, or `.drift/render_lock.json` requires a `syntax_version` bump plan.

---

## 8. Quick Pre-Merge Naming Checklist

Before adding or modifying any public model, enum, TOML key, or primitive helper, verify:

1. **Enum wire casing**: `UPPER_SNAKE_CASE` for outcomes/statuses/action verbs; `lower_snake_case` for choices/persisted states/discriminators; zero `kebab-case`.
2. **`state` vs. `status`**: Persisted `state.toml` lifecycle phases use `state` (`lower_snake_case`); computed verdicts use `status` (`UPPER_SNAKE_CASE`).
3. **Package & step identity**: Public JSON models use `package` (not `name`/`pkg`/`package_name`) and `step_name` (not `name`).
4. **Path suffixes & serialization**: Config/JSON directory roots use `*_directory`, files/executables use `*_path`/`*_file`, internal contexts & env vars use `*_dir`, leaf plans mark `drift_root` with `metadata={"serialize": False}`, and all serialized paths emit `.as_posix()`.
5. **Errors & collections**: New serialized error fields use `error_message` (+ optional `error_type`), counts use `*_count`, ms durations use `*_ms`, collections are plural.
6. **TOML keys**: `<action>_<scope>`, zero aliases, singular for `scalar | list`, plural strictly for mandatory lists and collection tables.
7. **Python prefixes**: `ensure_*` mutates, `assert_*` guards & raises, `check_*` inspects & returns; `prepare_*` plans read-only, `execute_*` mutates.
