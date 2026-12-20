# `src/drift/utils/` — Layer 0 Foundation Utilities Module Map

## 1. Subpackage Purpose & Architectural Boundary
* **Architectural Layer**: **Layer 0 (Foundation Utilities)**
* **Core Responsibility**: Provides low-level, domain-agnostic helper functions and foundational primitives for 3-state cross-platform path validation, filesystem mutation/inspection, TOML parsing/serialization, topological environment DAG resolution, Git sub-repository operations, subprocess execution, host platform probing, editor launching, and dynamic Python hook loading.
* **Dependency Rules**:
  * **Allowed Imports**: Standard library modules and minimal base constants/exceptions from [`../core/constants.py`](../core/constants.py), [`../core/exceptions.py`](../core/exceptions.py), and [`../core/mixins.py`](../core/mixins.py).
  * **Forbidden Imports**: Must **never** import from `models/`, `config/`, `hooks/`, `render/`, `primitives/`, or `cli/`.

---

## 2. Internal Dependency Order (Bottom-Up)
1. **Pure Functional & Path Primitives**: [`func_utils.py`](func_utils.py) $\rightarrow$ [`path_utils.py`](path_utils.py), [`toml_utils.py`](toml_utils.py) $\rightarrow$ [`toml_edit.py`](toml_edit.py), [`config_utils.py`](config_utils.py), [`host_facts.py`](host_facts.py)
2. **Environment & Process**: [`process_utils.py`](process_utils.py), [`env_utils.py`](env_utils.py), [`python_hook_utils.py`](python_hook_utils.py)
3. **Filesystem & Git Operations**: [`file_inspect.py`](file_inspect.py), [`file_ops.py`](file_ops.py), [`git_utils.py`](git_utils.py), [`editor_utils.py`](editor_utils.py), [`workspace_root.py`](workspace_root.py)

---

## 3. Module & Public API Catalog

### [`func_utils.py`](func_utils.py) — Functional Control-Flow, Null-Safety & Collection Helpers
* `partition(pred: Callable[[T], bool], items: Iterable[T]) -> Tuple[List[T], List[T]]` & `star_partition(pred: Callable[..., Any], items: Iterable[T]) -> Tuple[List[T], List[T]]`: Splits items (or unpacked tuple items) into `(truthy_list, falsy_list)`.
* `star_filter(pred: Callable[..., Any], items: Iterable[T]) -> Iterator[T]`: Filters an iterable of tuples by unpacking each element into `pred(*item)` (`filter` counterpart of `itertools.starmap`).
* `SpliceSpan(start, end, replacement)` & `splice_spans(seq: Sequence[T], spans: Sequence[SpliceSpan[T]]) -> Tuple[T, ...]`: Generic 1D slice replacement container (with `.overlaps_closed()`) and single-pass $O(N)$ gap-interleaving sequence splicer.
* `branch(pred1, fn1, ..., default_fn) -> T`: Lazy odd-arity `when-then-...-else` evaluator; evaluates predicates left-to-right and invokes the first matching `fn_k()`, or `default_fn()`.
* `choose(pred1, val1, ..., default_val) -> T`: Eager counterpart of `branch()`; returns the first matching `val_k` or `default_val` verbatim (callable values are never invoked). Use `branch()` when any candidate is expensive, side-effecting, or only valid under its condition.
* `when_not_none(a: Optional[S], b: Union[Callable[[S], Optional[T]], Callable[[], Optional[T]], Optional[T]]) -> Optional[T]`: Chooses/invokes `b` when `a is not None`, otherwise returns `None`.
* `when_none(a: Optional[S], b: Union[Callable[[], T], T]) -> Union[S, T]`: Chooses/invokes fallback `b` when `a is None`, otherwise returns `a`.
* `pluralize(count: int, singular: str, plural: Optional[str] = None) -> str` & `format_counted_items(items: Sequence[str], singular: str, plural: Optional[str] = None) -> str`: Singular/plural noun selection and counted comma-separated list formatting (e.g. `'1 package: mise'`, `'2 packages: a, b'`, `'0 packages'`).

