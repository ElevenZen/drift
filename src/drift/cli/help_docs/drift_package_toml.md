# 📝 drift_package.toml Complete Configuration Reference

## 📖 Overview
In Drift, each package under `src/<package_name>/` is governed by a `drift_package.toml` configuration file (with optional local overrides via `drift_package.local.toml` and programmatic extensions via `drift_package.py`).

This document provides a comprehensive reference for all configuration options available in a Drift package, including:
1. **Core Package Settings (`[package]`)**: Target deployment directories, installation methods (`symlink` symlinking vs. `copy` physical copy), Windows overrides, subfolder `source_directory` isolation, elevated privilege (`sudo = true`), and Fully Controlled Directories (`fully_controlled_dirs`).
2. **Inter-Package Dependencies (`[package] dependencies`)**: Declare prerequisite packages (`dependencies = ["pkg_a", "pkg_b"]` or array-of-tables `[[package.dependencies]]`) for topological DAG deployment ordering, reverse topological uninstallation, cycle detection, and missing dependency safeguards.
3. **Host Prerequisites & Requirements (`[package.requirements]`)**: Declarative pre-flight checks (OS, architecture, Linux distro, required binaries in `$PATH`, environment variables, LAN IP/subnets) evaluated strictly before template rendering that selectively enable or skip package deployment.
4. **Unified 6-Tier Environment Variables (`[env]`)**: Symmetrical package variable scopes across 4 sub-tables (`[env.override]`, `[env.secrets]`, `[env.default]`, `[env.fallback]`) with Kahn's topological sort DAG resolution, variable self-referencing (`$VAR`, `${VAR}`), and system/package fact injection.
5. **Lifecycle Command Hooks (`[hooks]`)**: Hook execution triggers across source rendering, installation, updates, uninstallation, and health checks, with `drift_hooks/` internal isolation and rollback management.
6. **Dynamic Python Package Hooks (`drift_package.py`)**: Programmatic preprocessors executed before variable stitching—the best place to dynamically fetch remote configuration or secret vaults and inject them into `[env.default]`, `[env.secrets]`, or `[env.override]`.
7. **Package-Level Render Engines (`[render.<name>]`)**: Per-package template engine overrides with field-level inheritance.

---

Below is a complete, fully documented template for `drift_package.toml` (or `drift_package.local.toml`):

