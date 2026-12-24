# `src/drift/models/` — Layer 1 Domain Data Models Module Map

## 1. Subpackage Purpose & Architectural Boundary
* **Architectural Layer**: **Layer 1 (Domain Options, Contexts, Plans & Result Models)**
* **Core Responsibility**: Houses all strongly-typed domain dataclasses (`*Options`, `*Context`, `*Plan`, status enums, and `*Result` containers) passed across primitive boundaries and serialized for CLI text/JSON output.
* **Dependency Rules**:
  * **Allowed Imports**: [`../core/`](../core/) (`constants.py`, `exceptions.py`, `file_action.py`, `folder_delivery.py`, `mixins.py`, `serialization.py`, `state_registry.py`), [`../utils/`](../utils/), [`../config/`](../config/), and [`../hooks/lifecycle_hooks.py`](../hooks/lifecycle_hooks.py) (`HookExecFlags`).
  * **Forbidden Imports**: Must **never** import from `primitives/` or `cli/`. All domain models are re-exported via [`__init__.py`](__init__.py).

---

## 2. Internal Dependency Order (Bottom-Up)
1. **Stage & Leaf Primitive Models**: [`reverse_sync_models.py`](reverse_sync_models.py), [`render_models.py`](render_models.py), [`stage_models.py`](stage_models.py), [`workspace_models.py`](workspace_models.py)
2. **Host Delivery & Adoption Models**: [`install_models.py`](install_models.py), [`uninstall_models.py`](uninstall_models.py), [`adopt_models.py`](adopt_models.py)
3. **Composite Pipeline Models**: [`deploy_models.py`](deploy_models.py) (aggregates `RenderResult`, `ReverseSyncResult`, `StageResult`, `InstallResult`, `GcResult`, and `PackageStagePlan`/`PackageInstallPlan`)

---

## 3. Module & Public API Catalog

### [`reverse_sync_models.py`](reverse_sync_models.py) — Primitive 1 (`drift reverse-sync`) Models
* `PackageReverseSyncPlan(package, drift_root, ...)`: Per-package reverse-sync action plan requiring `drift_root: Path` (omitted from JSON) with `.has_changes` and self-contained `.format_text(verbose=False)`.
* `ReverseSyncPlan(plans: List[PackageReverseSyncPlan])`: Batch reverse-sync plan.
* `PackageReverseSyncResult` & `ReverseSyncResult`: Execution results tracking synced packages and file action counts.

### [`render_models.py`](render_models.py) — Primitive 2 (`drift render`) Models
* `RenderOptions(no_cache=False, dry_run=False, silent=False, flags=None)`: Controls sandbox compilation and hook execution (`get_hook_flags(settings)`).
* `PackageRenderResult(package, drift_root, status="SUCCESS", actions=(), ...)`: Single-package render outcome requiring `drift_root: Path` (omitted from JSON) with self-contained `.format_text(verbose=False)`.
* `RenderResult(packages, status="SUCCESS", dry_run=False)`: Batch render result container with self-contained `.format_text(verbose=False)`.

### [`stage_models.py`](stage_models.py) — Primitive 4 (`drift stage`) Models
* `StageOptions(force=False, no_deps=False, dry_run=False, flags=None)`: Controls `render/` $\rightarrow$ `install/` staging and hook pre-flight resolution (`get_hook_flags(settings)`).
* `PackageStagePlan(package, drift_root, actions=())`: Per-package staging `FileAction` list requiring `drift_root: Path` (omitted from JSON) with `.has_changes` and self-contained `.format_text(verbose=False)`.
* `StagePlan(pkg_metadata, state_registry, packages_stage_order, unchanged_packages, package_plans, options)`: Complete prepared staging plan.
* `StageResult(packages_changed, packages, error_message=None, dry_run=False)`: Batch staging execution summary (with `.package_map` and dict-like accessors) and self-contained `.format_text(verbose=False)`.

