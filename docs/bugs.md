# 🐛 Drift Engineering Bug & Postmortem Ledger

This document is Drift's permanent record of **open, deferred, and fixed engineering bugs**, tracking the commit where each defect was discovered (`Found At`), the commit that fixed it (`Fixed In`), its regression test, and postmortem takeaways for profound defects.

* **Completed Engineering Milestones**: [`docs/changes.md`](changes.md)
* **Deferred Tech Debt & Refactors**: [`docs/tech_debt.md`](tech_debt.md)
* **Forward Roadmap**: [`docs/roadmap.md`](roadmap.md)
* **Architecture & Subsystem Index**: [`docs/architecture.md`](architecture.md)

**Conventions:**
- IDs (`BUG-001`, `BUG-002`, …) are strictly monotonic and never renumbered.
- `Found At` is the 7-char commit hash where the defect was verified; `Fixed In` is the 7-char commit hash that resolved it (or `—` if open/deferred).
- Commit-hash updates are recorded in a follow-up `docs(bugs,changes): ...` sync commit right after a fix batch lands so every hash is exact.

---

## 1. Open, Deferred & Intentional-Contract Items

| ID | Severity | Subsystem | Summary | Found At | Status |
| --- | --- | --- | --- | --- | --- |
| `BUG-047` | Medium | Adopt (`adopt_derender.py`) | Spurious EOF-newline-only `CleanPatchHunk` on `RH_EQUAL` when `T` omits trailing newline and render adds one | `0f080d8` | `open` (needs contract decision) |
| `BUG-010b` | Low | Utils (`file_ops.py`) | Pre-sudo `.exists()`/`.is_dir()`/`.is_symlink()` on Python `< 3.12` under non-`+x` ancestor dirs | `c8bdce4` | `deferred` |
| `BUG-028` | Low | Core (`state_registry.py`) | `check_is_package_rollback_eligible()` rejects committed packages whose `install/<pkg>/` dir was deleted | `0f080d8` | `intentional-contract` |

### Details
- **`BUG-047` (Wave 3 `W3-M7`)**: In [`adopt_derender.py`](../src/drift/adopt/adopt_derender.py), `_extract_clean_pos_replacement()` compares `t_tokens[-1].has_newline != h_tokens[-1].has_newline` even when `R == H` (`RH_EQUAL`), mutating template `T`'s trailing newline despite zero host drift. Currently explicitly asserted by `tests/test_adopt_derender.py:421-436`; recommended future change is comparing `r_tokens` vs `h_tokens` instead.
- **`BUG-010b`**: On Python `< 3.12`, unprivileged pre-checks in [`file_ops.py`](../src/drift/utils/file_ops.py) (`ensure_dir`, `copy_permissions`, `remove_tree`, `remove_file_or_empty_dir`) can raise `PermissionError` before `sudo` escalation if a parent directory denies `+x`. Deferred because changing every pre-check requires broader privilege-escalation restructuring.
- **`BUG-028` (Wave 1 `W1-L14`)**: Intentionally preserved — `tests/test_gc.py::test_purge_redundant_wal_folders_standalone_without_state_registry_arg` explicitly asserts that ghost packages whose `install/<pkg>/` directory is gone are never returned by `get_rollback_eligible_packages()`.

---

## 2. Fixed Bugs (Newest First)

### Batch 4 — GC Host-Drift/Dependency Safeguards & `drift plan --gc` Preview (`712d5b3`)

Discovered during rollback-scope design review at **`0c311cc`**, fixed and hardened through two-stage (`logic-reuse-auditor` + `aesthetic-diff-refiner`) review in **`712d5b3`** (also synced CI Nushell autoload completion verification in `c00c275`).

| ID | Severity | Subsystem | Summary | Found At | Fixed In | Test |
| --- | --- | --- | --- | --- | --- | --- |
| `BUG-086` | High | `workspace_gc.py`, `uninstall_repo.py`, `deploy_repo.py`, `cli/` | `drift gc` / `drift deploy --gc` hardcoded `UninstallOptions(force=True)`, silently bypassing orphan host-drift and remaining-dependency safeguards | `0c311cc` | `712d5b3` | `test_gc.py`, `test_deploy.py`, `test_cli.py` |
| `BUG-087` | Medium | `plan_repo.py`, `deploy_models.py`, `workspace_models.py`, `cli/` | `drift plan` lacked `--gc` and `drift deploy --dry-run --gc` silently ignored `opts.gc` without previewing orphan uninstalls, ghost entries, zombies, or orphan drift | `0c311cc` | `712d5b3` | `test_plan.py`, `test_gc.py`, `test_cli.py` |

