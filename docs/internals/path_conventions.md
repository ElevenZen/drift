# Drift Configuration Path Input & Cross-Platform Validation Conventions

This document is the authoritative specification for **configuration path inputs, 3-state path classification, empty/`.` handling, cross-platform syntax vs. host binding, expansion, and serialization** across Drift.

* **Architecture & Layer Hub**: [`docs/architecture.md`](../architecture.md)
* **Naming & Wire Schema Spec**: [`docs/internals/naming_conventions.md`](naming_conventions.md)
* **Config & Hooks Subsystem Spec**: [`docs/internals/configuration_and_hooks.md`](configuration_and_hooks.md)
* **Core Implementation**: [`src/drift/utils/path_utils.py`](../../src/drift/utils/path_utils.py), [`src/drift/utils/config_utils.py`](../../src/drift/utils/config_utils.py), [`src/drift/config/package_requirements.py`](../../src/drift/config/package_requirements.py), [`src/drift/config/package_config.py`](../../src/drift/config/package_config.py)

---

## 1. The 3-State Path Taxonomy

On POSIX, a `Path` is either relative or absolute. On Windows, `Path` / `PureWindowsPath` has **three** distinct states — treating `bool(p.anchor)` as "absolute" is a recurring bug because drive-relative (`C:foo`) and root-only (`/foo`, `\foo`) paths have a non-empty `.anchor` yet are **not** absolute.

All path classification in Drift routes exclusively through [`src/drift/utils/path_utils.py`](../../src/drift/utils/path_utils.py) (enforced by `INV002` in `script/audit_invariants.py`):

| State | Predicate (`path_utils.py`) | POSIX Examples | Windows Examples | Policy |
| :--- | :--- | :--- | :--- | :--- |
| **State 1: Strictly Relative** | `check_is_relative_path(p)` (`not p.anchor`) | `src`, `sub/file.txt`, `.` | `src`, `sub\file.txt`, `.` | Allowed for relative & hybrid fields |
| **State 2: Partially Anchored** | `check_is_partially_anchored_path(p)` (`bool(p.anchor) and not p.is_absolute()`) | *(none on `PosixPath`)* | `/etc/foo`, `\foo`, `C:foo` | **Always rejected** (`ConfigError`) |
| **State 3: Strictly Absolute** | `check_is_absolute_path(p)` (`p.is_absolute()`) | `/etc/foo`, `/opt/app` | `C:/Users/test_user`, `C:\dir`, `\\srv\share` | Required for host targets & resolved tier roots |

