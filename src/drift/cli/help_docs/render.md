# 🧪 Sandbox Compilation & Render Directory: `render/`

Drift decouples dotfile authoring from system deployment through a dedicated compilation stage: **Render**.
This document introduces both the **Render Verb (`drift render`)** and the **Render Repository (`render/` zone)**.

---

## 🚀 Part 1: The Render Verb (`drift render`)

The `render` verb transforms raw templates, static configuration files, and lifecycle hooks from **Zone 1 (`src/`)** into concrete, deployment-ready files in the **Zone 2 sandbox (`render/`)**. It executes with strict **zero-impact safety**: no changes touch active host destinations during rendering.

### 1. Pre-Flight Requirement Verification (`[package.requirements]`)
Before executing payload template engines, Drift evaluates declarative platform requirements:
* **Host Facts Auditing**: Evaluates operating system (`os`), CPU architecture (`arch`), Linux distribution (`distro`), required executables in host startup `$PATH` (`binary`), required host startup environment variables (`env`), and LAN IPv4/IPv6 addresses or CIDR/wildcard patterns (`ip`).
* **Dynamic Probe Hook**: Optionally executes `drift_hooks/probe` to run custom environment detection (e.g. verifying GPU drivers or GUI session types).
* **Payload Skipping**: If requirements are unmet, payload rendering is cleanly skipped (`status = "SKIPPED"`) with an informative log message.

### 2. Template Engine Settings & Configuration
Drift supports both global and package-level engine definitions:
* **Workspace Engine Settings (`drift_workspace.toml`)**:
  * Registered under `[render.<engine_name>]` (e.g. `[render.envsubst]`, `[render.mustache]`, `[render.jinja2]`).
  * `suffix`: Bare alphanumeric file suffix token triggering the engine (e.g. `"envst"`, `"j2"`, without dots).
  * `render_command`: Execution command string supporting dynamic placeholders (`%s` template source, `%i` input file), or `"internal"` for built-in variable substitution.
  * `input_file`: Optional dependency file inside `config/` providing structured input data (e.g. `"mustache.envst.json"`).
  * `use_env`: Optional boolean (default `true`) controlling whether resolved workspace/package environment variables are injected into external engine subprocesses and included in their Merkle cache hashes. Set `use_env = false` for pure input-file external engines that never read env vars (e.g. `mustache %i %s`, `jinja2 %s %i`, `tera --template %s %i` / `minijinja-cli` without `--env`, `jq -r -f %s %i`, `cue export %i %s`, `jsonnet`) so unrelated env or host fact changes never invalidate their cache; keep `true` for env-reading external commands (e.g. GNU `envsubst`, shell scripts, `gomplate` `.Env`, `tera --env`). Cannot be `false` on built-in `internal` engines.
* **Package-Level Engine Configuration (`drift_package.toml`)**:
  * Defined under `[render.<engine_name>]` within individual packages.
  * **Field-Level Inheritance**: Overlays onto workspace engines, inheriting unspecified `suffix`, `render_command`, and `use_env` while allowing package-specific customizations.
  * **Scoped Input Files**: Resolves `input_file` strictly inside `src/<pkg>/` (paths outside the package directory are forbidden), allowing packages to provide localized data sources.
  * **Exclusive Package Scope**: Package-level engines apply strictly to that package's source templates and hooks.
* **Selective Render Bypassing**:
  * Setting `[package] enable_render = false` bypasses template engine compilation and copies payload files verbatim.

### 3. Multi-Engine Pipeline & 3-Phase Merkle DAG Compilation
Drift executes template compilation through an orchestrated three-phase Merkle DAG pipeline:
* **Built-in vs. External Engines**:
  * **Built-in `internal` (`python_envsubst`)**: Native environment variable substitution selected explicitly via `render_command = "internal"` (the default for `[render.envsubst]`), requiring zero external subprocesses or external dependencies.
  * **External Engines**: Executes third-party CLI tools (`envsubst`, `mustache`, `jinja2`, `tera-cli`) explicitly configured via `render_command`, raising `RenderError` if the external command is missing or fails.
* **Phase 1: Package Config & Environment DAG**:
  * Compiles templated package configuration files (`drift_package.*.toml` → intermediate `render/<pkg>/.drift/render/package/drift_package.toml`), runs `drift_package.py` (`configure_package(context)`) with untouched `os.environ`, stitches 6-tier `[env.*]` variables, and writes `render/<pkg>/.drift/drift_package.toml`. Only global workspace engines can compile package configs.
* **Phase 2: Control-Plane Hooks, Requirements & `prepare_source`**:
  * Overlays package-level render engines onto workspace engines and compiles `src/<pkg>/drift_hooks/` into `render/<pkg>/.drift/hooks/` (enforcing `0o755` executable permissions).
  * Evaluates `[package.requirements]` and the `probe` hook (skipping Phase 3 payload compilation if unmet).
  * Triggers the `prepare_source` lifecycle hook (and re-runs Phase 1/2 if `src/<pkg>/` config or hooks changed dynamically).
