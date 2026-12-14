# Render DAG: Dependency Merkle Graph & Incremental Compilation Engine

This document provides a comprehensive design specification, mathematical modeling rationale, and implementation architecture for Drift's **Render DAG (Directed Acyclic Graph)** subsystem.

---

## 1. Architectural Mission & Rationale

### 1.1 The Legacy Procedural Bottleneck
In early versions of Drift, template rendering and static asset distribution were executed through procedural file scanning loops:
* **Redundant I/O**: Every invocation of `drift render` re-scanned directory trees and blindly re-rendered all templates or copied static files, regardless of whether source files or environment variables had changed.
* **Brittle Ordering**: Shared engine inputs, package configs, lifecycle hooks, and dotfile payloads were entangled in ad-hoc, procedural execution sequences.
* **Lack of Ahead-of-Time Inspection**: Without a formal dependency representation, dry-run simulation (`drift render --dry-run`) had to guess execution side-effects or duplicate execution code paths.
* **Collision Hazards**: When multiple source templates or engines targeted identical destination paths (e.g. `file.conf.j2` and `file.conf.tera`), procedural rendering produced unpredictable last-write-wins collisions without deterministic failure guards.

### 1.2 The Merkle DAG Solution
The Render DAG replaces procedural loops with a declarative, typed Abstract Syntax Tree (AST) dependency graph. Every compilable entity—whether a raw text string, an environment dictionary, a static dotfile, a Jinja2 template, or a lifecycle hook—is modeled as a node within an acyclic dependency graph.

Key capabilities delivered by this architecture:
1. **Mathematical Change Invariance**: Cryptographic Merkle hashing guarantees that if inputs, templates, environment variables, and engine definitions are invariant, compilation is skipped.
2. **Deterministic Acyclic Execution**: Depth-first post-order topological sorting guarantees that all prerequisites are validated and digested before their dependents.
3. **Collision-Free Safety**: Centralized destination path translation detects and rejects destination collisions before any filesystem mutation occurs.
4. **Declarative FileAction Simulation**: Node digestion yields strongly typed `FileAction`s, decoupling planning from execution and powering unified `--dry-run` and `--json` workflows.

---

## 2. Mathematical Modeling & Change Invariance

### 2.1 Formal Dependency Relations
Every entity managed during the rendering phase belongs to one of four formal dependency categories:

* **Static Leaf File ($S$)**: A static source file copied 1:1 to the destination:
  $$S_O : [S_I]$$
  where $S_O$ (the destination in `render/`) depends strictly on $S_I$ (the source leaf in `src/`). $S_I$ has no dependencies.
* **Independent Leaf / Template ($T$)**: An unmanaged source template or external asset:
  $$T : []$$
  Template sources represent terminal inputs and depend on no other entities.
