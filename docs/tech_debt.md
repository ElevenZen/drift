# 🧹 Drift Engineering Tech Debt & Refactoring Ledger

This document tracks **non-blocking internal engineering debt, redundant passes, cross-module deduplications, and post-release hygiene items** intentionally deferred so feature milestones remain focused and reviewable.

* **Forward New Features & Strategic Roadmap**: [`docs/roadmap.md`](roadmap.md)
* **Completed Engineering Milestones**: [`docs/changes.md`](changes.md)
* **Architecture & Subsystem Index**: [`docs/architecture.md`](architecture.md)

---

## 1. Render & Plan Pipeline Redundant Passes ("Disassemble / Reassemble" Debt)

These items represent redundant compute or disk-write passes discovered during pipeline audits. None of them violate functional correctness, but consolidating them will improve render/plan latency and simplify cache invariants.

1. **Double `[env]` Resolution in Phase 1 `PackageConfigNode` Compilation**
   * **Location**: [`src/drift/render/render_dag.py`](../src/drift/render/render_dag.py) (`PackageConfigNode.digest`), [`src/drift/config/package_loader.py`](../src/drift/config/package_loader.py) (`load_package_config_from_source_dir`)
   * **Symptom**: `PackageConfigNode.digest` computes `env_res` to interpolate and write `.drift/drift_package.toml`, discards `env_res`, and `load_package_config_from_source_dir` then parses the written TOML back through `PackageConfig.from_dict`, re-running `resolve_env_configs` a second time.
   * **Planned Cleanup**: Attach the pre-resolved `env_res` / parsed dict onto `DigestionResult` (or a dedicated Phase 1 output handle) so `load_package_config_from_source_dir` constructs `PackageConfig` without re-evaluating `[env.*]`.
2. **Double Phase 1 Compilation During `drift plan`**
   * **Location**: [`src/drift/primitives/plan_repo.py`](../src/drift/primitives/plan_repo.py)
   * **Symptom**: `plan_repo` runs `load_source_package_metadata` (`dry_run=True`) for upfront topological ordering, and `execute_plan_render_phase` then calls `render_package` which compiles Phase 1 (`PackageConfigNode`) a second time into `render/`.
   * **Planned Cleanup**: Reuse the upfront Phase 1 metadata/cache inside `execute_plan_render_phase` when no `prepare_source` hook has mutated `src/<pkg>/`.
3. **Duplicate `render_hooks` Invocation & Warm-Render `SKIPPED` Write Behavior**
   * **Location**: [`src/drift/hooks/lifecycle_hooks.py`](../src/drift/hooks/lifecycle_hooks.py) (`compile_source_hook_spec`), [`src/drift/render/render_package.py`](../src/drift/render/render_package.py)
   * **Symptom**:
     * During `render_package`, Phase 2 calls `render_hooks(...)` and then `trigger_probe` / `trigger_prepare_source` re-enters `compile_source_hook_spec`, which invokes `render_hooks(...)` again (currently mitigated by `RenderCache` hits, but still performs DAG construction twice).
     * When an already-rendered package (`had_render_dir == True`) later fails `[package.requirements]`, Phase 1/2 already writes updated `.drift/drift_package.toml`, `.drift/hooks/*`, and `render_lock.json` on disk before returning `SKIPPED` (only cold renders remove `real_render_pkg_dir`).
   * **Planned Cleanup**: Allow `render_package` to dispatch `probe` / `prepare_source` directly against already-compiled Phase 2 hooks without re-entering `render_hooks`, and defer flushing Phase 1/2 disk outputs until after declarative `[package.requirements]` pass.
4. **Render DAG Merkle Formula, Subtree Digest & Action Logging Consolidation**
   * **Location**: [`src/drift/render/render_hasher.py`](../src/drift/render/render_hasher.py), [`src/drift/render/render_lock.py`](../src/drift/render/render_lock.py), [`src/drift/render/render_dag.py`](../src/drift/render/render_dag.py), [`src/drift/render/render_digester.py`](../src/drift/render/render_digester.py)
   * **Planned Cleanup**:
     * Extract a single-source `compose_merkle_hash(cls_name, own_hash, dep_hashes)` in `render_hasher.py` shared by `compute_merkle_node_hash` and `render_lock.check_lockfile_matches` to eliminate hash-formula drift risk.
     * Extract a shared helper for the duplicated digest $\to$ prune $\to$ lockfile-update sequence in `PackageHooksNode.digest` and `PackagePayloadNode.digest`.
     * Unify `render_dag._log_digested_action` with `DigestionContext.log_action` (updating the 3 `assertLogs("drift.render.render_dag", ...)` checks in [`tests/test_render_digester.py`](../tests/test_render_digester.py)).

