# ⚙️ Configuration, Render Engines, Hooks & Dependencies Specification

This document specifies Drift's global workspace and package configuration schemas, `.local.toml` / `.envst.toml` layering, custom render engine pipelines, dynamic Python preprocessor hooks, subprocess lifecycle hooks, inter-package topological dependencies, `.drift_ignore` PCRE regex rules, and 3-state cross-platform path validation.

* **Core Architectural Overview**: [`docs/architecture.md`](../architecture.md)
* **Environment Variable Precedence & DAG Resolution**: [`docs/internals/env_modeling.md`](env_modeling.md)
* **Render DAG & Merkle Compilation**: [`docs/internals/render_dag.md`](render_dag.md)
* **Related Subpackage Maps**: [`src/drift/config/AGENT_MODULE.md`](../../src/drift/config/AGENT_MODULE.md), [`src/drift/hooks/AGENT_MODULE.md`](../../src/drift/hooks/AGENT_MODULE.md)

---

## 1. Global Workspace Configuration (`config/drift_workspace.toml`)

Rather than scanning the filesystem blindly, the Drift engine relies on a centralized workspace configuration file at `config/drift_workspace.toml` (which can itself be a template named `drift_workspace.envst.toml` and overlaid by `drift_workspace.local.toml` / `drift_workspace.local.envst.toml`). All persistent configuration files (`drift_workspace.toml`, `drift_package.toml`, `install/state.toml`, and `render_lock.json`) share a top-level `syntax_version = 1` schema guard (validated via [`parse_syntax_version`](../../src/drift/utils/config_utils.py) before key allowlists; omitted TOML `syntax_version` defaults to `1`).

It orchestrates four core responsibilities:
1. **Workspace Paths & Rendering Engines**: Defines directories (`source_directory`, `render_directory`, `install_directory`, `backup_directory`, `default_target_directory`, `default_install_method`) and template engines with their file suffixes and rendering commands.
2. **Global Execution Settings (`[settings]`)**: Configures workspace-level operational policies (`rollback = "auto" | "always" | "never"`, `ensure_hooks_executable_in_src`, `enable_symlink_on_windows`, `hook_inject_non_interactive_envs`, `hook_output_encoding = "system"`, `hook_timeout` (optional, unset = unlimited), `git_user_name`, `git_user_email`).
3. **Secrets Provider (`[secrets]`)**: Configures external secret decryption (`decrypt_command` with `%i`/`%s` tokens, `secrets_file`, `key_file`) or falls back to `config/secrets.env`.
4. **Enabled Packages Registry (`[packages.enable]`)**: Declares which package subfolders under `src/` are globally active (strict booleans `true` / `false`, plus optional `DEFAULT = true | false`).

```toml
# =====================================================================
# drift_workspace.toml Configuration
# =====================================================================
syntax_version = 1

[workspace]
source_directory = "src"
render_directory = "render"
install_directory = "install"
backup_directory = "backup"
default_target_directory = "~"
default_install_method = "symlink"
# hook_file = "drift_workspace.py"

[settings]
ensure_hooks_executable_in_src = true
enable_symlink_on_windows = false
hook_inject_non_interactive_envs = true
hook_output_encoding = "system"
# hook_timeout = false        # default unlimited; set positive seconds (e.g. 120) to enforce a workspace default
rollback = "auto"

[secrets]
# secrets_file = "secrets.env"
# key_file = "~/.age/key.txt"
# decrypt_command = ["age", "-d", "-i", "%i", "%s"]

[render.envsubst]
suffix = "envst"
render_command = "internal"

[render.mustache]
input_file = "mustache.envst.json"
suffix = "mustache"
render_command = "mustache %i %s"

[packages.enable]
DEFAULT = false
shell = true
nvim = true
qbittorrent = true
proxychains = false
```

### 1.1 Meta-Config Templating (`drift_workspace.envst.toml` & `drift_workspace.local.envst.toml`)
Workspace config files (`drift_workspace.toml` and `drift_workspace.local.toml`) can themselves be templates named `drift_workspace.envst.toml` or `drift_workspace.local.envst.toml`. Drift compiles them on-the-fly using `python_envsubst` populated with active system-level environment variables (`load_workspace_config_file_with_render` in [`src/drift/config/workspace_loader.py`](../../src/drift/config/workspace_loader.py)).

