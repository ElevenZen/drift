# `src/drift/core/` — Layer 1–2 Core Domain Engines Module Map

## 1. Subpackage Purpose & Architectural Boundary
* **Architectural Layer**: **Layer 1–2 (Core Domain Primitives, File Action Executor, WAL, Delivery Planner, Ignore Engine & State Registry)**
* **Core Responsibility**: Implements Drift's foundational domain mechanics: global constants and enums (`RollbackPolicy`, `InstallMethod`, `ExitCode`), typed domain exceptions, JSON serialization, `.drift_ignore` PCRE regex matching, directory tree diffing, the `FileAction` algebra with transactional Write-Ahead Log (`wal/`) recording/reversal, the pure per-path folder delivery planner (`plan_folder_delivery`), and the `install/state.toml` database (`StateRegistry`).
* **Dependency Rules**:
  * **Allowed Imports**: Standard library and [`../utils/`](../utils/).
  * **Forbidden Imports**: Must **never** import from `models/`, `config/`, `hooks/`, `render/`, `primitives/`, or `cli/` (keeping `core/` free of circular dependencies with higher layers).

---

## 2. Internal Dependency Order (Bottom-Up)
1. **Base Definitions**: [`mixins.py`](mixins.py), [`constants.py`](constants.py), [`exceptions.py`](exceptions.py), [`serialization.py`](serialization.py)
2. **Filtering, Diffing & State**: [`ignore.py`](ignore.py), [`folder_diff.py`](folder_diff.py), [`state_registry.py`](state_registry.py)
3. **Action Execution, WAL & Delivery Planning**: [`file_action.py`](file_action.py) $\rightarrow$ [`folder_delivery.py`](folder_delivery.py)

---

## 3. Module & Public API Catalog

### [`constants.py`](constants.py) & [`mixins.py`](mixins.py) — Enums, Constants & Test Mode
* **Enums**:
  * `PackageTier(str, Enum)`: `SOURCE = "source"`, `RENDER = "render"`, `INSTALL = "install"`, with `.from_str(val)`.
  * `InstallMethod(str, Enum)`: `DEFAULT = "symlink"`, `SYMLINK = "symlink"`, `COPY = "copy"`, with `.from_str(val)`.
  * `RollbackPolicy(str, Enum)`: `AUTO = "auto"`, `ALWAYS = "always"` (alias `"yes"`), `NEVER = "never"` (alias `"no"`), with `.from_val(val, context)`.
  * `BackupSubfolder(str, Enum)`: `OVERWRITTEN = "overwritten"`, `DELETED = "deleted"`, `WAL = "wal"`, `STASH = "stash"`.
  * `DirMode(str, Enum)`: `NO_DIR = "no_dir"`, `ONLY_EMPTY_DIR = "only_empty_dir"`, `ALL_DIRS = "all_dirs"`, with `.from_str(val)`.
  * `ExitCode(IntEnum)`: `SUCCESS = 0`, `GENERAL_ERROR = 1`, `CONFIG_ERROR = 2`, `DRIFT_DETECTED = 3`, `RENDER_ERROR = 4`, `COLLISION_ERROR = 5`, `HEALTH_CHECK_FAILED = 6`, `HOOK_SKIPPED = 7`.
* **Hook Constants**: `LIFECYCLE_HOOK_NAMES`, `INSTALLATION_HOOK_NAMES`, `UNINSTALL_HOOK_NAMES`, `DRY_RUN_ENABLED_HOOKS`, `LIFECYCLE_HOOK_DEFAULT_TIERS`.
* **Schema Version & Transaction State Constants**:
  * `SYNTAX_VERSION_KEY = "syntax_version"`, `CURRENT_WORKSPACE_CONFIG_SYNTAX_VERSION = 1`, `CURRENT_PACKAGE_CONFIG_SYNTAX_VERSION = 1`, `CURRENT_STATE_REGISTRY_SYNTAX_VERSION = 1`, `CURRENT_RENDER_LOCK_SYNTAX_VERSION = 1`, and `get_default_state_registry_content()` (`syntax_version = 1\n\n[packages]\n`).
  * `VALID_PACKAGE_STATES = frozenset({"staging", "staged", "installing", "installed"})`: Canonical lifecycle state allowlist enforced by `state_registry.py`.
  * `MIDWAY_TRANSACTION_STATES = frozenset({"staging", "installing"})`: Crash interlocks blocking new operations without `--force`.
  * `ROLLBACK_ELIGIBLE_STATES = frozenset({"staging", "staged", "installing"})`: States unconditionally eligible for rollback.