---

## 2. Config Models, Validation Combinators & Edge-Case Hardening

1. **Freeze `WorkspaceConfig`, Finish `load_known_table_fields` Rollout & Unify Strict Bool Parsing**
   * **Location**: [`src/drift/config/workspace_config.py`](../src/drift/config/workspace_config.py), [`src/drift/config/package_config.py`](../src/drift/config/package_config.py), [`src/drift/config/hook_table_parser.py`](../src/drift/config/hook_table_parser.py), [`src/drift/utils/config_utils.py`](../src/drift/utils/config_utils.py)
   * **Planned Cleanup**:
     * Convert `WorkspaceConfig` from a mutable dataclass with manual `__init__` and eager `parsed_root.resolve()` I/O to a pure canonical `@dataclass(frozen=True)` with `@classmethod def create(...)` (matching `PackageConfig` and `SettingsConfig`).
     * Migrate the remaining 5 table parsers (`PackageDependency.from_dict`, `PackageSectionConfig.from_dict`, `WorkspaceSectionConfig.from_dict`, `PackageConfig.from_dict`, `WorkspaceConfig.from_dict`) onto `load_known_table_fields`.
     * Consolidate strict boolean parsing (`_parse_strict_hook_bool`, `PackageDependency.from_dict`, `parse_bool_value(strict=True)`) into one canonical helper with a documented policy on `0`/`1` integers.
2. **Shared 3-State Path & Non-String Sequence Validation Combinators**
   * **Location**: [`src/drift/utils/config_utils.py`](../src/drift/utils/config_utils.py), [`src/drift/config/package_context.py`](../src/drift/config/package_context.py), [`src/drift/config/package_config.py`](../src/drift/config/package_config.py), [`src/drift/config/secrets_config.py`](../src/drift/config/secrets_config.py), [`src/drift/config/render_engine_config.py`](../src/drift/config/render_engine_config.py), [`src/drift/config/workspace_config.py`](../src/drift/config/workspace_config.py), [`src/drift/models/install_models.py`](../src/drift/models/install_models.py)
   * **Planned Cleanup**: Add `check_path_fields(...)` (supporting strict-absolute, non-partially-anchored, relative-only, and non-`.` modes) and `check_non_string_sequence(...)` to `config_utils.py`, migrating the 6 model validators alongside `check_bool_fields` and `check_field_types`.
3. **Eliminate Remaining 5 `SML001` Warnings in `adopt_models.py`**
   * **Location**: [`src/drift/models/adopt_models.py`](../src/drift/models/adopt_models.py) (`AdoptPatch.patch_from` and `PackageAdoptPlan.{src_pkg_dir, src_dir_to_render, install_pkg_dir, render_pkg_dir}`)
   * **Planned Cleanup**: Replace `field(default_factory=Path)` with required `Path` fields (or explicit `Optional[Path] = None`) and update caller/test fixtures so `python3 script/audit_invariants.py --strict-warnings` passes with `0 warning(s)`.
