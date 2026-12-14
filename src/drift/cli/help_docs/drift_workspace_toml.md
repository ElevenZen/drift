# 📝 drift_workspace.toml Complete Global Configuration Reference

A Drift workspace is configured by `config/drift_workspace.toml`, merged in strict order with optional local overrides in `config/drift_workspace.local.toml` (gitignored) and optional Python preprocessing in `config/drift_workspace.py`.

For conceptual deep-dives, see the dedicated manuals:
* **Workspace Layout & Multi-Machine Overrides**: `drift help workspace`
* **6-Tier Environment, Facts & Secrets**: `drift help env`
* **Python Preprocessor & Lifecycle Hooks**: `drift help hooks`
* **Render Engines & DAG Compilation**: `drift help render`
* **Rollback Policy**: `drift help rollback`

---

## 📄 Annotated Template

```toml
syntax_version = 1                       # Drift config syntax version (current: 1)

[workspace]
source_directory = "src"                 # Relative to workspace root
render_directory = "render"
install_directory = "install"
backup_directory = "backup"
default_target_directory = "~"           # Global fallback for packages (~ and ${VAR} supported)
default_install_method = "symlink"       # "symlink" or "copy"
# hook_file = "drift_workspace.py"       # Optional Python hook relative to config/

# 6-tier workspace variables (supports ${VAR} topological stitching & \${VAR} escaping)
# [env.override]                         # Tier 1: beats facts & host env
# [env.secrets]                          # Tier 4: masked in logs, beats [secrets]/secrets.env
[env.default]                            # Tier 5: standard workspace defaults
SOCKS_PROXY_HOST = "127.0.0.1"
SOCKS_PROXY_PORT = "1080"
DRIFT_SAMPLE_SOCKS_PROXY = "socks5h://${SOCKS_PROXY_HOST}:${SOCKS_PROXY_PORT}"
# [env.fallback]                         # Tier 6: soft fallback & host var cache tracking

# Optional in-memory secret decryption (when omitted, Drift reads config/secrets.env if present):
# [secrets]
# secrets_file = "secrets.env.age"       # %s: relative to config/ (or absolute / ~)
# key_file = "~/.ssh/id_ed25519"         # %i: optional key/identity file
# decrypt_command = "age -d -i %i %s"    # stdout parsed as UTF-8 KEY=VALUE lines (shell=False)

# Built-in zero-dependency variable substitution engine (Windows + POSIX)
[render.envsubst]
suffix = "envst"
render_command = "internal"

# External DAG-chained engine example (use_env = false for pure input-file compilers)
[render.mustache]
input_file = "mustache.envst.json"       # Pre-rendered filename inside config/
suffix = "mustache"
render_command = "mustache %i %s"
use_env = false

[settings]
# hook_inject_non_interactive_envs = true
# ensure_hooks_executable_in_src = true
# enable_symlink_on_windows = false
# hook_output_encoding = "system"        # "system" or Python codec (e.g. "utf-8")
# hook_timeout = false                   # Positive seconds, or false/-1/"none"/"disable"
# git_user_name = "Drift Bot"
# git_user_email = "drift@localhost"
# rollback = "auto"                      # "auto" | "always"/"yes" | "never"/"no"

[packages.enable]
DEFAULT = false                          # Default state for unlisted src/<pkg>/ folders
shell = true
nvim = true
```

---

## 1. `[workspace]` & 3-Layer Merging Hierarchy

| Field | Default | Purpose |
| :--- | :--- | :--- |
| `source_directory` | `"src"` | Relative path to source packages |
| `render_directory` | `"render"` | Relative path to render sandbox |
| `install_directory` | `"install"` | Relative path to state database |
| `backup_directory` | `"backup"` | Relative path to backup archive |
| `default_target_directory` | `"~"` | Fallback host target for packages |
| `default_install_method` | `"symlink"` | Fallback deploy method (`symlink`/`copy`) |
| `hook_file` | `"drift_workspace.py"` | Python preprocessor under `config/` |