* **Engine Output File ($O$)**: A compiled template artifact compiled by a render engine:
  $$O : [I, T, V, E]$$
  where:
  * $I$: Render engine input file (optional; may be an external asset $S$, or transitively another engine output $O'$).
  * $T$: Template source leaf file ($T : []$).
  * $V$: Deterministic environment variable dictionary in the current scope (`JsonNode(pkg_config.env_resolve.impact.restricted_env())`).
  * $E$: Render engine definition (binary, execution flags, suffix rules).
* **Directory Synchronization Target ($D$)**: A directory placeholder ensuring empty directory preservation:
  $$D : []$$
  Preserves structural topology across `src/`, `render/`, and `install/` via `.drift_keep`.

### 2.2 The Principle of Change Invariance
Let $\mathcal{R}$ be a deterministic render engine mapping $(I, T, V, E) \to O$. If none of the input entities undergo state transitions between runs:
$$(\Delta I = \varnothing) \land (\Delta T = \varnothing) \land (\Delta V = \varnothing) \land (\Delta E = \varnothing) \implies (\Delta O = \varnothing)$$

When this condition holds, physical compilation can be safely bypassed. The system validates the existing artifact on disk against its cryptographic proof and marks it as up to date.

### 2.3 Scoping of $V$: Per-Engine Environment Projection & Zero `os.environ` Mutation
Drift resolves $V$ according to the rendering engine's environment contract so templates never suffer unnecessary cache churn from unrelated variables or volatile host facts (such as `drift_ip_addresses`):

1. **Built-in `internal` (`python_envsubst`) Engine — Exact Variable Projection**:
   * Because `python_envsubst` substitutes strictly unescaped `$VAR` / `${VAR}` tokens matching `ENV_VAR_PATTERN`, `ExpansionContext.resolve_env_node_for_engine()` statically extracts the template's exact referenced variable names via [`extract_var_refs()`](../../src/drift/utils/env_utils.py) and constructs $V$ by projecting only those keys from `env_impact.full_env()`.
   * Unreferenced workspace/package variables, escaped `\$VAR` literals, and volatile facts (`drift_ip_addresses` when unused) incur **zero** cache invalidation; meanwhile, any host `os.environ` variable explicitly referenced in the template (e.g. `${HOME}`, `${USER}`) is accurately tracked even without declaring it in `[env.fallback]`.
2. **External Engines with `use_env = false` — Pure Input-File Mode**:
   * External engines driven solely by `%i` input files — such as `mustache %i %s` (logic-less spec with no env access; upstream `mustache.envst.json` already tracks exact env refs via `internal`), `jinja2 %s %i` (standard data-file invocation), `tera --template %s %i` / `minijinja-cli` (without `--env`), `jq -r -f %s %i`, `cue export %i %s`, `jsonnet`, or input-only custom Python/Node renderers — may set `use_env = false` under `[render.<name>]`.
   * `EngineOutputFileNode` omits $V$ (`env_node = None`) from its Merkle dependencies and invokes the subprocess with `env=None` (inheriting clean host `os.environ` without Drift's `[env.*]`, secrets, or `drift_*` facts). Switching `use_env` changes `engine_node` and automatically invalidates cached outputs.
3. **External Engines with `use_env = true` (Default) — Restricted Environment Tracking**:
   * External commands that directly read process environment variables (such as GNU `envsubst`, shell scripts expanding `$VAR`, `gomplate` using `.Env`, or `tera --env` using `get_env()`) keep the default `use_env = true`.
   * Because external black-box commands can inspect any declared Drift variable, $V$ binds to `pkg_config.env_resolve.impact.restricted_env()` (excluding volatile ambient session noise such as `SHLVL`, `_`, `OLDPWD`, `SSH_AUTH_SOCK`, `TMUX_PANE`), while execution passes a read-only `env_impact.full_env()` dict directly to `run_command(..., env=...)` with **zero** process-global `os.environ` mutations.
   * For ambient host variables consumed by external engines, declare them in **Tier 6 (`[env.fallback]`)** so they are deterministically tracked in `restricted_env()`.

```toml
[env.fallback]
# Declare ambient host variables needed by external engines (host value wins if set; fallback applies when unset)
EDITOR = "vim"
THEME  = "dark"
```

### 2.4 Cryptographic Merkle Hashing
To track invariance deterministically across command runs without relying on unreliable filesystem timestamps, each node in the DAG is identified by a two-component cryptographic hash:

#### 1. Low-Level Disk Hash (`own_hash`)
* **Regular File**: SHA-256 computed over the hybrid path key, POSIX file permissions mode (`st_mode & 0o777`), and raw file content bytes:
  $$\text{own_hash}(F) = \text{SHA256}(\text{path_key} \parallel \text{NUL} \parallel \text{mode} \parallel \text{NUL} \parallel \text{bytes})$$
  Where the path key follows a hybrid scope rule:
  $$\text{path_key}(P) = \begin{cases} P\text{.relative_to}(pkg\_render\_dir) & \text{if } P \in pkg\_render\_dir \\ P\text{.resolve()} & \text{otherwise (e.g. source files in } src/\text{, configs in } config/\text{)} \end{cases}$$
  * **Package-relative for rendered artifacts**: Artifacts in `render/<pkg>/` have identical relative paths in both canonical renders and isolated `--dry-run` / hook sandboxes, eliminating the need for sandbox path spoofing.
  * **Absolute for external dependencies**: Leaf source files and templates in `src/` embed their absolute host paths. Migrating the workspace directory or cloning onto a different machine changes the absolute path, deliberately invalidating cached Merkle hashes and enforcing a clean re-render to evaluate host-specific facts.
* **Directory**: SHA-256 computed over directory identity, hybrid path key, and POSIX mode:
  $$\text{own_hash}(D) = \text{SHA256}(\text{"DIR"} \parallel \text{NUL} \parallel \text{path_key} \parallel \text{NUL} \parallel \text{mode})$$
* **Virtual Nodes (Text / JSON)**: SHA-256 computed over normalized UTF-8 string content.
* **Root Container Nodes**: SHA-256 computed over node class name and package name (`"PackagePayloadNode:pkg_name"`).

#### 2. Merkle Dependency Hash (`merkle_hash`)
The Merkle hash binds a node's intrinsic identity to the cryptographic state of all its direct prerequisites.

For a leaf node without dependencies ($\text{depends_on} = \varnothing$):
$$\text{merkle_hash}(N_{\text{leaf}}) = \text{SHA256}\big(\text{NodeType} \parallel \text{":"} \parallel \text{own_hash}(N)\big)$$

For a node with dependencies, prerequisite hashes are first concatenated with colons:
$$\text{deps_str} = \operatorname{join}\big(\text{":"}, \, [\text{merkle_hash}(D) \mid D \in \text{depends_on}]\big)$$
$$= \text{merkle_hash}(D_1) \parallel \text{":"} \dots \parallel \text{":"} \parallel \text{merkle_hash}(D_k)$$

The final Merkle hash then incorporates $\text{deps_str}$:
$$\text{merkle_hash}(N) = \text{SHA256}\big(\text{NodeType} \parallel \text{":"} \parallel \text{own_hash}(N) \parallel \text{":"} \parallel \text{deps_str}\big)$$

Because digestion traverses the graph in topological order, every dependency's `merkle_hash` is fully computed and verified before its consumer is evaluated.

---

## 3. AST Node Taxonomy & Polymorphic Model

The AST is implemented in [`src/drift/render/render_dag.py`](../../src/drift/render/render_dag.py). It cleanly separates virtual data nodes from filesystem path nodes.

### 3.1 Class Hierarchy Overview

* [`Node`](../../src/drift/render/render_dag.py): Universal base AST class holding `value: str`, `depends_on: List[Node]`, and `hashes: Optional[NodeHashes]`.
  * [`TextNode`](../../src/drift/render/render_dag.py): Represents immutable text data; hashes content on initialization.
    * [`JsonNode`](../../src/drift/render/render_dag.py): Represents structured data serialized to deterministic JSON (sorted keys, compact separators). Retains `data: Any` for engine consumption.
  * [`PackageHooksNode`](../../src/drift/render/render_dag.py): Root Merkle container for Phase 2 (Hooks).
  * [`PackagePayloadNode`](../../src/drift/render/render_dag.py): Root Merkle container for Phase 3 (Payload).
  * [`PathNode[Generic[_DstT, _SrcT]]`](../../src/drift/render/render_dag.py): Base class for filesystem entities encapsulating target `dst_path` and source `src_path`.
    * [`DirectoryNode`](../../src/drift/render/render_dag.py): Represents empty directory targets synchronized via `.drift_keep`.
    * [`UnknownPathNode`](../../src/drift/render/render_dag.py): Transient placeholder for candidate paths awaiting AST expansion.
    * [`FileNode[Generic[_SrcT]]`](../../src/drift/render/render_dag.py): Base class for file-specific operations.
      * [`IndependentFileNode`](../../src/drift/render/render_dag.py): Unmanaged external asset or template source leaf (`depends_on=[]`).
      * [`StaticFileNode`](../../src/drift/render/render_dag.py): Static asset copied 1:1 from `src_path` to `dst_path`.
      * [`CachedNode`](../../src/drift/render/render_dag.py): In-memory hit from an earlier phase or run, bypassing re-expansion.
      * [`EngineOutputFileNode`](../../src/drift/render/render_dag.py): Compiled template artifact depending on `[I, T, V, E]`.
      * [`PackageConfigNode`](../../src/drift/render/render_dag.py): Phase 1 compilation root for package configuration and variable stitching.

### 3.2 Concrete Node Responsibilities

* **`IndependentFileNode`**
  * **Destination (`dst_path`)**: `src_path` (unmanaged leaf source path)
  * **Source (`src_path`)**: Source file path
  * **Prerequisites (`depends_on`)**: `[]`
  * **Digestion Semantics**: Computes low-level disk hash (`own_hash`) of the source file.

* **`StaticFileNode`**
  * **Destination (`dst_path`)**: Target path in `render/<pkg>/...`
  * **Source (`src_path`)**: Source asset in `src/<pkg>/...`
  * **Prerequisites (`depends_on`)**: `[IndependentFileNode(src_path)]`
  * **Digestion Semantics**: Verifies cache match (and executable mode when `dst_path` is in `context.expected_executable_dst_paths`); copies static file 1:1 to destination (applying POSIX `0o755` before hashing if `dst_path` is a configured hook); emits `CREATE_COPY` (if new) or `UPDATE_COPY` (if existing); computes Merkle hash and updates lockfile + `RenderCache` state.

* **`DirectoryNode`**
  * **Destination (`dst_path`)**: Target directory path in `render/<pkg>/dir`
  * **Source (`src_path`)**: Optional source directory path
  * **Prerequisites (`depends_on`)**: `[]`
  * **Digestion Semantics**: Creates directory on disk; touches `.drift_keep` placeholder to preserve empty directory structure; emits `ENSURE_DIR`.

* **`EngineOutputFileNode`**
  * **Destination (`dst_path`)**: Stripped output path in `render/<pkg>/file`
  * **Source (`src_path`)**: Template source path in `src/<pkg>/file.<suffix>`
  * **Prerequisites (`depends_on`)**: `[I?, T, V?, E]` (optional input file node `I`, template node `T`, optional environment `JsonNode` `V` — exact referenced-variable projection for `internal` engines, omitted when `use_env = false`, or package `restricted_env()` when `use_env = true` — and engine `JsonNode` `E`)
  * **Digestion Semantics**: Verifies cache match (and executable mode when `dst_path` is in `context.expected_executable_dst_paths`); compiles template via `render_template_to_file(..., env=...)` passing a local read-only `context.env_impact.full_env()` dict when `use_env=True` or `None` when `use_env=False` (preserving template mode bits, then applying `0o755` before hashing if `dst_path` is a configured hook); records child `input_node` active hashes in `NodeHashes.subtree_hashes`; emits `RENDER_ITEM`.

* **`PackageConfigNode`**
  * **Destination (`dst_path`)**: `render/<pkg>/.drift/drift_package.toml`
  * **Source (`src_path`)**: `src/<pkg>/drift_package.toml` (or first template source if static config is absent)
  * **Prerequisites (`depends_on`)**: `[UnknownPathNode(sources)...]` (omits redundant full-workspace `env_node` so static packages stay invariant across unrelated workspace env or IP changes, while compiled `.drift/drift_package.toml` `own_hash` captures all interpolated config output and templated configs track their own variables via `EngineOutputFileNode`)
  * **Digestion Semantics**: Merges candidate TOMLs; executes dynamic Python package hook (`apply_package_hook`); resolves and stitches package variables; compares stitched TOML against existing `.drift/drift_package.toml` to emit `SKIP_IDENTICAL` when unchanged or `WRITE_CONFIG` when created/modified; prunes obsolete config files (`DELETE_ITEM`); updates `config_hashes` bucket in `.drift/render_lock.json`.

* **`PackageHooksNode`**
  * **Destination (`dst_path`)**: `None` (Merkle container root)
  * **Source (`src_path`)**: `None`
  * **Prerequisites (`depends_on`)**: List of hook script AST nodes
  * **Digestion Semantics**: Evaluates hook dependencies; prunes obsolete hook scripts and directories in `render/<pkg>/.drift/hooks/`; commits hashes to the `hook_hashes` bucket.

* **`PackagePayloadNode`**
  * **Destination (`dst_path`)**: `None` (Merkle container root)
  * **Source (`src_path`)**: `None`
  * **Prerequisites (`depends_on`)**: List of payload dotfile AST nodes
  * **Digestion Semantics**: Evaluates payload dependencies; prunes obsolete files in `render/<pkg>/` (strictly shielding `.drift/`); commits hashes to the `payload_hashes` bucket.

* **`CachedNode`**
  * **Destination (`dst_path`)**: Existing compiled path
  * **Source (`src_path`)**: Underlying source path
  * **Prerequisites (`depends_on`)**: `[]`
  * **Digestion Semantics**: Reuses valid in-memory `RenderCache` entry; propagates both `self.merkle_hash` and any nested `self.hashes.subtree_hashes` (from compiled engine input files) into `context.active_hashes`; marks destination (and `.drift_keep` if present) as skipped; emits `SKIP_IDENTICAL`.

---

## 4. Graph Expansion & Collision Detection

AST expansion is implemented in [`src/drift/render/render_expansion.py`](../../src/drift/render/render_expansion.py). It transforms candidate files and unresolved `UnknownPathNode` instances into a fully resolved DAG.

### 4.1 State Container: `ExpansionContext`
The expansion pipeline relies on `ExpansionContext` to manage traversal state:
* `drift_root`: Absolute workspace anchor.
* `package_name`: Target package name.
* `package_render_dir` & `package_src_dir`: Canonical render and source directory paths for the package.
* `enable_render`: Boolean flag from package config (if `False`, all files are treated as static files).
* `env_node`: Deterministic `JsonNode` of the effective environment variables (`JsonNode(pkg_config.env_resolve.impact.restricted_env())`, see §2.3).
* `render_engines`: Active `RenderEngineRegistry`.
* `cache`: Process-level `RenderCache`.
* `path_translation`: Dictionary mapping source path prefixes to destination path prefixes.
* `expected_executable_src_paths` & `expected_executable_dst_paths`: `FrozenSet[Path]` sets of configured internal hook source paths (when `ensure_hooks_executable_in_src=True`) and destination paths in `render/<pkg>/.drift/hooks/`. During `create_node_for_file`, if either `check_missing_executable_mode(dst_path, ctx.expected_executable_dst_paths)` or `check_missing_executable_mode(file_path, ctx.expected_executable_src_paths)` is `True` on POSIX, `RenderCache` lookup is bypassed so a concrete `StaticFileNode` / `EngineOutputFileNode` re-digests and applies `0o755` instead of returning a stale `CachedNode`.
* `node_refs`: Dictionary mapping translation-aware keys (`f"{to_node_key(src)}::{to_node_key(dst)}"`) to existing AST node instances, ensuring diamond deduplication without colliding across engine-input vs. payload path translations.
* `collision_map`: Dictionary mapping `dst_path -> src_path` to detect output collisions.
* `visiting_paths` (`Set[str]`) & `visiting_engines` (`List[str]`): Active recursion chains for cycle detection.

### 4.2 Prefix-Based Path Translation
Paths are translated from declarative source locations to compilation destinations using the longest matching prefix rule:
$$T_{\text{path}}(P, \mathcal{M}) = \begin{cases} D_{\text{prefix}} / (P - S_{\text{prefix}}) & \text{if } P \text{ matches prefix } S_{\text{prefix}} \in \mathcal{M} \\ P & \text{otherwise} \end{cases}$$

```python
def translate_path(path, rules):
    # sorted by descending prefix length
    for (src_prefix, dst_prefix) in sorted(rules, key=lambda p: len(p.parts), reverse=True):
        if path.is_relative_to(src_prefix):
            return dst_prefix / path.relative_to(src_prefix)
    return path
```

Prefix translation rules are phase-specific:
* **Workspace Engine Inputs**:
  `config/<rel>` $\to$ `render/<pkg>/.drift/render/workspace/<rel>`
* **Package Engine Inputs**:
  `src/<pkg>/<rel>` $\to$ `render/<pkg>/.drift/render/package/<rel>`
* **Package Configuration (Phase 1 Staging)**:
  `src/<pkg>/drift_package[.local].toml` $\to$ `render/<pkg>/.drift/render/package/drift_package[.local].toml`
* **Lifecycle Hooks (Phase 2)**:
  `src/<pkg>/drift_hooks/<rel>` $\to$ `render/<pkg>/.drift/hooks/<rel>`
* **Dotfile Payload (Phase 3)**:
  `src/<pkg>/<rel>` $\to$ `render/<pkg>/<rel>`

### 4.3 Output Collision Detection
To prevent multiple templates or conflicting static files from competing for the same output path:
```python
def assert_no_render_collisions(dst_path: Path, src_path: Path, collision_map: Dict[Path, Path], package_name: str) -> None:
    if dst_path in collision_map and collision_map[dst_path] != src_path:
        prev_file = collision_map[dst_path]
        raise RenderCollisionError(
            f"Multiple source files in package '{package_name}' render to the same destination path '{dst_path.as_posix()}': "
            f"'{prev_file}' and '{src_path}'."
        )
```
If two distinct source files evaluate to the same stripped output path (e.g., `app.conf.j2` and `app.conf.tera`), compilation halts immediately before any file I/O occurs.

### 4.4 Template Target Protection
Templates are strictly prohibited from dynamically targeting control plane files such as `.drift_ignore`:
```python
def assert_not_driftignore_template_target(dst_path: Path, file_path: Path, package_name: str, package_render_dir: Path) -> None:
    target_name = encode_dot_prefix(Path(dst_path.name)).name
    if target_name in DRIFT_IGNORE_FILE_NAME_LIST:
        target_rel = to_relative_posix(dst_path, package_render_dir)
        raise ConfigError(
            f"Package '{package_name}' cannot render template '{file_path.name}' to '{target_rel}'. "
            f"'{DRIFT_IGNORE_FILE_NAME}' is a static configuration file and must be placed directly at the package root."
        )
```

---

## 5. Three-Phase Execution Pipeline

Package rendering is decomposed into three discrete, non-overlapping phases: **Config $\to$ Hooks $\to$ Payload**.

1. **Phase 1 — Package Configuration Compilation**: Compiles `drift_package.toml` / `.local.toml` / templates under workspace environment scope, executes `drift_package.py`, and writes stitched `.drift/drift_package.toml` (`WRITE_CONFIG` or `SKIP_IDENTICAL`).
2. **Phase 2 — Lifecycle & Custom Hooks Compilation**: Normalizes configured source hook modes (if enabled), compiles `src/<pkg>/drift_hooks/` into `.drift/hooks/` under package environment scope with in-DAG `0o755` enforcement, and evaluates `[requirements]` + `probe` hook.
3. **Phase 3 — Pre-Flight `prepare_source`, Control-Plane Sync & Payload Compilation**: Triggers `prepare_source` (re-running Phase 1 + Phase 2 if `prepare_source` succeeds), synchronizes `.drift/.drift_ignore`, digests payload templates & static files while shielding `.drift/`, triggers `post_render`, evaluates `.drift/render_lock.json` (`WRITE_CACHE` or `SKIP_IDENTICAL`), and folds all phase actions into a unified 1:1 stream.

### 5.1 The Bootstrapping Challenge
A single monolithic compilation pass cannot render a package because of strict chicken-and-egg dependency constraints:
1. **Dynamic Configuration**: Package configuration (`drift_package.toml`) may itself be a template compiled with workspace variables, or transformed via a dynamic Python hook (`drift_package.py`). We cannot inspect package settings (e.g. `enable_render`, custom engines, requirements) until this configuration is compiled.
2. **Hook Execution Requirements**: The pre-flight `probe` hook and pre-processing `prepare_source` hook must execute before dotfile payload files are scanned.
3. **Dynamic Source Generation**: The `prepare_source` hook frequently downloads, generates, or decrypts source files, `.local.toml` overrides, or hook scripts into `src/<pkg>/`. Discovering payload candidates (or freezing Phase 1/2 outputs) before `prepare_source` runs would miss dynamically generated artifacts.

### 5.2 Phase 1: Package Configuration (`PackageConfigNode`)
* **Scope**: Executed under global workspace environment scope via [`compile_package_config_from_source_dir()`](../../src/drift/config/package_loader.py).
* **Staging Isolation**: Source candidates (`drift_package.toml`, `drift_package.local.toml`, or their templates) compile into `render/<pkg>/.drift/render/package/`, avoiding collisions with the stitched output `.drift/drift_package.toml`.
* **Dry-Run Ephemeral Baseline Isolation**: Because Phase 1 must materialize and parse intermediate TOML templates to construct the `PackageConfig` object needed by Phases 2 and 3, `compile_package_config_from_source_dir(..., dry_run=True)` copies any existing `render/<pkg>/.drift/` directory into a temporary directory, digests the Phase 1 DAG against that baseline (preserving accurate `SKIP_IDENTICAL` vs `WRITE_CONFIG` / `RENDER_ITEM` / `UPDATE_COPY` detection without mutating `render/`), and rebases all emitted `FileAction` and `rendered_paths` / `pruned_paths` entries back onto canonical `render/<pkg>/`.
* **Digestion Sequence**:
  1. Digested template/static dependencies are parsed as TOML and merged using `merge_toml()`.
  2. Dynamic Python hook (`drift_package.py`) is invoked via `apply_package_hook()`.
  3. Package variables are resolved and interpolated via `resolve_and_interpolate_package_config()`.
  4. The stitched TOML is compared against `render/<pkg>/.drift/drift_package.toml`, emitting `SKIP_IDENTICAL` if identical or writing the file and emitting `WRITE_CONFIG` otherwise.
  5. Obsolete config files in `.drift/` and `.drift/render/` are pruned (`DELETE_ITEM`).
  6. The `config_hashes` bucket in `.drift/render_lock.json` is updated (`context.save_lockfile()`).
  7. The validated `PackageConfig` model is instantiated.

### 5.3 Phase 2: Lifecycle & Custom Hooks (`PackageHooksNode`) & In-DAG Permission Architecture
* **Scope**: Compiled via [`render_hooks()`](../../src/drift/render/render_hooks.py), passing `env_impact=hooks.ctx.env_resolve.impact` explicitly into `DigestionContext` so templated hooks render with read-only `env_impact.full_env()` and masked `secret_keys` without mutating process-global `os.environ`.
* **Compilation**: Translates scripts and templates from `src/<pkg>/drift_hooks/` (excluding `DEFAULT_JUNK_IGNORE_PATTERNS` junk) into `render/<pkg>/.drift/hooks/`.
* **In-DAG Executable Permission Enforcement (`0o755` on POSIX)**:
  Because [`own_hash`](#1-low-level-disk-hash-own_hash) hashes `st_mode & 0o777`, mutating hook permissions *after* DAG digestion would desynchronize disk modes from `RenderCache` and `render_lock.json` (causing false `SKIP_IDENTICAL` dry-runs and spurious cache misses on the next run). Drift instead enforces both source and destination permissions uniformly inside `Node.digest()` **immediately before `compute_merkle_node_hash()`**:
  1. **Leaf Source Normalization (`expected_executable_src_paths` on `IndependentFileNode.digest`)**: When `settings.ensure_hooks_executable_in_src` is `True`, `render_hooks()` populates `expected_executable_src_paths` with resolved source hook/template paths (`cmd.resolve_source_match().path`). During post-order digestion (when `context.dry_run` is `False`), leaf `IndependentFileNode.digest()` applies `0o755` (`ensure_executable_mode`) right before hashing the source file on disk (`create_node_for_file` also bypasses `RenderCache` if a configured source hook lost `+x`). When `ensure_hooks_executable_in_src` is `False`, `expected_executable_src_paths` is empty and `src/` files remain untouched.
  2. **Output Destination Enforcement (`expected_executable_dst_paths` on `StaticFileNode` / `EngineOutputFileNode.digest`)**: `render_hooks()` passes `expected_executable_dsts = frozenset(cmd.render_path for cmd in hooks.internal_commands)` into both `build_phase2_hooks_dag()` (`ExpansionContext.expected_executable_dst_paths`) and `DigestionContext.expected_executable_dst_paths`:
     * During `StaticFileNode.digest()` and `EngineOutputFileNode.digest()`, `_apply_executable_mode_if_configured()` sets `0o755` on configured destination hooks **immediately after writing/copying and before `compute_merkle_node_hash()`**, while unconfigured helper files in `drift_hooks/` preserve their original modes.
     * During cache lookup (`create_node_for_file` for `RenderCache` and `check_and_apply_cache` for `RenderLockfile`), `check_missing_executable_mode()` checks whether a configured hook on disk lacks executable bits (`not (st_mode & 0o111)`). If missing (for example, when an existing `0o644` helper in `drift_hooks/` is newly added to `[hooks]`), caches force a miss so the node re-digests, plans `UPDATE_COPY` / `RENDER_ITEM` accurately in `--dry-run`, applies `0o755` in live mode, and persists the `0o755` Merkle hash.
* **Pruning & Lockfile**: Obsolete hook scripts in `render/<pkg>/.drift/hooks/` are pruned (`DELETE_ITEM`), and `hook_hashes` in `.drift/render_lock.json` is updated.
* **Execution Gates & Dynamic Refresh**:
  1. **Pre-flight Requirements**: Evaluates declarative `[requirements]` and runs the `probe` hook. If unmet, `render_package()` halts early with `status="SKIPPED"`.
  2. **`prepare_source` Hook & Phase 1/2 Re-Compilation**: Executes `prepare_source`. Whenever `prepare_source` runs (`status == "SUCCESS"`), `render_package()` invalidates `render_cache` under `render/<pkg>/`, re-runs Phase 1 (`compile_package_config_from_source_dir`) and Phase 2 (`render_hooks`), and folds their action streams via `merge_render_actions()` so newly generated configs or hooks take effect before Phase 3.

### 5.4 Phase 3: Control-Plane `.drift_ignore` & Dotfile Payload (`PackagePayloadNode`)
* **Control-Plane `.drift_ignore` Synchronization**: [`handle_driftignore_file()`](../../src/drift/render/render_package.py) synchronizes root `.drift_ignore` into `render/<pkg>/.drift/.drift_ignore`, comparing both content and POSIX permissions (`contents_differ` / `permissions_differ`) to emit `CREATE_COPY`, `UPDATE_COPY`, `DELETE_ITEM` (when removed from `src/`), or `SKIP_IDENTICAL`.
* **Candidate Discovery**: Discovers files and empty directories in `src/<pkg>/` (or `source_directory` subfolder) with `ignore_junk_files=True`, filtering out control-plane items (`.drift/`, `drift_hooks/`, package config files/templates, `.drift_ignore`, and raw hidden files not using the `dot-` prefix).
* **AST Expansion & Digestion**: Templates are compiled (`RENDER_ITEM`), static files are copied (`CREATE_COPY` / `UPDATE_COPY`), and `.drift_keep` placeholders are touched in empty folders (`ENSURE_DIR`).
* **Scoped Pruning**: Obsolete payload files are deleted (`DELETE_ITEM`) while **strictly shielding** the entire `.drift/` control plane (`is_drift_internal_path`).
* **Lockfile & Post-Render Hook**: Updates `payload_hashes` in `.drift/render_lock.json`, then triggers `post_render`.

---

## 6. Digestion Subsystem & Topological Evaluation

Graph digestion is implemented in [`src/drift/render/render_digester.py`](../../src/drift/render/render_digester.py).

### 6.1 Topological Sorting
The DAG is evaluated using depth-first post-order traversal with 3-state cycle detection:
```python
def topological_sort_nodes(root_node: Node) -> List[Node]:
    visited: Dict[int, int] = {}  # id(node) -> 1 (visiting), 2 (visited)
    result: List[Node] = []

    def dfs(n: Node) -> None:
        nid = id(n)
        if visited.get(nid, 0) == 1:
            raise CyclicDependencyError(f"Cyclic dependency detected in render graph involving node: '{n.value}'")
        if visited.get(nid, 0) == 2:
            return
        visited[nid] = 1
        for dep in n.depends_on:
            dfs(dep)
        visited[nid] = 2
        result.append(n)

    dfs(root_node)
    return result
```
This guarantees that all input nodes, templates, environment JSON nodes, and engine definitions are evaluated before the output nodes that consume them.

### 6.2 Digestion Flow & Cache Verification
During `node.digest(context)`:
1. **Cache & Executable Mode Verification (`check_and_apply_cache`)**:
   * Returns `False` immediately if `context.force` is `True` or if `check_missing_executable_mode(target_path, context.expected_executable_dst_paths)` detects a configured hook script missing POSIX executable bits (`0o111`).
   * Otherwise checks `context.lockfile.check_lockfile_matches(...)` to verify the destination exists on disk and its candidate Merkle hash matches the recorded bucket hash.
   * On hit: skips disk writes, attaches `subtree_hashes` (`collect_node_subtree_hashes(node)`), appends `target_path` to `skipped_paths`, emits `SKIP_IDENTICAL`, records the hash in `active_hashes`, and updates `RenderCache`.
2. **Execution on Miss**:
   * Executes the physical operation when `context.dry_run` is `False` (compiling template, copying static file, or creating directory + `.drift_keep`), and applies `0o755` via `_apply_executable_mode_if_configured` if `dst_path` is in `context.expected_executable_dst_paths`.
   * Emits the corresponding `FileAction` (`CREATE_COPY`, `UPDATE_COPY`, `RENDER_ITEM`, `WRITE_CONFIG`, `ENSURE_DIR`).
   * Computes the post-permission disk `own_hash` and `merkle_hash` (attaching `subtree_hashes` for `EngineOutputFileNode`), appends `dst_path` to `rendered_paths`, and registers the hash in `active_hashes` and `RenderCache`.

---

## 7. Multi-Tier Caching & 3-Bucket Merkle Lockfile

Drift uses a two-tier caching hierarchy to deliver fast incremental compilation:

### 7.1 Tier 1: In-Memory Session Cache (`RenderCache`) & `subtree_hashes`
Defined in [`src/drift/render/render_cache.py`](../../src/drift/render/render_cache.py) and attached per-workspace to `WorkspaceConfig.render_cache`.
* **Scope**: Persists across phases and package renders during a single Drift command invocation.
* **Microsecond Stat Invalidation**: Stores nanosecond source file fingerprints (`source_mtime_ns`, `source_size`). If a source file is modified (or `chmod`ded) between phases, `check_entry_valid()` invalidates the entry immediately.
* **Subtree Hash Preservation (`NodeHashes.subtree_hashes`)**: When an `EngineOutputFileNode` compiles a chained engine input file (into `.drift/render/workspace/` or `.drift/render/package/`), `collect_node_subtree_hashes()` stores the child `input_node`'s active Merkle hashes inside the parent output's `NodeHashes.subtree_hashes`. When a later warm pass resolves the parent output directly to a `CachedNode` (skipping re-expansion of `input_node`), `CachedNode.digest()` replays `subtree_hashes` into `context.active_hashes` so the lockfile bucket retains every active dependency hash without churn.

### 7.2 Tier 2: Persistent 3-Bucket Lockfile (`render_lock.json`) & `WRITE_CACHE` Tracking
Defined in [`src/drift/render/render_lock.py`](../../src/drift/render/render_lock.py) and persisted to `render/<pkg>/.drift/render_lock.json`.

```json
{
  "syntax_version": 1,
  "config_hashes": [
    "1a2b3c...",
    "4d5e6f..."
  ],
  "hook_hashes": [
    "7g8h9i..."
  ],
  "payload_hashes": [
    "a0b1c2...",
    "d3e4f5..."
  ]
}
```

If `render_lock.json` is missing `"syntax_version"` or carries a mismatched value, `RenderLockfile.load_from_dir` cleanly returns an empty lockfile so the next render refreshes the cache automatically.

#### 3-Bucket Isolation Invariant
* **`RenderBucket.CONFIG` (`config_hashes`)**: Cryptographic proofs for Phase 1 configuration dependencies.
* **`RenderBucket.HOOKS` (`hook_hashes`)**: Cryptographic proofs for Phase 2 lifecycle & custom hook scripts.
* **`RenderBucket.PAYLOAD` (`payload_hashes`)**: Cryptographic proofs for Phase 3 dotfile templates and static assets.

Each phase updates only its designated bucket on `context.lockfile` (copied onto `context.result.updated_lockfile`) and calls `context.save_lockfile()`, which writes `render/<pkg>/.drift/render_lock.json` sorted deterministically when `context.dry_run` is `False`:
```python
context.lockfile.update_bucket_hashes(RenderBucket.PAYLOAD, context.active_hashes)
context.save_lockfile()
```
This guarantees self-pruning of stale hashes without cross-phase clobbering.

#### End-to-End Lockfile `FileAction` Emission (`WRITE_CACHE` vs `SKIP_IDENTICAL`)
Because `render_package()` tracks every mutation written into `render/<pkg>/` (including render-only `.drift/render_lock.json`, which `stage_repo` excludes when mirroring deployment control-plane artifacts into `install/<pkg>/`), it explicitly models the net lockfile transition across all 3 phases as a `FileAction`:
1. **Baseline Snapshot**: Before Phase 1 runs, `_read_optional_lockfile_text(lock_path)` reads the existing `render/<pkg>/.drift/render_lock.json` text (or `None` on initial render).
2. **Composite Lockfile Assembly**: After Phases 1–3 finish, `render_package()` constructs `final_lockfile` from the final `config_hashes`, `hook_hashes`, and `payload_hashes` reported by each phase's `DigestionResult.updated_lockfile`.
3. **Dry-Run Unmaterialized Output Guard**: In `dry_run=True` mode, newly planned outputs in `phase1_final_res.rendered_paths`, `phase2_final_res.rendered_paths`, or `phase3_res.rendered_paths` are not written to disk (so their post-render disk hashes evaluate to `None` during simulation). `has_unmaterialized_dry_run_nodes` detects any non-existent rendered destination path so dry-run never falsely reports the lockfile as unchanged on a cold package.
4. **Action Classification**: Emits `SKIP_IDENTICAL` when `initial_lock_text is not None`, `not has_unmaterialized_dry_run_nodes`, and `final_lockfile.to_json_text() == initial_lock_text`; otherwise emits `WRITE_CACHE` (`💾 [WRITE_CACHE]`) targeting `render/<pkg>/.drift/render_lock.json`.

---

## 8. Declarative FileActions, Unified Phase Folding & Dry-Run Planning

The Render DAG is completely decoupled from direct host output through [`FileAction`](../../src/drift/core/file_action.py).

### 8.1 Action Types & Visual Representation

| Action Type | Prefix | Description |
|---|---|---|
| `CREATE_COPY` | `➕ [CREATE_COPY]` | Initial static copy (payload, hooks, config inputs, `.drift_ignore`) |
| `UPDATE_COPY` | `✏️ [UPDATE_COPY]` | Overwrite existing static copy (content or mode change) |
| `RENDER_ITEM` | `🎨 [RENDER]` | Compile template via render engine |
| `WRITE_CONFIG` | `⚙️ [WRITE_CONFIG]` | Write stitched `.drift/drift_package.toml` |
| `WRITE_CACHE` | `💾 [WRITE_CACHE]` | Write or update `.drift/render_lock.json` |
| `ENSURE_DIR` | `📁 [ENSURE_DIR]` | Ensure empty directory (with `.drift_keep`) |
| `DELETE_ITEM` | `🗑️ [DELETE_ITEM]` | Prune obsolete payload or `.drift/` control-plane item |
| `SKIP_IDENTICAL` | `⏭️ [SKIP_IDENTICAL]` | Skip identical artifact or lockfile (cache hit) |

### 8.2 Unified 3-Phase Action Folding (`merge_render_actions`)
`render_package()` folds `(phase1_actions, phase2_actions, driftignore_actions, phase3_res.actions, (lock_action,))` through `merge_render_actions()` by `dst_path` while preserving deterministic execution order:
* **Mutating + `SKIP_IDENTICAL` $\to$ Mutating**: If a pre-`prepare_source` pass creates/updates an item and the post-`prepare_source` refresh sees `SKIP_IDENTICAL`, the mutating action is preserved.
* **`CREATE_COPY` + `UPDATE_COPY` $\to$ `CREATE_COPY`**: If a brand-new file is created and updated again within the same render run (e.g. modified by `prepare_source`), its net transition remains `CREATE_COPY`.
* **Status Derivation**: `PackageRenderResult.status` resolves to `"UP_TO_DATE"` when `actions` is non-empty and contains zero mutating actions (`is_mutating_action`), or `"SUCCESS"` when any file or control-plane artifact changed. This gives `drift render -n` and `drift plan` complete visibility across payload files, deployment control-plane metadata (`.drift/drift_package.toml`, `.drift/hooks/*`, `.drift/.drift_ignore`), and render-only artifacts (`.drift/render_lock.json`, `.drift/render/`), while `drift stage -n` mirrors only the payload and deployment control-plane subset into `install/<pkg>/`.

### 8.3 Dry-Run Simulation (`--dry-run`)
When `drift render --dry-run` (or `drift plan`) is invoked:
1. Phase 1 (`compile_package_config_from_source_dir(..., dry_run=True)`) compiles config templates inside an ephemeral directory pre-seeded from `render/<pkg>/.drift/` and rebases actions back to `render/<pkg>/`.
2. `context.dry_run = True` is propagated through Phase 2 and Phase 3 `DigestionContext`s (and `handle_driftignore_file`).
3. DAG construction, `expected_executable_src_paths` / `expected_executable_dst_paths` permission-miss detection, path translation, collision detection, and topological sorting execute normally without touching `src/` or `render/`.
4. Node digestion, `.drift_ignore` inspection, and `final_lockfile` comparison record exact planned `FileAction`s (including `WRITE_CONFIG`, hook `CREATE_COPY`/`UPDATE_COPY`/`RENDER_ITEM`, and `WRITE_CACHE`).

### 8.4 Functional Metrics Derivation
`PackageRenderResult` derives payload-only summary lists (`rendered_files` and `copied_static_files`) by filtering out `.drift/` control-plane paths (`not is_drift_internal_path(a.dst_path, render_pkg_dir)`) before projecting `RENDER_ITEM` and `(CREATE_COPY, UPDATE_COPY)` actions via `to_relative_posix`.

---

## 9. Architecture & Call Chain Summary

* **CLI Entry (`drift render` / `drift deploy`)** $\to$ `render_repo.py: run_primitive_2_render_packages()`
  * Iterates active packages with shared `RenderCache` $\to$ `render_package.py: render_package()`
    1. **Lockfile Baseline & Phase 1 (`compile_package_config_from_source_dir`)**:
       * Captures `initial_lock_text` from `render/<pkg>/.drift/render_lock.json`
       * Builds `PackageConfigNode` & expands `UnknownPathNode`s (using a pre-seeded ephemeral `.drift/` directory and rebasing actions when `dry_run=True`)
       * `digest_render_dag()` $\to$ merges TOMLs, runs `drift_package.py`, stitches envs, writes `.drift/drift_package.toml` (`WRITE_CONFIG` / `SKIP_IDENTICAL`), updates `config_hashes`
    2. **Phase 2 (`render_hooks` & `evaluate_requirements`)**:
       * `build_phase2_hooks_dag(..., expected_executable_src_paths=..., expected_executable_dst_paths=...)` & `digest_render_dag()` compile `drift_hooks/` into `.drift/hooks/` (applying `0o755` inside `IndependentFileNode.digest` when `settings.ensure_hooks_executable_in_src=True` and inside `StaticFileNode`/`EngineOutputFileNode.digest` via `expected_executable_dst_paths` right before Merkle hashing, pruning obsolete hooks, updating `hook_hashes`)
       * `evaluate_requirements()` checks declarative host facts & runs `probe` hook (returns `SKIPPED` if unmet)
    3. **Pre-Flight `prepare_source`, Phase 3 (`_execute_phase3_payload`) & Unified Action Merge**:
       * Runs `_trigger_prepare_source_with_notice()` (and invalidates `render_cache` + re-runs Phase 1 and Phase 2 when `prepare_source` succeeds)
       * Synchronizes `.drift_ignore` into `.drift/.drift_ignore` (`handle_driftignore_file`) and builds/digests `PackagePayloadNode` (shielding `.drift/`), updating `payload_hashes`
       * Runs `trigger_post_render()`, compares `final_lockfile` against `initial_lock_text` to emit `WRITE_CACHE` or `SKIP_IDENTICAL`, and folds all phase actions via `merge_render_actions()` into `PackageRenderResult`

---

## 10. Source Code Index Matrix

| Subsystem | Module Path | Primary Types & Functions |
| :--- | :--- | :--- |
| **AST Nodes** | [`render_dag.py`](../../src/drift/render/render_dag.py) | `Node`, `PathNode`, `EngineOutputFileNode`, `Package*Node`, `ensure_executable_mode` |
| **AST Expansion** | [`render_expansion.py`](../../src/drift/render/render_expansion.py) | `ExpansionContext`, `build_package_dag`, `expand_node_dependencies`, `translate_path` |
| **Digestion & Pruning** | [`render_digester.py`](../../src/drift/render/render_digester.py) | `DigestionContext`, `DigestionResult` (`.rebase()`), `check_and_apply_cache`, `digest_render_dag`, `prune_obsolete_*` |
| **Merkle Hashes** | [`render_hasher.py`](../../src/drift/render/render_hasher.py) | `compute_node_own_hash`, `compute_merkle_node_hash`, `hash_file_disk` |
| **Persistent Lockfile** | [`render_lock.py`](../../src/drift/render/render_lock.py) | `RenderLockfile`, `RenderBucket` |
| **Process Cache** | [`render_cache.py`](../../src/drift/render/render_cache.py) | `RenderCache`, `NodeHashes`, `CachedFileEntry` |
| **Pipeline Orchestrator** | [`render_package.py`](../../src/drift/render/render_package.py) | `render_package`, `build_phase3_payload_dag`, `handle_driftignore_file`, `merge_render_actions` |
| **Phase 2 Hooks** | [`render_hooks.py`](../../src/drift/render/render_hooks.py) | `render_hooks`, `build_phase2_hooks_dag` |
| **Phase 1 Config** | [`package_loader.py`](../../src/drift/config/package_loader.py) | `compile_package_config_from_source_dir`, `load_package_config_from_source_dir` |
| **Action Primitives** | [`file_action.py`](../../src/drift/core/file_action.py) | `FileAction`, `FileActionType`, `format_action_line`, `format_action_summary` |