* **Phase 3: Payload Compilation & `post_render`**:
  * Compiles engine input dependencies into `render/<pkg>/.drift/render/workspace/` and `render/<pkg>/.drift/render/package/`.
  * Copies static `.drift_ignore` into `render/<pkg>/.drift/.drift_ignore`, compiles deployable dotfiles from `src/<pkg>/` into `render/<pkg>/` (stripping engine suffixes like `dot-zshrc.envst` / `auth.envst.json` → `dot-zshrc` / `auth.json`, skipping hidden leading-dot files and `drift_hooks/`), and prunes obsolete rendered artifacts while recording SHA-256 proofs in `render/<pkg>/.drift/render_lock.json`.
  * Triggers the `post_render` lifecycle hook.

### 4. Variable Stitching & Environment Resolution
Template engines receive a rich, cohesive variable context stitched together across multiple layers (see `drift help env` for the full 6-tier model, render/hook scoping, secret masking, and Windows vs. Unix rules, and `drift help package_config` for TOML syntax).

* **Unified 6-Tier Environment Precedence**:
  1. Package & Workspace Overrides (`[env.override]`)
  2. Authoritative Package Facts (`drift_package_*`) & System Facts (`drift_*`)
  3. Ambient Process Environment & CLI Variables (`os.environ`)
  4. Secret Vaults (`[env.secrets]`, `config/secrets.env`)
  5. Package & Workspace Defaults (`[env.default]`)
  6. Package & Workspace Fallbacks (`[env.fallback]`)
* **Secret Vault Isolation (`config/secrets.env`)**:
  * Loads sensitive credentials into environment scope using transient clean-room isolation.
  * Automatically masks secret values in debug logs (`KEY=****`).
* **Dynamic Python Preprocessing (`drift_package.py`)**:
  * Runs programmatic pre-render scripts to dynamically fetch tokens or compute host-specific settings.
* **Native Variable Self-Referencing**:
  * Resolves inter-variable references (`$VAR`, `${VAR}`) across all TOML tables using Kahn's topological sort algorithm with cycle detection.
* **Execution Scoping & Env Cache Denoising**:
  * Template compilation passes an explicit read-only environment dictionary (`env_impact.full_env()`) directly into `python_envsubst(..., env=...)` and external engine subprocesses (`run_command(..., env=...)`), keeping both `drift_package.py` and template rendering free of process-global `os.environ` mutations.
  * Built-in `internal` (`python_envsubst`) templates project their Merkle cache dependency strictly to the variables referenced in the template text (`extract_var_refs`), while external engines can set `use_env = false` to receive only the clean inherited process environment and drop env-hash coupling altogether.

### 5. Render Collision Guard & Safety Checks
* **Render Collision Guard**: Detects when two different source templates would compile into the identical destination path (e.g. `config.j2` and `config.envst` both producing `config`) and halts with `RenderCollisionError` before writing.
* **Static Ignore Guard**: Rejects attempts to dynamically generate `.drift_ignore` from templates or nested files, ensuring ignore filtering remains strictly deterministic.

---

## 🏛️ Part 2: The Render Repository (`render/` Zone)

The `render/` directory is the **Zone 2 sandbox repository** in Drift's architecture. It serves as an isolated intermediate database tracking the output of all template compilation.

### 1. Package Structure in `render/`
Rendered packages cleanly separate deployable files from internal metadata:

```
render/
├── <pkg>/
│   ├── dot-config/             # Deployable dotfile payload (suffixes stripped, dot- prefix intact)
│   │   └── nvim/
│   │       └── init.lua
│   ├── dot-zshrc
│   └── .drift/                 # Internal control plane (NEVER deployed to host)
│       ├── drift_package.toml  # Compiled package configuration
│       ├── .drift_ignore       # Staged ignore rules
│       ├── hooks/              # Compiled lifecycle hook scripts (chmod +x)
│       └── render/             # Compiled engine input dependencies & assets
└── .git/                       # Dedicated sandbox Git repository
```

* **Deployable Payload**: Located at the package root (`render/<pkg>/...`). Contains compiled dotfiles with template suffixes stripped, ready for staging and installation.
* **Internal Control Plane (`.drift/`)**: Houses package configuration, lifecycle hooks, staged input dependencies, and ignore files. Hardcoded as ignored by deployment handlers so it is never copied or symlinked to host destinations.

### 2. Render Sandbox Functionality
* **Dedicated Git Repository**: The `render/` zone is initialized as an independent Git repository, recording every compilation pass in version control.
* **Pure Sandbox Isolation**: Compilation occurs entirely within `render/`. If a template fails to compile, an engine encounters an error, or a dependency is missing, **compilation halts immediately with zero side effects on your live system**.
* **Inspectability & Diffing**: Users can inspect compiled files directly or diff template vs. sandbox changes (`drift diff -t`) and sandbox vs. staged changes (`drift diff`) before deploying to the host.
* **Sandbox Commit Checkpointing (`drift render-commit`)**: Commits all compiled outputs into the `render/` Git repository history (automatically executed as step 2 of `drift deploy`).