```toml
[package]
# How files are deployed to the host.
# Options: "symlink" (symlinks) or "copy" (physical copies)
# Falls back to "default_install_method" in drift_workspace.toml if unspecified.
install_method = "symlink"

# The target folder path on the host where files should be mapped.
# Supports home expansion (~).
# Falls back to "default_target_directory" in drift_workspace.toml if unspecified.
target_directory = "~/.config/my_app"

# Optional Windows-specific target folder path.
# Used instead of target_directory when running on Windows (win32).
# Supports %USERPROFILE%, %APPDATA%, %LOCALAPPDATA%, ~, etc.
# target_directory_windows = "%LOCALAPPDATA%/my_app"

# Optional dynamic Python package hook file path (relative to src/<pkg>/, defaults to "drift_package.py" if present)
# hook_file = "drift_package.py"

# Execute physical file deployments (copy, symlink, deletions, permissions) with root privileges (sudo).
# Note: All lifecycle hooks always execute in user space without sudo to preserve all injected environment variables.
sudo = false

# Enable or disable template rendering for this package
enable_render = true

# Enable or disable installation/deployment for this package
enable_install = true

# Automatically roll back the entire deployment batch if installing/updating this package fails.
# Useful for critical services that should not be left in a broken state.
# Respects workspace [settings] rollback and CLI --rollback overrides (run 'drift help rollback' for details).
auto_rollback = false

# Fully-Controlled Directories (FCDs). Drift will audit and reverse-sync
# host-created files and deletions in these subdirectories for interactive adoption (`drift adopt`).
fully_controlled_dirs = [
    "themes",
    "plugins"
]

# ---------------------------------------------------------------------
# Inter-Package Dependencies (Topological Ordering & Prerequisite Guards)
# ---------------------------------------------------------------------
# Declare prerequisite packages required by this package.
# Drift sequences staging and deployment in topological DAG order, and uninstalls in reverse order.
# Inline list syntax (strings or inline tables):
# dependencies = ["base", "git", { name = "starship", optional = true }]
# Or array-of-tables syntax:
# [[package.dependencies]]
# name = "nodejs"
# optional = true

# Optional subfolder within src/<pkg>/ to render (defaults to ".").
# If specified, only files in this subfolder are compiled and deployed to the host.
# source_directory = "dotfiles"

# Host Requirements & Prerequisites (Declarative pre-flight checks evaluated strictly before rendering; package is skipped if unmet)
[package.requirements]
# os = ["linux"]                     # Allowed OS: "linux", "darwin", "windows", "freebsd"
# arch = ["x86_64", "aarch64"]        # Allowed Arch: "x86_64", "arm64", "aarch64", "x86"
# distro = ["arch", "ubuntu"]         # Allowed Linux Distro IDs from /etc/os-release
# binary = ["sway", "waybar"]         # Executables required in host startup $PATH
# env = ["WAYLAND_DISPLAY"]           # Required environment variables when starting drift
# ip = ["192.168.1.0/24"]             # Allowed LAN IPs (exact IP, CIDR subnet e.g. 10.0.0.0/8, or wildcard e.g. 192.168.1.*)

# ---------------------------------------------------------------------
# Package Environment Variables, Native Variable Stitching & 6-Tier Precedence
# ---------------------------------------------------------------------
# Drift TOML configurations natively support topological variable self-referencing and stitching ($VAR, ${VAR}).
# External render engines (e.g. drift_package.envst.toml) can also be used if dynamic generation
# is needed, but native self-referencing is the built-in, zero-dependency default for .toml files.
#
# Symmetrical Sub-Tables & 6-Tier Precedence Model:
# Both workspace and package configs share 4 symmetrical sub-tables under [env]:
# 1. [env.override]: Tier 1 - Highest-priority package variables (overrides facts/workspace env and ambient shell/CLI).
# 2. [env.secrets]:  Tier 4 - Package-scoped secret credentials (overrides workspace secrets and secrets.env).
# 3. [env.default]:  Tier 5 - Standard package baseline defaults (recommended default location).
# 4. [env.fallback]: Tier 6 - Low-priority fallbacks applied only when unset across all upper tiers.
# (Package > Workspace within each macro tier; System/Package facts reside in Tier 2; CLI & Ambient at Tier 3).
#
# Variable Stitching & Referencing Rules:
# 1. Topological Stitching in [env.*]: Variables can reference each other, system/package facts,
#    and workspace environment variables. Drift automatically evaluates dependencies using Kahn's DAG algorithm.
# 2. External References: You can reference host environment variables (${HOME}, ${USER}), secret vault entries,
#    package facts (${drift_package_name}, ${drift_package_target_dir}), and system facts (${drift_os}, ${drift_arch}).
# 3. Non-Env Sections: Fields across [package], [hooks], etc. can reference any resolved environment
#    variables (e.g. target_directory = "${HOME}/.config/${drift_package_name}").
# 4. Values-Only Scope: Variable stitching and interpolation occurs STRICTLY within configuration field values
#    (strings, arrays). Variable references are NEVER evaluated in TOML keys, table names, or section headers.
# 5. Escaping: Use a leading backslash (\${VAR} or \$VAR) to keep literal strings without interpolation.

# [env.override]
# APP_URL = "http://${APP_HOST}:${APP_PORT}"
# APP_SRC = "${drift_package_source_dir}"

# [env.secrets]
# APP_API_KEY = "package-secret-token"

[env.default]
APP_PORT = "8080"
APP_HOST = "localhost"
APP_DATA_DIR = "${HOME}/.local/share/${drift_package_name}"

# [env.fallback]
# APP_LOG_LEVEL = "info"


[hooks]
# Lifecycle Hooks (Optional shell command execution)
# Note: All hook fields specify the path/filename AFTER rendering (without template engine suffixes like .envst).
# If a hook is authored as a template (e.g. drift_hooks/health.sh.envst), configure its rendered name (drift_hooks/health.sh).
# Drift automatically resolves and renders matching template files into the sandbox before executing hooks.
#
# Dedicated Lifecycle Directory (`drift_hooks/`):
# Hook scripts placed in `drift_hooks/` (e.g. `drift_hooks/bootstrap.sh`) compile to `render/<pkg>/.drift/hooks/`
# and stage to `install/<pkg>/.drift/hooks/`. Because `.drift/` is an internal sandbox directory, these scripts
# are strictly isolated and never deployed/symlinked to the target directory.
#
# Working Directory (`cwd`) Semantics:
# Package-internal scripts (`drift_hooks/*`) execute with `cwd = script_path.parent` (the directory containing
# the executed script), allowing sibling helpers (`source ./lib/helper.sh`) to be sourced naturally.
# External script paths and `$PATH` binary commands execute with `cwd = pkg_tier_dir`.
# The host target directory is always accessible via `$drift_package_target_dir`.
#
# Privilege Model:
# All hooks run in user space with full environment variable inheritance (all 6 tiers).
# If a hook command requires root privileges, use 'sudo' explicitly inside the hook script.
# Package-wide scalar hook defaults (accept native bool/number or ${VAR}-stitched strings):
timeout = 120          # Optional seconds (positive number), or false / -1 / "none" / "disable" to disable (defaults to [settings] hook_timeout, or unlimited)
preflight_check = true
# Control whether installation hook failure is treated as a fatal deployment error requiring rollback (default: true).
failure_is_fatal = true

# Run pre-flight dynamic requirement probe (Exit 0 = Met, Exit != 0 = Unmet -> package gracefully skipped)
# Executed during pre-flight requirement validation with cwd = hook_path.parent
# probe = "drift_hooks/check_wayland.sh"

# Run before reading/writing source package files (e.g. generating dynamic files based on system status before render, adopt, or add)
# Executed before reading source templates with cwd = hook_path.parent
prepare_source = "drift_hooks/generate_dynamic_templates.sh"

# Run before a first-time installation (cwd = hook_path.parent)
pre_install = "drift_hooks/bootstrap.sh"

# Run before updating an already installed package (cwd = hook_path.parent)
pre_update = "drift_hooks/backup_settings.sh"

# Run after updating an already installed package (cwd = hook_path.parent, target accessible via $drift_package_target_dir)
post_update = "drift_hooks/reload_service.sh"

# Run before uninstalling a package (cwd = hook_path.parent)
pre_uninstall = "drift_hooks/cleanup_pre.sh"

# Run after uninstalling a package (cwd = hook_path.parent)
post_uninstall = "drift_hooks/cleanup_post.sh"

# Run immediately after sandbox rendering is complete (cwd = hook_path.parent)
post_render = "drift_hooks/generate_checksums.sh"

# Run runtime health check probes on installed package (cwd = hook_path.parent)
health = "drift_hooks/health_check.sh"

# Any hook needing per-hook timeout, preflight_check, or failure_is_fatal (installation hooks only)
# can be written as a sub-table with 'command' (str or list[str]):
[hooks.post_install]
command = "echo 'Completed installation!'"
timeout = 30
preflight_check = true
failure_is_fatal = false

# Custom ad-hoc hooks invoked via `drift hook <pkg> <name>`:
[hooks.custom]
reload = "systemctl --user reload my-app"

[hooks.custom.build]
tier = "source"           # 'source' | 'render' | 'install' (custom hooks only; default: 'install')
timeout = 60
preflight_check = true
command = "drift_hooks/build.sh"


# Optional Windows-specific hook overrides.
# When running on Windows (win32), entries defined here override or partially patch [hooks] entries.
# On Windows, '.exe' binary files are executed directly as native executables,
# and following file types are automatically executed via their respective interpreters:
#   • .ps1  -> powershell.exe -NoProfile -ExecutionPolicy Bypass -File <script>
#   • .bat / .cmd -> cmd.exe /c <script>
#   • .py   -> python <script>
#   • .nu   -> nu.exe <script>
#   • .sh / .bash / .zsh / .fish -> bash.exe / zsh.exe / fish.exe <script> (if available in PATH)
[hooks.windows]
pre_install = "drift_hooks/bootstrap.exe"
post_update = "drift_hooks/reload_service.bat"
health = "drift_hooks/health_check.ps1"

# Partial Windows override: inherits timeout = 30, preflight_check = true, failure_is_fatal = false from [hooks.post_install]
[hooks.windows.post_install]
command = "drift_hooks/setup.ps1"


# ---------------------------------------------------------------------
# Package-Level Render Engines & Field-Level Inheritance
# ---------------------------------------------------------------------
# Packages can define custom render engines or override workspace engines.
# When overriding an existing engine from drift_workspace.toml, unspecified fields (suffix, render_command, use_env)
# are inherited from workspace configuration, while specified fields (such as input_file or use_env) are overridden.
# Relative input_file paths are resolved relative to this package's directory (src/<pkg>/). Paths outside the package directory are forbidden.
# Intermediate input file template outputs are rendered into render/<pkg>/.drift/render/package/ sandbox.
#
# Note: 'input_file' fields in render engines are specified as names BEFORE rendering
# (e.g. "config_data.envst.json" rather than "config_data.json"). Because input files frequently contain
# render engine names/suffixes, specifying the pre-rendered source name allows Drift to unambiguously
# detect dependencies and compile inputs in topological DAG order.

# Define a brand new package-scoped render engine (set use_env = false when it reads only %i):
[render.custom]
input_file = "config_data.json"
suffix = "custom"
render_command = "jq -r -f %s %i"
use_env = false  # Default when omitted is true; false skips env injection & env hashing for pure input-file engines

# Or override only the input_file of a workspace-level engine (inherits suffix, render_command, and use_env):
# [render.mustache]
# input_file = "pkg_vars.envst.json"
```

## 🪝 Lifecycle Hooks Execution Matrix

All lifecycle and custom hooks execute **in user space without `sudo`**, preserving all 6 tiers of environment variables (`$drift_package_*`, `$drift_*`, `[env.override]`, `[env.secrets]`, `[env.default]`, `[env.fallback]`). For package-internal scripts (`drift_hooks/...`), the working directory (`cwd`) defaults to `script_path.parent`; for external host scripts and bare `PATH` commands, `cwd` defaults to the active tier's package directory (`src/<pkg>`, `render/<pkg>`, or `install/<pkg>`). The target directory is always accessible via `$drift_package_target_dir`. If elevated root privileges are required for a specific command (e.g., restarting a service), write `sudo` explicitly within the hook script.

| Hook Name | Lifecycle Trigger Stage |
| :--- | :--- |
| `probe` | Pre-flight requirement validation (`deploy`, `render`, `status`) |
| `prepare_source` | Before reading/writing templates (`render`, `adopt`, `add`, `deploy`) |
| `post_render` | After sandbox compilation (`render`, `deploy`) |
| `pre_install` | Before first-time deployment (`apply`, `deploy`, `rollback`) |
| `post_install` | After first-time deployment (`apply`, `deploy`, `rollback`) |
| `pre_update` | Before updating an installed package (`apply`, `deploy`, `rollback`) |
| `post_update` | After updating an installed package (`apply`, `deploy`, `rollback`) |
| `pre_uninstall` | Before unlinking/deleting files (`uninstall`, `gc`, `deploy`) |
| `post_uninstall` | After unlinking/deleting files (`uninstall`, `gc`, `deploy`) |
| `health` | During `drift health` probe execution |

> **Important — Hook Working Directory (`cwd`):** For internal scripts inside `drift_hooks/`, the execution working directory defaults to `script_path.parent` across every hook (including `drift health`), allowing sibling helper scripts such as `. ./helper.sh` or `. ./lib/utils.sh` to be sourced naturally relative to the script regardless of tier. External scripts and `PATH` binaries default to the active tier's package directory (`src/<pkg>`, `render/<pkg>`, or `install/<pkg>`). The destination target directory is always accessible via `$drift_package_target_dir`.

> **Tip — Dedicated `drift_hooks/` Directory & `.drift/hooks/` Isolation:**
> Place lifecycle scripts inside `src/<pkg>/drift_hooks/` (e.g., `drift_hooks/bootstrap.sh`). Drift automatically compiles them to `render/<pkg>/.drift/hooks/` and stages them into `install/<pkg>/.drift/hooks/`. Because `.drift/` is an internal Drift metadata directory, hook scripts and helper libraries are completely isolated from deployment and never deployed or symlinked to the host target directory.

> **Important — Hook File Paths & Template Compilation:** All hook fields in `drift_package.toml` are defined using their **post-rendering paths** (without template engine suffixes like `.envst`). If your source repository contains a template script like `drift_hooks/health.sh.envst` or `drift_hooks/prepare_source.sh.envst`, configure `health = "drift_hooks/health.sh"` or `prepare_source = "drift_hooks/prepare_source.sh"`. Drift automatically detects, compiles, and stages matching templates into the render sandbox before executing the hook.

> **Note:** Pass `--no-hooks` (or `--no-hook`) on relevant CLI commands (`render`, `stage`, `apply`, `deploy`, `plan`, `adopt`, `add`, `uninstall`, `rollback`, `gc`) to bypass hook execution entirely.

> **Tip — Triggering Hooks Directly:** You can trigger any individual lifecycle or custom hook script in isolation using the low-level command:
> ```bash
> drift hook <package> <hook-name> [--from source|render|install] [--json]
> ```
> When `--from` is omitted, Drift resolves lifecycle hooks using their canonical default tiers (`probe` and `prepare_source` → `source`, `post_render` → `render`, and all remaining lifecycle hooks → `install`) and custom `[hooks.custom]` hooks by inspecting `install` and dispatching to their configured `tier` (default `install`), executing with standard `cwd` rules (`script_path.parent` for `drift_hooks/*`, `pkg_tier_dir` for external/PATH commands) and full environment variable injections.

## 🌐 Package Environment Variables & Preemption Order
 
When executing lifecycle hooks (such as `prepare_source`, `post_render`, `pre_install`, `post_update`, `pre_uninstall`, `post_uninstall`, `health`) and when rendering package template files (e.g. `.envst` templates via `envsubst`), Drift automatically injects authoritative host facts and package-specific environment variables:
 
### 🖥️ Auto-Populated System Facts:
*   **`$drift_os`**: Target OS family (`linux`, `darwin`, `windows`, `freebsd`).
*   **`$drift_arch`**: Target CPU architecture (`x86_64`, `arm64`, `aarch64`, `x86`).
*   **`$drift_distro`**: Linux distribution ID or OS identifier (`ubuntu`, `arch`, `debian`, `fedora`, `macos`, `windows`).
*   **`$drift_hostname`**: Host network hostname.
*   **`$drift_user`**: Current user login name.
*   **`$drift_ip_addresses`**: Semicolon-separated (`;`) non-loopback host IPv4/IPv6 addresses.

### 📦 Package-Specific Facts:
*   **`$drift_package_name`**: Name / directory name of the package.
*   **`$drift_package_target_dir`**: Resolved absolute destination target directory path on the host system.
*   **`$drift_package_source_dir`** / **`$drift_package_src_dir`**: Absolute path to the package's source directory (`<drift_root>/src/<pkg>`).
*   **`$drift_package_render_dir`**: Absolute path to the package's compiled sandbox directory (`<drift_root>/render/<pkg>`).
*   **`$drift_package_install_dir`**: Absolute path to the package's state database directory (`<drift_root>/install/<pkg>`).
*   **`$drift_package_install_method`**: Resolved deployment method (`symlink` or `copy`).
 
### ⚡ Six-Tier Variable Preemption Order:
When rendering package templates and running hook scripts, variables resolve in the following strict order (Package > Workspace within each macro tier, highest priority wins; run `drift help env` for full render/hook scoping, secret masking, and Windows vs. Unix semantics):
1. **Tier 1 (Override)**: Package `[env.override]` > Workspace `[env.override]`
2. **Tier 2 (Facts)**: Package Facts (`drift_package_*`) > System Facts (`drift_*`)
3. **Tier 3 (CLI & Ambient Context)**: Ambient Process Environment (`os.environ`) & CLI Variables
4. **Tier 4 (Secrets)**: Package `[env.secrets]` > Workspace `[env.secrets]` > `config/secrets.env`
5. **Tier 5 (Default)**: Package `[env.default]` > Workspace `[env.default]`
6. **Tier 6 (Fallback)**: Package `[env.fallback]` > Workspace `[env.fallback]`
 
 
## 🐍 Dynamic Python Package Hooks (`drift_package.py`)

For programmatic, procedural package configuration that exceeds static TOML or variable stitching capabilities, Drift supports **dynamic Python package hooks**.

> **Tip — Best Practice (Remote Secrets & Configs Fetching):**
> `drift_package.py` is the **recommended, canonical place** to fetch package-specific configuration files or secrets from remote servers (such as 1Password CLI, Bitwarden, HashiCorp Vault, AWS Secrets Manager, or remote HTTP endpoints) and inject them directly into `[env.default]`, `[env.secrets]`, or `[env.override]`. Because this hook runs as a preprocessor before variable stitching, any values injected into `context.config["env"]` participate seamlessly in topological DAG resolution and cross-section template interpolation!

### Automatic Discovery or Custom Path
* **Default Path**: Place a `drift_package.py` file directly in your package's source directory (`src/<pkg>/drift_package.py`). Drift automatically scaffolds this when running `drift new <package_name>`.
* **Custom Path**: Explicitly configure `[package] hook_file = "my_hook.py"` (resolved relative to `src/<pkg>/`).

### Execution Model & Pipeline Order
1. **Multi-File Discovery & Merging**: Discovers candidate configuration files (`drift_package.toml`, `drift_package.local.toml`, or custom layers) and `.envst.toml` templates via the Phase 1 Merkle DAG package compilation pipeline, merging them sequentially.
2. **Dynamic Python Package Hook (Preprocessor)**: Executes `configure_package(context)` BEFORE variable stitching with **zero footprint on `os.environ`**. The hook receives the raw merged dictionary and has full in-memory access to resolved host facts (`context.facts`), package facts (`context.package_facts`), system facts (`context.os`, `context.arch`, `context.distro`, etc.), and active environment snapshot (`context.env`). The hook can inject `[env]`, customize `target_directory`, or set `enable_install = False`.
3. **Variable Stitching & Topological Resolution (Compiler)**: Resolves all `[env]` tables (including any injected by the hook) according to Drift's 6-tier precedence model and Kahn's topological sort algorithm.
4. **Cross-Section Interpolation**: Interpolates `${VAR}` expressions across non-env sections (`target_directory`, `requirements`, etc.).
5. **Render Staging**: Writes the fully resolved, stitched configuration to `render/<pkg>/.drift/drift_package.toml`. Downstream install stages (`apply`, `deploy`) consume the rendered static TOML, ensuring single compilation and high performance.
6. **Schema Validation & Model Construction**: Instantiates the strongly-typed `PackageConfig` object.

### `PackageHookContext` Reference
The `context` object passed into `configure_package(context)` is an instance of `PackageHookContext` and provides:
* `context.config`: The package's raw configuration dictionary (from `drift_package.toml` and `.local.toml`).
* `context.package_name`: Active package name (`str`).
* `context.package_dir`: Absolute path to the package's source directory (`Path`).
* `context.workspace_config`: The parent `WorkspaceConfig` object (`Optional[WorkspaceConfig]`).
* `context.env`: Full in-memory environment snapshot including workspace secrets, host facts, and package facts (`Dict[str, str]`). The hook executes without mutating ambient `os.environ`.
* `context.get_env(key, default=None)`: Platform-aware lookup into `context.env` (exact on Unix; case-insensitive on Windows).
* `context.facts`: Detected system facts (`drift_os`, `drift_arch`, `drift_distro`, `drift_hostname`, `drift_user`, `drift_ip_addresses`).
* `context.package_facts`: Detected package facts (`drift_package_name`, `drift_package_source_dir`, `drift_package_src_dir`, `drift_package_render_dir`, `drift_package_install_dir`, `drift_package_target_dir`, `drift_package_install_method`).
* Helper properties: `context.os`, `context.arch`, `context.distro`, `context.hostname`, `context.user`.

### Example `drift_package.py`
```python
# src/my_app/drift_package.py
from __future__ import annotations
import subprocess
from typing import TYPE_CHECKING, Any, Dict

if TYPE_CHECKING:
    from drift.hooks import PackageHookContext


def configure_package(context: PackageHookContext) -> Dict[str, Any]:
    """Dynamically transform package configuration based on host facts, remote secrets, and workspace settings."""
    cfg = context.config
    pkg = cfg.setdefault("package", {})

    # 1. Strictly disable package installation on incompatible hosts
    if context.os not in ("linux", "darwin"):
        pkg["enable_install"] = False
        return cfg

    # 2. Dynamically select install method or target directory based on OS
    if context.os == "darwin":
        pkg["target_directory"] = "~/Library/Application Support/my_app"
    elif context.os == "linux" and context.distro == "arch":
        pkg["install_method"] = "symlink"

    # 3. Dynamically set host requirements
    reqs = pkg.setdefault("requirements", {})
    if context.arch == "x86_64":
        reqs["binary"] = ["my_app_x86"]

    # 4. Fetch remote secrets / config and inject into package [env.override]
    # token = subprocess.check_output(["op", "read", "op://vault/my_app/api_token"], text=True).strip()
    env_override = cfg.setdefault("env", {}).setdefault("override", {})
    # env_override["MY_APP_API_TOKEN"] = token
    env_override["APP_RUN_MODE"] = "optimized" if "prod" in context.hostname else "debug"

    return cfg
```


## 🎨 Package-Level Render Engines & 3-Phase Compilation

Packages can define custom render engines or override global workspace render engines via `[render.<name>]` in `drift_package.toml`.

### 1. Field-Level Inheritance
When a package defines a `[render.<name>]` table for an engine already defined in `drift_workspace.toml`, Drift applies **field-level inheritance**:
* **`input_file`**: Overridden by the package's local input file (must reside within `src/<pkg>/`; paths outside are forbidden).
* **`suffix`**: Inherited from the workspace engine if omitted in the package config.
* **`render_command`**: Inherited from the workspace engine if omitted in the package config.
* **`use_env`**: Inherited from the workspace engine if omitted in the package config (defaults to `true`; set to `false` on input-file-only external engines such as `mustache %i %s`, `jinja2 %s %i`, `tera --template %s %i`, `jq -r -f %s %i`, or `cue export %i %s` to ignore unrelated env/fact changes, and keep `true` for env-reading tools like external `envsubst`, `gomplate`, or `tera --env`).

### 2. Multi-Phase Compilation Chain & Sandbox Isolation
Drift evaluates compilation pipelines across three distinct phases:
1. **Phase 1 (Package Config & Environment)**: Global workspace engines compile templated package configuration files (`src/<pkg>/drift_package.envst.toml` → intermediate `render/<pkg>/.drift/render/package/drift_package.toml`), `drift_package.py` runs with untouched `os.environ`, and resolved static TOML is written to `render/<pkg>/.drift/drift_package.toml`. *(Only global workspace engines can compile package configuration templates).*
2. **Phase 2 (Control-Plane Hooks, Requirements & `prepare_source`)**: Package engines are overlaid onto workspace engines, `src/<pkg>/drift_hooks/` compiles into `render/<pkg>/.drift/hooks/`, `[package.requirements]` and `probe` are evaluated, and `prepare_source` runs.
3. **Phase 3 (Payload Dotfiles)**: Workspace and package-level input templates compile into `render/<pkg>/.drift/render/{workspace,package}/`, and package payload files/templates under `src/<pkg>/` compile into `render/<pkg>/` using the effective engine registry. *(Engines defined in `drift_package.toml` operate exclusively on package hooks and payload files).*

### 3. Reverse Sync, Add, & Adopt Integration
All downstream primitives (`drift adopt`, `drift add`, `drift reverse-sync`) automatically respect package-level render engine definitions and suffix mappings when reconciling file modifications, renames, and imports.

## 🔗 Inter-Package Dependencies & Topological Ordering

Packages can declare explicit dependencies on other packages using the `dependencies` field within `drift_package.toml`. Drift uses a Directed Acyclic Graph (DAG) resolved via **Kahn's algorithm** to guarantee deterministic execution order across all workspace operations.

### 1. Declaration Syntax

Drift supports both inline list syntax and standard TOML array-of-tables syntax:

#### Inline List Syntax
For concise declarations, specify a list of package names as strings or inline tables:

```toml
[package]
name = "zsh"
install_method = "symlink"
target_directory = "~/.config/zsh"

# List of required and optional prerequisite packages
dependencies = [
    "base_tools",
    "git",
    { name = "starship", optional = true },
    { name = "fzf", optional = true }
]
```

#### Array-of-Tables Syntax (`[[package.dependencies]]`)
For multi-line clarity or automated tooling, use the array-of-tables representation:

```toml
[package]
name = "neovim"
target_directory = "~/.config/nvim"

[[package.dependencies]]
name = "base_tools"
optional = false

[[package.dependencies]]
name = "nodejs"
optional = true
```

> **Note:** Choose either inline list syntax (`dependencies = [...]`) or array-of-tables syntax (`[[package.dependencies]]`). In compliance with standard TOML parsing specifications, do not mix both syntaxes within the same configuration file.

### 2. Required vs. Optional Dependencies

* **Required Dependencies (`optional = false`, default)**:
  The target package must exist in the workspace and be enabled for deployment. If any required dependency is missing from the active package universe, Drift halts staging or deployment with a descriptive error before any files are modified.
* **Optional Dependencies (`optional = true`)**:
  If the prerequisite package is present in the workspace and enabled, Drift guarantees that it is compiled, staged, and deployed **before** this package. If the optional dependency is absent or disabled, Drift gracefully prunes the dependency edge without failing.

### 3. Forward Topological Staging & Deployment
During staging (`drift stage`) and deployment (`drift apply` or `drift deploy`):
1. **DAG Graph Construction**: Drift collects dependencies across all targeted and already-installed packages in the workspace.
2. **Cycle Detection**: Drift checks the graph for circular references (e.g. `A -> B -> A`). If a cycle is detected, execution halts immediately with a `ConfigError` detailing the cyclic path.
3. **Kahn's Topological Sort**: Packages are ordered such that base prerequisite packages are always processed first. For example, if `zsh` depends on `base_tools`, `base_tools` is staged into `install/` and deployed to the host before `zsh` is processed.

### 4. Reverse Topological Uninstallation & Rollback Recovery
During uninstallation (`drift uninstall`) and rollback recovery:
* **Reverse Ordering**: Packages are dismantled in **reverse topological order** (dependents before prerequisites). In the example above, `zsh` is uninstalled and unlinked from the host *before* `base_tools` is removed.
* **Rollback Safety**: If a multi-package deployment fails mid-flight, Drift unrolls actions in reverse order to restore the host system cleanly.

### 5. Dependency Safeguards & Guardrails

Drift enforces strict guardrails to prevent broken environments:
* **Missing Prerequisite Guard**: When staging or deploying, `assert_required_package_dependencies_exist` ensures all required dependencies exist in the package universe.
* **Broken Reverse Dependency Guard**: When uninstalling, `assert_no_broken_dependencies_on_uninstall` scans the active state database (`install/`) to ensure no remaining installed packages still depend on the packages being uninstalled. If package `A` is scheduled for removal but installed package `B` requires `A`, uninstallation is blocked.
* **Ghost Package Recovery**: If a package entry exists in the state database (`state.toml`) but its physical folder in `install/` is missing, Drift gracefully logs a warning, cleans the registry entry, and continues without raising an unhandled exception.

### 6. CLI Bypass Flags & Overrides

You can bypass dependency validation guards when needed:
* **`--no-deps`**:
  Available on `stage`, `apply`, `deploy`, `plan`, and `uninstall` commands. Bypasses prerequisite existence checks and broken dependency guards.
* **`--force` (`-f`)**:
  Available on `stage`, `apply`, `deploy`, `plan`, and `uninstall` (among others). Includes `--no-deps` and `--adhoc` where applicable, and forcibly removes targeted packages on `uninstall` even if remaining packages depend on them.
* **`drift gc` (Garbage Collection)**:
  Audits the state database, removes ghost package entries whose physical directories have been deleted, and uninstalls orphaned installed packages (disabled in workspace config, removed from `src/`, or configured with `enable_install = false`).


## 🛡️ Declarative Host Requirements ([package.requirements])

Packages can define declarative pre-flight criteria in `[package.requirements]` that must be satisfied for the package payload to be compiled and deployed to the host machine.

### 1. Pre-Payload Skipping (Evaluated in Phase 2)

> **Important — Pre-Payload Evaluation:** Host requirements are evaluated in **Phase 2** of Primitive 2 (after `.drift/` control-plane config and hooks compile, and strictly before Phase 3 payload rendering begins). If any requirement is unmet:
> * The package is marked as `SKIPPED` immediately.
> * No payload template engines are invoked and no deployable payload files in `render/<pkg>/` are compiled or staged.
> * The rest of the workspace proceeds normally without error.

### 2. Supported Requirement Criteria

| Field | Type | Description & Matching Rules |
| :--- | :--- | :--- |
| **`os`** | `str \| list[str]` | Target OS family: `"linux"`, `"darwin"`, `"windows"`, `"freebsd"`. |
| **`arch`** | `str \| list[str]` | CPU architecture: `"x86_64"`, `"arm64"`, `"aarch64"`, `"x86"`. |
| **`distro`** | `str \| list[str]` | Linux distribution IDs from `/etc/os-release` (matches `ID` or `ID_LIKE`), e.g. `"arch"`, `"ubuntu"`, `"debian"`, `"fedora"`. On macOS/Windows, matches `"macos"` or `"windows"`. |
| **`binary`** | `str \| list[str]` | Names of executable binaries that must exist in host startup `$PATH` (e.g. `["sway", "waybar"]`). |
| **`env`** | `str \| list[str]` | Environment variable names that must be present and non-empty in the host startup environment (e.g. `["WAYLAND_DISPLAY"]`). |
| **`ip`** | `str \| list[str]` | Host non-loopback IPv4/IPv6 addresses or subnets. Supports exact IP (`"192.168.1.100"`, `"fe80::1"`), CIDR subnet (`"10.0.0.0/8"`, `"fd00::/8"`), or wildcard (`"192.168.1.*"`). |

### 3. Pre-Flight Dynamic Probe Hook (`probe`)
In addition to static TOML fields, packages can configure a dynamic verification script via `[hooks] probe = "drift_hooks/check.sh"`.
* Executed during pre-flight requirement validation before template rendering.
* Runs in user space with `cwd = hook_path.parent`.
* **Exit code `0`**: Requirements met; package proceeds to rendering.
* **Exit code non-zero**: Requirements unmet; package is skipped cleanly.

```toml
[package]
install_method = "symlink"
target_directory = "~/.config/sway"

[package.requirements]
os = ["linux"]
arch = ["x86_64", "aarch64"]
distro = ["arch", "fedora"]
binary = ["sway", "waybar"]
env = ["WAYLAND_DISPLAY"]

[hooks]
probe = "drift_hooks/verify_display_server.sh"
```