4. **Low-Frequency Config & Path Edge Cases**
   * **Cross-OS Linux-Only Package Paths on Windows** ([`package_config.py`](../src/drift/config/package_config.py), [`hook_models.py`](../src/drift/config/hook_models.py)): A Linux-only package (`[package.requirements] os = "linux"`) declaring POSIX absolute `target_directory = "/etc/..."` or `/usr/bin/...` without Windows overrides fails 3-state partially-anchored validation on Windows during `PackageConfig.from_dict()` before `evaluate_requirements()` can skip the package. Evaluate evaluating `[package.requirements]` or deferring host-OS path anchor validation for mismatched-OS packages.
   * **Explicit `target_directory = ""` / `"."` Fallback** ([`package_config.py`](../src/drift/config/package_config.py)): Align explicit empty/dot `target_directory` with `workspace_config.default_target_path` instead of `~` when the workspace customizes `default_target_directory`.
   * **Minor Docstring / Guard Cleanups**:
     * [`package_config.py`](../src/drift/config/package_config.py) (`PackageDependency.validate`) & [`package_context.py`](../src/drift/config/package_context.py) (`PackageContext.validate`): align trimmed-name and non-`.` `target_dir` checks with their docstrings.
     * [`workspace_config_hook.py`](../src/drift/hooks/workspace_config_hook.py): pass `is_table=True` when reading `env.secrets` / `env.override` so malformed non-table values raise `ConfigError` rather than `AttributeError`.
     * [`path_utils.py`](../src/drift/utils/path_utils.py): reject `norm.startswith("/")` inside `check_is_confined_relative_path` so POSIX handles leading backslashes (`\foo`) symmetrically with Windows.
     * [`process_utils.py`](../src/drift/utils/process_utils.py): fix the outdated comment on Windows shell resolution and use `get_env_path_value` when `env` is explicitly passed without `PATH` on Windows.
     * [`toml_utils.py`](../src/drift/utils/toml_utils.py): replace chained `.replace()` in the Python < 3.11 fallback `_unescape_string` with a single-pass escape scanner so `C:\\new` is preserved verbatim (or migrate to the lexer-based fallback planned in `roadmap.md`).
     * [`hook_table_parser.py`](../src/drift/config/hook_table_parser.py): clean up remaining historical alias wording in internal function docstrings.

---

## 3. Cross-Module Infrastructure & Deduplication

1. **Centralize Raw `git` Subprocess Calls, `"state.toml"` Literals & Process/ANSI Utilities**
   * **Location**: [`src/drift/utils/git_utils.py`](../src/drift/utils/git_utils.py), [`src/drift/utils/process_utils.py`](../src/drift/utils/process_utils.py), [`src/drift/core/state_registry.py`](../src/drift/core/state_registry.py), [`src/drift/primitives/workspace_diff.py`](../src/drift/primitives/workspace_diff.py), [`src/drift/primitives/rollback_repo.py`](../src/drift/primitives/rollback_repo.py), [`src/drift/primitives/install_repo.py`](../src/drift/primitives/install_repo.py), `src/drift/adopt/*.py`
   * **Planned Cleanup**:
     * Route all 17 raw `subprocess.run(["git", ...])` calls through `utils/git_utils.py` (backed by `run_command` for consistent Windows environment normalization and logging) — aligns with the `GitRepo` abstraction goal in `roadmap.md`.
     * Replace all 14 hardcoded `"state.toml"` literals with `STATE_REGISTRY_FILE_NAME`.
     * Replace `workspace_diff.py`'s local `ANSI_ESCAPE_RE` with `utils/process_utils.py:strip_ansi`, and `install_repo.py`'s manual bytes decoding with `decode_process_stream`.
2. **Parameterize Symmetric `render/` vs `install/` Workspace Check & Repair Handlers**
   * **Location**: [`src/drift/primitives/workspace_check.py`](../src/drift/primitives/workspace_check.py), [`src/drift/primitives/workspace_repair.py`](../src/drift/primitives/workspace_repair.py)
   * **Planned Cleanup**: Collapse the parallel copy-pasted `render/` and `install/` Git/gitignore check & repair functions into parameterized helpers `_check_internal_repo(...)` and `_repair_internal_repo(...)` (~200 LOC reduction).
3. **Deduplicate Python Hook Context/Path Resolution & Config Env-Interpolation Pipelines**
   * **Location**: [`src/drift/hooks/package_config_hook.py`](../src/drift/hooks/package_config_hook.py), [`src/drift/hooks/workspace_config_hook.py`](../src/drift/hooks/workspace_config_hook.py), [`src/drift/utils/python_hook_utils.py`](../src/drift/utils/python_hook_utils.py), [`src/drift/config/package_loader.py`](../src/drift/config/package_loader.py), [`src/drift/config/workspace_loader.py`](../src/drift/config/workspace_loader.py)
   * **Planned Cleanup**: Extract a shared `HookContextFactsMixin` (6 identical host-fact properties) and `resolve_python_hook_path(...)` (using `module_path.as_posix()`), and factor the shared env-resolve $\to$ `interpolate_config_dict` $\to$ stitch-env-dict pipeline out of `package_loader.py` and `workspace_loader.py`.