### [`path_utils.py`](path_utils.py) — 3-State Path Taxonomy, String Formatting & Dot-Prefix Translation
* `as_posix(path: Union[str, PurePath]) -> str`: Converts a `Path`, `PurePath`, or string into a POSIX path string.
* `as_windows(path: Union[str, PurePath]) -> str`: Converts a `Path`, `PurePath`, or string into a Windows backslash path string.
* `expand_path(path_input: Union[str, Path]) -> Path`: Expands `~` and environment variables (`$VAR`, `%VAR%`) into a `Path`.
* `check_has_path_separator(token: str) -> bool`: Returns `True` iff `token` contains `/` or `\`.
* `check_is_relative_path(path: PurePath) -> bool`: Returns `True` iff `not path.anchor` (**State 1: Strictly Relative**).
* `check_is_partially_anchored_path(path: PurePath) -> bool`: Returns `True` iff `bool(path.anchor) and not path.is_absolute()` (**State 2: Partially Anchored**, e.g. Windows `/foo`, `\foo`, or `C:foo`).
* `check_is_absolute_path(path: PurePath) -> bool`: Returns `True` iff `path.is_absolute()` (**State 3: Strictly Absolute**, root on POSIX, drive/UNC + root on Windows).
* `check_is_confined_relative_path(path: PurePath, allow_dot: bool = True) -> bool`: Returns `True` iff `path` is strictly relative across both POSIX and Windows (State 1, rejecting leading `/`, `\`, and Windows drive anchors) and does not escape upward via `..` (nor collapse to `.` when `allow_dot=False`).
* `resolve_hybrid_path(path: Path, base_dir: Path, field_desc: str = "path", error_cls: Type[Exception] = ValueError) -> Path`: Resolves a 3-state hybrid path (returns `path` if strictly absolute, `base_dir / path` if relative, or raises `error_cls` if partially anchored).
* `is_relative_to(path: Path, other: Path) -> bool`: Cross-version `Path.is_relative_to` check.
* `encode_dot_prefix(relative_path: Path) -> Path`: Translates `dot-` segments to `.` (`dot-config/nvim` $\rightarrow$ `.config/nvim`). Requires `check_is_relative_path(relative_path)`.
* `decode_dot_prefix(relative_path: Path) -> Path`: Translates `.` segments back to `dot-` (`.config/nvim` $\rightarrow$ `dot-config/nvim`). Requires `check_is_relative_path(relative_path)`.
* `relative_path_between(from_dir: Path, to_path: Path) -> Path`: Computes relative path from `from_dir` to `to_path`.
* `normalize_readlink_target(raw: str) -> Path`: Strips Windows extended-length prefixes (`\\?\UNC\` $\rightarrow$ `\\`, `\\?\`) from `os.readlink()` output on `win32`; leaves POSIX unchanged.
* `compute_relative_symlink_target(source_path: Path, link_parent_dir: Path) -> Path`: Computes relative symlink target pointing from `link_parent_dir` to `source_path`.
* `to_relative_path(path: Path, base_dir: Path) -> Path` & `to_relative_posix(path: Path, base_dir: Path) -> str`: Converts `path` relative to `base_dir`.
* `rebase_path(path: Optional[Path], old_base: Path, new_base: Path) -> Optional[Path]`: Rebases `path` from `old_base` onto `new_base` if relative to `old_base`.

### [`file_inspect.py`](file_inspect.py) — Read-Only Filesystem Inspection & Hashing
* `is_binary_file(file_path: Path) -> bool`: Detects NUL bytes in the first 8 KB.
* `file_hash(file_path: Path) -> str`: Computes MD5 hex digest of a file for change tracking.
* `normalize_newlines(content: bytes, line_ending: LineEnding = LineEnding.LF) -> bytes`: Normalizes CRLF/LF line endings.
* `contents_differ(file1: Path, file2: Path, convert_line_endings: Optional[bool] = None) -> bool`: Compares regular file contents (follows symlinks, raises `ValueError` on directories, returns `False` when both paths are missing or both are broken symlinks).
* `permissions_differ(file1: Path, file2: Path) -> bool` & `is_mode_only_change(file1: Path, file2: Path, ...) -> bool`: Compares POSIX executable/mode bits (`0o777`).
* `tree_files(dir_path: Path) -> List[Path]`: Recursively lists relative file paths under `dir_path`.
* `is_temp_file(file_name_or_path: Union[str, Path]) -> bool`: Matches `TEMPORARY_FILE_PATTERNS`.
* `is_concrete_dir(path: Path) -> bool`: Returns `True` iff `path.is_dir() and not path.is_symlink()`.
* `resolve_symlink_target(path: Path) -> Tuple[Path, bool]`: Safely resolves symlinks, returning `(target_path, is_broken)` (`(path, False)` for non-symlinks; `(resolved_target, True)` for broken links; `(path, True)` on `OSError`/`RuntimeError`).
* `check_symlinks_same_target(link_a: Path, link_b: Path) -> bool`: Compares two symlinks by normalized raw `os.readlink()` target via `normalize_readlink_target()`.
* `is_internal_lock_file(path: Path, base_dir: Optional[Path] = None) -> bool`: Identifies `.drift/render_lock.json`.
* `is_internal_render_artifact(path: Path, base_dir: Optional[Path] = None) -> bool`: Identifies `.drift/render` and any entries beneath it.
* `is_render_only_control_path(path: Path, base_dir: Optional[Path] = None) -> bool`: Identifies render-only control-plane artifacts (`.drift/render_lock.json` or `.drift/render/`).
* `check_is_trackable(path: Path, base_dir: Optional[Path] = None) -> bool`: Filters out render-only control-plane artifacts, temp files, and concrete directories while keeping symlinks and user files.
* `check_can_symlink() -> bool`: Probes whether the current OS/user can create symlinks.

### [`file_ops.py`](file_ops.py) — Physical Filesystem Mutations (with Optional `sudo`)
* `ensure_dir(path: Path, sudo: bool = False) -> None`: Creates directory hierarchy (`mkdir -p`).
* `assert_writable(path: Path, sudo: bool = False) -> None`: Raises `PermissionError` if `path` (or nearest existing ancestor) is not writable.
* `prune_empty_parents(dir_path: Path, limit_dir: Path, sudo: bool = False) -> None`: Removes empty parent directories upward stopping at `limit_dir` (delegating to `sudo rmdir` when `sudo=True` and directory inspection raises `PermissionError`).
* `copy_permissions(src: Path, dst: Path, sudo: bool = False) -> None`: Synchronizes POSIX file mode bits (`& 0o777`) from `src` to `dst`, skipping symlinks and logging failures symmetrically.
* `remove_tree(path: Path, sudo: bool = False) -> None`: Recursively removes a directory tree or file (`rm -rf` / `shutil.rmtree` with read-only clearing).
* `remove_file_or_empty_dir(path: Path, sudo: bool = False) -> bool`: Safely removes a file, symlink, or **empty** directory (`rmdir`); skips non-empty directories with a warning (and lets `sudo rmdir` enforce emptiness on unreadable `0o700` dirs on POSIX).
* `remove_with_parents(file_path: Path, limit_dir: Optional[Path] = None) -> None`: Removes file and prunes empty parent directories up to `limit_dir`.
* `create_symlink(src: Path, dst: Path, sudo: bool = False) -> None` & `copy_symlink(src: Path, dst: Path, sudo: bool = False) -> None`: Creates or clones relative/target symlinks.
* `copy_file(src: Path, dst: Path, sudo: bool = False, line_ending: LineEnding = LineEnding.PRESERVE, follow_symlinks: bool = True) -> None`: Copies file preserving permissions and optional line-ending normalization.
* `write_file(dst: Path, content: Union[str, bytes], sudo: bool = False, permission: Optional[int] = None) -> None`: Atomically writes content to `dst` (temp file + `os.replace`, or `sudo mv`). `permission=None` preserves an existing regular file's mode; new files (or replaced symlinks) get `0o666 & ~umask`.
* `copy_tree(src: Path, dst: Path, sudo: bool = False) -> None` & `move_tree(src: Path, dst: Path, sudo: bool = False) -> None`: Copies or moves directory trees or files.

### [`env_utils.py`](env_utils.py) — 6-Tier Pure In-Memory Environment Resolution, Platform Matching & Kahn's DAG
* **Platform-Aware Env Primitives** (single source of truth for Unix exact casing vs. Windows case-insensitive matching via uniform `key.upper()` while preserving winning key casing on merge — zero `drift_*` prefix special cases):
  * `canonical_env_key(key: str, *, case_insensitive: Optional[bool] = None) -> str`: Returns the platform lookup/comparison key (`key` on Unix; `key.upper()` on Windows).
  * `merge_env_dicts(*mappings, case_insensitive: Optional[bool] = None) -> Dict[str, str]`: Merges environment mappings from lowest to highest precedence with platform-aware case-insensitive deduplication (preserving the highest-precedence key's original casing) and `Path -> as_posix()` conversion.
  * `normalize_env_dict(env_map: Mapping[str, Any], *, case_insensitive: Optional[bool] = None) -> Dict[str, str]`: Returns a plain deduplicated `Dict[str, str]` copy preserving winning key casing.
  * `prepare_env_lookup(env_map: Mapping[str, Any], *, case_insensitive: Optional[bool] = None) -> Mapping[str, Any]`: Returns a read-only mapping keyed by `canonical_env_key` (zero-copy on Unix; upper-keyed dict on Windows).
  * `get_env_value(env_map: Mapping[str, str], key: str, default=None, *, case_insensitive: Optional[bool] = None) -> Optional[str]`: Platform-aware uniform lookup (zero exact-then-fallback branching).
  * `get_env_path_value(env_map: Mapping[str, str], *, case_insensitive: Optional[bool] = None) -> str`: Delegates to `get_env_value(env_map, "PATH", "", case_insensitive=case_insensitive)` so `shutil.which(..., path=...)` never silently falls back to host `os.environ["PATH"]`.
  * `update_env_dict(target, source, overwrite=True, env_keep=None, *, case_insensitive: Optional[bool] = None) -> MutableMapping[str, str]`: Pure in-memory dictionary updater that explicitly raises `ValueError` if `target is os.environ`, matching `target` / `env_keep` via `canonical_env_key`, preserving winning key casing from `source`, and pruning stale case-colliding keys when overwriting on Windows.
* `EnvConfig`: Immutable container for `default`, `override`, `fallback`, and `secrets` environment mappings (`parse_env_dict(data, context_name="") -> EnvConfig` aggregates all unknown `[env]` keys, non-table sub-sections, and non-scalar values into a single `ConfigError`).
* `EnvImpact`: Compiled two-phase environment delta (`defaults`, `overrides`, `secret_keys`, `declared_keys`) exposing:
  * `.restricted_env(base_env=os.environ, *, case_insensitive=None) -> Dict[str, str]`: Closed over declared keys (preserving declared key casing invariant to host casing variations on Windows) for deterministic Render DAG Merkle hashing.
  * `.full_env(base_env=os.environ, *, case_insensitive=None) -> Dict[str, str]`: Full environment for TOML interpolation and explicit subprocess execution (merged via `merge_env_dicts`, zero `os.environ` mutation).
* `build_env_impact(effective: EnvConfig, all_facts=None, *, case_insensitive=None) -> EnvImpact` & `EnvResolve(current, effective, raw, all_facts)`: Pure `@dataclass(frozen=True)` with `EnvResolve.create(current=None, effective=None, raw=None, all_facts=None)` (defaulting `raw` from `current` when omitted, wrapping `all_facts` in `MappingProxyType`) and `@cached_property .impact -> EnvImpact` derived lazily from `(effective, all_facts)`.
* `resolve_env_configs(current_layer, lower_layer=None, package_facts=None, *, interpolate_current=True) -> EnvResolve`: Resolves the 6-tier environment hierarchy purely in-memory via `merge_env_dicts` and `update_env_dict` (preserving `raw` pre-interpolation values and skipping `${VAR}` expansion of `current_layer` when `interpolate_current=False`).
* `topological_sort(graph: Mapping[T, Set[T]], error_cls=ValueError) -> List[T]`: Generic Kahn's algorithm topological sort with cycle detection.
* `topological_sort_env(raw_env: Mapping[str, str], error_cls=ConfigError, *, case_insensitive=None) -> List[str]`: Sorts environment variable keys by `${VAR}` reference dependencies (matching references via `canonical_env_key` on Windows).
* `interpolate_config_dict(data: Dict[str, Any], env: Mapping[str, str], exclude_keys=None, error_cls=ConfigError) -> Dict[str, Any]`: Recursively interpolates `${VAR}` across parsed config dictionaries.
* `python_envsubst(template_content: str, error_cls: Type[DriftError], env: Optional[Mapping[str, str]] = None, *, case_insensitive=None) -> str`: Pure-Python `envsubst` supporting `$VAR`, `${VAR}`, and `\$` / `\${` escaping with uniform `prepare_env_lookup` + `canonical_env_key` matching.
* `extract_var_refs(value: str) -> FrozenSet[str]`: Extracts unescaped `$VAR` / `${VAR}` reference names using `ENV_VAR_PATTERN` (shared by Kahn's env DAG sort and built-in `internal` render engine variable projection).
* `read_plain_secrets_file(file_path: Path, required: bool = False) -> Dict[str, str]`, `parse_env_text(content: str, strict: bool = False, source_desc: str = "env") -> Dict[str, str]`, `parse_env_file(file_path: Path) -> Dict[str, str]`.

### [`toml_edit.py`](toml_edit.py) — Format-Preserving TOML Text Editing
* `set_toml_table_bools(text, table_keys, updates: Mapping[str, bool], create_table_if_missing=False) -> TomlBoolEditResult`: Line-surgical boolean edits inside a `[table]` section. Rewrites only the value token of existing single-line keys (keeping indentation, key quoting, `=` spacing, trailing comments), inserts missing keys after the section's last assignment, keeps CRLF and a missing final newline as-is, and raises `ValueError` on multi-line values, dotted-key conflicts, or a missing table (unless `create_table_if_missing`).
* `scan_toml_logical_lines(text) -> List[TomlLogicalLine]` & `find_toml_table_span(lines, table_keys) -> Optional[TomlTableSpan]`: Tokenizer-aware structure discovery (reuses `_ParserState` / `_strip_line_comment`), ignoring commented headers and header-like text inside multiline strings.
* `format_toml_key(key) -> str` & `split_toml_dotted_key(raw) -> List[str]`: Bare-vs-quoted key emission and unquoted-dot key splitting.
* `TomlEditAction` (`UPDATED` / `INSERTED` / `UNCHANGED`), `TomlLineKind`, `TomlLogicalLine`, `TomlTableSpan`, `TomlBoolEditResult`.

### [`config_utils.py`](config_utils.py) & [`toml_utils.py`](toml_utils.py) — Config Predicates & TOML Engine
* `get_nested_from(data: dict, keys: Union[str, Sequence[str]], default=None, required=False, is_table=False, context="configuration") -> Any`: Traverses nested dict paths with type/presence validation.
* `suggest_closest_key(unknown_key: Any, known_keys: Iterable[str]) -> Optional[str]` & `validate_known_keys(data: Mapping, known_keys: Iterable[str], context: str = "", message_prefix: Optional[str] = None, suffix: str = "") -> None`: Raises `ConfigError` on unknown keys with automatic `"Did you mean '...'?"` guidance (including `version`/`schema_version`/`config_version` $\to$ `syntax_version`).
* `parse_syntax_version(data, *, supported_version: int, context: str, default_when_missing: Optional[int] = None) -> int`: Validates top-level `syntax_version` integers (rejecting booleans, non-integers, non-positive values, and unsupported versions) before table-key validation.
* `parse_string_or_list_field(raw_val: Any, field_name: str, *, context: str = "", suffix: str = "") -> Tuple[str, ...]` & `load_known_table_fields(data, field_parsers, *, known_keys=None, context="", message_prefix=None, suffix="") -> Dict[str, Any]`: Reusable scalar-or-list non-empty string parser and single-pass multi-error TOML table loader aggregating unknown-key and per-field `ConfigError`s.
* `parse_bool_value(val: Any, default: bool = False, strict: bool = False, context: str = "") -> bool`: Coerces boolean values.
* `parse_command_tokens(raw_cmd: Any, field_name: str = "command", context: str = "") -> List[str]`: Parses a command string (`shlex.split(..., posix=True)`) or sequence of non-empty strings into `List[str]`.
* `parse_config_path(raw_val: Any, field_name: str = "path", default: Optional[Path] = None, expand: bool = False, allow_dot: bool = False, context: str = "") -> Path`, `parse_optional_config_path(raw_val: Any, field_name: str = "path", expand: bool = False, empty_as_none: bool = False, allow_dot: bool = False, base_dir: Optional[Path] = None, must_be_inside_base: bool = False, context: str = "") -> Optional[Path]`, & `resolve_path_within_base_dir(path: Path, base_dir: Path, field_name: str = "path", context: str = "") -> Path`: Coerces `(str, Path)` configuration fields into `Path` or `Optional[Path]` with empty/`.` guards (`empty_as_none` for TOML clearable files, `allow_dot` for root-default subdirs), optional `~` / `$VAR` / `%VAR%` expansion, 3-state checks, and strict `base_dir` containment validation.
* `capture_config_error(fn: Callable[[], T]) -> Tuple[Optional[T], Optional[str]]` & `partition_config_outcomes(outcomes) -> Tuple[Tuple[T, ...], Tuple[str, ...]]`: Generic `ConfigError` outcome-tuple capture and single-pass `(values, errors)` partitioner for multi-error config parsers.
* `check_bool_fields(obj, field_names, context="", prefix="") -> Tuple[str, ...]`, `check_field_types(obj, field_specs, context="", allow_none=False, prefix="") -> Tuple[str, ...]`, `check_duplicate_keys(items, key_fn, format_err) -> Tuple[str, ...]`, `check_is_valid_hook_timeout(val) -> bool`, & `parse_hook_timeout(raw_val, label, context="", *, allow_none=False) -> Optional[float]`: Composable dataclass `validate()` primitives for strict booleans, typed fields (rejecting `bool` on `int`/`float`), duplicate-key detection, and canonical hook timeout validation/parsing (positive finite float or disable sentinels `false` / `-1` / `'false'` / `'none'` / `'disable'` $\rightarrow$ `None`).
* `parse_toml(content: str) -> dict`, `format_toml_parse_error(err, source_path=None, *, is_rendered_template=False) -> str`, `parse_config_toml(content, source_path=None, *, is_rendered_template=False) -> dict`, `dump_toml(data: dict) -> str`, `merge_toml(dict_a: dict, dict_b: dict) -> dict`: Zero-dependency TOML parser (`tomllib` on Python 3.11+ with custom fallback parser), actionable `ConfigError` TOML diagnostics (including Windows backslash-escape hints for rendered templates and static configs), recursive serializer (supporting arbitrary-depth nested subtables and `[[array_of_tables]]`), and deep table merger.

### [`git_utils.py`](git_utils.py) — Sub-Repository Git Operations
* `GitRename(old_path: Path, new_path: Path)` & `GitStatusChanges(added, modified, deleted, renamed)`: Structured porcelain status models.
* `unquote_git_path(path_str: str) -> str`: Unquotes Git C-style quoted paths (handling spaces and non-ASCII).
* `get_git_status_porcelain(repo_path: Path, pkg_path: Optional[Union[str, Path]] = None) -> List[str]`: Trackable-filtered porcelain query (`-uall`).
* `has_uncommitted_modifications(repo_path: Path, sub_path: Optional[Union[Path, str]] = None) -> bool`: General dirty-tree check.
* `parse_git_status_porcelain(repo_path: Path, pkg_name: Optional[str] = None) -> GitStatusChanges`: Structured status parser mapped to `GitStatusChanges`.
* `commit_repo_changes(repo_path: Path, commit_message: str, target_pkgs: Sequence[str] = (), repo_name: str = "repository") -> bool`: Target-scoped `add` and `commit`, resetting cleanly if empty.
* `commit_staged_repo_changes(repo_path: Path, commit_message: str, repo_name: str = "repository") -> bool`: Clean-tree stage verification and `commit`.
* `get_git_toplevel(dir_path: Path) -> Path`: Pure Git toplevel lookup (raises `RuntimeError` outside a work tree). **Never** use it to locate the drift workspace root.
* `is_git_tracked(dir_path: Path) -> bool`: Returns True if the directory is tracked by a git repository.
* `is_bare_repository(dir_path: Path) -> bool`: Checks for bare repository.
* `is_detached_head(dir_path: Path) -> bool`: Checks for detached HEAD.
* `is_merge_or_rebase_in_progress(dir_path: Path) -> bool`: Checks for active merge or rebase.
* `assert_git_repository_health(dir_path: Path) -> None`: Pre-flight assertion against bare, detached, or mid-merge/rebase git configurations.
* `check_repo_can_commit(repo_path: Path) -> Optional[str]`: Pre-flight user.name/email check, falling back to process envs.
* `check_repo_git_user_synced(repo_path: Path, expected_name: Optional[str] = None, expected_email: Optional[str] = None) -> Optional[str]`: Validates local repo identity.
* `configure_repo_git_user(repo_path: Path, user_name: Optional[str] = None, user_email: Optional[str] = None) -> None`: Configures local git user/email.
* `git_init_repo(dir_path: Path, name: str) -> bool`: Idempotent git initialization.
* `append_to_gitignore(drift_root: Path, folders_to_ignore: Sequence[str]) -> None`: Safe `.gitignore` addition.

### [`workspace_root.py`](workspace_root.py) — Marker-Based Workspace Root Discovery
* `check_is_drift_workspace_root(dir_path: Path) -> bool`: True if `dir_path/config/` contains any `WORKSPACE_ROOT_MARKER_FILE_NAMES` file.
* `iter_self_and_ancestor_dirs(start_dir: Path) -> Iterator[Path]`: Resolved `start_dir` followed by its parents.
* `find_drift_workspace_root(start_dir: Path) -> Optional[Path]`: Nearest marked ancestor (nearest wins for nested workspaces).
* `resolve_drift_workspace_root(start_dir: Path) -> Path`: Same, raising `WorkspaceNotFoundError` (`ConfigError`, exit `2`) with an actionable hint. Used by `DriftCLIContext.get_drift_root()`.

### [`process_utils.py`](process_utils.py), [`host_facts.py`](host_facts.py), [`editor_utils.py`](editor_utils.py) & [`python_hook_utils.py`](python_hook_utils.py)
* `decode_process_stream(val: Optional[Union[str, bytes]], encoding: str = "utf-8") -> str`: Normalizes optional `str` or `bytes` process output into a decoded string.
* `format_subprocess_env_diff(effective_env, base_env=None, mask_keys=()) -> Optional[str]`: Computes a single sorted, secret-masked `[External] Env diff (...)` summary of added/updated/removed keys relative to `base_env` (case-insensitive on Windows), returning `None` when unchanged.
* `run_command(cmd, sudo=False, streaming=False, suppress_output=False, mask_env_keys=(), **kwargs)`: Unified `shell=False` subprocess runner with UTF-8/encoding handling, Windows PATH shell resolution (`_resolve_windows_shell_executable` via `get_env_path_value(..., case_insensitive=True)` covering `bash`, `zsh`, `fish`, `nu`, `pwsh`, `powershell`), consolidated masked `[External] Env diff` debug logging when `env` is supplied, and ANSI stream cleanup.
* `has_admin_privileges() -> bool` & `assert_can_escalate(packages=(), operation=None) -> None`: Checks root/Admin privileges or passwordless/cached `sudo` capability (identifying the packages requiring sudo in logs and errors); raises `AdminPrivilegeError` / `PermissionError` on failure.
* `SystemFacts`, `init_system_facts() -> Dict[str, str]`, `get_cached_system_facts() -> Dict[str, str]`: Probes and caches `drift_os`, `drift_arch`, `drift_distro`, `drift_hostname`, `drift_user`, and `drift_ip_addresses` without mutating `os.environ`.
* `launch_single_file_editor(file_path: Path) -> None` & `launch_side_by_side_editor(file_pairs: Sequence[Tuple[Path, Path]]) -> None`: Launches `$VISUAL` / `$EDITOR` (`<editor> <left> -c "vert diffsplit <right>"` for Neovim/Vim, `code` / `codium` / `code-oss` / `code-insiders` `--wait --diff`, `emacs --eval '(ediff-files ...)'`).
* `load_python_module(module_path: Path, module_name: str)` & `execute_python_hook(hook_path: Path, func_name: str, context: Any, ...)`: Dynamically imports and executes Python preprocessor hook functions.

---

## 4. Local Invariants & Modification Rules
1. **3-State Path Discipline**: Centralize all relative/partial/absolute path classification through `check_is_relative_path(p)` (**State 1**), `check_is_partially_anchored_path(p)` (**State 2**), and `check_is_absolute_path(p)` (**State 3**). Never treat `bool(p.anchor)` as "is absolute" — on hybrid paths, reject `check_is_partially_anchored_path(p)` first and branch on `check_is_absolute_path(p)`.
2. **Host Directory Deletion Safety**: `remove_file_or_empty_dir` must never recursively delete non-empty directories (`rmdir` only); recursive `remove_tree` is restricted to internal workspace/sandbox directories or explicitly confirmed source deletions.
3. **Zero Ambient `os.environ` Pollution & Unified Platform Key Canonicalization**: Drift never mutates process-global `os.environ` anywhere in the codebase (`init_system_facts`, `resolve_env_configs`, `execute_python_hook`, template rendering, and lifecycle hook execution) — `update_env_dict` explicitly raises `ValueError` if passed `os.environ`, and child processes receive explicit `env=` dicts via `EnvImpact.full_env(os.environ)` with consolidated masked `format_subprocess_env_diff` debug logging. All plain-dict environment layering and lookups route through `env_utils.py` (`canonical_env_key`, `merge_env_dicts`, `normalize_env_dict`, `prepare_env_lookup`, `get_env_value`) with zero ad-hoc `sys.platform == "win32"` env casing checks or exact-then-fallback branches elsewhere.

---

## 5. Related Feature Docs & Targeted Tests
* **Feature Specifications**: [`docs/internals/path_conventions.md`](../../../docs/internals/path_conventions.md), [`docs/internals/env_modeling.md`](../../../docs/internals/env_modeling.md), [`docs/internals/configuration_and_hooks.md`](../../../docs/internals/configuration_and_hooks.md)
* **Targeted Unit Tests**:
  ```bash
  PYTHONPATH=src python3 -m unittest tests/test_utils.py
  PYTHONPATH=src python3 -m unittest tests/test_file_utils.py
  PYTHONPATH=src python3 -m unittest tests/test_env.py
  PYTHONPATH=src python3 -m unittest tests/test_toml_parser.py
  PYTHONPATH=src python3 -m unittest tests/test_toml_edit.py
  PYTHONPATH=src python3 -m unittest tests/test_host_facts.py
  ```