* **Ignore Defaults**: `DEFAULT_DRIFT_IGNORE_CONTENT` (scaffolded `.drift_ignore` text) = header + `DEFAULT_DRIFT_IGNORE_JUNK_CONTENT` + deploy-policy block (`^/README.*`, `^/LICENSE.*`, `^/COPYING.*`, `.drift/`). `DEFAULT_IGNORE_PATTERNS` parses the full text; `DEFAULT_JUNK_IGNORE_PATTERNS` parses only the junk block (bytecode, tool caches, VCS, editor temp, OS metadata) and is the only set safe to enforce at render time.
* **Test Mode Controls**: `set_test_mode(enabled: bool, enable_logging: bool = False) -> None`.
* **Mixins ([`mixins.py`](mixins.py))**: `AlwaysTruthy` base class (`__bool__` always returns `True`).

### [`exceptions.py`](exceptions.py) & [`serialization.py`](serialization.py) — Domain Exceptions & JSON Serialization
* `DriftError(Exception)`: Base domain exception (`exit_code`, `packages: List[str]`, `logged: bool`).
* **Subclasses**: `ConfigError` (`ExitCode.CONFIG_ERROR`; subclasses `CyclicDependencyError`, `WorkspaceNotFoundError`), `SafeguardError` (bypassable operational safeguards; subclasses `DriftDetectedError` with `ExitCode.DRIFT_DETECTED`, `MidwayTransactionError`, `DirtySourceFileError`, `PackageDisabledError`, `PackageEnabledError`, and `MissingDependencyError(SafeguardError, ConfigError)` with `ExitCode.CONFIG_ERROR`), `RenderError` & `RenderCollisionError` (`ExitCode.RENDER_ERROR`), `InstallCollisionError` & `CrossPackageCollisionError` (`ExitCode.COLLISION_ERROR`), `HookMissingError(hook_name, hook_file)` (subclass `HookBinaryMissingError(binary_name: str)`), `HookExecutionError(is_fatal: bool, exit_code: Optional[int])`, `MidwayCrashError`, `PackageInstallDirMissingError`, `TargetPermissionError`, `AdminPrivilegeError`.
* `assert_valid_drift_root(drift_root: Any, model_name: str) -> None`, `SerializableModel`, & `serialize_for_json(obj: Any) -> Any`: Strictly-absolute `Path` validator for model `drift_root` fields and recursive dataclass/Path/Enum/Mapping-to-JSON serializer honoring `field(metadata={"serialize": False})` to omit non-serialized runtime context fields.

### [`ignore.py`](ignore.py) — `.drift_ignore` PCRE Regex Engine
* `DriftIgnore.load_from_dir(package_dir: Path, is_source: bool = False) -> DriftIgnore`: Loads `.drift_ignore` (from root if `is_source=True`, else `.drift/.drift_ignore`; rejects nested ignore files with `ValueError`).
* `DriftIgnore.match_path(rel_path: Union[str, Path], is_dir: bool = False) -> bool`: Evaluates GNU Stow 2-group PCRE regex patterns (Group 1 with `/` matches `/rel_path`; Group 2 without `/` matches `basename`) and permanently ignores `.drift/`.
* `DriftIgnore.filter_deployable_files(install_pkg_dir: Path, include_empty_dirs: bool = True) -> List[Path]`: Returns sorted relative deployable paths (translating `<dir>/.drift_keep` to `<dir>` when `include_empty_dirs=True`).
* `resolve_deployable_paths_with_empty_dirs(paths: Sequence[Path], ignore_handler: Optional[IgnoreHandler] = None) -> List[Path]`: Transforms raw file paths into deployable paths, mapping `.drift_keep` stubs whose parent has no regular files into empty directory leaf paths.

### [`folder_diff.py`](folder_diff.py) — Directory Tree Comparison
* `FolderDiff(added: List[Path], modified: List[Path], deleted: List[Path], matches: List[Path], permissions_differ: List[Path])` (`matches` marked `metadata={"serialize": False}` so JSON deltas omit unchanged files).
* `compare_folders(src_dir, dst_dir, ignore_handler=None, src_only=False, translate_mode=None, ...) -> FolderDiff`: Compares two directory trees with optional `dot-` prefix translation (`"forward"` or `"reverse"`).
* `list_folder_paths(src_dir: Path, base_rel=None, ignore_handler=None, resolve_symlinks=True, translate_mode=None, dir_mode=DirMode.ALL_DIRS, dest_dir=None, ignore_junk_files=False) -> List[Path]`: Recursively lists paths in `src_dir`. `ignore_junk_files=True` skips `DEFAULT_JUNK_IGNORE_PATTERNS` entries (matched relative to `src_dir`, independent of `base_rel`; used by render Phase 2 & 3).