---

## 4. Post-Release Hygiene Sweep & Additional AST Gate Rules

1. **Dead Parameters, Legacy Helpers & Unused Imports**
   * **Unused & Always-Constant Parameter Audit** *(review extensibility & API symmetry before removing)*:
     * *Likely safe to prune (internal / strictly unused)*: `_inspect_resolved_leaf_file(..., handled_targets)` ([`folder_delivery.py`](../src/drift/core/folder_delivery.py)), `rollback_uninstalled_first_time_package(..., flags=None)` ([`rollback_repo.py`](../src/drift/primitives/rollback_repo.py)), unused `drift_root` across 6 helpers & legacy alias `check_drift_workspace` in [`workspace_check.py`](../src/drift/primitives/workspace_check.py), and unused `workspace_config`/`drift_root` in `repair_secrets_env`/`repair_package_metadata_structure` ([`workspace_repair.py`](../src/drift/primitives/workspace_repair.py)) — bundle the latter two with Section 3.2.
     * *Evaluate extensibility / public symmetry first*: `execute_stage_packages(workspace_config, plan)` ([`stage_repo.py`](../src/drift/primitives/stage_repo.py), symmetrical with `execute_install`/`execute_uninstall_packages`), `assert_packages_install_ready(..., full_universe_deps=None)` ([`install_repo.py`](../src/drift/primitives/install_repo.py)), `check_existing_workspace_status`/`check_workspace_config` `quiet=False` default ([`workspace_check.py`](../src/drift/primitives/workspace_check.py)), `resolve_and_commit_converged_drifts(..., dry_run=False)` ([`adopt_repo.py`](../src/drift/primitives/adopt_repo.py)), and `CommandStepResult.resolved_target` rename review ([`workspace_models.py`](../src/drift/models/workspace_models.py)).
   * Retire the 9 legacy test-only compatibility wrapper helpers identified during cold-context audits (Group D3) by migrating their unit tests directly to the canonical APIs.
   * Prune unused top-level imports in [`src/drift/cli/actions.py`](../src/drift/cli/actions.py) (31 unused model/exception imports) and sibling modules.
   * Remove legacy constant alias `DEFAULT_DRIFT_LOCAL_TOML_CONTENT`, deduplicate `RollbackPolicy._missing_` vs `from_val` ([`constants.py`](../src/drift/core/constants.py)), and share a `get_system_encoding()` helper across [`workspace_config.py`](../src/drift/config/workspace_config.py) and [`lifecycle_hooks.py`](../src/drift/hooks/lifecycle_hooks.py).
2. **Small Orchestrator Boilerplate Cleanups**
   * Implement `assert_no_cyclic_package_dependencies` via `resolve_package_install_order` ([`package_assertions.py`](../src/drift/primitives/package_assertions.py)).
   * Factor repeated `is_logged`/`mark_logged` blocks in [`deploy_repo.py`](../src/drift/primitives/deploy_repo.py), repeated `(ok_dict, err_dict)` 3-tuple partitioning in [`plan_repo.py`](../src/drift/primitives/plan_repo.py), repeated `decode_dot_prefix` extraction in [`uninstall_repo.py`](../src/drift/primitives/uninstall_repo.py), and repeated git-count / 3-line preview formatting in [`workspace_models.py`](../src/drift/models/workspace_models.py).
3. **Future `WARNING`-Level AST Rules for [`script/audit_invariants.py`](../script/audit_invariants.py)**
   * Flag raw `subprocess.run` calls outside `utils/process_utils.py`.
   * Flag cross-module imports of `_private` helpers.
   * Flag hardcoded internal filenames (`"state.toml"`, `"render_lock.json"`) outside `core/constants.py`.
   * Flag unused top-level imports in `src/drift/`.
   * Optionally cross-check user-facing error hints against retired synonym keys in `config_utils._COMMON_KEY_SYNONYMS`.
