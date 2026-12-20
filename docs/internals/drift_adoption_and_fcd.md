# 🔄 Bidirectional Drift Detection, Adoption (`drift adopt`) & Fully-Controlled Directories (FCD)

This document specifies how Drift detects live host configuration modifications via **Primitive 1 (`drift reverse-sync`)**, automatically resolves converged drifts during `drift deploy`, reconciles divergent changes back into declarative source templates via **`drift adopt`**, and manages **Fully-Controlled Directories (`fully_controlled_dirs`)**.

* **Core Architectural Overview**: [`docs/architecture.md`](../architecture.md)
* **3-Way Template De-Rendering (Math & Algorithms)**: [`docs/internals/template_adopt_derendering.md`](template_adopt_derendering.md)
* **3-Way Template De-Rendering (Models & Architecture)**: [`docs/internals/template_adopt_architecture.md`](template_adopt_architecture.md)
* **Empty Folder & `.drift_keep` Dataflow**: [`docs/internals/empty_folder_dataflow.md`](empty_folder_dataflow.md)
* **Related Subpackage Maps**: [`src/drift/adopt/AGENT_MODULE.md`](../../src/drift/adopt/AGENT_MODULE.md), [`src/drift/primitives/AGENT_MODULE.md`](../../src/drift/primitives/AGENT_MODULE.md), [`src/drift/models/AGENT_MODULE.md`](../../src/drift/models/AGENT_MODULE.md)

---

## 1. Primitive 1: Reverse Sync (Host $\rightarrow$ `install/`)

Implemented in [`src/drift/primitives/reverse_sync.py`](../../src/drift/primitives/reverse_sync.py) (`run_primitive_1_reverse_sync`).

**Installed-State Gate**: Before scanning any files on the host, `plan_package_reverse_sync` inspects `install/state.toml`. Any package recorded with `state != "installed"` (including never-installed `"staged"` packages and uncommitted re-staged / `"staging"` / `"installing"` transactions) is skipped immediately (`status="SKIPPED"`). This prevents wiping newly staged files on a fresh host (where `deployed_files` is empty) and prevents an older host baseline from clobbering uncommitted staged changes in `install/<pkg>/`.

Rather than scanning the entire target host directory (e.g. `$HOME`), Reverse Sync performs targeted $O(N_{\text{pkg}})$ inspection across two scopes:

### 1.1 Tracked Package Files (`gather_tracked_reverse_sync_files`)
* Inspects files tracked in `install/<pkg>/` against `target_directory` and plans reverse delivery via `plan_folder_delivery(..., reverse_mode=True)`:
  * **Modified on Host**: Reverse-copied from host back into `install/<pkg>/` (translating leading `.` back to `dot-`).
  * **Deleted on Host**: Symmetrically deleted from `install/<pkg>/`.
  * **Type Changes**: If a file became a directory on the host (or vice-versa), its new representation is synced into `install/<pkg>/`.

### 1.2 Scoped Fully-Controlled Directories (`gather_fcd_reverse_sync_files`)
* Subdirectories listed under `fully_controlled_dirs` in `drift_package.toml` (relative to `target_directory`) are owned in full by the package.
* Reverse Sync traverses those specific subdirectories on the host (respecting `.drift_ignore`):
  * **Untracked / Wild Files**: Copied into `install/<pkg>/` with reverse `dot-` prefix translation.
  * **Wild Empty Folders**: Scanned with `DirMode.ONLY_EMPTY_DIR`, planning `FileActionType.CREATE_KEEP_FILE` to write `<rel_dir>/.drift_keep` in `install/<pkg>/`.
  * **Populated Empty Folders**: Prunes obsolete `.drift_keep` stubs via `FileActionType.DELETE_ITEM`.
  * **Deleted Subtrees**: Uses `reverse_mode=True` to plan `FileActionType.DELETE_TREE` in `install/<pkg>/`.

---

## 2. Sentinel Drift Alignment & Convergent Drift Auto-Resolution

Implemented in [`src/drift/primitives/deploy_repo.py`](../../src/drift/primitives/deploy_repo.py) and [`src/drift/primitives/adopt_repo.py`](../../src/drift/primitives/adopt_repo.py).