### 1.2 Native TOML Variable Stitching & Unidirectional 2-Stage Evaluation
Drift provides native, zero-dependency topological variable stitching across all TOML configuration files (`drift_workspace.toml`, `drift_workspace.local.toml`, `drift_package.toml`, `drift_package.local.toml`):
1. **Stage 1 (Environment Tables Resolution)**: Environment tables (`[env.default]`, `[env.override]`, `[env.fallback]`, `[env.secrets]`) evaluate first in topological order via Kahn's algorithm ([`topological_sort_env`](../../src/drift/utils/env_utils.py)). Cyclic or self-referencing variables raise [`ConfigError`](../../src/drift/core/exceptions.py).
2. **Stage 2 (Non-Env Section Interpolation)**: All other string configuration fields (`[workspace]`, `[secrets]`, `[package]`, `[package.requirements]`, `[hooks]`, `[render.*]`) are recursively interpolated using the resolved environment (`resolved_env.impact.full_env()`). Prepending a backslash (`\$VAR` or `\${VAR}`) preserves literal strings.

### 1.3 Dynamic Workspace Python Hook (`config/drift_workspace.py`)
Executed dynamically during workspace loading ([`apply_workspace_hook`](../../src/drift/hooks/workspace_config_hook.py)) before package scanning and rendering begin:
```python
from typing import Dict, Any
from drift import WorkspaceHookContext

def configure_workspace(context: WorkspaceHookContext) -> Dict[str, Any]:
    if context.os == "linux" and context.distro == "arch":
        context.config.setdefault("packages", {}).setdefault("enable", {})["hyprland"] = True
    return context.config
```
* **`WorkspaceHookContext` Properties**: `context.config`, `context.drift_root`, `context.env` (in-memory environment snapshot with **zero footprint on `os.environ`**), `context.facts` (`drift_os`, `drift_arch`, `drift_distro`, `drift_hostname`, `drift_user`, `drift_ip_addresses`), `context.discovered_packages`, and convenience accessors (`context.os`, `context.arch`, `context.distro`, `context.hostname`, `context.user`). If `configure_workspace` mutates `context.config["secrets"]`, `load_workspace_config` automatically re-fetches workspace secrets.

---

## 2. Custom Render Engines & Template Input Dependencies

Defined in [`src/drift/config/render_engine_config.py`](../../src/drift/config/render_engine_config.py).

### 2.1 Render Engine Schema (`[render.<engine_name>]`)
1. **`input_file`**: Optional file path providing variables/values to the engine. Relative paths resolve against `config/` (workspace engines) or `src/<pkg>/` (package engines); paths escaping `base_dir` are rejected.
2. **`suffix`**: File extension token matched by the engine (e.g. `envst`, `mustache`). **Cannot contain dots (`.`)** and cannot use reserved Drift keywords (`drift_package`, `drift_hook`, `drift_ignore`, `drift_workspace`, `drift_hooks`, `drift`).
3. **`render_command`**: Shell command pattern supporting `%i` (resolved absolute path of compiled `input_file`) and `%s` (absolute path of source template). If `%i` is referenced (`requires_input_file = True`), `input_file` is mandatory.
4. **`use_env`**: Optional boolean (default: `true`; `None` on `RenderEngineOverride` to inherit workspace settings). When set to `false` on an external engine (such as input-file-only Mustache or Jinja2 compilers), Drift neither injects package/workspace `[env.*]` / `drift_*` facts into the subprocess nor tracks them in the template's Merkle hash. Setting `use_env = false` on the built-in `render_command = "internal"` engine raises `ConfigError`.

### 2.2 Template Naming Convention (IDE & LSP Friendly)
* **Format**: `[filename].[engine_suffix].[target_extension]` (e.g. `dot-bashrc.envst.sh`, `settings.mustache.json`).
* Because the terminal extension is the target format (`.sh`, `.json`, `.nix`), editors and LSPs apply syntax highlighting and linting natively without custom filetype mappings.