**Profound Postmortems (Batch 4):**
- **`BUG-086` (`workspace_gc.py`, `deploy_repo.py`)**: Passing hardcoded `UninstallOptions(force=True)` inside `run_primitive_9_purge_workspace_garbage()` silently activated `remove_modified=True` and `no_deps=True` after Milestone 34 introduced uninstall host-drift protection, wiping locally edited orphan host files and breaking active dependents. **Fix:** Introduced frozen `GcOptions` + orthogonal `--keep-modified` / `--remove-modified` / `--no-deps` / `--force` flags on `drift gc`, enforced both safeguards by default, formatted command-accurate error hints (`drift gc` vs `drift deploy --gc`), and preserved Stage 2 `deployed_packages` when Stage 3 `--gc` aborts in `deploy_repo.py`.
- **`BUG-087` (`plan_repo.py`, `deploy_models.py`, `workspace_models.py`)**: `handle_deploy(..., dry_run=True, gc=True)` forwarded `gc=True` into `DeployOptions`, which `preview_deploy()` never read, and `drift plan` did not expose `--gc`. **Fix:** Added `--gc` on `drift plan`, `execute_plan_gc_phase()` using Phase 3 `compiled_install_metadata` (handling newly-planned dependents, dropped dependencies, and missing orphan uninstall hooks via `resolve_options_hook_flags`), `GcResult.purged_ghost_packages` / `uninstall_result` / `format_text()`, and `WorkspaceDeployPreview.gc_preview` + `disabled_installed_packages`.

---

### Batch 3 — Post-Fix Cold-Context Audit (Waves 1–4 Re-Audit) & `adopt --dry-run` Render Buffer (`1be1145`)

Audited immediately after Waves 1–4 landed via 2 parallel cold-context `logic-reuse-auditor` runs (`c4684f7`, `d3d6576`, `96727f1`, `d1a9013`) followed by 2 short-window `aesthetic-diff-refiner` passes; all resolved in **`1be1145`** with 12 new regression tests in `tests/test_post_fix_regressions.py`.

| ID | Severity | Subsystem | Summary | Found At | Fixed In | Test |
| --- | --- | --- | --- | --- | --- | --- |
| `BUG-070` | High | `deploy_repo.py` | Non-fatal hook failure partial-commit included unattempted packages after `e.package` and pre-hook failures | `c4684f7` | `1be1145` | `test_post_fix_regressions.py`, `test_error_stacking.py` |
| `BUG-071` | High | `uninstall_repo.py`, `file_ops.py` | `sudo` `prune_empty_parents()` and `copy_file()` failed on `PermissionError` / `0o600`; restored backup parents not pruned | `c4684f7` | `1be1145` | `test_post_fix_regressions.py` |
| `BUG-072` | High | `file_action.py` | `restore_wal_stash(..., sudo=True)` raised `PermissionError` on root-owned `0o700` stash dirs | `c4684f7` | `1be1145` | `test_post_fix_regressions.py` |
| `BUG-073` | Medium | `render_digester.py`, `render_package.py` | Broken symlinks skipped in config prune; dry-run logged non-empty dirs and duplicate Phase 1 prunes | `d3d6576` | `1be1145` | `test_post_fix_regressions.py` |
| `BUG-074` | High | `adopt_package.py` | `git ls-files` directory-prefix false positive, glob/recursive `git rm`, and unmapped deleted `.drift_keep` dirs | `96727f1` | `1be1145` | `test_post_fix_regressions.py`, `test_adopt.py` |
| `BUG-075` | High | `adopt_plan.py` | `_temporary_stage_package_index()` ran `git add` outside `try:`; symlink routing gap; unsanitized `display_diff` | `96727f1` | `1be1145` | `test_adopt.py` |
| `BUG-076` | High | `adopt_patch.py` | `generate_install_git_patch()` & `generate_source_to_install_patch()` used `errors="replace"` instead of `surrogateescape` | `96727f1` | `1be1145` | `test_adopt.py` |
| `BUG-077` | High | `adopt_actions.py` | Case-only rename on APFS/NTFS could unlink original on patch failure or keep stale on-disk casing | `96727f1` | `1be1145` | `test_adopt.py` |
| `BUG-078` | High | `git_utils.py` | `commit_repo_changes()` failed to unstage non-trackable files on unborn-`HEAD` repositories | `d1a9013` | `1be1145` | `test_post_fix_regressions.py` |
| `BUG-079` | Medium | `git_utils.py` | `parse_git_status_porcelain()` mishandled `RD` entries and `.strip()` trimmed filename whitespace | `d1a9013` | `1be1145` | `test_post_fix_regressions.py` |
| `BUG-080` | High | `env_utils.py`, `package_config.py`, `render_dag.py`, `package_loader.py` | Compiled Phase 1 `drift_package.toml` double-evaluated package-level `\$VAR` literals; `EnvResolve.create()` raw default | `d1a9013` | `1be1145` | `test_post_fix_regressions.py` |
| `BUG-081` | Medium | `add_resource.py` | Built import worklist against pre-hook `target_directory` instead of post-`prepare_source` reloaded config | `d1a9013` | `1be1145` | `test_post_fix_regressions.py` |
| `BUG-082` | Medium | `workspace_repair.py` | `dry_run=True` on legacy `drift.toml` also reported default generation; `engine.input_file` raised `ValueError` | `d1a9013` | `1be1145` | `test_post_fix_regressions.py` |
| `BUG-083` | Medium | `workspace_clone.py` | Raw-string `[packages.enable]` patching emitted invalid unquoted TOML for dotted package names | `d1a9013` | `1be1145` | `test_post_fix_regressions.py` |
| `BUG-084` | Medium | `adopt_repo.py` | `adopt --dry-run` left stale `render/<pkg>/` baselines; aligned to canonical `render/` buffer zone (Option A) | `96727f1` | `1be1145` | `test_adopt.py` |
| `BUG-085` | Low | `package_assertions.py`, `stage_repo.py`, `plan_repo.py`, `render_core.py` | Duplicated dirty-staged check, dead parameters (`pkg_metadata`, `workspace_config`, `state_registry`), and unused imports | `c4684f7` | `1be1145` | `test_stage.py`, `test_plan.py` |