During `drift deploy` (Stage 1):
1. **Render First**: Drift compiles `src/` $\to$ `render/` (Primitive 2) and commits `render/` (Primitive 3).
2. **Reverse Sync & Midway Staged Interlock**: Drift runs Primitive 1 (`host` $\to$ `install/`). Packages skipped by Reverse Sync (e.g. never-installed `"staged"` packages with `not has_been_deployed`) are excluded from drift detection so their untracked staged files in `install/<pkg>/` proceed directly to fresh installation. Conversely, if a **previously-installed** package (`has_been_deployed=True`) is in `state == "staged"` with uncommitted files in `install/<pkg>/` and `--force` is not set, `drift deploy` halts with [`MidwayTransactionError`](../../src/drift/core/exceptions.py) rather than misreporting staged payload as host drift.
3. **Convergent Drift Auto-Resolution (`resolve_and_commit_converged_drifts`)**:
   * If a user edited both the host file and the source template in `src/` identically (or a tool updated both), [`check_is_drifted_path_converged(install_pkg_dir, render_pkg_dir, rel_path)`](../../src/drift/primitives/adopt_repo.py) detects that the uncommitted file in `install/<pkg>/` is byte-for-byte and permission-identical to the newly rendered file in `render/<pkg>/`.
   * Converged paths are automatically staged and committed in `install/` (`execute_converged_drifts`) without blocking deployment or modifying `src/`.
4. **Divergent Drift Sentinel Halt**:
   * If divergent uncommitted changes remain in `install/` (Diff B), `drift deploy` **halts immediately** with [`DriftDetectedError`](../../src/drift/core/exceptions.py) (Exit Code `3`).
   * The user must either reconcile changes via `drift adopt` or explicitly override via `drift deploy --force` (which commits a recoverable **Drift Snapshot** into `install/.git` history before overwriting).

---

## 3. Bidirectional Drift Adoption (`drift adopt`)

Implemented across [`src/drift/adopt/`](../../src/drift/adopt/AGENT_MODULE.md) (`adopt_fission`, `adopt_derender`, `adopt_patch`, `adopt_plan`, `adopt_actions`, `adopt_handlers`, `adopt_package`), [`src/drift/primitives/adopt_repo.py`](../../src/drift/primitives/adopt_repo.py) (Layer 5 orchestrator), and [`src/drift/models/adopt_models.py`](../../src/drift/models/adopt_models.py).

### 3.1 Preparation & Planning Pipeline (`prepare_adopt` $\to$ `plan_package_adopt`)
1. **Pre-Adoption Sync & Render**: Runs `reverse-sync` (skipped under `--dry-run` or `--no-reverse-sync`) and scoped `render` on drifted packages directly into canonical `render/<pkg>/` as a buffer zone (unless `--no-render` is passed). Under `--dry-run`, `reverse-sync` is skipped and render hooks stay suppressed (`no_hooks=True`, unless `--with-render` is explicitly requested) so `src/`, `install/`, and `install/.git/index` remain untouched while compiled baselines in `render/<pkg>/` stay fresh for accurate 3-way de-rendering.
2. **Scoped Git Cleanliness Guard**: Verifies that `src/<pkg>/` has no uncommitted Git modifications (unless `--force` is passed) so template patching has a clean rollback baseline.
3. **Drift Partitioning & 3-Way De-Rendered Patch Pre-Computation (`plan_package_adopt`)**:
   * Inspects `git -C install status --porcelain` (with rename detection).
   * Partitions converged paths into `PackageAdoptPlan.converged_files` and divergent paths into `additions`, `deletions`, `modifications`, and `renames`.
   * Pre-computes `PackageAdoptPlan.mod_patches` (`Dict[str, AdoptPatch]`, keying renames via `get_rename_patch_key`):
     * **Templated modifications & renames**: Synthesizes a 3-way de-rendered `AdoptPatch` via [`generate_derendered_patch`](../../src/drift/adopt/adopt_derender.py) using **Hunk Fission**, the **5×5 Orthogonal Matrix (`0.1`–`4.2`)**, and **Two-Step Patching** (`clean_hunks` + `conflict_clusters`, see [`template_adopt_derendering.md`](template_adopt_derendering.md) and [`template_adopt_architecture.md`](template_adopt_architecture.md)).
     * **Static files**: Extracts unified diffs (`generate_install_git_patch` / `generate_source_to_install_patch`) against `HEAD`.
   * Preserves the `install/` Git index without mutation.

### 3.2 Reconciling Divergent Operations (`execute_package_adopt`)
Before modifying `src/<pkg>/`, triggers the `prepare_source` hook (if configured and not already triggered). Each item returns an [`ItemAdoptOutcome`](../../src/drift/models/adopt_models.py) (`ADOPTED`, `SKIPPED`, or `CONFLICT`):