### 2.3 Transitive Input Dependencies & Single-Dependency Constraint
* An engine's `input_file` can itself be a template matching another registered engine (e.g. `mustache` uses `input_file = "mustache.envst.json"`, which is compiled first by `envsubst` into `render/<pkg>/.drift/render/workspace/mustache.json`).
* **Single-Dependency Constraint**: Each input file matches at most one engine suffix at the outermost level (`file.<engine1>.<engine2>.ext` evaluates `<engine2>` first and yields `file.<engine1>.ext`).
* **Cyclic Detection**: During AST expansion ([`expand_node_dependencies`](../../src/drift/render/render_expansion.py)), circular engine chains (`A -> B -> A`) raise [`CyclicDependencyError`](../../src/drift/core/exceptions.py).
* **Render Collision Detection**: Across all three DAG phases — Phase 1 (`drift_package.toml` + `drift_package.<suffix>.toml` or multi-engine config templates), Phase 2 (`drift_hooks/`), and Phase 3 (payload dotfiles) — if two source files compile or copy to the same destination path, compilation halts with [`RenderCollisionError`](../../src/drift/core/exceptions.py).

### 2.4 Package-Level Render Engines & Scope Invariants
* **Overlay & Field-Level Inheritance**: Package-level `[render.<name>]` entries are parsed into `Tuple[RenderEngineOverride, ...]` (`pkg_config.render_engine_overrides`), and `workspace_config.render_engine_configs.overlay(pkg_config.render_engine_overrides)` merges them over workspace engines, inheriting unspecified fields (`input_file`, `suffix`, `render_command`, `use_env`) while validating completeness and collecting all invalid/duplicate entries across `RenderEngineRegistry`.
* **Global Engines Only for Package Config**: Only workspace-level engines in `config/drift_workspace.toml` can compile `src/<pkg>/drift_package.<suffix>.toml` during Phase 1 bootstrap. Package-level `[render.<name>]` engines operate strictly in Phase 2 (hooks) and Phase 3 (payload dotfiles).

---

## 3. Package Configuration (`src/<pkg>/drift_package.toml`)

Every package requires `drift_package.toml` (or templated `drift_package.<suffix>.toml`) at the root of `src/<pkg>/`, optionally overlaid by git-ignored `drift_package.local.toml` (or templated `drift_package.local.<suffix>.toml`). If `[package] name` is explicitly provided, it must match `<pkg>`.

### 3.1 Unified Control-Plane Target (`render/<pkg>/.drift/drift_package.toml`)
During Phase 1 of rendering ([`load_package_config_from_source_dir`](../../src/drift/config/package_loader.py)), base and local override configs are compiled (passing `env_impact.full_env()` explicitly inside `EngineOutputFileNode.digest()` without mutating `os.environ`), merged, passed through `drift_package.py` (if present), interpolated across all 6 environment tiers, and written to `render/<pkg>/.drift/drift_package.toml` (and staged 1:1 to `install/<pkg>/.drift/drift_package.toml`). Downstream primitives (`stage`, `apply`, `uninstall`, `health`) read this static rendered TOML strictly from `.drift/drift_package.toml` via `PackageConfig.from_render_dir` / `PackageConfig.from_install_dir`.

### 3.2 Dynamic Package Python Hook (`src/<pkg>/drift_package.py`)
Executed in-memory by [`apply_package_hook`](../../src/drift/hooks/package_config_hook.py) with **zero footprint on `os.environ`**:
```python
from __future__ import annotations
from typing import TYPE_CHECKING, Any, Dict

if TYPE_CHECKING:
    from drift.hooks import PackageHookContext

def configure_package(context: PackageHookContext) -> Dict[str, Any]:
    if context.os == "darwin":
        context.config.setdefault("package", {})["target_directory"] = "~/Library/Application Support/MyApp"
    return context.config
```
* **`PackageHookContext` Properties**: `context.config`, `context.package_name`, `context.package_dir`, `context.drift_root`, `context.workspace_config`, `context.env`, `context.facts`, `context.package_facts` (`drift_package_name`, `drift_package_source_dir`, `drift_package_src_dir`, `drift_package_render_dir`, `drift_package_install_dir`, `drift_package_target_dir`, `drift_package_install_method`), plus `.os`, `.arch`, `.distro`, `.hostname`, `.user`.