**Profound Postmortems (Batch 3):**
- **`BUG-074` (`adopt_package.py`)**: `git ls-files --error-unmatch -- pkg/sub` exits `0` for any directory prefix with tracked descendants, and recursive `git rm -r --cached` can silently unstage skipped sibling files. **Fix:** Checked exact leaf membership (`target in stdout.splitlines()`) with `--literal-pathspecs`, mapped deleted empty-dir stubs back to `<rel>/.drift_keep`, and switched to non-recursive `git rm --cached`.
- **`BUG-077` (`adopt_actions.py`)**: On case-insensitive filesystems, patching in place during a case-only rename (`foo` $\to$ `Foo`) neither protected `old_src_file` on patch failure nor updated on-disk casing. **Fix:** Patched into a sibling temp file when `is_same_file` is `True`, unlinking the temp file on failure and performing a two-step swap on success.
- **`BUG-080` (`env_utils.py`, `package_config.py`, `render_dag.py`, `package_loader.py`)**: Compiled Phase 1 `drift_package.toml` values already had `${VAR}` expanded and `\$VAR` unescaped; reloading them through `PackageConfig.from_dict()` ran `resolve_env_references()` a second time. **Fix:** Added `interpolate_current: bool = True` on `resolve_env_configs()` and `interpolate_env: bool = True` on `PackageConfig.from_dict()`, passing `interpolate_env=False` strictly from compiled-config loaders (`PackageConfigNode.digest` and `load_package_config_rendered`).

---

### Batch 2 — Full Codebase Logic & Reuse Audit (Waves 1–4)

Audited at **`0f080d8`** across 4 parallel cold-context `logic-reuse-auditor` waves; fixed across 4 commits (`c4684f7`, `d3d6576`, `96727f1`, `d1a9013`).

#### Wave 4 — Workspace/Lifecycle Primitives, Hooks & Utils (`d1a9013`)