1. **Modifications (`handle_single_modification` / `patch_and_edit`)**:
   * Resolves the corresponding file or template in `src/<pkg>/` by matching active `RenderEngineRegistry` suffixes (e.g. mapping `install/shell/dot-bashrc` to `src/shell/dot-bashrc.envst.sh`).
   * For templated files, applies the `AdoptPatch` in **100% pure Python** via [`apply_source_patch`](../../src/drift/adopt/adopt_patch.py) (`_apply_step1_clean_hunks` followed by `splice_conflict_clusters_diff3` when `accept_conflicts=True`), and synchronizes POSIX file permissions (`chmod`). For static files, copies `install_file` directly onto `src_file` and syncs permissions.
2. **Renames (`handle_single_rename` / `adopt_rename`)**:
   * Symmetrically renames the source file/template in `src/<pkg>/` while preserving its template engine suffix (e.g. `old.envst.sh` $\to$ `new.envst.sh`), applies any de-rendered or adjusted content patch, and syncs permissions.
3. **Additions (`handle_single_addition`)**:
   * Copies newly discovered files from `install/<pkg>/` (such as new files inside `fully_controlled_dirs`) into `src/<pkg>/`. For empty directories, creates the concrete folder via `ensure_dir` without copying `.drift_keep`.
4. **Deletions (`handle_single_deletion`)**:
   * **Adopt Deletion**: Removes the corresponding file or empty directory from `src/<pkg>/` and commits the deletion in `install/`.
   * **Discard Deletion (Restore File on Next Deploy)**: Commits the deletion in `install/` **without** deleting the template in `src/`. On the next `drift deploy`, Stage 2 sees the file present in `render/` and missing from `install/`, staging and re-deploying it back onto the host.

### 3.3 Interactive Guided Reconciliation (`drift adopt -i`)
* **Clean Patches**: Displays the unified diff and offers:
  1. `Adopt modifications`
  2. `Adopt and Edit in Editor` (`$VISUAL` / `$EDITOR`)
  3. `Open Side-by-Side Reference` ([`fallback_side_by_side`](../../src/drift/adopt/adopt_actions.py) supporting `nvim -d`, `vim -d`, `code --wait --diff`, `emacs --eval '(ediff-files ...)'`)
  4. `Discard modifications / Restore`
  5. `Skip file`
* **Conflicted Patches (`conflict_clusters` Non-Empty)**:
  1. `Write Merge Conflicts`: Splices 3-way `diff3` conflict markers (`<<<<<<< `, `||||||| `, `=======`, `>>>>>>> `) directly in pure Python (`splice_conflict_clusters_diff3`) and moves to the next file.
  2. `Open Merge Conflict Editor`: Splices 3-way `diff3` conflict markers and opens `$EDITOR`.
  3. `Side-by-Side Reference`: Opens source template and live `install/` file side-by-side.
  4. `Over-render & Freeze`: Backs up the template to `.bak` and writes the live file content.
  5. `Discard / Restore`: Discards drift and restores original template on next deployment.
  6. `Skip` (leaves file unstaged in `install/` and records it in `PackageAdoptResult.skipped_files`).

### 3.4 FCD Untacked File Reconciliation Matrix (`Adopt` vs `Ignore` vs `Discard`)
When untracked files appear inside a `fully_controlled_dirs` path on the host and are swept into `install/<pkg>/`:

| User Choice | Action on `src/<pkg>/` | Action on `install/<pkg>/` | Effect on Host System |
| :--- | :--- | :--- | :--- |
| **Adopt** | Copies file to `src/<pkg>/` | Stages & commits file | Managed permanently by Drift |
| **Ignore** | Appends rule to `.drift_ignore` | Removes file (`git rm --cached` + unlink) | Untouched on host; ignored in future |
| **Discard / Delete** | Untouched (absent from `src/`) | Stages & commits file (`git add`) | Pruned as orphan (`BACKUP_PRUNE`) on next `deploy` |

### 3.5 5-State `AdoptStatus` Result Model
[`PackageAdoptResult`](../../src/drift/models/adopt_models.py) and [`AdoptResult`](../../src/drift/models/adopt_models.py) classify execution into [`AdoptStatus`](../../src/drift/models/adopt_models.py):
* `UP_TO_DATE`: No drifts detected (or only converged drifts auto-resolved).
* `SUCCESS`: All divergent drifts adopted cleanly (`conflicted_files` and `skipped_files` are empty).
* `PARTIAL`: At least one item adopted cleanly alongside skipped or conflicted items.
* `SKIPPED`: Zero items adopted cleanly (user skipped all items or remaining items had unresolved conflicts recorded in `conflicted_files`).
* `FAILED`: Unhandled runtime or configuration exception aborted adoption.