### 3.3 Full `drift_package.toml` Reference Schema
```toml
syntax_version = 1

[package]
# hook_file = "drift_package.py"
enable_render = true
enable_install = true
install_method = "symlink"          # "symlink" or "copy"
target_directory = "~/.config/example"
# target_directory_windows = "%LOCALAPPDATA%/example"
# dependencies = ["base", { name = "git" }, { name = "nodejs", optional = true }]
# source_directory = "dotfiles"
sudo = false
auto_rollback = false
fully_controlled_dirs = ["sub_dir1", "sub_dir2"]

[package.requirements]
os = ["linux", "darwin"]
# arch = ["x86_64", "arm64"]
# distro = ["arch", "fedora"]
binary = ["curl", "git"]
# env = ["WAYLAND_DISPLAY"]
# ip = ["192.168.1.*", "10.0.0.0/8", "fe80::/10"]

[hooks]
timeout = 120                       # optional positive finite number/str, or false/-1/"none"/"disable" (defaults to [settings] hook_timeout, or unlimited)
failure_is_fatal = true             # strict bool or boolean string (default for installation hooks)
preflight_check = true              # strict bool or boolean string (internal drift_hooks/ scripts are always checked)
probe = "drift_hooks/probe.bash --check"
prepare_source = "drift_hooks/prepare-source.bash"
post_render = "drift_hooks/post-render.bash"
pre_install = ["drift_hooks/pre-install.bash", "systemctl --user daemon-reload"]
pre_update = "drift_hooks/pre-update.bash"
post_update = "drift_hooks/post-update.bash"
pre_uninstall = "drift_hooks/pre-uninstall.bash"
post_uninstall = "drift_hooks/post-uninstall.bash"
health = "drift_hooks/health.bash"

[hooks.post_install]
command = "drift_hooks/post-install.bash"
timeout = 30
preflight_check = true
failure_is_fatal = false

[hooks.custom]
reload = ["drift_hooks/reload.sh --fast", "killall -HUP waybar"]

[hooks.custom.build]
tier = "source"                     # "source" | "render" | "install" (custom hooks only; default "install")
timeout = 60
command = "drift_hooks/build.sh"
```

### 3.4 Three Cascading Enablement Switches
1. **`drift_workspace.toml -> [packages.enable]`**: Controls global workspace discovery. Toggling a previously installed package to `false` leaves it installed until you explicitly run `drift deploy --gc` (or `drift gc`) to uninstall it as an orphan.
2. **`drift_package.toml -> enable_render`**: Controls whether template engines run during Primitive 2 (`false` copies files 1:1 as static assets).
3. **`drift_package.toml -> enable_install`**: Controls whether compiled files in `render/` are staged to `install/` and deployed to the host (`false` isolates the package strictly inside the `render/` sandbox, even under `--force`).

### 3.5 Tier-Aware Lifecycle & Custom Hooks (`PackageContext`, `HookCommand`, `HookSpec`, `PackageHooks`)
> For the full parsing, cross-OS overlay algebra, pre-flight payload timeline, source-tier template compilation, interpreter dispatch, and execution engine specification, see [`lifecycle_hooks.md`](lifecycle_hooks.md).

* **4-Step `PackageConfig.from_dict` Ingestion Order**:
  1. Parses `PackageSectionConfig` (resolving default `target_directory` from `workspace_config.default_target_path` when omitted).
  2. Parses `render_engine_overrides` (`RenderEngineOverride`) and computes `effective_engines`.
  3. Parses `requirements` and `env_resolve` (extracting `override_env_keys = frozenset(env_resolve.effective.override.keys())`).
  4. Builds `PackageContext.create(...)` (target directory, effective render engines, `env_resolve`, `source_payload_subdir`, `enable_render`) and parses `PackageHooks.from_dict(hooks_data, ctx=ctx, tier=tier, default_timeout=workspace_config.settings.hook_timeout)`.
* **Command Classification (`HookCommandKind` & `HookCommand.from_tokens`)**:
  * Each hook accepts either a single command string or a `List[str]` of sequential commands parsed with `shlex.split(raw_cmd, posix=True)` under `[hooks]` / `[hooks.custom]` and `posix=False` under `[hooks.windows]` / `[hooks.windows.custom]`.
  * **`INTERNAL_SCRIPT`**: Relative path under `drift_hooks/<sub_rel>` (or an absolute path inside `src/<pkg>/drift_hooks/`). Stores `internal_script_relpath: Path` and resolves `source_path`, `render_path`, `install_path`, and `script_path` dynamically via `PackageContext`.
  * **`EXTERNAL_SCRIPT`**: Absolute path outside `src/<pkg>/drift_hooks/` (or `~/...` expanded at ingestion). Relative paths outside `drift_hooks/` containing path separators raise `ConfigError`.
  * **`SYSTEM_BINARY`**: Bare command name without path separators (`script_path = None`, `binary_name = token`), resolved via `shutil.which` against the active package `PATH`.
