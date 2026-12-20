# `src/drift/render/` — Layer 2–3 Incremental Render DAG & Merkle Compilation Module Map

## 1. Subpackage Purpose & Architectural Boundary
* **Architectural Layer**: **Layer 2–3 (3-Phase Merkle DAG Compilation, Caching & Lockfile Engine)**
* **Core Responsibility**: Compiles declarative source packages (`src/<pkg>/`) into the isolated `render/<pkg>/` sandbox across 3 non-overlapping phases — Phase 1 (`PackageConfigNode` $\rightarrow$ `.drift/drift_package.toml`), Phase 2 (`PackageHooksNode` $\rightarrow$ `.drift/hooks/`), and Phase 3 (`PackagePayloadNode` $\rightarrow$ `render/<pkg>/` + `.drift/render/`) — backed by cryptographic Merkle hashing, an in-memory nanosecond stat cache (`RenderCache`), and a 3-bucket persistent lockfile (`RenderLockfile`).
* **Dependency Rules**:
  * **Allowed Imports**: [`../utils/`](../utils/), [`../core/`](../core/), [`../models/render_models.py`](../models/render_models.py), [`../config/`](../config/), and [`../hooks/`](../hooks/).
  * **Forbidden Imports**: Must **never** import from `primitives/` or `cli/`.

---

## 2. Internal Dependency Order (Bottom-Up)
1. **Hashing, Cache & Lockfile Primitives**: [`render_hasher.py`](render_hasher.py), [`render_cache.py`](render_cache.py), [`render_lock.py`](render_lock.py), [`render_core.py`](render_core.py)
2. **AST Node Hierarchy & Graph Expansion**: [`render_dag.py`](render_dag.py) $\rightarrow$ [`render_expansion.py`](render_expansion.py)
3. **Topological Digestion & Pruning**: [`render_digester.py`](render_digester.py)
4. **Phase 2 & Phase 3 Orchestrators**: [`render_hooks.py`](render_hooks.py) $\rightarrow$ [`render_package.py`](render_package.py)

---

## 3. Module & Public API Catalog

### [`render_hasher.py`](render_hasher.py), [`render_cache.py`](render_cache.py) & [`render_lock.py`](render_lock.py) — Merkle Hashes, Cache & Lockfile
* `NodeHashes(own_hash: Optional[str] = None, merkle_hash: Optional[str] = None, subtree_hashes: Tuple[str, ...] = ())` & `CachedFileEntry(hashes: NodeHashes, source_mtime_ns: Optional[int], source_size: Optional[int])`.
* `RenderCache`: Per-workspace in-memory cache (`WorkspaceConfig.render_cache`) mapping destination paths to `CachedFileEntry` with automatic invalidation when `(st_mtime_ns, st_size)` changes on disk.
* `RenderBucket(str, Enum)`: `CONFIG = "config"`, `HOOKS = "hooks"`, `PAYLOAD = "payload"`.
* `RenderLockfile`: Manages `render/<pkg>/.drift/render_lock.json` (`"syntax_version": 1`, invalidating cache cleanly on missing/mismatched `syntax_version`) with 3 isolated hash buckets (`config_hashes`, `hook_hashes`, `payload_hashes`).
* `hash_file_disk(file_path, package_render_dir=None) -> Optional[str]`, `hash_directory_disk(...)`, `compute_node_own_hash(node, package_render_dir=None) -> Optional[str]`, `compute_merkle_node_hash(node, package_render_dir=None) -> Optional[str]`.

### [`render_core.py`](render_core.py) — Low-Level Template Engine Subprocess Execution
* `resolve_render_input_file(engine_config: RenderEngineConfig, engine_config_input_base_dir: Path, input_file_path_override: Optional[Path] = None) -> Path`: Validates and resolves engine `input_file` using 3-state path rules.
* `render_template(engine_config: RenderEngineConfig, drift_root: Path, template_file_path: Path, input_file_path: Optional[Path] = None, env: Optional[Mapping[str, str]] = None, mask_env_keys: Iterable[str] = ()) -> str`: Substitutes `%i` and `%s` in `render_command` (or uses fast built-in `python_envsubst` when `render_command = ("internal",)`, logging one masked `[Internal] Template vars (N used)` summary at DEBUG level) with an optional read-only `env` mapping and `mask_env_keys` forwarded to `run_command` (zero `os.environ` mutation), returning compiled text.
* `render_template_to_file(engine_config: RenderEngineConfig, drift_root: Path, template_file_path: Path, output_file_path: Path, input_file_path: Optional[Path] = None, env: Optional[Mapping[str, str]] = None, mask_env_keys: Iterable[str] = ()) -> None`: Compiles template to `output_file_path` and copies POSIX permissions from `template_file_path`.

