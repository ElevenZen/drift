# 📝 drift_package.toml Complete Configuration Reference

Each package under `src/<pkg>/` is configured by `drift_package.toml`, with optional local overrides in `drift_package.local.toml` (gitignored) and optional Python preprocessing in `drift_package.py`.

For conceptual deep-dives, see the dedicated manuals:
* **Environment, Facts & Secrets**: `drift help env`
* **Lifecycle, Custom & Python Hooks**: `drift help hooks`
* **Render Engines & 3-Phase Compilation**: `drift help render`
* **FCDs & `.drift_ignore`**: `drift help fcd`, `drift help ignore`
* **Auto-Rollback Policy**: `drift help rollback`

---

## 📄 Annotated Template

```toml
syntax_version = 1                       # Drift config syntax version (current: 1)

[package]
# Optional explicit name (defaults to directory name under src/)
# name = "my_app"
install_method = "symlink"               # "symlink" or "copy" (inherits workspace default)
target_directory = "~/.config/my_app"    # Supports ~ and ${VAR} (inherits workspace default)
# target_directory_windows = "%LOCALAPPDATA%/my_app"
# source_directory = "."                 # Optional payload subfolder inside src/<pkg>/
# hook_file = "drift_package.py"         # Optional Python hook relative to src/<pkg>/
sudo = false                             # Elevate physical file ops only (hooks stay user-space)
auto_rollback = false                    # Roll back whole batch if this package fails install
fully_controlled_dirs = []               # Subdirectories audited for wild host files (FCD)
enable_render = true                     # Set false to skip template compilation
enable_install = true                    # Set false to render/stage without host installation

# Inter-package dependencies (use either inline list OR [[package.dependencies]], not both):
# dependencies = ["base", { name = "starship", optional = true }]
# [[package.dependencies]]
# name = "nodejs"
# optional = true

[package.requirements]
# Evaluated before payload rendering; any unmet criterion skips the package cleanly.
# Each field accepts a single string or a list of strings:
# os = ["linux"]                         # "linux", "darwin", "windows", "freebsd"
# arch = ["x86_64", "aarch64"]           # "x86_64", "arm64", "aarch64", "x86"
# distro = ["arch", "ubuntu"]            # Linux /etc/os-release ID/ID_LIKE, "macos", "windows"
# binary = ["sway", "waybar"]            # Executables in host startup $PATH
# env = ["WAYLAND_DISPLAY"]              # Non-empty vars in host startup environment
# ip = ["192.168.1.0/24"]                # Exact IP, CIDR subnet, or wildcard (192.168.1.*)

# 6-tier package variables (Package > Workspace; supports ${VAR} stitching & \${VAR} escaping)
# [env.override]                         # Tier 1: beats facts & host env
# [env.secrets]                          # Tier 4: masked in logs, beats workspace secrets
[env.default]                            # Tier 5: standard package defaults
APP_PORT = "8080"
APP_DATA_DIR = "${HOME}/.local/share/${drift_package_name}"
# [env.fallback]                         # Tier 6: soft fallback & host var cache tracking

[hooks]
# Shared package-wide hook defaults (see `drift help hooks` for full details):
# timeout = false                        # Positive seconds, or false/-1/"none"/"disable"
# preflight_check = true                 # Verify scripts/binaries exist before staging
# failure_is_fatal = true                # Applies to install/update/uninstall hooks
# probe = "drift_hooks/check.sh"         # Exit 0 = met, non-zero = skip package
# prepare_source = "drift_hooks/prep.sh"
# post_render = "drift_hooks/post_render.sh"
# pre_install = "drift_hooks/bootstrap.sh"
# pre_update = "drift_hooks/pre_update.sh"
# post_update = "drift_hooks/reload.sh"
# pre_uninstall = "drift_hooks/pre_uninstall.sh"
# post_uninstall = "drift_hooks/post_uninstall.sh"
# health = "drift_hooks/health.sh"

# Per-hook policy sub-table:
# [hooks.post_install]
# command = "drift_hooks/post_install.sh"
# timeout = 30
# preflight_check = true
# failure_is_fatal = false

# Ad-hoc custom hooks (`drift hook <pkg> <name>`):
# [hooks.custom.reload]
# command = "drift_hooks/reload.sh"
# tier = "install"                       # "source" | "render" | "install" (default)
# timeout = 15

# Windows overrides (validated on every OS, applied on win32; inherits omitted sub-fields):
# [hooks.windows]
# pre_install = "drift_hooks/bootstrap.ps1"
# [hooks.windows.post_install]
# command = "drift_hooks/setup.ps1"

# Package-scoped render engine or workspace engine override (field-level inheritance):
# [render.custom]
# input_file = "config_data.json"        # Relative to src/<pkg>/ (pre-rendered filename)
# suffix = "custom"
# render_command = "jq -r -f %s %i"
# use_env = false                        # Default true; set false for pure input-file engines
```

---

## 1. `[package]` Field Reference

| Field | Default | Purpose |
| :--- | :--- | :--- |
| `name` | Folder name | Package identifier |
| `install_method` | Workspace | `"symlink"` or `"copy"` |
| `target_directory` | Workspace | Host destination (`~` and `${VAR}` supported) |
| `target_directory_windows` | *(none)* | Windows-only destination override |
| `source_directory` | `"."` | Payload subfolder inside `src/<pkg>/` |
| `hook_file` | `"drift_package.py"` | Python preprocessor path under `src/<pkg>/` |
| `sudo` | `false` | Elevate physical file ops only |
| `auto_rollback` | `false` | Auto-rollback batch on install failure |
| `fully_controlled_dirs` | `[]` | Subdirs audited for wild host files (FCD) |
| `enable_render` | `true` | Toggle template compilation |
| `enable_install` | `true` | Toggle host installation |
| `dependencies` | `[]` | Prerequisite packages for DAG ordering |

