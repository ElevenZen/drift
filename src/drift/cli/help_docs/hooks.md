# 🪝 Package Lifecycle, Custom & Python Hooks (`drift help hooks`)

Drift supports two complementary kinds of hooks:
1. **Command / Lifecycle Hooks (`[hooks]`)** — Shell scripts, Python scripts, or system binaries triggered at package lifecycle milestones or on demand via `drift hook`.
2. **Dynamic Python Preprocessor Hooks (`drift_workspace.py` & `drift_package.py`)** — Programmatic Python functions that transform raw TOML configuration dictionaries in memory before variable stitching (ideal for host-driven logic and remote secret vaults).

---

## 1. The 10 Built-in Lifecycle Hooks

| Hook | When It Runs | Default Tier |
| :--- | :--- | :--- |
| `probe` | Before rendering payload (non-zero skips pkg) | `source` |
| `prepare_source` | Before reading/compiling source files | `source` |
| `post_render` | After compiling templates into `render/` | `render` |
| `pre_install` | Before first-time host delivery | `install` |
| `post_install` | After first-time host delivery | `install` |
| `pre_update` | Before updating an already-installed pkg | `install` |
| `post_update` | After updating an already-installed pkg | `install` |
| `pre_uninstall` | Before removing host files | `install` |
| `post_uninstall` | After removing host files | `install` |
| `health` | During `drift health` runtime checks | `install` |

* **Default Tier** applies when you trigger a hook manually with `drift hook <pkg> <hook>` without passing `--from`.
* **`copy` vs `symlink` timing**: With `install_method = "copy"`, host files stay on the old version while `pre_update` runs (ideal for stopping daemons before config files change). With `install_method = "symlink"`, symlinks point into `install/`, so new content is visible immediately after staging.

---

## 2. Where Hook Scripts Live (`drift_hooks/`)

Place package hook scripts inside `src/<pkg>/drift_hooks/`:

```text
src/my_app/
├── drift_package.toml
└── drift_hooks/
    ├── install.sh.envst   # Template compiled into .drift/hooks/install.sh
    └── lib/common.sh      # Helper sourced via `. ./lib/common.sh`
```

* **Control-plane isolation**: Drift compiles `src/<pkg>/drift_hooks/` into `<tier>/<pkg>/.drift/hooks/` and sets executable permissions (`0o755` on POSIX). Because `.drift/` is never deployed, hook scripts never leak into your host target directory.
* **Post-render paths in TOML**: Always reference the rendered path without template suffixes—e.g. `post_install = "drift_hooks/install.sh"` even when the source file is `drift_hooks/install.sh.envst`.

---

## 3. Configuration Syntax (`drift_package.toml`)

```toml
[hooks]
# Shared defaults for hooks in this package:
timeout = 60            # Seconds (optional; omit to inherit [settings] hook_timeout; false/-1 disables)
failure_is_fatal = true # Applies to install/update/uninstall hooks

# Single command (internal script, external script, or PATH binary)
post_install = "drift_hooks/install.sh"
post_update = "systemctl --user reload my-app"

# Multi-step sequential command list
pre_update = [
    "drift_hooks/check_state.sh",
    "systemctl --user stop my-app",
]

# Per-hook options table
[hooks.post_uninstall]
command = "drift_hooks/cleanup.sh"
timeout = 30
failure_is_fatal = false
preflight_check = true

# Optional Windows-only overrides (validated on every OS, applied on Windows)
[hooks.windows]
post_install = "drift_hooks/install.ps1"

# User-defined on-demand hooks (`drift hook my_app reload`)
[hooks.custom.reload]
command = "drift_hooks/reload.sh"
tier = "install"        # Optional: "install" (default), "render", or "source"
timeout = 15
```

---

## 4. Execution Rules (`cwd`, Environment, Privileges & Timeouts)

* **User-space only**: Hooks never run under `sudo`. If one specific step needs root, invoke `sudo` explicitly inside your script.
* **Working directory (`cwd`)**:
  * Internal scripts (`drift_hooks/...`): `cwd` is the script's parent directory (`script_path.parent`), so relative helpers like `. ./lib/common.sh` always work.
  * External scripts & `PATH` binaries: `cwd` is the active package tier directory (`src/<pkg>`, `render/<pkg>`, or `install/<pkg>`).
  * The package's host target path is always available in `$drift_package_target_dir`.