### [`render_dag.py`](render_dag.py) — Polymorphic Merkle AST Node Hierarchy
* `check_missing_executable_mode(path: Path, expected_executable_paths: FrozenSet[Path]) -> bool` & `ensure_executable_mode(path: Path, label: str) -> None`: Shared POSIX `0o755` inspection and enforcement helpers for configured hook scripts.
* `Node(value: str, depends_on: List[Node], hashes: Optional[NodeHashes])`: Base AST node with `.digest(context) -> None`.
* **Virtual Data Nodes**: `TextNode`, `JsonNode(data)` (deterministic sorted-key JSON hash used for `env_node` and engine config nodes).
* **Filesystem Path Nodes (`PathNode[Generic[_DstT, _SrcT]]`)**:
  * `DirectoryNode(dst_path, src_path=None)`: Empty directory node ensuring directory existence (`ENSURE_DIR`).
  * `UnknownPathNode(src_path)`: Unexpanded source path placeholder resolved during expansion.
  * `FileNode`: Base file node with concrete subclasses:
    * `IndependentFileNode(dst_path)`: Leaf source file (`depends_on=[]`).
    * `StaticFileNode(dst_path, src_path)`: 1:1 copied static asset (`CREATE_COPY` / `UPDATE_COPY` / `SKIP_IDENTICAL`).
    * `CachedNode(dst_path, src_path, hashes)`: In-memory `RenderCache` hit bypassing re-compilation.
    * `EngineOutputFileNode(dst_path, input_node, template_node, env_node, engine_node, engine_config)`: Compiled template node depending on `[input_node?, template_source_node, env_node?, engine_def_node]` (`RENDER_ITEM`); derives a read-only `context.env_impact.full_env()` dict locally when `engine_config.use_env` is `True` (or `None` when `False`) and passes it explicitly without mutating `os.environ`.
    * `PackageConfigNode`: Phase 1 root node depending on `sources` (without redundant full-workspace `env_node` noise), compiling/merging base & `.local` configs, running `drift_package.py`, stitching 6-tier `[env]`, and writing `.drift/drift_package.toml` (`WRITE_CONFIG`).
* **Phase Root Containers**: `PackageHooksNode` (Phase 2 root) and `PackagePayloadNode` (Phase 3 root).

### [`render_expansion.py`](render_expansion.py) — AST Graph Expansion & Collision Detection
* `ExpansionContext`: Carries `drift_root`, `package_name`, `enable_render`, `env_node`, `render_engines`, `cache: RenderCache`, `env_impact: Optional[EnvImpact]`, `path_translation`, `expected_executable_src_paths: FrozenSet[Path]`, `expected_executable_dst_paths: FrozenSet[Path]`, `node_refs` (keyed by `path_node_key(path: Path) -> str` = `f"{to_node_key(src)}::{to_node_key(dst)}"` so shared `(src_path, dst_path)` pairs deduplicate without cross-target hijacking between payload files and `.drift/render/package/` engine inputs), and `visiting_paths` cycle-detection stacks. Exposes `resolve_env_node_for_engine(engine, template_path)` (exact `extract_var_refs` projection from `full_env()` for built-in `internal` engines, `None` when `use_env=False`, shared `env_node` otherwise).
* `build_package_dag(root_cls, items, pkg_ctx: PackageContext, render_cache, path_translation, expected_executable_src_paths=frozenset(), expected_executable_dst_paths=frozenset()) -> _RootNodeT`: Shared package-scoped DAG builder and expander for Phase 2 (`PackageHooksNode`) and Phase 3 (`PackagePayloadNode`), reading `PackageContext` (`source_dir`, `render_dir`, `drift_root`, `render_engines`, `enable_render`, and `env_resolve.impact`) and bypassing `CachedNode` when a configured hook source/output lacks POSIX executable bits.
* `expand_node_dependencies(root: Node, ctx: ExpansionContext) -> None`: Recursively replaces `UnknownPathNode` placeholders with concrete `StaticFileNode`, `EngineOutputFileNode`, or `CachedNode` instances while detecting circular engine input chains (`A -> B -> A`).
* `assert_no_render_collisions(dst_path: Path, src_path: Path, collision_map: Dict[Path, Path], package_name: str) -> None`: Raises `RenderCollisionError` if two source files resolve to the same `dst_path` in `render/<pkg>/`.
* `assert_not_driftignore_template_target(dst_path: Path, file_path: Path, package_name: str, package_render_dir: Path) -> None`: Prohibits templated `.drift_ignore` files (e.g. `.drift_ignore.envst`).