Configuration loads through three layers before validation:
1. **`config/drift_workspace.toml`** — Version-controlled shared baseline.
2. **`config/drift_workspace.local.toml`** — Uncommitted, gitignored deep-merged machine overrides.
3. **`config/drift_workspace.py`** — Dynamic `configure_workspace(context)` hook executed before variable stitching without mutating `os.environ` (see **`drift help hooks`**, Section 6).

---

## 2. `[env.*]` & `[secrets]`

| Tier | Name | Source | Beats Host? |
| :---: | :--- | :--- | :---: |
| **1** | Override | `[env.override]` | Yes |
| **2** | Facts | `drift_*` / `drift_package_*` | Yes |
| **3** | Ambient | Host `os.environ` / CLI | Base |
| **4** | Secrets | `[env.secrets]`, `[secrets]` / `secrets.env` | No |
| **5** | Default | `[env.default]` | No |
| **6** | Fallback | `[env.fallback]` | No |

* Within each tier, **Package > Workspace**.
* Values in `[env.*]` support topological `${VAR}` self-referencing (Kahn's DAG with cycle detection), unidirectional interpolation into non-env sections, and `\${VAR}` escaping (values only—never TOML keys or headers).
* `[secrets]` supports `secrets_file`, optional `key_file`, and optional `decrypt_command` (`%s` / `%i`, `shell=False`); omitting `[secrets]` loads `config/secrets.env` when present.
* Run **`drift help env`** for built-in facts, secret masking, `use_env` cache scoping, and OS rules.

---

## 3. `[render.<name>]` Global Render Engines

| Field | Default | Purpose |
| :--- | :--- | :--- |
| `suffix` | *(required)* | Bare alphanumeric trigger token (`"envst"`) |
| `render_command` | *(required)* | `"internal"` or shell command (`%s`, `%i`) |
| `input_file` | *(none)* | Pre-rendered data file inside `config/` |
| `use_env` | `true` | Inject resolved env & hash it in cache |

* Specify `input_file` using its **pre-rendered** name (e.g. `"mustache.envst.json"`) so Drift compiles upstream templates first in topological order.
* Set `use_env = false` on pure input-file external engines (`mustache`, `jinja2 %s %i`, `tera --template %s %i`, `jq`, `cue`, `jsonnet`) to avoid cache churn from unrelated env/fact changes. Keep `use_env = true` for `internal` and env-reading commands (GNU `envsubst`, `gomplate`, `tera --env`). See **`drift help render`**.

---

## 4. `[settings]` Workspace Behavioral Flags

| Field | Default | Purpose |
| :--- | :--- | :--- |
| `hook_inject_non_interactive_envs` | `true` | Inject `PAGER=cat`, `CI=true`, etc. in hooks |
| `ensure_hooks_executable_in_src` | `true` | Auto `chmod 0o755` on `src/<pkg>/drift_hooks/` |
| `enable_symlink_on_windows` | `false` | Opt in to native symlinks on Windows |
| `hook_output_encoding` | `"system"` | Hook stdout/stderr codec (`"system"` or name) |
| `hook_timeout` | `false` | Global hook timeout in seconds (`false`=off) |
| `git_user_name` | *(none)* | Git `user.name` applied by `drift repair` |
| `git_user_email` | *(none)* | Git `user.email` applied by `drift repair` |
| `rollback` | `"auto"` | Workspace auto-rollback policy (`auto`/`always`/`never`) |

---

## 5. `[packages.enable]` Package Activation

* Explicit entries map `src/<pkg>/` folder names to `true` or `false`.
* `DEFAULT = false` (opt-in whitelist, default) or `DEFAULT = true` (opt-out) governs unlisted packages.
* Precedence: `DEFAULT` → `drift_workspace.toml` → `drift_workspace.local.toml` → `drift_workspace.py`.
* Toggle entries safely from the CLI without losing comments or formatting:
  ```bash
  drift enable nvim zsh            # edits config/drift_workspace.toml
  drift disable --local docker     # edits config/drift_workspace.local.toml
  drift enable -n tmux             # dry-run diff preview
  ```