### [`install_models.py`](install_models.py) — Primitive 5 (`drift apply`) Models
* `InstallOptions(resolve_symlinks=True, force=False, reinstall=False, run_hooks_when_unchanged=False, dry_run=False, no_deps=False, rollback=None, flags=None)`: Frozen options dataclass validating canonical `Optional[RollbackPolicy]` on construction and controlling physical host installation, hook execution, and automatic rollback policy.
* `PackageInstallContext`: Immutable validated per-package execution context encapsulating `pkg_name`, `install_pkg_dir`, `backup_pkg_dir`, `target_dir`, `install_method`, `ignore_handler`, `sudo`, `is_first_time`, `drift_root`, required `hooks: PackageHooks`, `source_dir_mask`, `reinstall`, `run_hooks_when_unchanged`, `has_pending_state` (`pkg_state.state != "installed"`), `auto_rollback`, `.delivery_context`, `.file_action_context` (with `wal_dir = backup_pkg_dir / "wal"`), and identity-preserving `.rebase_install_dir(install_base)`.
* `PackageInstallPlan(package, drift_root, target_directory="", install_method=InstallMethod.DEFAULT, actions=(), ...)`: Per-package planned host actions requiring `drift_root: Path` (omitted from JSON) with `.can_skip` and self-contained `.format_text(verbose=False)`.
* `InstallPlan(state_registry, options, packages_install_order, skipped_packages, contexts, package_plans)`: Prepared batch installation plan.
* `PackageInstallResult(plan: PackageInstallPlan, is_first_time=False, status="SUCCESS", skip_reason=None, error_message=None)` & `InstallResult(..., error_message=None)`: Execution result containers separating benign `skip_reason` (`SKIPPED` rendered with `⏭️`) from `error_message` and counting only mutating actions in dry-run totals.

### [`uninstall_models.py`](uninstall_models.py) — Primitive 7 (`drift uninstall`) Models
* `UninstallOptions(force=False, adhoc=False, dry_run=False, detach=False, no_deps=False, keep_modified=False, remove_modified=False, flags=None)`: Controls package uninstallation or symlink detachment (`force` composes `adhoc`, `no_deps`, and `remove_modified` unless `keep_modified` is set; `keep_modified` preserves locally modified files/foreign symlinks on the host; `remove_modified` backs them up to `backup/<pkg>/deleted/` before removal).
* `PackageUninstallContext`: Self-contained uninstallation context built from `StateRegistry` and required `pkg_config: PackageConfig` (`from_package_state(..., pkg_config: PackageConfig, ...)`), retaining `sudo`, `target_dir`, `install_method`, `deployed_files`, and `hooks: PackageHooks` even if `install/<pkg>/` is missing, with `.file_action_context`.
* `PackageUninstallPlan(package, drift_root, ...)` (requiring `drift_root: Path`, omitted from JSON, with self-contained `.format_text(verbose=False)`), `UninstallPlan`, `RestoredBackup`, `PackageUninstallResult(plan: PackageUninstallPlan, ...)` (required `plan`), `UninstallResult`.