| ID | Severity | Subsystem | Summary | Found At | Fixed In | Test |
| --- | --- | --- | --- | --- | --- | --- |
| `BUG-053` | High | `workspace_diff.py` | Windows UTF-8 crash + un-unquoted C-escaped paths & broken `R`/`C` rename parsing | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-054` | High | `git_utils.py` | `commit_repo_changes()` leaked staged non-trackable files in Git index on `False` return | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-055` | High | `workspace_repair.py` | `drift repair --dry-run` crashed when only legacy `drift.local[.envst].toml` existed | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-056` | High | `env_utils.py`, `package_config_hook.py`, `package_loader.py` | Double `resolve_env_configs()` broke escaped `\$VAR` literals | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-057` | Medium | `git_utils.py` | `parse_git_status_porcelain()` dropped `T`/`C` entries and split `" -> "` on non-renames | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-058` | Medium | `workspace_clone.py` | Raw-string TOML patching and missing package-name validation in legacy dotfiles conversion | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-059` | Medium | `workspace_gc.py` | `drift gc` crashed with `OSError` on directory symlinks in `render/` or `install/` | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-060` | Medium | `workspace_check.py`, `workspace_repair.py` | Nested tier dirs, non-hybrid `engine.input_file`, and bare-repo git user config | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-061` | Medium | `workspace_diff.py`, `workspace_status.py` | Discarded `RenderResult`, reporting `SUCCESS` against stale `render/` on render failure | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-062` | Medium | `add_resource.py` | Triggered `prepare_source` before validating import paths/conflicts and never reloaded config | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-063` | Medium | `workspace_config_hook.py` | Missing 3-state relative path check on `workspace.source_directory` | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-064` | Low | `lifecycle_hooks.py` | Uncaught `HookMissingError` broke dry-run multi-error aggregation in `_preflight_check_command()` | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-065` | Low | `env_utils.py` | Single-character `"` / `'` stripped to `""` in `parse_env_text()` | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-066` | Low | `workspace_diff.py` | Symlink comparison parity (`resolve_symlinks=False`) & over-quoting diff headers | `0f080d8` | `d1a9013` | `test_diff.py` |
| `BUG-067` | Low | `git_utils.py` | Direct `os.environ.get()` in `check_repo_can_commit()` instead of `get_env_value()` | `0f080d8` | `d1a9013` | `test_wave4_regressions.py` |
| `BUG-068` | Low | `workspace_diff.py`, `workspace_repair.py`, `workspace_loader.py` | Duplicated `ANSI_ESCAPE_RE` and `LEGACY_WORKSPACE_CONFIG_FILE_NAMES` | `0f080d8` | `d1a9013` | `test_diff.py`, `test_repair.py` |
| `BUG-069` | Low | `src/drift/utils/AGENT_MODULE.md` | Stale `git_utils.py` signatures and missing exports | `0f080d8` | `d1a9013` | — |

**Profound Postmortems (Wave 4):**
- **`BUG-053` (`workspace_diff.py`)**: Raw `subprocess.run(..., text=True)` without UTF-8 encoding crashed on Windows locales, and `split(maxsplit=1)` corrupted C-quoted paths and `Rxxx\told\tnew` renames. **Fix:** Routed through `run_command(..., text=True, check=False)`, split `R`/`C` lines on `\t`, and decoded every path with `unquote_git_path()`.
- **`BUG-054` (`git_utils.py`)**: `commit_repo_changes()` ran `git add` before filtering trackable changes, returning `False` while leaving non-trackable files staged to leak into the next package's commit. **Fix:** Explicitly `git reset -q -- <targets>` when no trackable changes remain.
- **`BUG-055` (`workspace_repair.py`)**: In `dry_run=True`, legacy local files (`drift.local.toml`) were not renamed yet, causing `check_workspace_config()` to raise `ConfigError` before planning completed. **Fix:** Exempted already-queued legacy local files via `check_legacy=False`.
- **`BUG-056` (`env_utils.py`, `package_config_hook.py`, `package_loader.py`)**: Passing already-resolved `workspace_config.env_resolve.effective` through `resolve_env_configs()` a second time re-evaluated unescaped literal `$VAR` strings. **Fix:** Preserved `raw` and `raw_lower` pre-resolution layers on `EnvResolve` so downstream fact injection evaluates each value strictly once.

---

#### Wave 3 — Template Adopt & Derendering (`96727f1`)

| ID | Severity | Subsystem | Summary | Found At | Fixed In | Test |
| --- | --- | --- | --- | --- | --- | --- |
| `BUG-041` | High | `adopt_actions.py`, `adopt_package.py` | Ignoring an untracked addition aborted `git add` for the whole package while returning `SUCCESS` | `0f080d8` | `96727f1` | `test_adopt.py` |
| `BUG-042` | High | `adopt_plan.py`, `adopt_package.py` | `_translate_keep_to_dir` made `git add` recursively stage skipped/conflicted sibling files | `0f080d8` | `96727f1` | `test_adopt.py` |
| `BUG-043` | High | `adopt_repo.py`, `adopt_plan.py` | `prepare_adopt(..., dry_run=True)` mutated `install/` via live reverse-sync and modified `.git/index` | `0f080d8` | `96727f1` | `test_adopt.py` |
| `BUG-044` | High | `adopt_actions.py` | Case-only rename data loss (macOS APFS) & silent byte drop on modified static binary renames | `0f080d8` | `96727f1` | `test_adopt.py` |
| `BUG-045` | Medium | `adopt_patch.py`, `adopt_derender.py` | LF/CRLF drift, `str.splitlines()` offset shifts on `\f`/`\v`/`\x85`/`\u2028`, non-atomic `write_text`, missing Step 2 `OSError` guard | `0f080d8` | `96727f1` | `test_adopt.py`, `test_adopt_derender.py` |
| `BUG-046` | Medium | `adopt_plan.py`, `adopt_package.py` | Broad `except Exception` in `_resolve_package_source_context()` masked invalid `drift_package.toml` | `0f080d8` | `96727f1` | `test_adopt.py` |
| `BUG-048` | Medium | `adopt_handlers.py`, `adopt_plan.py`, `adopt_repo.py` | Post-mutation editor failure returned `SKIPPED`; raw `git` calls; per-file `git_root`; redundant `copy_permissions`; manual pluralize | `0f080d8` | `96727f1` | `test_adopt.py` |
| `BUG-049` | Low | `adopt_actions.py` | Static file named after an engine suffix got false suffix injection on rename | `0f080d8` | `96727f1` | `test_adopt.py` |
| `BUG-050` | Low | `adopt_derender.py` | Silent fallthrough on empty `derendered_lines` for `SINGLE_SKEL_EDIT` | `0f080d8` | `96727f1` | `test_adopt_derender.py` |
| `BUG-051` | Low | `adopt_patch.py` | `_resolve_step1_eof_newline` checked `== len(src_lines)` instead of `>=` | `0f080d8` | `96727f1` | `test_adopt.py` |
| `BUG-052` | Low | `adopt_plan.py`, `adopt_derender.py`, `adopt_patch.py`, `adopt/AGENT_MODULE.md` | Double `.stat().st_size` and stale docstrings / `AGENT_MODULE.md` | `0f080d8` | `96727f1` | `test_adopt.py` |

**Profound Postmortems (Wave 3):**
- **`BUG-041` & `BUG-042` (`adopt_package.py`)**: Passing deleted untracked paths or translated parent directories (`sub` instead of `sub/.drift_keep`) into `git add` either aborted staging for all siblings (while reporting `SUCCESS`) or silently staged skipped/conflicted siblings. **Fix:** Separated disk/index-verified Git stage targets from source directory ops, kept `.drift_keep` stub paths for staging, and propagated non-zero `git add` exits to `AdoptStatus.FAILED`/`PARTIAL`.
- **`BUG-043` (`adopt_repo.py`, `adopt_plan.py`)**: `adopt --dry-run` invoked live `run_primitive_1_reverse_sync` and ran `git add --all` + `git restore --staged` (wiping pre-existing staged state). **Fix:** Skipped reverse-sync in `dry_run`, propagated `dry_run` to config compilation, and snapshotted/restored `.git/index` bytes verbatim.
- **`BUG-044` (`adopt_actions.py`)**: On case-insensitive filesystems, `PosixPath("Foo") != PosixPath("foo")` unlinked the newly renamed file; modified binary renames had empty `@@` hunks and copied old source bytes instead of drifted host bytes. **Fix:** Guarded unlinks with `samefile()` and copied `patch_from` when static binary renames have no `@@` hunks.

---

#### Wave 2 — Render DAG, Cache & Hashing (`d3d6576`)

| ID | Severity | Subsystem | Summary | Found At | Fixed In | Test |
| --- | --- | --- | --- | --- | --- | --- |
| `BUG-030` | High | `render_cache.py`, `render_expansion.py`, `render_dag.py` | `RenderCache` warm-cache false hits (blind to `st_mode`, `.drift_keep`, `engine`, `env`, `input_file`, warm cycles) | `0f080d8` | `d3d6576` | `test_wave2_regressions.py` |
| `BUG-031` | High | `render_dag.py`, `render_package.py` | `dry_run=True` on existing outputs computed & cached bogus mixed Merkle hashes | `0f080d8` | `d3d6576` | `test_wave2_regressions.py` |
| `BUG-032` | High | `render_digester.py` | Pruning traversed directory symlinks (`resolve_symlinks=True`) and leaked broken symlinks | `0f080d8` | `d3d6576` | `test_wave2_regressions.py` |
| `BUG-033` | Medium | `render_expansion.py` | `create_node_for_dir` checked `RenderCache` before `assert_no_render_collisions()` | `0f080d8` | `d3d6576` | `test_wave2_regressions.py` |
| `BUG-034` | Medium | `package_loader.py` | Phase 1 `translation_map` built from `workspace_config.source_path / pkg_name` instead of `package_dir` | `0f080d8` | `d3d6576` | `test_render_phase1_phase2.py` |
| `BUG-035` | Medium | `render_dag.py`, `render_lock.py` | `DirectoryNode` lockfile cache hit skipped verifying `.drift_keep` existed | `0f080d8` | `d3d6576` | `test_wave2_regressions.py` |
| `BUG-036` | Medium | `render_dag.py`, `render_core.py` | Non-atomic writes & `0o444` overwrite failures bypassing `file_ops.copy_file` / `write_file` | `0f080d8` | `d3d6576` | `test_wave2_regressions.py` |
| `BUG-037` | Medium | `render_digester.py`, `render_package.py` | Obsolete intermediate engine input artifacts under `.drift/render/{workspace,package}/` never pruned | `0f080d8` | `d3d6576` | `test_wave2_regressions.py` |
| `BUG-038` | Medium | `render_package.py` | $O(N^2)$ dict copying in `merge_render_actions()` | `0f080d8` | `d3d6576` | `test_render_digester.py` |
| `BUG-039` | Low | `render_digester.py` | Misleading `reason="<unnamed engine>"` on static/directory cache hits | `0f080d8` | `d3d6576` | `test_render_digester.py` |
| `BUG-040` | Low | `render_hasher.py`, `render_lock.py`, `render_core.py`, `render/AGENT_MODULE.md` | Duplicated Merkle formula & logger, chained `%i`/`%s` `.replace()`, PID-only temp lockfile, raw `{path}`, stale `AGENT_MODULE.md` | `0f080d8` | `d3d6576` | `test_render_digester.py` |

**Profound Postmortems (Wave 2):**
- **`BUG-030` (`render_cache.py`, `render_expansion.py`)**: Memoizing purely on `(st_mtime_ns, st_size)` missed `chmod`, deleted `.drift_keep`, and changes to `engine_config`/`env`/`input_file`, and short-circuited before collision/cycle validation. **Fix:** Recorded `source_mode` and `dependency_fingerprint(input_node, env_node, engine_node)` in `CachedFileEntry`, verified `.drift_keep` for directory hits, and moved collision checks ahead of cache lookup (`BUG-033`).
- **`BUG-031` (`render_dag.py`, `render_package.py`)**: Dry-run skipped writes but still hashed stale on-disk outputs with new dependency hashes and wrote them to `active_hashes`, lockfile, and `RenderCache`. **Fix:** Guarded post-write hashing and cache/lockfile recording with `if not context.dry_run:` and marked `has_unmaterialized_dry_run_nodes` whenever dry-run plans any render or prune action.
- **`BUG-032` (`render_digester.py`)**: Prune enumeration used default `resolve_symlinks=True` (risking deletion inside external symlink targets) while `_prune_obsolete_entries` skipped broken symlinks. **Fix:** Enumerated with `resolve_symlinks=False` and unlinked `cand.is_symlink() or cand.is_file()`.

---

#### Wave 1 — Delivery & Recovery Primitives (`c4684f7`)

| ID | Severity | Subsystem | Summary | Found At | Fixed In | Test |
| --- | --- | --- | --- | --- | --- | --- |
| `BUG-015` | High | `rollback_repo.py` | `_resolve_package_sudo()` dropped `sudo = true` after resetting `install/<pkg>` to `HEAD` | `0f080d8` | `c4684f7` | `test_wave1_regressions.py` |
| `BUG-016` | High | `file_action.py`, `file_ops.py`, `uninstall_repo.py` | `sudo = true` backups chowned files to user, losing original `root:root` ownership on restore | `0f080d8` | `c4684f7` | `test_wave1_regressions.py` |
| `BUG-017` | High | `plan_repo.py`, `package_assertions.py` | Duplicate per-package `assert_no_cross_package_conflicts()` caused false-positive collisions on batch migrations | `0f080d8` | `c4684f7` | `test_wave1_regressions.py` |
| `BUG-018` | High | `install_repo.py`, `deploy_repo.py`, `state_registry.py` | Non-fatal `pre_install`/`pre_update` failure corrupted `state.toml` for `"staged"` packages | `0f080d8` | `c4684f7` | `test_wave1_regressions.py` |
| `BUG-019` | High | `state_registry.py` | `save_state_registry()` wrote `install/state.toml` non-atomically via `Path.write_text()` | `0f080d8` | `c4684f7` | `test_wave1_regressions.py` |
| `BUG-020` | Medium | `deploy_repo.py`, `plan_repo.py` | Silently swallowed `reverse_sync` `status="FAILED"` | `0f080d8` | `c4684f7` | `test_wave1_regressions.py` |
| `BUG-021` | Medium | `install_models.py` | Divergent `is_first_time` predicate vs `state_registry.check_has_been_deployed()` | `0f080d8` | `c4684f7` | `test_install.py` |
| `BUG-022` | Medium | `deploy_repo.py` | Emergency recovery card & `MidwayCrashError` listed untouched packages | `0f080d8` | `c4684f7` | `test_wave1_regressions.py` |
| `BUG-023` | Medium | `state_registry.py` | `build_destination_ownership_map()` ignored non-`"installed"` packages with `deployed_files` | `0f080d8` | `c4684f7` | `test_wave1_regressions.py` |
| `BUG-024` | Medium | `plan_repo.py`, `deploy_models.py`, `package_assertions.py` | Parity gaps vs live deploy (`dirty_staged_pkgs`, post-compile `enable_install`, `no_hooks`+`with_hooks` conflict) | `0f080d8` | `c4684f7` | `test_wave1_regressions.py`, `test_plan.py` |
| `BUG-025` | Medium | `reverse_sync.py` | Reloaded `state.toml` per package from `workspace_config.install_path` instead of once from `install_base` | `0f080d8` | `c4684f7` | `test_reverse_sync.py` |
| `BUG-026` | Low | `rollback_repo.py` | Explicit `HookExecFlags(raise_on_error=True)` beat rollback's `fallback` error suppression | `0f080d8` | `c4684f7` | `test_rollback.py` |
| `BUG-027` | Low | `stage_repo.py` | Called `assert_can_escalate(..., operation="staging")` when staging always runs with `sudo=False` | `0f080d8` | `c4684f7` | `test_wave1_regressions.py` |
| `BUG-029` | Low | `install_repo.py`, `reverse_sync.py`, `package_assertions.py`, `plan_repo.py`, `rollback_repo.py` | Raw `str(Path)` formatting, mutable `{}` default, raw `subprocess.run` git calls | `0f080d8` | `c4684f7` | `test_rollback.py` |

**Profound Postmortems (Wave 1):**
- **`BUG-015` (`rollback_repo.py`)**: Resetting `install/<pkg>` to `HEAD` reverted `drift_package.toml` back to `sudo = false` before WAL rollback ran, leaving root-owned artifacts unrecoverable. **Fix:** `_resolve_package_sudo()` consults `state_sudo or _load_install_config_sudo(...)`.
- **`BUG-016` (`file_action.py`, `file_ops.py`, `uninstall_repo.py`)**: Backing up root-owned host files with default `chown=True` permanently destroyed original `uid:gid` (and could strip setuid/setgid). **Fix:** Passed `chown=False` on backup/stash/restore moves, added `-p` to symlink-resolving POSIX moves (`cp -p`), and threaded `sudo` through `prune_empty_parents()`.
- **`BUG-017` (`plan_repo.py`)**: Running `assert_no_cross_package_conflicts()` once over `ready_pkgs` and again inside `_plan_single_install()` excluding only `{pkg}` caused false collisions when two packages swapped/migrated a shared target in the same batch. **Fix:** Added `check_conflicts=False` in `_plan_single_install()` so the batch check is the single authority.
- **`BUG-018` (`install_repo.py`, `deploy_repo.py`)**: Overwriting state to `"installing"` without capturing `previous_state` caused non-fatal pre-hook failures to mark undelivered `"staged"` packages as `"installed"` (or delete fresh `"staged"` entries). **Fix:** Captured `previous_state` before mutating and restored it via `restore_package_state()`, leaving still-staged packages uncommitted on non-fatal hook errors.

---

### Batch 1 — Filesystem Core Audit (`0f080d8`)

Audited at **`c8bdce4`** across `folder_diff.py`, `file_action.py`, `file_inspect.py`, `file_ops.py`, `folder_delivery.py`, `adopt_actions.py`, `adopt_handlers.py`, `reverse_sync.py`, and `AGENT_MODULE.md` maps; fixed in **`0f080d8`**.

| ID | Severity | Subsystem | Summary | Found At | Fixed In | Test |
| --- | --- | --- | --- | --- | --- | --- |
| `BUG-001` | High | `file_action.py` | `backup_item(resolve_symlinks=True)` crashed on symlink-to-directory due to `compare_folders()` double-recursion | `c8bdce4` | `0f080d8` | `test_file_utils.py` |
| `BUG-002` | High | `file_ops.py` | `create_symlink()` evaluated `src.is_dir()` against process CWD instead of `dst.parent` | `c8bdce4` | `0f080d8` | `test_file_utils.py` |
| `BUG-003` | High | `file_ops.py`, `file_action.py` | Elevated `copy_tree`/`move_tree`/`backup_item` bypassed `ensure_dir(..., sudo=sudo)`; WAL undo passed `chown=True` | `c8bdce4` | `0f080d8` | `test_file_utils.py` |
| `BUG-004` | High | `path_utils.py`, `file_ops.py`, `folder_delivery.py`, `folder_diff.py` | Windows `\\?\UNC\` symlink prefix corrupted to `UNC\...`; `folder_diff.py` skipped prefix stripping | `c8bdce4` | `0f080d8` | `test_file_utils.py`, `test_folder_diff.py` |
| `BUG-005` | High | `folder_diff.py` | Unclaimed `dst/dot-foo` collided with `src/dot-foo` in `compare_folders()` loop 2 under `translate_mode="forward"` | `c8bdce4` | `0f080d8` | `test_folder_diff.py` |
| `BUG-006` | High | `folder_diff.py` | `check_circular_dest_symlink()` compared resolved symlink target against unresolved `dest_dir` | `c8bdce4` | `0f080d8` | `test_folder_diff.py` |
| `BUG-007` | Medium | `file_ops.py` | Self-move data loss (`move_tree(x, x)`), POSIX/Windows `dst` replacement asymmetry, redundant `rm -rf` after `mv` | `c8bdce4` | `0f080d8` | `test_file_utils.py` |
| `BUG-008` | Medium | `file_action.py` | Partial-failure WAL recording gaps in `execute_single_action()` & duplicate `NotADirectoryError` check | `c8bdce4` | `0f080d8` | `test_file_utils.py` |
| `BUG-009` | Medium | `file_ops.py` | `_atomic_copy_elevated()` ran redundant `sudo rm -f` on success & missed `CalledProcessError` in `finally` | `c8bdce4` | `0f080d8` | `test_file_utils.py` |
| `BUG-010` | Medium | `file_ops.py` | `remove_file_or_empty_dir()` blocked `sudo rmdir` on `0o700` dirs; `prune_empty_parents()` unguarded `iterdir()` | `c8bdce4` | `0f080d8` | `test_file_utils.py` |
| `BUG-011` | Medium | `utils/AGENT_MODULE.md`, `core/AGENT_MODULE.md` | Stale `contents_differ()` semantics, `TargetPermissionError` typo, and stale function signatures | `c8bdce4` | `0f080d8` | — |
| `BUG-012` | Low | `file_inspect.py`, `file_ops.py`, `adopt/*`, `reverse_sync.py` | Duplicated symlink resolve, `_sync_file_mode`, `is_concrete_dir`, unmasked `st_mode`, asymmetric `copy_permissions()` | `c8bdce4` | `0f080d8` | `test_file_utils.py` |
| `BUG-013` | Low | `folder_diff.py` | Unsorted/un-deduped `diff.matches`, duplicated subtree walkers & raw symlink checks | `c8bdce4` | `0f080d8` | `test_folder_diff.py` |
| `BUG-014` | Low | `file_inspect.py`, `file_ops.py` | Duplicated 64 KB loop in `contents_differ()`, broad `is_binary_file()` catch, `copy_file()` mode-only shortcut ignoring `line_ending` | `c8bdce4` | `0f080d8` | `test_file_utils.py` |

**Profound Postmortems (Batch 1):**
- **`BUG-001` (`file_action.py`)**: `backup_item()` ran `compare_folders(src, backup_dest, resolve_symlinks=True)`, emitting both `dirlink` and `dirlink/a.txt`; moving `dirlink` first deleted it before the next iteration. **Fix:** Replaced with `_backup_resolved_item()` walking concrete directories by direct children.
- **`BUG-004` (`path_utils.py`)**: Naive `.removeprefix("\\\\?\\")` corrupted `\\?\UNC\server\share` to `UNC\server\share`. **Fix:** Centralized `normalize_readlink_target()` + `check_symlinks_same_target()` across all 4 call sites.
- **`BUG-005` (`folder_diff.py`)**: Loop 2 already knew `d_name` was unclaimed, yet reconstructed `src_dir / decode_dot_prefix(rel)` and re-entered `_compare_recursive()`. Because `decode_dot_prefix()` is non-injective (`.foo` and literal `dot-foo` both map to `dot-foo`), an orphan `dst/dot-foo` collided with `src/dot-foo`. **Fix:** Called `_add_subtree(..., is_deleted=True)` directly.

---

## 3. Recurring Root-Cause Patterns (Audit Checklist)

Almost all High-severity defects lived at **imperative boundaries** rather than mathematical cores, clustering into 5 repeatable interface invariants:

1. **Read-Only `dry_run` Contract** (`BUG-031`, `BUG-043`, `BUG-055`, `BUG-062`)
   - `dry_run=True` must perform zero mutations to `install/`, `.git/index`, `RenderCache`, `active_hashes`, and lockfiles, and must exempt deferred dry-run migrations from failing validation.
2. **Memoization ≠ Validation** (`BUG-030`, `BUG-033`, `BUG-035`)
   - A cache hit is only sound when its key covers every input affecting output (`st_mode`, `.drift_keep`, engine/env/input dependency hashes), and collision/cycle checks must execute *before* the cache shortcut.
3. **Lossless, Atomic Transition Pairs** (`BUG-003`, `BUG-008`, `BUG-015`, `BUG-016`, `BUG-018`, `BUG-019`, `BUG-036`)
   - Capture the pre-mutation state (`previous_state`, pre-reset `sudo`, original ownership) before mutating, flush WAL records in `finally:`, and write durable state/config files atomically via `file_ops.write_file()`.
4. **One Canonical Representation per Boundary** (`BUG-002`, `BUG-004`, `BUG-005`, `BUG-006`, `BUG-041`, `BUG-042`, `BUG-044`, `BUG-045`, `BUG-053`, `BUG-054`, `BUG-057`)
   - Never compare mixed normalization spaces (resolved vs. unresolved, raw vs. `\\?\`-stripped), never pass lossy inverses (`decode_dot_prefix`, `sub` instead of `sub/.drift_keep`, `str.splitlines()` on `\f`) across command boundaries, and always unquote/clean Git outputs and indexes explicitly.
5. **Run Each Transformation Strictly Once** (`BUG-017`, `BUG-056`)
   - Never re-run `resolve_env_configs()` on already-unescaped output (preserve raw layers), and never re-run batch conflict checks per-item with a narrower exclusion set.