### [`file_action.py`](file_action.py) — `FileAction` Algebra, Execution & Write-Ahead Log (WAL)
* `FileActionType(str, Enum)`: `CREATE_SYMLINK`, `CREATE_COPY`, `UPDATE_COPY`, `UPDATE_PERMISSION`, `ENSURE_DIR`, `CREATE_KEEP_FILE`, `SKIP_IDENTICAL`, `BACKUP_OVERWRITE`, `BACKUP_PRUNE`, `DELETE_ITEM`, `DELETE_TREE`, `RENDER_ITEM`, `WRITE_CONFIG`, `WRITE_CACHE`, `INFO_MESSAGE`.
* `FileAction`, `NormalFileAction`, `BackupFileAction(backup_package_dir: Path, ...)`: Action dataclasses with polymorphic `FileAction.from_dict(data)` deserialization and `rebase_file_action(action, old_base, new_base)`.
* `FileActionExecutionContext(sudo=False, resolve_symlinks=True, wal_dir=None)`.
* `execute_single_action(context: FileActionExecutionContext, action: FileAction) -> None` & `execute_delivery_actions(context: FileActionExecutionContext, actions: Sequence[FileAction]) -> None`: Executes planned actions sequentially and appends reversible actions to `context.wal_dir / "actions.json"`.
* `backup_item(src: Path, backup_dest: Path, backup_package_dir: Path, sudo: bool = False, resolve_symlinks: bool = True) -> None`: Moves displaced host item to `backup_dest`, stashing any pre-existing backup at `backup_dest` into `backup/<pkg>/wal/stash/` via `rebase_path`.
* **WAL Recovery & Hygiene**:
  * `rollback_package_wal(pkg_backup_root: Path, sudo: bool = False) -> bool`: Replays `wal/actions.json` in reverse (LIFO) order to undo host mutations.
  * `restore_wal_stash(pkg_backup_root: Path, sudo: bool = False) -> None`: Restores stashed prior backups from `wal/stash/` back to `overwritten/` and `deleted/`.
  * `clear_package_wal(pkg_backup_root: Path, sudo: bool = False) -> None`: Removes `backup/<pkg>/wal/`.
* `format_action_line(action, drift_root=None) -> str`, `format_action_summary(actions) -> str`, `is_mutating_action(action) -> bool`, `filter_display_actions(actions, verbose: bool = False) -> List[FileAction]`.

### [`folder_delivery.py`](folder_delivery.py) — Pure Per-Path Folder Delivery Planner
* `DeliveryInspectionContext`: Frozen context (`target_dir`, `source_dir`, `drift_root`, `install_method`, `is_first_time`, `backup_pkg_dir`, `backup_subfolder`, `source_dir_mask`, `reverse_mode`, `reinstall`), with `.check_is_symlink_pointing_into_drift_root(symlink_path: Path) -> bool` (resolving `self.drift_root` on demand rather than eagerly in `__post_init__`).
* `assert_target_dir_outside_drift_root(target_dir: Path, drift_root: Path) -> None`: Raises `InstallCollisionError` if `target_dir.resolve()` is inside or equal to `drift_root.resolve()`.
* `plan_folder_delivery(context: DeliveryInspectionContext, deployable_files: Sequence[Path], deployed_files: Sequence[Path] = ()) -> List[FileAction]`: Pure, side-effect-free planner inspecting ancestor directories (shallowest-first), leaf files/symlinks/empty dirs, and historical orphans.
* `plan_backup_restoration(backup_overwritten_dir: Path, target_dir: Path, drift_root: Path, exclude_targets: Collection[Path] = ()) -> List[FileAction]`: Compiles backup restoration actions (skipping any paths in `exclude_targets`, routing ancestor collision backups to `deleted/`).
* `plan_symlink_conversions(deployed_files, target_dir, install_pkg_dir) -> List[FileAction]`: Compiles symlink-to-copy actions for `drift uninstall --detach`.
* `HostFileDriftKind(str, Enum)` & `inspect_host_file_drift(rel_path, target_dir, install_pkg_dir, install_method) -> Optional[HostFileDriftKind]`: Typed divergence classification (`SYMLINK_POINTS_ELSEWHERE`, `SYMLINK_REPLACED_BY_FILE`, `FILE_REPLACED_BY_SYMLINK`, `REPLACED_BY_DIRECTORY`, `CONTENT_MODIFIED` with `.description`), reusing `_check_symlink_points_to_source()` (via `normalize_readlink_target()` & relative-link resolution) and `_check_contents_differ()` (exception-safe).
* `plan_file_removals(deployed_files, target_dir) -> List[FileAction]`: Compiles `DELETE_ITEM` actions for uninstalled files/dirs (deepest-first).
* `plan_actions_from_folder_diff(diff: FolderDiff, src_dir: Path, dst_dir: Path) -> List[FileAction]`: Compiles staging actions from a `FolderDiff`.