* **Custom Hooks (`[hooks.custom]`)**: Pure custom-hook namespace (supporting shorthand values or `[hooks.custom.<name>]` sub-tables with `command`, `tier` via `PackageTier.from_str` defaulting to `PackageTier.INSTALL`, `timeout`, and `preflight_check`, plus `[hooks.windows.custom]` / `[hooks.windows.custom.<name>]` partial overrides; `[hooks.custom.windows]` and reserved policy/command/tier keys directly under `[hooks.custom]` are rejected). Triggered via `drift hook <pkg> <custom_hook_name> [--from source|render|install]`: `drift hook` enforces `assert_workspace_healthy` (and exits `7` on `SKIPPED`), loads staged configuration strictly from `PackageTier.INSTALL` when `--from` is omitted (with zero cross-tier fallback), and dispatches to `HookSpec.default_tier`; passing `--from <tier>` (`--from-tier`) inspects and executes strictly in `<tier>`. By contrast, `drift health` intentionally bypasses `assert_workspace_healthy`, reports legacy root `drift_package.toml` in `render/`/`install/` as `ERROR`, and exits `6` (`HEALTH_CHECK_FAILED`) on `UNHEALTHY`, `TIMEOUT`, `MISSING_HOOK`, or `ERROR`.
* **Unified Co-Located Schema, Partial Windows Overrides & Pre-Flight Policies**:
  * **Top-level `[hooks]` & `[hooks.windows]` defaults**: `timeout` accepts a positive finite `int | float | str` (or `false`, `-1`, `-1.0`, `'false'`, `'-1'`, `'-1.0'`, `'none'`, `'disable'` to disable the timeout); when omitted, hooks fall back to workspace `[settings] hook_timeout` (default `None` = unlimited). `preflight_check` and `failure_is_fatal` accept strict `bool | str` booleans.
  * **Per-hook sub-tables (`[hooks.<name>]`, `[hooks.custom.<name>]`)**: Accept `command` (`str | list[str]`; `"disable"`, `"disabled"`, `""`, or `[]` disables the hook), `timeout`, `preflight_check`, `failure_is_fatal` (allowed **only** on `INSTALLATION_HOOK_NAMES`: `pre_install`, `post_install`, `pre_update`, `post_update`), and `tier` (allowed **only** on custom hooks; lifecycle hooks have fixed `LIFECYCLE_HOOK_DEFAULT_TIERS`).
  * **Cross-OS validation & field-level Windows merging**: `[hooks.windows]` (and `[package] target_directory_windows`) is validated on every OS using `posix=False` tokenization / `PureWindowsPath` checks (with `suggest_closest_key` hints for typos). On Windows (`sys.platform == "win32"`), `[hooks.windows.<name>]` and `[hooks.windows.custom.<name>]` merge field-by-field over their base hook entries (`command` is optional when overriding an existing base hook, required otherwise; `"disable"` / `"disabled"` / `""` / `[]` disables the hook).
  * `preflight_check`: `INTERNAL_SCRIPT` commands are always verified on disk; `EXTERNAL_SCRIPT` (allowing payload-delivered target files only when `will_install_payload and metadata.package.enable_install` on `post_install`, `post_update`, `pre_uninstall`, `health`, and `INSTALL`-tier custom hooks, while always rejecting `post_uninstall` scripts inside the package's own payload since payload removal precedes `post_uninstall`) and `SYSTEM_BINARY` commands are verified when `preflight_check` is enabled. Dry-run pre-flight checks aggregate **all** failing command steps into `HookResult.steps` and `HookExecutionError`.
* **Control-Plane Isolation & Working Directory Defaults (`cmd.default_cwd(tier)`)**:
  * Internal hook scripts compile into `render/<pkg>/.drift/hooks/` and stage into `install/<pkg>/.drift/hooks/`, executing with `cwd` set to the compiled script directory (`script_path.parent`). Shebang-less script extensions resolve across POSIX (`.sh`, `.bash`, `.zsh`, `.fish`, `.nu`, `.py`) and Windows (`.ps1`, `.bat`, `.cmd`, `.py`, `.nu`, `.sh`, `.bash`, `.zsh`, `.fish`, `.exe`).
  * External scripts and system binaries execute with `cwd` set to the package's tier directory (`src/<pkg>`, `render/<pkg>`, or `install/<pkg>`).
* **Execution Environment & Runtime Facts**: All hooks run in user space without `sudo` (activating all 6 environment tiers when `HookExecFlags.load_envs` is `True`), inject `drift_hook=1`, `drift_non_interactive=1`, `drift_hook_name`, and `drift_hook_tier`, and filter `DEFAULT_HOOK_NON_INTERACTIVE_EXTERNAL_ENVS` against `spec.ctx.override_env_keys` so package `[env.override]` values are never clobbered.
* **Multi-Step Result Model (`CommandStepResult` & `HookResult`)**: Each command step produces an immutable `CommandStepResult` (`executable_path`, `command`, `cwd`, ...), and `HookResult` aggregates `steps: List[CommandStepResult]`, `tier: PackageTier`, `package_tier_dir: Path`, and derived `duration_ms`, `exit_code`, `stdout`, `stderr`, and `timed_out` properties.
* **Hook Fatality (`failure_is_fatal`)**: Defaults to `true` for installation hooks (`[hooks] failure_is_fatal` or per-hook `[hooks.<install_hook>] failure_is_fatal`). Accepts a strict boolean (`true` / `false` or boolean string). When non-fatal on `post_install` or `post_update`, the package still transitions to `"installed"` and commits its `install/` state before reporting the non-fatal hook error.
* **Event Ordering (`symlink` vs `copy`)**:
  * Under `install_method = "copy"`, host files remain at their prior version during `pre_update`, are updated during physical delivery, and have the new state during `post_update`.
  * Under `install_method = "symlink"`, staging (`render/` $\to$ `install/`) updates existing symlink targets before `pre_update` runs, while new/deleted symlinks are applied between `pre_update` and `post_update`.

---

## 4. Inter-Package Dependencies & Topological DAG Orchestration

Implemented in [`src/drift/config/package_config.py`](../../src/drift/config/package_config.py) (`PackageDependency`, `PackageDependencies`) and [`src/drift/primitives/package_assertions.py`](../../src/drift/primitives/package_assertions.py).

* **Required Dependencies (`optional = false`, Default)**: Must exist in the active package universe (installed in `state.toml` or targeted in the current batch with `enable_install = true`). Validated by [`assert_required_package_dependencies_exist`](../../src/drift/primitives/package_assertions.py) (bypassed via `--force` or `--no-deps`).
* **Optional Dependencies (`optional = true`)**: Ordering-only constraint; silently pruned if absent from the active universe.
* **Forward Order (Stage & Install)**: [`resolve_package_install_order`](../../src/drift/primitives/package_assertions.py) and [`resolve_target_package_order`](../../src/drift/primitives/package_assertions.py) sort prerequisites before dependents using Kahn's algorithm after verifying acyclicity via [`assert_no_cyclic_package_dependencies`](../../src/drift/primitives/package_assertions.py).
* **Reverse Order (Uninstall & Rollback)**: [`resolve_package_uninstall_order`](../../src/drift/primitives/package_assertions.py) sorts dependents before prerequisites. During uninstallation, [`assert_no_broken_dependencies_on_uninstall`](../../src/drift/primitives/package_assertions.py) prevents removing packages still required by remaining installed packages (unless `--force` or `--no-deps`).

---

## 5. Ignore Engine (`.drift_ignore`) & Prefix Conversion Rules

Implemented in [`src/drift/core/ignore.py`](../../src/drift/core/ignore.py) and [`src/drift/utils/path_utils.py`](../../src/drift/utils/path_utils.py).

1. **Single Root `.drift_ignore` File**: Canonical path is `src/<pkg>/.drift_ignore` (rendered/staged to `.drift/.drift_ignore`; root legacy `.driftignore` / root compiled `.drift_ignore` emit deprecation warnings). Nested `.drift_ignore` or `.driftignore` files in subdirectories raise `ValueError`.
2. **PCRE Regular Expressions (Two-Group Stow Matching)**:
   * **Group 1 (Patterns containing `/`)**: Matched against the normalized relative path prefixed with `/` (e.g. `^/dot-config/nvim/init\.lua$`, `/cache/`).
   * **Group 2 (Patterns without `/`)**: Matched against the file or directory basename anywhere in the tree (e.g. `\.bak$`, `\.swp$`).
3. **Pre-Conversion Evaluation Timing**: Patterns match source filenames **before** `dot-` prefix translation or template suffix stripping (e.g. match `dot-bashrc.envst.sh`, not `.bashrc`).
4. **Hardcoded Control-Plane Shielding**: `.drift/` (`^/\.drift/`, `^/\.drift$`) is permanently excluded from host deployment.
5. **Mandatory `dot-` Prefix Rule**: Hidden target files in `src/<pkg>/` must use the `dot-` prefix (`dot-bashrc` $\leftrightarrow$ `.bashrc`, `dot-config/` $\leftrightarrow$ `.config/`). Raw dot-files in `src/<pkg>/` (except `.drift_ignore`) are skipped during rendering.

---

## 6. Cross-Platform 3-State Path Taxonomy & Boundary Validation

> **Authoritative Path Specification**: See [`docs/internals/path_conventions.md`](path_conventions.md) for the complete 4-category config path table, `""` / `"."` policy, and target-platform vs. running-platform validation matrix (including `[package.requirements] os` foreign-OS handling).

Implemented in [`src/drift/utils/path_utils.py`](../../src/drift/utils/path_utils.py). Across POSIX and Windows, every `pathlib.Path` falls into one of **3 mutually exclusive states**:

| State | Classification | Predicate | Examples | `base_dir / p` Behavior |
| :--- | :--- | :--- | :--- | :--- |
| **State 1** | **Strictly Relative** | `not p.anchor` | `Path("src")`, `Path("a/b")` | Joins safely beneath `base_dir` |
| **State 2** | **Partially Anchored** | `bool(p.anchor) and not p.is_absolute()` | Win `Path("/foo")`, `Path("C:foo")` | **Hazardous**: strips `base_dir` path/drive |
| **State 3** | **Strictly Absolute** | `p.is_absolute()` | `Path("/etc")`, `Path("C:\\Users")` | Replaces `base_dir` completely |

* **Helper Predicates**: [`check_is_relative_path`](../../src/drift/utils/path_utils.py) validates State 1 (`not p.anchor`), [`check_is_partially_anchored_path`](../../src/drift/utils/path_utils.py) detects State 2 (`bool(p.anchor) and not p.is_absolute()`), [`check_is_absolute_path`](../../src/drift/utils/path_utils.py) validates State 3 (`p.is_absolute()`), and [`resolve_hybrid_path`](../../src/drift/utils/path_utils.py) rejects State 2 before branching on `check_is_absolute_path(p)`.

* **Contract A — Strictly Relative Fields** (TOML `[workspace]` tier directory keys, `PackageContext.source_payload_subdir`, `HookCommand.internal_script_relpath`, `fully_controlled_dirs`, `encode_dot_prefix`, `decode_dot_prefix`): Enforce `check_is_relative_path(p)` (plus `..` escape rejection on internal subpaths).
* **Contract B — Strictly Absolute Fields** (`WorkspaceConfig.drift_root`, `PackageContext.{source_dir,render_dir,install_dir,drift_root}`, `HookCommand.{cwd,external_path}`, leaf plan `drift_root`, and `target_directory` at deployment pre-flight via `assert_packages_target_dirs_valid`): Enforce `check_is_absolute_path(p)`.
* **Contract C — Hybrid Relative-or-Absolute Inputs** (`hook_file`, `[hooks].*`, `[secrets].{secrets_file,key_file}`, `[render.<engine>].input_file`): Explicitly reject State 2 (`check_is_partially_anchored_path`) via `resolve_hybrid_path` before branching `branch(check_is_absolute_path(p), lambda: p, lambda: base_dir / p)` (with `[render.<engine>].input_file` additionally enforcing `must_be_inside_base=True`).