### Dependencies (`dependencies` / `[[package.dependencies]]`)
* **Inline syntax**: `dependencies = ["base", { name = "fzf", optional = true }]`
* **Table-array syntax**: `[[package.dependencies]]` with `name` and optional `optional = true`. Do not mix both syntaxes in the same file.
* **Semantics**: Required dependencies (`optional = false`, default) must exist and be enabled; optional dependencies only affect ordering when enabled. Drift stages and deploys in **topological order** (Kahn's DAG with cycle detection), uninstalls and rolls back in **reverse topological order**, and blocks uninstalling a package still required by another installed package (bypass with `--no-deps` or `--force`).

---

## 2. `[package.requirements]` Criteria

All fields accept either a single string or a list of strings and are evaluated **before** payload rendering:

| Field | Matches Against | Examples |
| :--- | :--- | :--- |
| `os` | Normalized OS family | `"linux"`, `"darwin"`, `"windows"`, `"freebsd"` |
| `arch` | CPU architecture | `"x86_64"`, `"arm64"`, `"aarch64"`, `"x86"` |
| `distro` | OS / Linux distro ID | `"arch"`, `"ubuntu"`, `"macos"`, `"windows"` |
| `binary` | Executables in host `$PATH` | `["sway", "waybar"]` |
| `env` | Non-empty host startup vars | `["WAYLAND_DISPLAY"]` |
| `ip` | Host non-loopback IP / CIDR | `"10.0.0.0/8"`, `"192.168.1.*"` |

* `distro` matches both `ID` and `ID_LIKE` from `/etc/os-release` on Linux.
* `binary` and `env` inspect the unmutated host startup environment (isolated from `[env.*]`).
* Combine with `[hooks] probe = "drift_hooks/check.sh"` for dynamic checks (exit `0` = met; non-zero = `SKIPPED`).

---

## 3. `[env.*]` & Variable Stitching

Packages share the same four symmetrical sub-tables as workspaces (`[env.override]`, `[env.secrets]`, `[env.default]`, `[env.fallback]`) with **Package > Workspace** precedence inside each tier:
* Values inside `[env.*]` support topological self-referencing (`$VAR`, `${VAR}`) with cycle detection and escape sequences (`\$VAR`, `\${VAR}`).
* Resolved variables and built-in facts (`${drift_os}`, `${drift_package_name}`, `${drift_package_target_dir}`, etc.) can be interpolated into string values across `[package]`, `[hooks]`, and `[render.*]` (never inside TOML keys or table headers).
* Run **`drift help env`** for the full 6-tier precedence ladder, built-in facts list, secret masking, and Windows vs. Unix rules.

---

## 4. Lifecycle Hooks Execution Matrix

All lifecycle and custom hooks execute **in user space without `sudo`**. Run **`drift help hooks`** for full syntax, `drift_hooks/` isolation, `cwd` semantics, `[hooks.custom]`, `[hooks.windows]`, timeouts, and `drift_package.py`.

| Hook | Trigger Stage | Default Tier |
| :--- | :--- | :--- |
| `probe` | Pre-flight requirement check | `source` |
| `prepare_source` | Before reading source templates | `source` |
| `post_render` | After sandbox compilation | `render` |
| `pre_install` | Before first-time host delivery | `install` |
| `post_install` | After first-time host delivery | `install` |
| `pre_update` | Before updating installed pkg | `install` |
| `post_update` | After updating installed pkg | `install` |
| `pre_uninstall` | Before removing host files | `install` |
| `post_uninstall` | After removing host files | `install` |
| `health` | During `drift health` probe | `install` |

* Reference hooks by their **post-render** path (e.g. `drift_hooks/health.sh` even when authored as `drift_hooks/health.sh.envst`).
* Trigger any hook manually with `drift hook <pkg> <name> [--from source|render|install]`, or skip hooks globally with `--no-hooks`.

---

## 5. `[render.<name>]` Package Render Engines

Packages can define local engines or override workspace engines with **field-level inheritance**:
* `input_file` — Must stay inside `src/<pkg>/`; specify the **pre-rendered** filename (e.g. `"vars.envst.json"`) so DAG dependencies resolve automatically.
* `suffix`, `render_command`, `use_env` — Inherited from the matching workspace engine when omitted (`use_env` defaults to `true`; set `false` for pure input-file external engines like `mustache`, `jinja2`, `tera`, `jq`, or `cue`).
* Package engines apply to Phase 2 hooks and Phase 3 payload files (Phase 1 `drift_package.*.toml` templates use global workspace engines only). See **`drift help render`**.

---

## 6. Dynamic Python Package Hook (`drift_package.py`)

Place `configure_package(context: PackageHookContext) -> Dict[str, Any]` in `src/<pkg>/drift_package.py` (or configure `[package] hook_file`) to mutate raw config dictionaries or inject remote vault secrets before variable stitching without touching `os.environ`. See **`drift help hooks`** (Section 6) for full context fields and examples.