### [`adopt_models.py`](adopt_models.py) — `drift adopt` Models
* `AdoptStatus(str, Enum)`: 5-state adoption status (`UP_TO_DATE`, `SUCCESS`, `PARTIAL`, `SKIPPED`, `FAILED`).
* `ItemAdoptOutcome(str, Enum)`: 3-state single-item outcome (`ADOPTED`, `SKIPPED`, `CONFLICT`; truthy iff `ADOPTED`).
* `TokenKind(str, Enum)`, `TokenizedLine` (with `.has_newline`), `SkeletonMatch`: Lossless Neovim-style word tokenization and slot-normalized skeleton similarity models.
* `DiffRelation(str, Enum)` (`TR`, `RH`), `DiffUnitType(str, Enum)` (`EQUAL`, `SINGLE_EDIT`, `SINGLE_SKEL_EDIT`, `BLOCK_EDIT`, `INSERT`, `DELETE`), & `DiffUnit`: Unified atomic alignment unit models across $T \to R$ and $R \to H$.
* `CleanPatchHunk(t_start, t_end, old_lines, new_lines, old_eof_newline=True, new_eof_newline=True)` (with `.is_old_eof_nl_valid`, `.is_new_eof_nl_valid`), `ConflictCluster`, `TwoStepDerenderPlan`, & `AdoptPatch(src_match, patch_from, has_conflict, clean_hunks, conflict_clusters, display_diff)`: Two-step 3-way de-rendering and unified patch/target containers.
* `AdoptOptions(interactive=False, accept_conflicts=False, force=False, dry_run=False, no_render=False, with_render=False, no_reverse_sync=False, skip_patches=False, flags=None)`.
* `PackageDriftFiles(additions, deletions, modifications, renames, converged_files)`.
* `PackageAdoptPlan(..., render_pkg_dir, mod_patches: Dict[str, AdoptPatch], prepare_source_already_triggered: bool = False)` & `AdoptPlan`: Self-contained pre-computed adoption plans holding unified `AdoptPatch` entries for both modifications (`rel_mod.as_posix()`) and renames (`get_rename_patch_key(old_rel, new_rel)`), with pure `.format_text(verbose=False)`.
* `PackageAdoptResult` & `AdoptResult`: Tracks `adopted_*`, `conflicted_files`, `skipped_files`, `dry_run` (omitted from per-package JSON), and self-contained `.format_text(verbose=False)`.

### [`deploy_models.py`](deploy_models.py) — `drift deploy`, `drift rollback` & `drift plan` Models
* `DeployOptions(force=False, adhoc=False, gc=False, reinstall=False, no_deps=False, no_hooks=False, with_hooks=False, no_cache=False, dry_run=False, show_all=False, verbose=False, rollback=None, flags=None)`.
* `CompletedStep(step_index, step_name, status="SUCCESS")`, `DeployFailure(step_index, step_name, package, error_message, error_type, requires_rollback, next_action_type, ..., exit_code=ExitCode.GENERAL_ERROR)`, `DeployResult(..., disabled_installed_packages)`. `DeployFailure.exit_code` carries the failing exception's `DriftError.exit_code` (e.g. `3` for `DriftDetectedError`) so CLI text and `--json` modes exit consistently.
* `RollbackResult(command="rollback", status="SUCCESS", target_packages=[], restored_packages=[], error_message=None)`: Result model for Primitive 8 (`drift rollback`).
* `PackageDeployPreview(package, drift_root, ...)` & `WorkspaceDeployPreview(..., gc_preview=None, disabled_installed_packages=[])`: Full-cycle dry-run simulation models for Primitive 17 (`drift plan`) with required `drift_root: Path` on `PackageDeployPreview` (omitted from JSON) and self-contained `.format_text(verbose=False)` / `.format_text(verbose=False, show_all=False)` (formatting paths inside `drift_root` as relative POSIX paths while keeping external host paths absolute, reporting `(in-place via existing symlinks)` / `(already linked)` for symlink payload updates and `(no host file changes)` for control-plane-only updates with hooks, rendering `gc_preview` when `--gc` is passed, or printing `format_disabled_installed_packages_hint()` when disabled installed packages remain).