* **Environment variables**: Hooks receive the full 6-tier package environment (explicit `env=`, zero mutation of `os.environ`), runtime facts (`drift_hook=1`, `drift_non_interactive=1`, `drift_hook_name`, `drift_hook_tier`), and non-interactive defaults (`PAGER=cat`, `GIT_PAGER=cat`, `SYSTEMD_PAGER=cat`, `BAT_PAGER=cat`, `DEBIAN_FRONTEND=noninteractive`, `CI=true`) unless overridden in `[env.override]`. See `drift help env`.
* **Timeout precedence**: `[hooks.<name>] timeout` → `[hooks] timeout` → workspace `[settings] hook_timeout` → unlimited (`None`). Set `timeout = false` or `-1` to disable a timeout.
* **Fatal vs. non-fatal failures**: When `failure_is_fatal = true` on install/update hooks, failure aborts deployment and respects the rollback policy (`drift help rollback`). When `false`, the error is logged as a warning and deployment continues.

---

## 5. Running & Bypassing Hooks from the CLI

```bash
# Run a lifecycle or custom hook on demand
drift hook my_app reload
drift hook my_app post_render --from render
drift hook my_app prepare_source --from source

# Run runtime health probes across installed packages
drift health

# Skip all hooks during deployment, rollback, or uninstall
drift deploy --no-hooks
drift rollback my_app --no-hooks
drift uninstall my_app --force --no-hooks
```

---

## 6. Dynamic Python Preprocessor Hooks (`drift_workspace.py` & `drift_package.py`)

When static TOML and `${VAR}` stitching are not enough—such as dynamically selecting packages per hostname or fetching credentials from remote vaults (`op`, `bw`, Vault, AWS Secrets Manager)—use a Python preprocessor hook.

### Execution Model & Pipeline Position
1. Drift merges `*.toml` + `*.local.toml` into a raw configuration dictionary.
2. Drift executes `configure_workspace(context)` or `configure_package(context)` **before** `[env.*]` topological stitching and cross-section `${VAR}` interpolation.
3. Execution is strictly **clean-room**: `os.environ` is never mutated. Values injected into `context.config["env"]` participate in 6-tier resolution and template interpolation automatically.

### Workspace vs. Package Python Hooks

| Aspect | Workspace Hook | Package Hook |
| :--- | :--- | :--- |
| **Default File** | `config/drift_workspace.py` | `src/<pkg>/drift_package.py` |
| **Custom Path Key** | `[workspace] hook_file` | `[package] hook_file` |
| **Entry Function** | `configure_workspace(context)` | `configure_package(context)` |
| **Context Type** | `WorkspaceHookContext` | `PackageHookContext` |

**Shared `context` attributes**:
* `context.config` — Mutable raw merged TOML dictionary (`Dict[str, Any]`).
* `context.env` / `context.get_env(key, default=None)` — In-memory environment snapshot (exact lookup on Unix; case-insensitive on Windows).
* `context.facts` and shortcuts `context.os`, `context.arch`, `context.distro`, `context.hostname`, `context.user`.

**Scope-specific `context` attributes**:
* `WorkspaceHookContext`: `context.drift_root` (`Path`), `context.discovered_packages` (`List[str]`).
* `PackageHookContext`: `context.package_name`, `context.package_dir` (`Path`), `context.workspace_config`, `context.package_facts`.

### Example: `config/drift_workspace.py`

```python
from __future__ import annotations
from typing import TYPE_CHECKING, Any, Dict

if TYPE_CHECKING:
    from drift.hooks import WorkspaceHookContext


def configure_workspace(context: WorkspaceHookContext) -> Dict[str, Any]:
    cfg = context.config

    # Inject OS-specific defaults or fetch remote vault tokens into [env.secrets]
    env_default = cfg.setdefault("env", {}).setdefault("default", {})
    if context.os == "darwin":
        env_default["HOMEBREW_PREFIX"] = "/opt/homebrew"

    # Toggle packages dynamically based on host facts
    enable = cfg.setdefault("packages", {}).setdefault("enable", {})
    enable["cuda_tools"] = context.os == "linux" and "gpu" in context.hostname
    enable["macos_apps"] = context.os == "darwin"
    return cfg
```

### Example: `src/my_app/drift_package.py`

```python
from __future__ import annotations
from typing import TYPE_CHECKING, Any, Dict

if TYPE_CHECKING:
    from drift.hooks import PackageHookContext


def configure_package(context: PackageHookContext) -> Dict[str, Any]:
    cfg = context.config
    pkg = cfg.setdefault("package", {})

    if context.os == "darwin":
        pkg["target_directory"] = "~/Library/Application Support/my_app"

    # Values injected into [env.*] participate in stitching and secret masking
    env_override = cfg.setdefault("env", {}).setdefault("override", {})
    env_override["APP_MODE"] = "prod" if "prod" in context.hostname else "dev"
    return cfg
```

---

## 📚 Related Documentation

* `drift help health` — Runtime health probes (`drift health`) and exit codes.
* `drift help env` — 6-tier variables, runtime hook facts, and Windows/Unix rules.
* `drift help rollback` — How fatal hook failures interact with automatic rollback.
* `drift help drift_package.toml` — Complete package configuration reference.
* `drift help drift_workspace.toml` — Complete workspace configuration reference.