* **Portable Relative Check**: `check_is_confined_relative_path(path, allow_dot=True)` checks **both** `check_is_relative_path(path)` and `check_is_relative_path(PureWindowsPath(as_posix(path)))`, normalizes `\` $\rightarrow$ `/`, and rejects `..` upward traversal as well as leading `/` (and `.` when `allow_dot=False`). This guarantees `/foo`, `\foo`, `C:foo`, `C:\foo`, and `../escape` are rejected identically on Linux, macOS, and Windows.
* **Hybrid Resolution**: `resolve_hybrid_path(path, base_dir, field_desc, error_cls)` rejects State 2 first, returns State 3 verbatim, or joins State 1 onto `base_dir`.

---

## 2. Config Path Categories & `""` / `"."` Policy

Python's `pathlib.Path("") == pathlib.Path(".")` can silently conflate an empty string (e.g. an unfilled placeholder or an empty `${VAR}` expansion) with the current directory `"."`. Drift separates raw emptiness (`""`) from literal `"."` strictly at parsing time (`parse_config_path` / `parse_optional_config_path` in [`src/drift/utils/config_utils.py`](../../src/drift/utils/config_utils.py)):

| Category | TOML Fields | Anchoring & Confinement | `""` (empty / whitespace) | `"."` / `Path(".")` | Expansion |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **1. Confined Repo-Relative** | `[workspace] {source,render,install,backup}_directory`, `[package] source_directory`, `[package] fully_controlled_dirs`, internal hook scripts (`drift_hooks/...`) | State 1 portable relative (no POSIX `/`, no Windows `\` or `C:`, no `..` escape) | **Error** (`ConfigError`) | Allowed **only** on `[package] source_directory`; **Error** everywhere else | None |
| **2. Repo-Bound Hybrid File** | `[workspace] hook_file`, `[package] hook_file`, `[secrets] secrets_file` / `key_file`, `[render.*] input_file` | State 1 (relative to `config/` or `src/<pkg>/`) or State 3 (absolute); reject State 2; `input_file` must stay strictly inside its base dir | **Error** on `hook_file` & `input_file`; **`None` (unset)** on `[secrets] secrets_file` / `key_file` | **Error** (a directory is never a concrete file) | `~` / `$VAR` / `%VAR%` on `[secrets]`; none on `hook_file` / `input_file` |
| **3. Host Target Root** | `[workspace] default_target_directory`, `[package] target_directory`, `[package] target_directory_windows` | Reject State 2; strictly absolute on its target platform (outside `drift_root` enforced at install time) | **Error** (`ConfigError`) | **Error** (`ConfigError`) | `~`, `$VAR`/`${VAR}`, Windows-only `%VAR%` |
| **4. Hook Executables** | `[hooks]`, `[hooks.windows]`, `[hooks.custom]` | Bare binary (`PATH`), confined `drift_hooks/<script>`, or State 3 / `~/` external script; reject State 2 | Scalar `""` / `"disable"` / `"disabled"` disables hook; list item is **Error** | **Error** (`"."`, `".."`, `"~"` rejected) | `~/` / `~\` on executable token |

### Policy Details
* **Inheriting Workspace Target Defaults**: To inherit `[workspace] default_target_directory`, omit `[package] target_directory` (do not set `""` or `"."`). Setting `""` or `"."` fails fast so empty `${VAR}` expansions or `"."` misunderstandings never silently deploy into `$HOME`.
* **Why `[secrets]` Allows `""` (and Rejects `"."`)**: TOML has no `null` literal; setting `secrets_file = ""` or `key_file = ""` in `config/drift_workspace.local.toml` lets a local override clear an encrypted vault file configured in `drift_workspace.toml` and fall back to default behavior (`empty_as_none=True, allow_dot=False`). Literal `"."` is still rejected because a directory cannot be a secrets or key file.
* **Runtime Sandbox Rebinding**: `[workspace] {source,render,install,backup}_directory` must be strictly relative in `drift_workspace.toml` (`WorkspaceSectionConfig.from_dict`), while `WorkspaceSectionConfig.validate()` allows State 3 absolute `Path` values at runtime when `WorkspaceConfig.with_install_sandbox(...)` redirects `install_directory` to `render/`.
* **Post-Expansion Dot Guard**: When `expand=True`, `parse_config_path` re-checks `resolved == Path(".")` *after* `expand_path(...)` so an environment variable set to `""` (`target_directory = "$EMPTY_VAR"`) fails instead of collapsing to `Path(".")`.

---

## 3. Target-Platform vs. Running-Platform Validation Matrix

A single Drift Git repository is routinely shared across Linux, macOS, and Windows. Path validation therefore separates **Cross-OS Syntax Validation** (which always runs on every OS to catch typos early) from **Host `Path` Binding** (which depends on the running platform):

| Scope / Config Field | Target Platform Semantics | Syntax Validation (Runs on **ALL** OSes) | Host `Path` Binding (Running Platform) |
| :--- | :--- | :--- | :--- |
| `target_directory_windows`, `[hooks.windows]`, `[hooks.windows.custom]` | **Windows-only** | Always validated with `PureWindowsPath` (and `shlex(..., posix=False)` for hooks) on every OS; rejects `""`, `"."`, and State 2 (`/` or `\` root-only, `C:rel`). | Applied **only** when `sys.platform == "win32"`. Not bound on POSIX. |
| `[workspace] default_target_directory` | **Active running host OS** | Must be non-empty, non-`.`, and State 3 strictly absolute after expansion on the running OS (`"~"` is universally portable; per-OS overrides live in `drift_workspace.local.toml` or `drift_workspace.py`). | Bound directly to host `Path`. |
| `[package]` & `[hooks]` when `[package.requirements] os` is **omitted or includes running OS** | **Active running host OS** | Validated strictly against the running OS's 3-state `Path` rules (e.g. `/etc/foo` without `target_directory_windows` or `requirements.os` fails fast on Windows). When `target_directory_windows` is also set on Windows, `target_directory` is still checked for non-empty/non-`.`. | Bound directly to host `Path` (`PackageSectionConfig`, `PackageContext`, `HookCommand`). |
| `[package]` & `[hooks]` when `[package.requirements] os` **explicitly excludes running OS** (e.g. `os = "linux"` on Windows, or `os = "windows"` on Linux) | **Foreign OS (inactive on this host)** | **Full syntax validation still runs** against the declared target OS flavor: `PurePosixPath` for POSIX-only packages (`is_posix_only`), `PureWindowsPath` for Windows-only packages (`is_windows_only`), and full `_parse_validated_hook_table` on `[hooks]` & `[hooks.windows]`. Genuine errors (`""`, `"."`, `C:bad`, `../escape.sh`, unknown keys) still fail everywhere. | Foreign absolute paths are **not** forced into incompatible host `Path` objects (`target_directory` binds to `workspace_config.default_target_path` as an inert canonical placeholder, foreign-absolute `hook_file` binds as `None`, and `compile_hook_specs_from_dict(..., bind_host_commands=False)` returns `{}`). Downstream `evaluate_requirements()` then cleanly returns `SKIPPED`. |
| Category 1 Confined Repo-Relative fields | **Platform-neutral** | Always validated identically on every OS via `check_is_confined_relative_path` / dual POSIX+Windows anchor checks. | Joined onto `drift_root`, `source_dir`, or `target_dir`. |

### Why Foreign-OS Placeholders Preserve Canonical Invariants & Fail-Fast Guardrails
* `PackageConfig.from_dict()` parses `[package.requirements]` **first** (Stage 1) before constructing `PackageSectionConfig`, `PackageContext`, and `PackageHooks`.
* `PackageRequirements.check_foreign_os_path_is_inactive_absolute(raw_text, field_desc)` owns the cross-OS predicate:
  * Between POSIX peers (`darwin`-only package loaded on Linux), `PosixPath("/Library/...")` is already a valid host `Path`, so no placeholder swap occurs.
  * Across the POSIX $\leftrightarrow$ Windows boundary (`linux`-only `/etc/...` loaded on Windows, or `windows`-only `C:/...` loaded on Linux), valid foreign absolute paths skip host binding while keeping `PackageSectionConfig.validate()`, `PackageContext.validate()`, and `HookCommand.validate()` **100% strict and unweakened**.
* **Fail-Fast Execution & Accessor Guards** (preventing accidental execution against placeholder paths or silent no-ops when a caller skips `evaluate_requirements()`):
  * `PackageConfig.assert_host_os_compatible(operation)` and `PackageConfig.get_target_directory()` immediately raise `ConfigError` when `[package.requirements] os` excludes the running host OS (protecting `drift add`, `install`, `uninstall`, `reverse-sync`, and pre-flight assertions).
  * `PackageHooks` carries `host_os_mismatch_reason: Optional[str]` (requiring `specs` to be empty when set); `PackageHooks.trigger(...)` and `PackageHooks.check_missing_hooks(...)` raise `ConfigError` instead of silently returning `HookResult.skipped` / `[]`.
  * `trigger_hook.py` (`drift hook`) checks `pkg_config.assert_host_os_compatible(...)` before looking up hooks, raising an explicit OS-mismatch error instead of `"No hooks are configured"`.
  * `package_health.py` (`drift health --from source`) returns `PackageHealthStatus.SKIPPED` with the OS-mismatch reason instead of misleading `NO_HOOK`.
* `resolve_package_hook_path()` in [`src/drift/hooks/package_config_hook.py`](../../src/drift/hooks/package_config_hook.py) applies the same foreign-OS absolute check before calling `resolve_hybrid_path`, so Linux-only packages declaring an absolute POSIX `hook_file` also skip cleanly on Windows during Phase 1 loading.

---

## 4. Expansion, Parsing Primitives & Output Formatting

* **Expansion (`expand_path`)**:
  1. `%VAR%` expansion runs **strictly on Windows** (`sys.platform == "win32"`), matching `os.environ` case-insensitively with `COMMON_WINDOWS_PATH_ENVS` fallbacks.
  2. `$VAR` / `${VAR}` expansion runs via `posixpath.expandvars`.
  3. On Windows, backslashes are normalized to `/` before `~` expansion so `~/...` and `~\...` behave identically.
  4. Leading `~` / `~/` expands via `Path.home()`.
* **Parsing Primitives (`config_utils.py`)**:
  * `parse_config_path(raw_val, field_name, default=None, expand=False, allow_dot=False, context="") -> Path`: Required path parser; always rejects empty strings and rejects `"."` / `Path(".")` unless `allow_dot=True`.
  * `parse_optional_config_path(raw_val, field_name, expand=False, empty_as_none=False, allow_dot=False, base_dir=None, must_be_inside_base=False, context="") -> Optional[Path]`: Optional path parser composing `parse_config_path`, optional `"" -> None` clearing (`empty_as_none=True`), 3-state checks, and `base_dir` resolution / strict containment (`resolve_path_within_base_dir`).
* **Pathlib Identity Algebra**: Never guard `base / rel` against `Path(".")` (`base / Path(".") == base`).
* **Wire, Log & Error Formatting**:
  * Never interpolate raw `Path` / `PurePath` via `str(p)` or `f"{p}"`. Always call `p.as_posix()`, `as_posix(p)`, or `to_relative_posix(p, drift_root)` in logs, errors, `format_text()`, JSON/TOML payloads, dict keys, and Git args.
  * Use `as_windows(p)` strictly for Windows-native command arguments, and pass `Path` / `os.fspath(p)` strictly at OS/subprocess boundaries.

---

## 5. Testing & Authoring Checklist for New Path Fields

1. Classify the field into one of the 4 categories above and choose matching `parse_config_path` / `parse_optional_config_path` flags (`allow_dot`, `empty_as_none`, `expand`, `base_dir`, `must_be_inside_base`).
2. Mirror the exact canonical invariant in `validate()` (reject non-`Path`, `Path(".")` when `allow_dot=False`, State 2 partially anchored paths, and `..` escapes for confined relative paths).
3. Test `""`, `"   "`, `"."`, `Path(".")`, non-string scalars (`123`, `True`), State 2 paths (`C:rel`, `\rooted`, `/rooted` on Windows), and cross-OS `[package.requirements] os` interaction when applicable.
4. Always call `.resolve()` on synthetic `Path("/...")` test fixtures passed to strict-absolute validators (`WorkspaceConfig.drift_root`, `PackageContext`, leaf plans) so tests remain valid on Windows (`C:\...`).