### [`state_registry.py`](state_registry.py) — `install/state.toml` Database & Rollback Eligibility
* `PackageState`: Per-package entry (`state`, `target_directory`, `last_deployed`, `install_method`, `deployed_files`, `sudo`) with read-only properties `.has_been_deployed` (`state == "installed"` or non-empty deployment metadata) and `.is_never_installed_staged` (`state == "staged" and not has_been_deployed`).
* `StateRegistry`: Manages versioned `install/state.toml` (`syntax_version = 1`, validated strictly on load with no legacy flat string support and no silent exception swallowing):
  * `parse_state_registry_content(content: str, state_file: Optional[Path] = None) -> StateRegistry`: Validates top-level `syntax_version` (defaulting to `1` when omitted), enforces `STATE_REGISTRY_TOP_KEYS` / `PACKAGE_STATE_KNOWN_KEYS` / `VALID_PACKAGE_STATES`, rejects legacy flat string entries, and aggregates all per-package schema violations into a single `ConfigError`.
  * `load_state_registry(filepath: Path) -> StateRegistry`, `save_state_registry(registry: StateRegistry) -> None` (writes `syntax_version = 1` + sorted escaped TOML), `load_head_state_registry(install_base: Path) -> StateRegistry` (parses `git show HEAD:state.toml`).
  * `.set_package_state(pkg, state, last_deployed=None)`, `.sync_deployed_files(pkg, target_directory, install_method, deployable_files=(), sudo=False)`, `.remove_package(pkg)`, `.check_has_been_deployed(pkg) -> bool`, `.check_is_never_installed_staged(pkg) -> bool`.
  * `.get_target_migrated_from(pkg, current_target) -> Optional[Path]`, `.build_destination_ownership_map(exclude_packages=None) -> Dict[Path, str]`.
  * `.restore_package_state(pkg, previous_state) -> None`
  * `.get_rollback_eligible_packages(target_packages=None, install_base=None) -> List[Tuple[str, str]]`.
* `check_is_package_uncommitted_in_install(pkg: str, state_registry: StateRegistry, install_base: Path, head_registry: Optional[StateRegistry] = None) -> bool`: Returns `True` iff `pkg` is `"installed"`, `install/<pkg>` exists on disk, and `install/<pkg>` has uncommitted Git changes or `pkg` is absent from `HEAD:state.toml`.
* `check_is_package_rollback_eligible(pkg: str, state_registry: StateRegistry, install_base: Optional[Path] = None, head_registry: Optional[StateRegistry] = None) -> bool`: Returns `True` iff `install/<pkg>` exists and `pkg` is in `ROLLBACK_ELIGIBLE_STATES` or `check_is_package_uncommitted_in_install` is `True`.

---

## 4. Local Invariants & Modification Rules
1. **Zero-Mutation Planning (`folder_delivery.py`)**: All `plan_*` functions in `folder_delivery.py` must remain 100% read-only; physical mutations occur exclusively in `file_action.py` (`execute_delivery_actions`).
2. **WAL Stashing Before Overwrite (`file_action.py`)**: Whenever `backup_item` writes to `backup/<pkg>/overwritten/` or `deleted/` and a file already exists at `backup_dest`, it must stash the old backup into `backup/<pkg>/wal/stash/` before overwriting.
3. **Ghost Exclusion in Rollback Eligibility (`state_registry.py`)**: `check_is_package_rollback_eligible` must always reject ghost packages whose `install/<pkg>/` directory is missing on disk.

---

## 5. Related Feature Docs & Targeted Tests
* **Feature Specifications**: [`docs/internals/delivery_engine.md`](../../../docs/internals/delivery_engine.md), [`docs/internals/rollback_and_wal.md`](../../../docs/internals/rollback_and_wal.md), [`docs/internals/empty_folder_dataflow.md`](../../../docs/internals/empty_folder_dataflow.md)
* **Targeted Unit Tests**:
  ```bash
  PYTHONPATH=src python3 -m unittest tests/test_folder_delivery.py
  PYTHONPATH=src python3 -m unittest tests/test_ignore.py
  PYTHONPATH=src python3 -m unittest tests/test_state_registry.py
  PYTHONPATH=src python3 -m unittest tests/test_rollback.py
  ```