### [`workspace_models.py`](workspace_models.py) — Primitives 3, 6, 9–16, Init & Hook Models
* `InitResult(drift_root, command="init", status="SUCCESS")` (`drift init`) & `CommitResult(command, committed=False, message="", packages=(), status="SUCCESS")` (Primitive 3 `drift render-commit` & Primitive 6 `drift install-commit`): Validated `SerializableModel` JSON output containers.
* `GcOptions(dry_run=False, force=False, no_deps=False, keep_modified=False, remove_modified=False, flags=None)` & `GcResult(..., purged_ghost_packages=[], uninstall_result=None)` with `.has_changes` and `.format_text(verbose=False)` (Primitive 9 `drift gc`), `NewPackageResult` (Primitive 10 `drift new`), `PackageEnableResult` (`drift enable` / `drift disable`: `status` `SUCCESS`/`UNCHANGED`, per-package `actions`, `shadowed_packages`, `diff`, `format_text()`), `AddResourcePlan(package, drift_root, source_directory, target_directory, ...)` & `AddResourceResult(plan: AddResourcePlan, ...)` (Primitive 11 `drift add`; required `drift_root` on `AddResourcePlan` and required `plan` on `AddResourceResult`, with self-contained `.format_text(verbose=False)`).
* `PackageHealthStatus`, `PackageHealthResult`, `HealthResult` (Primitive 12 `drift health`).
* `CloneResult` (Primitive 13 `drift clone`), `RepairCheckDetail` & `RepairResult` (Primitive 14 `drift repair`, with self-contained `.format_text()` and non-serialized `drift_root`), `ComponentStatus`, `CheckResult`, `WorkspaceHealthReport` (`workspace_check`).
* `WorkspaceDiffType`, `FileDiffDetail`, `PackageDiffDetail`, `DiffResult` (Primitive 15 `drift diff`).
* `PackageStatus(package, ...)` & `StatusResult` (Primitive 16 `drift status`).
* `CommandStepResult(executable_path, command, cwd, exit_code, duration_ms, stdout, stderr, timed_out, error)` (with `error` non-serialized and `.to_dict()` emitting `error_message` + `error_type`) & `HookResult(package, hook_name, tier, package_tier_dir, status="SUCCESS", steps=[], error_message=None)` (`drift hook`, with derived `.duration_ms`, `.exit_code`, `.stdout`, `.stderr`, `.timed_out`, `.hook_path`, `.skipped(...)`, and `.skipped_spec(spec)`).
* `InstalledCompletionEntry(shell, path)`, `CompletionScriptResult`, & `CompletionInstallResult` (`drift complete` read-only script emission and multi-shell installation result models with `.validate()` and `.format_text()`).

---

## 4. Local Invariants & Modification Rules
1. **No Raw Dicts Across Boundaries**: All primitive entry points and `prepare_*` / `execute_*` functions must accept and return typed models from this package.
2. **`SerializableModel` & `AlwaysTruthy`**: Result and plan models serialized by `--json` must inherit [`SerializableModel`](../core/serialization.py). Option/plan containers that may have empty collections but should evaluate as `True` in `if options:` checks should inherit [`AlwaysTruthy`](../core/mixins.py).
3. **Self-Contained Pure Formatting & Required `drift_root` on Leaf Plans**: Every leaf action-formatting model (`PackageRenderResult`, `PackageStagePlan`, `PackageInstallPlan`, `PackageUninstallPlan`, `PackageReverseSyncPlan`, `AddResourcePlan`, `PackageDeployPreview`) requires a strictly absolute `drift_root: Path = field(repr=False, metadata={"serialize": False})` validated on construction via `assert_valid_drift_root`, so `.format_text(...)` is a 100% self-contained pure string builder without external `drift_root` arguments.
4. **Canonical Field, Enum & State Naming**: Follow [`docs/internals/naming_conventions.md`](../../../docs/internals/naming_conventions.md) for all new model fields, enums, and statuses (`package`/`step_name`, `*_directory` vs `*_path`/`*_file` vs `*_dir`, `error_message`, `UPPER_SNAKE_CASE` computed statuses/actions vs `lower_snake_case` choices/persisted states).

---

## 5. Related Feature Docs & Targeted Tests
* **Feature Specifications**: [`docs/internals/naming_conventions.md`](../../../docs/internals/naming_conventions.md), [`docs/internals/plan_engine.md`](../../../docs/internals/plan_engine.md), [`docs/internals/drift_adoption_and_fcd.md`](../../../docs/internals/drift_adoption_and_fcd.md), [`docs/internals/rollback_and_wal.md`](../../../docs/internals/rollback_and_wal.md)
* **Targeted Unit Tests**:
  ```bash
  PYTHONPATH=src python3 -m unittest tests/test_install.py
  PYTHONPATH=src python3 -m unittest tests/test_adopt.py
  PYTHONPATH=src python3 -m unittest tests/test_plan.py
  ```