### [`render_digester.py`](render_digester.py) — Topological Digestion, Lockfile Verification & Scoped Pruning
* `DigestionContext(drift_root, package_name, package_render_dir, lockfile, bucket, cache, env_impact, dry_run=False, ...)` (requiring an explicit `EnvImpact` so `EngineOutputFileNode.digest` passes a read-only `full_env()` dict without mutating process-global `os.environ`) & `DigestionResult(actions, rendered_paths, skipped_paths, pruned_paths, updated_lockfile)` (with `.rebase(old_base, new_base) -> DigestionResult` for sandbox-to-workspace path rebasing).
* `topological_sort_nodes(root_node: Node) -> List[Node]`: Post-order DFS topological sort (leaves before dependents).
* `check_and_apply_cache(node: Node, target_path: Path, context: DigestionContext) -> bool`: Compares computed `merkle_hash` against `lockfile` and verifies output existence + permissions on disk, recording `SKIP_IDENTICAL` and returning `True` on cache hit.
* `digest_render_dag(root: Node, context: DigestionContext) -> DigestionResult`: Evaluates nodes bottom-up, updates `RenderCache` and `RenderLockfile`, prunes obsolete files in the active bucket (`prune_obsolete_config_files`, `prune_obsolete_hooks`, `prune_obsolete_payload_files`), and atomically saves `.drift/render_lock.json`.

### [`render_hooks.py`](render_hooks.py) & [`render_package.py`](render_package.py) — Phase 2 & Phase 3 Orchestrators
* `build_phase2_hooks_dag(pkg_ctx: PackageContext, render_cache, expected_executable_src_paths=frozenset(), expected_executable_dst_paths=frozenset()) -> PackageHooksNode` & `render_hooks(hooks: PackageHooks, render_cache, settings: SettingsConfig, dry_run=False, silent=False, no_cache=False) -> DigestionResult`: Compiles `src/<pkg>/drift_hooks/` into `<pkg_render_dir>/.drift/hooks/` with `0o755` permissions enforced uniformly inside DAG digestion immediately before Merkle hashing (`IndependentFileNode.digest` via `expected_executable_src_paths` when `settings.ensure_hooks_executable_in_src` is `True`, and `StaticFileNode` / `EngineOutputFileNode.digest` via `expected_executable_dst_paths`).
* `build_phase3_payload_dag(pkg_config, render_cache) -> PackagePayloadNode`, `handle_driftignore_file(...) -> List[FileAction]`, `merge_render_actions(*action_groups) -> List[FileAction]`.
* `render_package(workspace_config: WorkspaceConfig, package_dir: Path, options: Optional[RenderOptions] = None) -> PackageRenderResult`: Executes the full 3-phase package render pipeline (Phase 1 config DAG $\rightarrow$ Phase 2 hooks DAG $\rightarrow$ declarative `[package.requirements]` against genuine host facts & startup `os.environ` + scoped `probe` check, cleaning up any newly created `render/<pkg>/` stub on cold `SKIPPED` $\rightarrow$ `prepare_source` hook with post-hook Phase 1/2 re-compilation $\rightarrow$ `.drift_ignore` sync + Phase 3 payload DAG $\rightarrow$ `post_render` hook $\rightarrow$ lockfile `WRITE_CACHE`), merging all phase `FileAction`s in 1:1 correspondence with `render/<pkg>/`.

---

## 4. Local Invariants & Modification Rules
1. **3-Bucket Lockfile Isolation**: Phase 1 (`RenderBucket.CONFIG`), Phase 2 (`RenderBucket.HOOKS`), and Phase 3 (`RenderBucket.PAYLOAD`) must only read/write/prune their own bucket in `RenderLockfile`.
2. **Control-Plane Shielding in Phase 3**: `prune_obsolete_payload_files` must strictly shield `render/<pkg>/.drift/` (`is_drift_internal_path`) so Phase 1 configs, Phase 2 hooks, and `.drift/render_lock.json` are never deleted during payload pruning.
3. **Per-Engine Environment Hashing & Zero `os.environ` Mutation**: Built-in `internal` (`python_envsubst`) templates project only referenced variables via `extract_var_refs()` from `env_impact.full_env()`; external engines with `use_env = false` omit `env_node` and run with `env=None`; external engines with `use_env = true` hash `env_impact.restricted_env()` and receive read-only `env_impact.full_env()` via explicit `env=` arguments without mutating `os.environ`.
4. **Junk-Free Candidate Discovery**: Phase 2 and Phase 3 candidate listing must call `list_folder_paths(..., ignore_junk_files=True)` so machine-generated junk (e.g. `__pycache__/` written by Python package hooks) never enters `render/` or `install/`. Only `DEFAULT_JUNK_IGNORE_PATTERNS` may be enforced here; deploy-policy patterns (README/LICENSE) stay under package `.drift_ignore` control at delivery time.

---

## 5. Related Feature Docs & Targeted Tests
* **Feature Specifications**: [`docs/internals/render_dag.md`](../../../docs/internals/render_dag.md), [`docs/internals/empty_folder_dataflow.md`](../../../docs/internals/empty_folder_dataflow.md)
* **Targeted Unit Tests**:
  ```bash
  PYTHONPATH=src python3 -m unittest tests/test_render.py
  PYTHONPATH=src python3 -m unittest tests/test_render_phase1_phase2.py
  PYTHONPATH=src python3 -m unittest tests/test_render_dag.py
  PYTHONPATH=src python3 -m unittest tests/test_render_digester.py
  PYTHONPATH=src python3 -m unittest tests/test_render_lock.py
  ```
